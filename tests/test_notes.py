from __future__ import annotations

import os
import random
import re
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import ghsync.notes as notes
from ghsync.config import DAILY_DIR
from ghsync.errors import ConfigError, NoteConflictError, NoteError, VaultUnavailableError
from ghsync.models import DATA_TYPES, MACHINE_FIELDS, METRIC_FIELDS, HealthDay
from ghsync.notes import NoteWriter, render_summary
from vault_factory import (
    EMPTY_DAY, HANDWRITTEN, HANDWRITTEN_DAY, LEGACY, LEGACY_DAY, ODD, ODD_DAY,
    build_vault, example_day, full_day, note_path, put,
)

TZ = timezone(timedelta(hours=-5))
T1, T2, T3 = (datetime(2031, 2, d, 3, 0, tzinfo=TZ) for d in (1, 2, 3))


class Clock:
    def __init__(self):
        self.time = T1

    def __call__(self):
        return self.time


@pytest.fixture
def vault(tmp_path):
    return build_vault(tmp_path)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def backups(tmp_path):
    return tmp_path / "state/backups"


@pytest.fixture
def writer(vault, clock, backups):
    return NoteWriter(vault, DAILY_DIR, now=clock, backup_dir=backups)


_NOTE = re.compile(rb"(?:\xef\xbb\xbf)?---[ \t]*\r?\n((?:.*?\n)??)---[ \t]*(?:\r?\n|\Z)", re.S)


def front(content: str | bytes) -> dict:
    raw = content.encode("utf-8") if isinstance(content, str) else content
    return yaml.safe_load(_NOTE.match(raw)[1].decode("utf-8")) or {}


def body(content: bytes) -> bytes:
    """Everything after the closing fence."""
    m = _NOTE.match(content)
    return content[m.end():] if m else content


def tree(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.lstat().st_mtime_ns, p.lstat().st_mode, p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))}


def patch(tmp_path: Path, before: bytes | None, diff: str) -> bytes:
    """Apply a diff with git, to prove it is exact."""
    work = tmp_path / "apply"
    target = work / DAILY_DIR
    target.mkdir(parents=True)
    name = re.search(r"\+\+\+ b/.*/([^/\t]+)\t", diff)[1]
    if before is not None:
        (target / name).write_bytes(before)
    subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], input=diff.encode(), cwd=work, check=True,
                   env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path), "GIT_CONFIG_GLOBAL": "/dev/null"})
    return (target / name).read_bytes()


# --- new notes -----------------------------------------------------------------------------------

def test_new_note(writer, vault):
    day = full_day(EMPTY_DAY)
    assert writer.write(day).status == "created"
    text = note_path(vault, EMPTY_DAY).read_text("utf-8")
    data = front(text)
    assert list(data) == list(MACHINE_FIELDS)
    assert data["date"] == EMPTY_DAY and data["source"] == "google-health"
    for field in ("steps", "distance_km", "flights_climbed", "carbs_g", "exercise_sessions"):
        assert data[field] == day.values[field] and type(data[field]) is type(day.values[field])
    assert data["sleep_start"] == datetime.fromisoformat(day.values["sleep_start"])
    assert data["synced_at"] == T1
    assert data["estimated_fields"] == ["calories_out_total", "vo2_max"]
    assert data["retained_fields"] is None
    assert all(data[f"source_{g}"] == "google-health" for g in ("activity", "energy", "sleep", "body"))
    assert "\nsource: google-health\n" in text and "\nsource_sleep: google-health\n" in text
    assert "# Health — 2031-01-08\n" in text and text.endswith("## Notes\n\n")


def test_new_note_body_reads_only_known_fields(writer, vault):
    writer.write(full_day(EMPTY_DAY))
    text = body(note_path(vault, EMPTY_DAY).read_bytes()).decode()
    assert set(re.findall(r"this\.(\w+)", text)) <= set(METRIC_FIELDS)
    assert "::" not in text                                 # would create Dataview inline fields
    for query in re.findall(r"`= ([^`]*)`", text):
        assert "default(" in query and query.count("(") == query.count(")")
    assert "2222" not in text                               # values live in the frontmatter only


def test_absent_is_empty_and_zero_is_zero(writer, vault):
    writer.write(HealthDay(EMPTY_DAY, {"steps": 0}))
    text = note_path(vault, EMPTY_DAY).read_text("utf-8")
    assert "\nsteps: 0\n" in text and "\nweight_lb:\n" in text and "\nretained_fields:\n" in text
    data = front(text)
    assert data["source_activity"] == "google-health" and data["source_body"] is None


def test_new_note_with_failed_types_leaves_them_empty_then_fills(writer, vault):
    writer.write(full_day(EMPTY_DAY, failed={"weight": "api_error"}))
    assert front(note_path(vault, EMPTY_DAY).read_bytes())["weight_lb"] is None
    writer.write(full_day(EMPTY_DAY))
    assert front(note_path(vault, EMPTY_DAY).read_bytes())["weight_lb"] == 122.2


def test_nothing_read_means_nothing_written(writer, vault):
    failed = dict.fromkeys(DATA_TYPES, "api_error")
    before = tree(vault)
    for day in (EMPTY_DAY, LEGACY_DAY):
        assert writer.write(full_day(day, failed=failed)).status == "unchanged"
    assert tree(vault) == before


@pytest.mark.parametrize("content", [b"", b"\xef\xbb\xbf"])
def test_empty_file_becomes_a_full_note(writer, vault, content):
    path = put(vault, EMPTY_DAY, content)
    assert writer.write(full_day(EMPTY_DAY)).status == "updated"
    assert path.read_bytes().startswith(content + b"---\n")
    assert b"## Notes" in path.read_bytes()
    assert writer.write(full_day(EMPTY_DAY)).status == "unchanged"


# --- existing notes --------------------------------------------------------------------------------

def test_legacy_upgrade(writer, vault):
    path = note_path(vault, LEGACY_DAY)
    day = full_day(LEGACY_DAY, weight_lb=None, weight_kg=None, body_fat_pct=None, resting_hr=None, calories_in=None)
    assert writer.write(day).status == "updated"
    after = path.read_bytes()
    data = front(after)
    assert body(after) == body(LEGACY.encode())
    assert list(data)[:9] == ["date", "source", "steps", "distance_km", "flights_climbed", "weight_lb",
                              "sleep_hours", "resting_hr", "calories_in"]
    assert data["steps"] == 2222 and data["sleep_hours"] == 7.22 and data["flights_climbed"] == 0
    assert (data["weight_lb"], data["resting_hr"], data["calories_in"]) == (111.1, 41, 1001)
    assert data["retained_fields"] == ["calories_in", "weight_lb", "resting_hr"]
    assert data["source_body"] is None                      # nothing in it is Google's
    assert data["source_vitals"] == "google-health"         # hrv is; resting_hr is listed as retained
    # and they survive every later run, even though source_vitals is now google-health
    assert writer.write(day).status == "unchanged"
    assert path.read_bytes() == after


def test_retained_value_is_replaced_once_google_has_one(writer, vault):
    writer.write(full_day(LEGACY_DAY, weight_lb=None))
    assert front(note_path(vault, LEGACY_DAY).read_bytes())["retained_fields"] == ["weight_lb"]
    writer.write(full_day(LEGACY_DAY))
    data = front(note_path(vault, LEGACY_DAY).read_bytes())
    assert data["weight_lb"] == 122.2 and data["retained_fields"] is None


def test_manual_weight_kept_when_google_has_no_body_data(writer, vault):
    day = full_day(EMPTY_DAY, weight_lb=None, weight_kg=None, body_fat_pct=None)
    writer.write(day)
    path = note_path(vault, EMPTY_DAY)
    path.write_bytes(path.read_bytes().replace(b"\nweight_lb:\n", b"\nweight_lb: 133.3\n"))
    writer.write(day)
    data = front(path.read_bytes())
    assert data["weight_lb"] == 133.3 and data["retained_fields"] == ["weight_lb"]
    assert data["source_body"] is None
    writer.write(day)
    assert front(path.read_bytes()) == data


def test_value_corrected_then_removed_by_google(writer, vault, clock, backups):
    writer.write(full_day(EMPTY_DAY))
    path = note_path(vault, EMPTY_DAY)
    clock.time = T2
    result = writer.write(full_day(EMPTY_DAY, steps=3333))
    changed = [x for x in result.diff.splitlines() if x[0] in "+-" and x[:3] not in ("+++", "---")]
    assert changed == ["-steps: 2222", "+steps: 3333", f"-synced_at: {T1.isoformat()}", f"+synced_at: {T2.isoformat()}"]
    assert not backups.exists()                             # ghsync's own note, nothing of the user's lost
    before = path.read_bytes()
    clock.time = T3
    writer.write(full_day(EMPTY_DAY, steps=None))
    data = front(path.read_bytes())
    assert data["steps"] is None and data["retained_fields"] is None and data["synced_at"] == T3
    assert [p.read_bytes() for p in backups.iterdir()] == [before]      # clearing a value is recoverable


def test_group_provenance_is_cleared_when_google_removes_everything(writer, vault):
    writer.write(full_day(EMPTY_DAY))
    writer.write(full_day(EMPTY_DAY, weight_lb=None, weight_kg=None, body_fat_pct=None))
    data = front(note_path(vault, EMPTY_DAY).read_bytes())
    assert data["source_body"] is None and data["weight_lb"] is None and data["retained_fields"] is None


def test_estimated_flag_follows_the_value(writer, vault):
    writer.write(full_day(EMPTY_DAY))
    writer.write(full_day(EMPTY_DAY, vo2_max=None))
    assert front(note_path(vault, EMPTY_DAY).read_bytes())["estimated_fields"] == ["calories_out_total"]
    writer.write(full_day(EMPTY_DAY, vo2_max=None, failed={"total-calories": "api_error"}))
    assert front(note_path(vault, EMPTY_DAY).read_bytes())["estimated_fields"] == ["calories_out_total"]


def test_partial_fetch_leaves_unknown_fields_alone(writer, vault):
    writer.write(full_day(EMPTY_DAY))
    path = note_path(vault, EMPTY_DAY)
    before = path.read_bytes()
    failed = {"sleep": "api_error", "weight": "missing_scope", "exercise": "api_error"}
    assert writer.write(full_day(EMPTY_DAY, failed=failed)).status == "unchanged"
    writer.write(full_day(EMPTY_DAY, failed=failed, steps=3333, body_fat_pct=None))
    data, old = front(path.read_bytes()), front(before)
    assert {k for k in data if data[k] != old[k]} == {"steps", "body_fat_pct"}
    assert data["source_body"] == "google-health"           # the unread weight still came from Google


def test_partial_fetch_does_not_claim_legacy_values(writer, vault):
    """weight unread while body fat is present: the old weight must not later be taken for Google's."""
    writer.write(full_day(LEGACY_DAY, failed={"weight": "api_error"}))
    path = note_path(vault, LEGACY_DAY)
    data = front(path.read_bytes())
    assert data["source_body"] == "google-health" and data["retained_fields"] == ["weight_lb"]
    assert "weight_kg" not in data                          # unread and missing: not added
    writer.write(full_day(LEGACY_DAY, weight_lb=None, weight_kg=None))
    assert front(path.read_bytes())["weight_lb"] == 111.1


def test_foreign_provenance_label_is_kept(writer, vault):
    put(vault, EMPTY_DAY, "---\nweight_lb: 133.3\nsource_body: manual\n---\n")
    writer.write(full_day(EMPTY_DAY, weight_lb=None, weight_kg=None, body_fat_pct=None))
    assert front(note_path(vault, EMPTY_DAY).read_bytes())["source_body"] == "manual"


def test_odd_note(writer, vault):
    path = note_path(vault, ODD_DAY)
    writer.write(full_day(ODD_DAY, weight_lb=None))
    text = path.read_text("utf-8")
    assert body(path.read_bytes()) == body(ODD.encode())
    assert '"date": 2031-01-07   # quoted key\n' in text
    assert "\nsteps: 2222  # text, not a number\n" in text          # text corrected to a number
    assert "aliases: ['It''s Tuesday', \"tab\\there\"]\n" in text
    assert "-   fake/nested   # odd spacing\n" in text
    assert "poem: |\n  steps: 999\n  # not a comment\n\n  last line\nweight_lb: 122.2\n" in text
    assert "folded: >-\n  one\n  two\n---\nBody" in text
    assert "\n# a comment inside the list\n" in text and "old session" not in text
    assert front(text)["exercise_sessions"] == full_day(ODD_DAY).values["exercise_sessions"]
    assert writer.write(full_day(ODD_DAY, weight_lb=None)).status == "unchanged"


def test_body_without_frontmatter_gets_a_block_in_front(writer, vault):
    path = note_path(vault, HANDWRITTEN_DAY)
    writer.write(full_day(HANDWRITTEN_DAY))
    assert path.read_bytes().endswith(b"---\n" + HANDWRITTEN.encode())
    assert front(path.read_bytes())["steps"] == 2222


@pytest.mark.parametrize("content", ["---\n---\nbody", "---\n# only a comment\n---\nbody", "---\n\n---\nbody",
                                     "---  \nmood: ok\n--- \nbody", "---\nmood: ok\n---"])
def test_minimal_frontmatter(writer, vault, content):
    path = put(vault, EMPTY_DAY, content)
    writer.write(full_day(EMPTY_DAY))
    after = path.read_text("utf-8")
    kept = content.rindex("---")
    assert after.startswith(content[:kept]) and after.endswith(content[kept:])
    assert yaml.safe_load(after.split("\n---")[0])["steps"] == 2222


@pytest.mark.parametrize("content", [
    b"---\nsteps: 1\nno end",
    b"---",
    b"---\nsteps: 1\nsteps: 2\n---\n",
    b"---\nmood: {a: 1, a: 2}\n---\n",
    b"---\n- a\n- b\n---\n",
    b"---\n{steps: 1}\n---\n",
    b"---\njust text\n---\n",
    b"---\ntitle: a: b\n---\n",
    b"---\ntitle: {{title}}\n---\n",
    b"---\nwhen: 2031-13-45\n---\n",
    b"---\n\tsteps: 1\n---\n",
    b"---\na: 1\n...\n---\n",
    b"---\nsteps: &x 1\nother: *x\n---\n",
    b"---\r\rsteps: 1\r---\r",
    b"---\ntitle: caf\xe9\n---\n",
    b"\xff\xfe-\x00-\x00-\x00",
    b"---\ndate: 2031-01-09\n---\n",
    b"---\ndate: someday\n---\n",
])
def test_unsafe_notes_are_refused_untouched(writer, vault, backups, content):
    path = put(vault, EMPTY_DAY, content)
    before = tree(vault)
    for call in (writer.plan, writer.write):
        with pytest.raises(NoteError) as error:
            call(full_day(EMPTY_DAY))
        assert "caf" not in str(error.value) and "someday" not in str(error.value)
    assert path.read_bytes() == content and tree(vault) == before and not backups.exists()


@pytest.mark.parametrize("value", ["2031-01-08", '"2031-01-08"', "2031-01-08T00:00:00", ""])
def test_date_already_right_or_empty(writer, vault, value):
    path = put(vault, EMPTY_DAY, f"---\ndate: {value}\n---\n")
    writer.write(full_day(EMPTY_DAY))
    data = front(path.read_bytes())
    assert str(data["date"]).startswith("2031-01-08")
    if value:
        assert f"date: {value}\n" in path.read_text("utf-8")


NASTY = ['a: b', '"quoted" \'single\'', "# hash", "[[Link|alias]] #tag", "line\nbreak\r\n", "---", "- dash", "tab\t",
         "back\\slash", "{x}", "&a *b !c %d @e `f`", "null", "123", "2031-01-01", "é 🏃 \u2028 \x85 \x07 \ud800", " pad "]


def test_strings_round_trip(writer, vault):
    day = full_day(EMPTY_DAY, exercise_sessions=NASTY)
    writer.write(day)
    text = note_path(vault, EMPTY_DAY).read_text("utf-8")
    assert yaml.safe_load(text.split("\n---\n")[0])["exercise_sessions"] == NASTY
    assert writer.write(day).status == "unchanged"


@pytest.mark.parametrize("value", [1e-05, 1e20, 0.1 + 0.2, 7, -1.5])
def test_numbers_stay_numbers(writer, vault, value):
    writer.write(full_day(EMPTY_DAY, fat_g=value))
    assert front(note_path(vault, EMPTY_DAY).read_bytes())["fat_g"] == value
    assert writer.write(full_day(EMPTY_DAY, fat_g=value)).status == "unchanged"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, {"a": 1}])
def test_unusable_values_are_refused(writer, vault, value):
    with pytest.raises(NoteError):
        writer.write(full_day(EMPTY_DAY, fat_g=value))
    assert not note_path(vault, EMPTY_DAY).exists()


def test_equal_values_written_differently_are_left_alone(writer, vault):
    """Obsidian's property editor restyles YAML; that alone must not cause a rewrite."""
    writer.write(full_day(EMPTY_DAY))
    path = note_path(vault, EMPTY_DAY)
    text = path.read_text("utf-8")
    text = text.replace("carbs_g: 122.0", "carbs_g: 122").replace(
        "estimated_fields: [calories_out_total, vo2_max]", "estimated_fields:\n  - calories_out_total\n  - vo2_max"
    ).replace("sleep_start: 2031-01-04T23:02:00-05:00", 'sleep_start: "2031-01-04T23:02:00-05:00"')
    path.write_text(text, "utf-8")
    assert writer.write(full_day(EMPTY_DAY)).status == "unchanged"


# --- property-style: random notes -------------------------------------------------------------------

UNKNOWN = [
    "mood: good", "title: 'It''s'", 'quote: "a \\" b"', "tags: [a, 'b', \"c: d\"]", "tags2:\n- a\n-  b # c",
    "nested:\n    steps: 7\n    deep: {x: [1, 2]}\n    list:\n      - k: v\n        w: z", "empty:", "tilde: ~",
    "poem: |\n  steps: 1\n\n  # text", "fold: >-\n  a\n  b", "keep: |+\n  a\n\n", "multi: one\n  two\n  three",
    "0123: octal", "yes: 12:30", "when: 2031-01-02T03:04:05Z", "'quoted key': 1", "? complex\n: value",
    "link: \"[[Note]]\"", "ünï: ✓", "nan: .nan", "anchor: &z [1]\nalias: *z", "trail: x   ", "long: \"a\n  b\"",
    "steps_goal: 9000", "Steps: 5",
]
MACHINE = [
    "steps: 11", "steps: '11'", "steps:", "steps:    # none", "distance_km: 1.10 # km", "weight_lb: 111.1",
    "exercise_sessions:\n- a\n- b", "exercise_sessions: [a, 'b # c'] # d", "exercise_sessions: |\n  a\n  b\n",
    "exercise_sessions:\n  - a # one\n  # two\n  - b # three", "calories_in: \"1001\"", "resting_hr:\n  41",
    "source: apple-health", "source: google-health", "date: 2031-01-08", "'date': 2031-01-08", "synced_at: ",
    "retained_fields: [weight_lb]", "retained_fields:\n- resting_hr", "source_body: google-health",
    "source_vitals: google-health", "source_nutrition: manual", "fat_g: 1", "hrv_ms: ''", "water_ml: []",
]
FILLER = ["", "# comment", "  # indented comment", "   "]
BODIES = ["", "text", "\n\n# H\n\n---\nsteps: 5\n---\n", "a  \n\tb\n\n\n", "```yaml\n---\nsteps: 1\n---\n```", "é\u2028x\x0cy"]


def random_note(rng: random.Random) -> tuple[bytes, list[str], str, str]:
    def name(block):
        return block.partition(":")[0].strip("'")
    pool = rng.sample(UNKNOWN, rng.randint(0, 7)) + rng.sample(MACHINE, rng.randint(0, 9))
    rng.shuffle(pool)
    blocks = list({name(b) if not b.startswith("?") else b: b for b in pool}.values())
    parts = []
    for block in blocks:
        parts += [block] + ([rng.choice(FILLER)] if rng.random() < .3 else [])
    eol = rng.choice(["\n", "\n", "\r\n"])
    text = "\n".join(["---", *parts, "---"]) + rng.choice(["", "\n"])
    if text.endswith("\n"):
        text += rng.choice(BODIES)
    bom = rng.choice(["", "", "\ufeff"])
    foreign = [b for b in blocks if name(b) not in MACHINE_FIELDS]
    return (bom + text.replace("\n", eol)).encode(), [b.replace("\n", eol) for b in foreign], eol, bom


def random_day(rng: random.Random) -> HealthDay:
    failed = {t: "api_error" for t in rng.sample(DATA_TYPES, rng.choice([0, 0, 1, 3]))}
    absent = dict.fromkeys(rng.sample(METRIC_FIELDS, rng.randint(0, 20)))
    return full_day(EMPTY_DAY, failed=failed, **absent)


@pytest.mark.parametrize("seed", range(600))
def test_random_notes_keep_everything_that_is_not_ours(tmp_path, seed):
    rng = random.Random(seed)
    vault = tmp_path / "v"
    content, foreign, eol, bom = random_note(rng)
    path = put(vault, EMPTY_DAY, content)
    writer = NoteWriter(vault, DAILY_DIR, now=lambda: T1, backup_dir=tmp_path / "b")
    day = random_day(rng)

    snapshot = tree(tmp_path)
    plan = writer.plan(day)
    assert tree(tmp_path) == snapshot                       # planning writes nothing
    result = writer.write(day)
    after = path.read_bytes()
    assert result.diff == plan.diff and result.status == plan.status.replace("would_update", "updated")

    old, new, new_text = front(content), front(after), after.decode()
    # body, unknown keys (as bytes, in order) and comments
    assert body(after) == body(content)
    position = 0
    for block in foreign:
        position = new_text.index(eol + block, position) + 1
    assert repr([i for i in old.items() if i[0] not in MACHINE_FIELDS]) == \
        repr([i for i in new.items() if i[0] not in MACHINE_FIELDS])
    assert content.count(b"#") <= after.count(b"#") + str(old.get("exercise_sessions")).count("#")
    assert new_text.startswith(bom + "---" + eol) and (eol == "\n" or "\n" not in new_text.replace("\r\n", ""))
    # nothing is lost: each old value is kept, replaced by Google's, or was ghsync's own
    kept = new["retained_fields"] or []
    for field in METRIC_FIELDS:
        if old.get(field) in (None, "", []):
            continue
        ours = old.get(f"source_{notes.FIELD_TO_GROUP[field]}") == "google-health" and \
            field not in (old.get("retained_fields") or [])
        if field in day.unknown_fields:
            assert new[field] == old[field] and (field in kept) == (not ours)
        elif day.values[field] is None:
            assert (new[field] is None and field not in kept) if ours else (new[field] == old[field] and field in kept)
    # second run: no rewrite at all
    stat = path.stat()
    again = writer.write(day)
    assert (again.status, again.diff) == ("unchanged", "")
    assert path.read_bytes() == after and (path.stat().st_mtime_ns, path.stat().st_ino) == (stat.st_mtime_ns, stat.st_ino)


# --- diffs and dry runs --------------------------------------------------------------------------------

@pytest.mark.parametrize("day", [LEGACY_DAY, HANDWRITTEN_DAY, ODD_DAY, EMPTY_DAY])
def test_diff_is_exact_and_plan_writes_nothing(writer, vault, tmp_path, day):
    path = note_path(vault, day)
    before = path.read_bytes() if path.exists() else None
    snapshot = tree(tmp_path)
    plan = writer.plan(full_day(day))
    assert tree(tmp_path) == snapshot
    assert plan.status == ("would_update" if before else "would_create")
    assert plan.path == f"{DAILY_DIR}/{day}.md"
    assert writer.write(full_day(day)).diff == plan.diff
    assert patch(tmp_path, before, plan.diff) == path.read_bytes()


def test_plan_does_not_create_the_daily_folder(tmp_path):
    vault = tmp_path / "v"
    (vault / "16 Health").mkdir(parents=True)
    writer = NoteWriter(vault, DAILY_DIR, now=lambda: T1)
    writer.plan(full_day(EMPTY_DAY))
    assert not (vault / DAILY_DIR).exists()
    assert writer.write(full_day(EMPTY_DAY)).status == "created"


def test_synced_at_moves_only_on_real_change(writer, vault, clock):
    writer.write(full_day(EMPTY_DAY))
    path = note_path(vault, EMPTY_DAY)
    first, mtime = path.read_bytes(), path.stat().st_mtime_ns
    clock.time = T2
    result = writer.write(full_day(EMPTY_DAY))
    assert result.status == "unchanged" and result.diff == ""
    assert path.read_bytes() == first and path.stat().st_mtime_ns == mtime
    path.write_bytes(first + b"my own words\n")             # writing in the body is not a sync change
    assert writer.write(full_day(EMPTY_DAY)).status == "unchanged"
    writer.write(full_day(EMPTY_DAY, steps=1))
    assert front(path.read_bytes())["synced_at"] == T2
    assert path.read_bytes().endswith(b"my own words\n")


def test_other_files_are_never_touched(writer, vault):
    dashboard = vault / "16 Health/Health.md"
    before = (dashboard.read_bytes(), dashboard.stat().st_mtime_ns)
    for day in (LEGACY_DAY, HANDWRITTEN_DAY, ODD_DAY, EMPTY_DAY):
        writer.write(full_day(day))
    assert (dashboard.read_bytes(), dashboard.stat().st_mtime_ns) == before
    assert not list(vault.rglob("*.tmp"))
    fields = re.search(r"TABLE (.*)", dashboard.read_text())[1].split(", ")
    for day in (LEGACY_DAY, EMPTY_DAY):
        data = front(note_path(vault, day).read_bytes())
        assert all(isinstance(data[f], (int, float)) for f in fields)


# --- filesystem safety ------------------------------------------------------------------------------------

def test_backup_once(writer, vault, backups):
    writer.write(full_day(LEGACY_DAY))
    writer.write(full_day(LEGACY_DAY, steps=1))
    writer.write(full_day(LEGACY_DAY, steps=2))
    saved = list(backups.iterdir())
    assert [p.read_bytes() for p in saved] == [LEGACY.encode()]
    assert saved[0].name.startswith("2031-01-05.") and saved[0].stat().st_mode & 0o777 == 0o600


def test_no_change_without_a_backup(writer, vault, backups):
    backups.parent.mkdir()
    backups.write_text("a file where the folder should be")
    with pytest.raises(VaultUnavailableError):
        writer.write(full_day(LEGACY_DAY))
    assert note_path(vault, LEGACY_DAY).read_bytes() == LEGACY.encode()


@pytest.mark.parametrize("mode", [0o600, 0o644, 0o664])
def test_file_mode_is_kept(writer, vault, mode):
    path = note_path(vault, LEGACY_DAY)
    path.chmod(mode)
    os.utime(path, (1, 1))
    writer.write(full_day(LEGACY_DAY))
    assert path.stat().st_mode & 0o777 == mode and path.stat().st_mtime > 1_000_000


def test_crash_before_replace_leaves_the_original(writer, vault, monkeypatch):
    path = note_path(vault, LEGACY_DAY)
    real = os.replace

    def crash(src, dst):
        if Path(dst) == path:
            assert Path(src).read_bytes() != LEGACY.encode()
            raise KeyboardInterrupt
        real(src, dst)
    monkeypatch.setattr(notes.os, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        writer.write(full_day(LEGACY_DAY))
    assert path.read_bytes() == LEGACY.encode() and not list(vault.rglob("*.tmp"))
    monkeypatch.undo()
    assert writer.write(full_day(LEGACY_DAY)).status == "updated"


def test_leftover_temp_files_are_cleaned_up_but_nothing_else(writer, vault, backups):
    folder = note_path(vault, LEGACY_DAY).parent
    writer.write(full_day(LEGACY_DAY))
    stale = [folder / ".ghsync-2031-01-05.md-0123456789ab.tmp", folder / ".ghsync-real.md-0123456789ab.tmp",
             folder / ".ghsync-2031-01-09.md-0123456789ab.tmp",
             backups / ".ghsync-2031-01-05.0123456789ab.md-0123456789ab.tmp"]
    others = [folder / ".ghsync-2031-01-05.md-mine.tmp", folder / "x.ghsync-2031-01-05.md-0123456789ab.tmp"]
    link = folder / ".ghsync-2031-01-06.md-0123456789ab.tmp"
    for path in stale + others:
        path.write_text("half")
    link.symlink_to(others[0])
    writer.plan(full_day(LEGACY_DAY))
    assert all(p.exists() for p in stale)                   # a dry run deletes nothing
    assert writer.write(full_day(LEGACY_DAY)).status == "unchanged"
    assert not any(p.exists() for p in stale)
    assert all(p.exists() for p in others) and link.is_symlink()


def test_disk_full(writer, vault, monkeypatch):
    def full(fd):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(notes.os, "fsync", full)
    before = tree(vault)
    with pytest.raises(VaultUnavailableError):
        writer.write(full_day(EMPTY_DAY))
    assert {k: v[2] for k, v in tree(vault).items()} == {k: v[2] for k, v in before.items()}


def edit_during_write(monkeypatch, action):
    real = NoteWriter._temp_file

    def hooked(target, content, mode):
        temp = real(target, content, mode)
        if target.parent.name == "Daily":
            action()
        return temp
    monkeypatch.setattr(NoteWriter, "_temp_file", staticmethod(hooked))


def test_edit_during_write_is_a_conflict(writer, vault, monkeypatch):
    path = note_path(vault, LEGACY_DAY)
    edit_during_write(monkeypatch, lambda: path.write_text("my new words"))
    with pytest.raises(NoteConflictError):
        writer.write(full_day(LEGACY_DAY))
    assert path.read_text() == "my new words" and not list(vault.rglob("*.tmp"))


def test_deletion_during_write_is_a_conflict(writer, vault, monkeypatch):
    path = note_path(vault, LEGACY_DAY)
    edit_during_write(monkeypatch, path.unlink)
    with pytest.raises(NoteConflictError):
        writer.write(full_day(LEGACY_DAY))
    assert not path.exists()


@pytest.mark.parametrize("hard_links", [True, False])
def test_note_created_during_write_is_a_conflict(writer, vault, monkeypatch, hard_links):
    path = note_path(vault, EMPTY_DAY)
    if not hard_links:
        def unsupported(*_):
            raise PermissionError
        monkeypatch.setattr(notes.os, "link", unsupported)
        assert writer.write(full_day(date(2031, 1, 9))).status == "created"
    edit_during_write(monkeypatch, lambda: path.write_text("mine"))
    with pytest.raises(NoteConflictError):
        writer.write(full_day(EMPTY_DAY))
    assert path.read_text() == "mine"


def test_symlinks(writer, vault, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text(LEGACY)
    path = note_path(vault, LEGACY_DAY)
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(NoteError):
        writer.write(full_day(LEGACY_DAY))
    assert outside.read_text() == LEGACY
    path.unlink()
    path.symlink_to(vault / "missing.md")
    with pytest.raises(NoteError):
        writer.write(full_day(LEGACY_DAY))
    path.unlink()
    inside = vault / "real.md"
    inside.write_text(LEGACY)
    path.symlink_to(inside)
    writer.write(full_day(LEGACY_DAY))
    assert path.is_symlink() and front(inside.read_text())["steps"] == 2222


def test_daily_folder_symlinked_out_of_the_vault(tmp_path):
    vault, outside = tmp_path / "v", tmp_path / "out"
    (vault / "16 Health").mkdir(parents=True)
    outside.mkdir()
    (vault / DAILY_DIR).symlink_to(outside)
    with pytest.raises(VaultUnavailableError):
        NoteWriter(vault, DAILY_DIR, now=lambda: T1).write(full_day(EMPTY_DAY))
    assert not list(outside.iterdir())


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_read_only_folder_and_note(writer, vault):
    path = note_path(vault, LEGACY_DAY)
    path.parent.chmod(0o555)
    try:
        for day in (LEGACY_DAY, EMPTY_DAY):
            with pytest.raises(VaultUnavailableError):
                writer.write(full_day(day))
    finally:
        path.parent.chmod(0o755)
    path.chmod(0o444)
    with pytest.raises(NoteError):
        writer.write(full_day(LEGACY_DAY))
    path.chmod(0o000)
    with pytest.raises(NoteError):
        writer.write(full_day(LEGACY_DAY))
    path.chmod(0o644)
    assert path.read_bytes() == LEGACY.encode() and not list(vault.rglob("*.tmp"))


def test_missing_vault_is_never_created(tmp_path):
    vault = tmp_path / "v"
    writer = NoteWriter(vault, DAILY_DIR, now=lambda: T1)
    for call in (writer.check_vault, lambda: writer.write(full_day(EMPTY_DAY))):
        with pytest.raises(VaultUnavailableError):
            call()
    assert not vault.exists()
    vault.mkdir()                                           # e.g. an unmounted drive's empty mount point
    with pytest.raises(VaultUnavailableError):
        writer.write(full_day(EMPTY_DAY))
    assert not list(vault.iterdir())


def test_note_not_downloaded_from_icloud(writer, vault):
    note_path(vault, EMPTY_DAY).with_name(".2031-01-08.md.icloud").write_text("placeholder")
    with pytest.raises(NoteError):
        writer.write(full_day(EMPTY_DAY))
    assert not note_path(vault, EMPTY_DAY).exists()


def test_directory_where_the_note_should_be(writer, vault):
    note_path(vault, EMPTY_DAY).mkdir()
    with pytest.raises(NoteError):
        writer.write(full_day(EMPTY_DAY))


@pytest.mark.parametrize("daily", ["/etc", "../x", "a/../../x", ""])
def test_daily_dir_must_stay_inside(tmp_path, daily):
    with pytest.raises(ConfigError):
        NoteWriter(tmp_path, daily)


# --- plain-text summary --------------------------------------------------------------------------------------

def test_render_summary():
    text = render_summary(full_day(EMPTY_DAY, weight_lb=None, weight_kg=None, body_fat_pct=None,
                                   failed={"steps": "api_error"}))
    assert text.startswith("Health 2031-01-08\n")
    assert "0 floors" in text and "not read: steps" in text and "23:02 to 06:42" in text
    assert re.search(r"Body: +no data", text) and "2002 kcal total (est.)" in text
    assert "None" not in text and "None" not in render_summary(HealthDay(EMPTY_DAY))


def test_documented_example_is_what_the_writer_produces(writer, vault):
    writer.write(example_day())
    doc = (Path(__file__).parent.parent / "docs/NOTE_FORMAT.md").read_text("utf-8")
    assert "````markdown\n" + note_path(vault, EMPTY_DAY).read_text("utf-8").rstrip() + "\n````" in doc
    assert all(f"`{field}`" in doc for field in METRIC_FIELDS)


def test_value_typed_into_a_group_google_also_fills(writer, vault, backups):
    """Known limit of the merge rule: indistinguishable from a value Google withdrew. Recoverable, and avoidable."""
    day = full_day(EMPTY_DAY, weight_lb=None, weight_kg=None)
    writer.write(day)
    path = note_path(vault, EMPTY_DAY)
    typed = path.read_bytes().replace(b"\nweight_lb:\n", b"\nweight_lb: 133.3\n")
    path.write_bytes(typed)
    writer.write(day)
    assert front(path.read_bytes())["weight_lb"] is None
    assert [p.read_bytes() for p in backups.iterdir()] == [typed]
    path.write_bytes(typed.replace(b"\nretained_fields:\n", b"\nretained_fields: [weight_lb]\n"))
    assert writer.write(day).status == "unchanged"
