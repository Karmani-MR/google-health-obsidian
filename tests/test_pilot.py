import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from reliability_fakes import CANARY, FakeWriter, World, d
from ghsync.credentials import MemoryStore
from ghsync.errors import ReauthRequiredError
from ghsync.models import DATA_TYPES, HealthDay
from ghsync.pilot import run_pilot

ROOT = Path(__file__).resolve().parent.parent
DAY = d("2031-03-14")


@pytest.fixture
def w(tmp_path, monkeypatch):
    from qa_helpers import freeze_config_clock
    freeze_config_clock(monkeypatch)

    class Writer(FakeWriter):
        def __init__(self, vault, daily_dir, *, now=None, backup_dir=None):
            super().__init__(vault, daily_dir)
    monkeypatch.setitem(sys.modules, "ghsync.notes", types.SimpleNamespace(NoteWriter=Writer))
    world = World(tmp_path)
    world.by_family = {}            # source family -> HealthDay or exception
    world.families, world.printed = [], []

    def fetch(client, start, end, tz):
        world.families.append((client, start, end))
        answer = world.by_family.get(client, HealthDay(start, {"steps": CANARY}))
        if isinstance(answer, Exception):
            raise answer
        return {start: answer}
    world.pilot = lambda day=DAY, **kw: run_pilot(world.config, None, day, emit=world.printed.append,
                                                  make_client=lambda family: family, fetch=fetch, **kw)
    return world


def text(w):
    return "\n".join(w.printed)


def test_shows_the_note_and_writes_nothing(w, tmp_path):
    r = w.pilot()
    assert r.ok and r.vault_note == "new" and r.note_path == f"{w.config.daily_dir}/{DAY}.md"
    assert f"steps: {CANARY}" in text(w) and "no data" in text(w) and "no note for this date yet" in text(w)
    assert sorted(p.name for p in tmp_path.rglob("*")) == ["vault"]


def test_default_is_yesterday_and_only_that_day_is_read(w):
    assert w.pilot(None).day == d("2031-03-19")
    assert {(a, b) for _, a, b in w.families} == {(d("2031-03-19"), d("2031-03-19"))}


def test_diff_against_the_existing_note(w):
    note = w.daily / f"{DAY}.md"
    note.parent.mkdir(parents=True)
    note.write_text("steps: 1\n")
    r = w.pilot()
    assert r.vault_note == "exists" and "-steps: 1" in text(w) and f"+steps: {CANARY}" in text(w)
    assert note.read_text() == "steps: 1\n"
    note.write_text(f"steps: {CANARY}\n")
    w.printed.clear()
    w.pilot()
    assert "already up to date" in text(w)


def test_missing_vault_still_previews_and_is_not_created(w):
    w.vault.rmdir()
    r = w.pilot()
    assert r.ok and r.vault_note == "unreachable" and not w.vault.exists()


def test_out_folder(w, tmp_path):
    r = w.pilot(out=tmp_path / "previews")
    saved = Path(r.out_file)
    assert saved.read_text() == f"steps: {CANARY}\n" and saved.stat().st_mode & 0o077 == 0
    r = w.pilot(out=w.vault / "sub")
    assert r.error["code"] == "config_error" and list(w.vault.iterdir()) == []


def test_all_sources_names_only(w):
    w.by_family["all-sources"] = HealthDay(DAY, {"steps": CANARY, "weight_kg": 77777, "hrv_ms": 0})
    r = w.pilot()
    assert [f for f, _, _ in w.families] == ["google-sources", "all-sources"]
    assert r.all_sources_adds == ["weight_kg", "hrv_ms"]
    assert "Only all-sources would fill: weight_kg, hrv_ms" in text(w)
    assert "GHSYNC_SOURCE_FAMILY=all-sources" in text(w) and "77777" not in text(w)


def test_a_field_that_could_not_be_read_is_not_claimed_for_all_sources(w):
    w.by_family["google-sources"] = HealthDay(DAY, {"steps": 1}, {"weight": "api_error"})
    w.by_family["all-sources"] = HealthDay(DAY, {"steps": 1, "weight_kg": 77777})
    r = w.pilot()
    assert r.all_sources_adds == [] and not r.ok and r.error is None
    assert "could not be read (api_error)" in text(w)


@pytest.mark.parametrize("second", [ReauthRequiredError("x"), ValueError("x"),
                                    HealthDay(DAY, {}, {"steps": "api_error"})])
def test_failing_second_read_does_not_fail_the_pilot(w, second):
    w.by_family["all-sources"] = second
    r = w.pilot()
    assert r.ok and r.all_sources_adds is None and "Could not be compared" in text(w)


def test_errors_are_codes_not_tracebacks(w):
    w.by_family["google-sources"] = ValueError(f"bad value {CANARY}")
    r = w.pilot()
    assert r.error["code"] == "internal_error" and str(CANARY) not in text(w)
    assert w.pilot(d("2031-04-01")).error["code"] == "invalid_date"
    w.by_family["google-sources"] = HealthDay(DAY, {}, dict.fromkeys(DATA_TYPES, "missing_scope"))
    assert w.pilot().error["code"] == "missing_scope"


def test_missing_credentials(w):
    r = run_pilot(w.config, MemoryStore(), DAY, emit=w.printed.append)
    assert not r.ok and r.error["code"] == "not_authorized" and "not_authorized" in text(w)


@pytest.mark.skipif(not (ROOT / ".venv/bin/python").exists(), reason="pilot.sh needs the README install in .venv")
def test_script_without_credentials(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GHSYNC_")}
    env |= {"HOME": str(tmp_path), "GHSYNC_STATE_DIR": str(tmp_path / "state"), "GHSYNC_CLIENT_ID": "fake-id",
            "GHSYNC_CONFIG": str(tmp_path / "none.toml"), "GHSYNC_VAULT_PATH": str(tmp_path / "vault"),
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
    p = subprocess.run([ROOT / "scripts" / "pilot.sh"], env=env, capture_output=True, text=True, cwd=tmp_path)
    out = p.stdout + p.stderr
    assert p.returncode == 1 and "Traceback" not in out and "Pilot stopped: " in out
    assert "not_authorized" in out or "auth_error" in out, out
    assert not (tmp_path / "vault").exists() and not (tmp_path / "state").exists()


def test_with_the_real_note_writer(w, monkeypatch):
    monkeypatch.delitem(sys.modules, "ghsync.notes")
    daily = w.daily
    daily.mkdir(parents=True)
    note = daily / f"{DAY}.md"
    note.write_text("---\nmood: fine\n---\nmine\n")
    r = w.pilot()
    assert r.ok and r.note_path == f"{w.config.daily_dir}/{DAY}.md" and r.vault_note == "exists"
    assert "mood: fine" in text(w) and f"+steps: {CANARY}" in text(w)
    assert note.read_text() == "---\nmood: fine\n---\nmine\n" and list(daily.iterdir()) == [note]
    assert not w.state.exists()
