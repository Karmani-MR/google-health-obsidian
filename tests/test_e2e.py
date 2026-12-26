"""End to end against the strict fake Google: token refresh -> fetch -> merge -> note.
Expected values are derived by hand from the documented rules and Google's docs, not from the code."""
from __future__ import annotations

import json
import os
import random
import re
import shutil
from datetime import date, timedelta

import pytest

from qa_helpers import CREDS, D, NOW, World, freeze_config_clock, mg, split_note, tree

FULL_DAY = {
    "steps": 11110 + D.toordinal() % 10, "distance_km": 7.65, "flights_climbed": 0,
    "active_minutes": 33, "active_zone_minutes": 33,
    "exercise_sessions": ["17:30 Fake Run, 32 min, 5.10 km, 320 kcal"],
    "calories_out_total": 2222, "calories_out_active": 778,
    "calories_in": 1999, "protein_g": 111, "carbs_g": 201.5, "fat_g": 66, "water_ml": 2345,
    "sleep_hours": 7.0, "sleep_deep_min": 80, "sleep_rem_min": 100, "sleep_light_min": 240,
    "sleep_awake_min": 30, "other_sleep_min": None,
    "weight_lb": 176.4, "weight_kg": 80.0, "body_fat_pct": 22.2,
    "resting_hr": 55, "hrv_ms": 44.4, "spo2_pct": 96.6, "respiratory_rate": 14.4, "vo2_max": 45.6,
}


@pytest.fixture
def w(tmp_path, monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    freeze_config_clock(monkeypatch)
    world = World(tmp_path)
    yield world
    assert world.google.writes == [], "client attempted something other than the permitted reads"


def days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def seed(w, first=D, last=None):
    for d in days(first, last or first):
        mg.seed_day(w.google, d)


# ---- the happy path ----------------------------------------------------------------------

def test_create_full_note_from_refresh_token(w):
    seed(w)
    report = w.engine().sync(D, D)
    assert report.ok, report
    assert [o.note.status for o in report.outcomes] == ["created"]
    assert w.google.rejected == [], "a request broke the documented API rules"
    fm = w.fields(D)
    assert {k: fm.get(k) for k in FULL_DAY} == FULL_DAY
    assert str(fm["date"]) == "2031-03-14" and fm["source"] == "google-health"
    assert str(fm["sleep_start"]).replace(" ", "T") == "2031-03-13T23:00:00-04:00"
    assert str(fm["sleep_end"]).replace(" ", "T") == "2031-03-14T06:30:00-04:00"
    assert set(fm["estimated_fields"]) == {"calories_out_total", "vo2_max"}
    assert all(fm[f"source_{g}"] == "google-health"
               for g in ("activity", "energy", "nutrition", "sleep", "body", "vitals"))


def test_new_note_body_never_embeds_values(w):
    seed(w)
    w.engine().sync(D, D)
    body = split_note(w.path(D).read_bytes())[1].decode()
    assert "# Health — 2031-03-14" in body and "## Notes" in body
    assert not re.search(r"\b(1111\d|2222|176\.4|96\.6)\b", body), "body would go stale"


def test_rerun_is_byte_identical_and_does_not_touch_the_file(w):
    seed(w, D, D + timedelta(days=2))
    w.engine().sync(D, D + timedelta(days=2))
    before, stat = tree(w.vault), w.path(D).stat()
    w.now += timedelta(hours=5)                      # synced_at must not move
    report = w.engine().sync(D, D + timedelta(days=2))
    assert [o.note.status for o in report.outcomes] == ["unchanged"] * 3
    assert all(o.note.diff == "" for o in report.outcomes)
    assert tree(w.vault) == before
    assert w.path(D).stat().st_mtime_ns == stat.st_mtime_ns and w.path(D).stat().st_ino == stat.st_ino


def test_late_data_is_picked_up_by_nightly_and_changes_only_what_changed(w):
    seed(w)
    del w.google.points["sleep"]
    w.engine().sync(D, D)
    assert w.fields(D)["sleep_hours"] is None
    before = w.path(D).read_text().splitlines()
    g = w.google
    g.rollup("steps", D, {"countSum": "12345"})
    g.sleep("2031-03-14T03:00:00Z", "2031-03-14T10:30:00Z", asleep=420, main=True,
            stages={"AWAKE": 30, "LIGHT": 240, "DEEP": 80, "REM": 100})
    w.now += timedelta(minutes=5)
    w.engine().nightly()
    fm = w.fields(D)
    assert fm["steps"] == 12345 and fm["sleep_hours"] == 7.0 and fm["source_sleep"] == "google-health"
    after = w.path(D).read_text().splitlines()
    changed = {a.split(":")[0] for a, b in zip(after, before, strict=True) if a != b}
    assert changed == {"steps", "sleep_hours", "sleep_start", "sleep_end", "sleep_deep_min",
                       "sleep_rem_min", "sleep_light_min", "sleep_awake_min", "source_sleep", "synced_at"}


def test_dry_run_changes_nothing_and_does_not_count_as_done(w):
    seed(w, D, D + timedelta(days=1))
    w.path(D).write_text("---\nmood: fine\n---\nmine\n")
    before = tree(w.vault)
    report = w.engine().sync(D, D + timedelta(days=1), dry_run=True)
    assert [o.note.status for o in report.outcomes] == ["would_update", "would_create"]
    assert all(o.note.diff for o in report.outcomes)
    assert tree(w.vault) == before
    w.engine().backfill(D, D + timedelta(days=1), dry_run=True)
    assert tree(w.vault) == before
    w.engine().backfill(D, D + timedelta(days=1))    # must not be skipped because of the dry run
    assert w.fields(D)["steps"] and w.fields(D + timedelta(days=1))["steps"]


# ---- interruption, outages, revocation -----------------------------------------------------

class CountingWriter:
    def __init__(self, inner, stop_after=None):
        self.inner, self.stop_after, self.written = inner, stop_after, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def write(self, day):
        if len(self.written) == self.stop_after:
            raise KeyboardInterrupt
        self.written.append(day.day)
        return self.inner.write(day)


def test_backfill_interrupted_then_resumed(w):
    first, last = date(2031, 1, 20), date(2031, 3, 10)          # 50 days: crosses 14 and DST
    seed(w, first, last)
    broken = CountingWriter(w.writer(), stop_after=20)
    try:
        w.engine(broken).backfill(first, last)
    except KeyboardInterrupt:
        pass
    assert len(broken.written) == 20
    second = CountingWriter(w.writer())
    w.engine(second).backfill(first, last)
    assert not set(broken.written) & set(second.written), "finished dates were written twice"
    assert sorted(broken.written + second.written) == days(first, last)
    assert {p.stem for p in w.daily.iterdir()} == {d.isoformat() for d in days(first, last)}
    third = CountingWriter(w.writer())
    w.engine(third).backfill(first, last)
    assert third.written == []
    assert w.google.rejected == []


def test_vault_missing_then_back(w):
    old = date(2031, 2, 1)                                      # outside the nightly recheck window
    seed(w, old)
    seed(w)
    parked = w.vault.with_name("unmounted")
    w.vault.rename(parked)
    r1 = w.engine().sync(old, old)
    r2 = w.engine().sync(D, D)
    for r in (r1, r2):
        assert not r.ok and [o.status for o in r.outcomes] == ["queued"], r
    assert not w.vault.exists(), "vault root must never be created"
    parked.rename(w.vault)
    w.engine().nightly()
    assert w.fields(old)["steps"] and w.fields(D)["steps"]


def test_missing_health_folder_is_not_created(w):
    seed(w)
    shutil.rmtree(w.vault / "16 Health")
    report = w.engine().sync(D, D)
    assert not report.ok and not (w.vault / "16 Health").exists()


def test_revoked_token_stops_cleanly_and_recovers(w):
    seed(w)
    w.google.revoked = True
    report = w.engine().sync(D, D)
    assert not report.ok and report.error["code"] == "reauth_required"
    assert w.google.token_calls == 1, "invalid_grant must never be retried"
    assert tree(w.vault) == {}
    w.google.revoked = False
    w.engine().nightly()
    assert w.fields(D)["steps"]


def test_revoked_in_the_middle_of_a_run(w):
    seed(w)
    client = w.client()
    assert client.identity_ok()
    w.google.revoked = True
    w.google.expire_access_tokens()
    from ghsync.errors import ReauthRequiredError
    from ghsync.fetch import fetch_range
    with pytest.raises(ReauthRequiredError):
        fetch_range(client, D, D, w.config().tz)
    assert w.google.token_calls == 2


def test_expired_access_token_is_refreshed_once_and_reused(w):
    seed(w)
    client = w.client()
    client.identity_ok()
    w.google.expire_access_tokens()
    assert client.identity_ok()
    assert w.google.token_calls == 2


def test_partial_scopes_degrade(w):
    seed(w)
    w.path(D).write_text("---\nprotein_g: 99\nsource_nutrition: google-health\n---\nbody\n")
    w.google.granted = tuple(s for s in mg.FOUR_SCOPES if s != mg.NUTRITION)
    report = w.engine().sync(D, D)
    out = report.outcomes[0]
    assert report.error is None and out.status == "partial"
    assert out.failed_data_types == {"nutrition-log": "missing_scope", "hydration-log": "missing_scope"}
    fm = w.fields(D)
    assert fm["steps"] == FULL_DAY["steps"]
    assert fm["protein_g"] == 99 and fm["source_nutrition"] == "google-health", "unknown is not absent"


def test_account_not_linked(w):
    w.google.linked = False
    report = w.engine().sync(D, D)
    assert not report.ok and "account_not_linked" in json.dumps([report.error, *(
        [o.error, o.failed_data_types] for o in report.outcomes)], default=str)
    assert tree(w.vault) == {}


def test_rate_limit_recovers_and_honours_retry_after(w):
    seed(w)
    w.google.fail(429, times=2, data_type="steps", retry_after="7")
    w.google.fail(503, times=1, data_type="sleep")
    report = w.engine().sync(D, D)
    assert report.ok and w.fields(D)["steps"] and w.fields(D)["sleep_hours"] == 7.0
    assert sum(s >= 7 for s in w.sleeps) == 2, w.sleeps
    assert len(w.sleeps) == 3 and min(w.sleeps) > 0


def test_permanent_rate_limit_on_one_type_is_partial_and_requeued(w):
    seed(w)
    w.google.fail(429, times=None, data_type="steps")
    report = w.engine().sync(D, D)
    assert report.outcomes[0].status == "partial" and list(report.outcomes[0].failed_data_types) == ["steps"]
    assert w.fields(D)["distance_km"] == 7.65 and not w.fields(D).get("steps")
    assert len([u for _, u in w.google.requests if "/steps/" in u]) <= 5
    w.google.rules.clear()
    w.engine().nightly()
    assert w.fields(D)["steps"] == FULL_DAY["steps"]


def test_token_endpoint_outage_is_not_a_reauth(w):
    seed(w)
    w.google.token_status = 503
    report = w.engine().sync(D, D)
    assert not report.ok and "reauth" not in json.dumps(report.error or {})
    assert tree(w.vault) == {}


# ---- notes that already exist --------------------------------------------------------------

LEGACY_BODY = ("\n# Friday\r\n\n---\nsteps: 5 is text here, not data\n---\n\n"
               "Felt fine\u2026 \u00a0trailing spaces  \n\t- [ ] tab\n```yaml\nsteps: 1\n```\nno newline at end").encode()


@pytest.mark.parametrize("head", [
    b"---\r\ntitle: 'Quoted'   # keep me\r\nsteps: 123\r\ntags: [a,  b]\r\n---\r\n",
    b"---\ntitle: 'Quoted'   # keep me\nsteps: 123\ntags: [a,  b]\n---\n",
    b"",
])
def test_legacy_body_survives_byte_for_byte(w, head):
    seed(w)
    w.path(D).write_bytes(head + LEGACY_BODY)
    assert w.engine().sync(D, D).ok
    raw = w.path(D).read_bytes()
    assert raw.endswith(LEGACY_BODY)
    assert split_note(raw)[1].lstrip(b"\r\n") == LEGACY_BODY.lstrip(b"\r\n")
    assert w.fields(D)["steps"] == FULL_DAY["steps"]
    if head:
        nl = b"\r\n" if b"\r\n" in head else b"\n"
        assert b"title: 'Quoted'   # keep me" + nl in raw and b"tags: [a,  b]" + nl in raw
        assert raw.count(b"\nsteps: ") == 1 + LEGACY_BODY.count(b"\nsteps: ")
    backups = [p.read_bytes() for p in (w.state / "backups").rglob("*") if p.is_file()]
    assert backups == [head + LEGACY_BODY]
    before = raw
    w.engine().sync(D, D)
    assert w.path(D).read_bytes() == before


def test_manual_value_kept_when_google_has_none(w):
    seed(w)
    w.google.points["weight"].clear()
    w.path(D).write_text("---\nweight_lb: 170.5\nsteps: 4\n---\nx\n")
    w.engine().sync(D, D)
    fm = w.fields(D)
    assert fm["weight_lb"] == 170.5 and "weight_lb" in fm["retained_fields"]
    assert fm["steps"] == FULL_DAY["steps"] and "steps" not in (fm["retained_fields"] or [])
    before = w.path(D).read_bytes()
    w.engine().sync(D, D)                                       # stays manual on the second run too
    assert w.path(D).read_bytes() == before


def test_google_value_later_deleted_is_cleared(w):
    seed(w)
    w.engine().sync(D, D)
    w.google.points["weight"].clear()
    w.engine().sync(D, D)
    assert w.fields(D)["weight_lb"] is None and not w.fields(D)["retained_fields"]


@pytest.mark.parametrize("bad", [b"---\nsteps: 1\nsteps: 2\n---\nx\n", b"---\nsteps: [1\n---\nx\n",
                                 b"---\nsteps: 1\nnever closed\n", b"---\nmood: \xff\xfe\n---\nx\n"])
def test_one_bad_note_among_good_ones(w, bad):
    seed(w, D, D + timedelta(days=2))
    w.path(D + timedelta(days=1)).write_bytes(bad)
    report = w.engine().sync(D, D + timedelta(days=2))
    assert [o.status for o in report.outcomes] == ["ok", "failed", "ok"]
    assert report.outcomes[1].error["code"] == "note_error"
    assert w.path(D + timedelta(days=1)).read_bytes() == bad
    assert w.fields(D)["steps"] and w.fields(D + timedelta(days=2))["steps"]
    assert {p.name for p in w.daily.iterdir()} == {f"{x}.md" for x in days(D, D + timedelta(days=2))}


# ---- meaning of the data --------------------------------------------------------------------

def test_absent_is_none_and_zero_is_zero(w):
    w.google.rollup("steps", D, {"countSum": "0"})
    w.google.rollup("floors", D, {})                            # present without a sum = worn, zero
    w.google.rollup("active-minutes", D, {"activeMinutesRollupByActivityLevel": [
        {"activityLevel": "LIGHT", "activeMinutesSum": "50"}]})
    w.google.rollup("nutrition-log", D, {"energy": {"kcalSum": 500}})
    v = w.fetch(D)[D].values
    assert (v["steps"], v["flights_climbed"], v["active_minutes"]) == (0, 0, 0)
    assert v["calories_in"] == 500 and v["protein_g"] is None and v["water_ml"] is None
    assert v["distance_km"] is None and v["exercise_sessions"] is None and v["sleep_hours"] is None
    assert w.fetch(D)[D].failed == {}


def test_every_requested_day_is_present_across_chunks_pages_and_order(w):
    first, last = date(2030, 11, 25), date(2031, 3, 15)         # > 90 days
    seed(w, first, last)
    normal = w.fetch(first, last)
    w.google.page_cap = 3
    paged = w.fetch(first, last)
    w.google.oldest_first = True
    reversed_ = w.fetch(first, last)
    for fams in w.google.points.values():
        random.Random(1).shuffle(fams)
    assert sorted(normal) == days(first, last)
    assert normal == paged == reversed_
    assert all(d.values["steps"] and d.values["sleep_hours"] for d in normal.values())
    assert w.google.rejected == []


def test_latest_weigh_in_wins_in_any_order(w):
    w.google.sample("weight", "2031-03-14T11:00:00Z", "-14400s", weightGrams=80000)
    w.google.sample("weight", "2031-03-15T03:59:00Z", "-14400s", weightGrams=81000)   # 23:59 local
    w.google.sample("weight", "2031-03-15T04:01:00Z", "-14400s", weightGrams=82000)   # next day
    for w.google.oldest_first in (False, True):
        got = w.fetch(D, D + timedelta(days=1))
        assert got[D].values["weight_kg"] == 81.0
        assert got[D + timedelta(days=1)].values["weight_kg"] == 82.0


@pytest.mark.parametrize("day,start,end,s_off,e_off,want_start,want_end", [
    # spring forward: 2031-03-09 02:00 EST -> 03:00 EDT
    (date(2031, 3, 9), "2031-03-09T04:00:00Z", "2031-03-09T11:00:00Z", "-18000s", "-14400s",
     "2031-03-08T23:00:00-05:00", "2031-03-09T07:00:00-04:00"),
    # fall back: 2030-11-03 02:00 EDT -> 01:00 EST
    (date(2030, 11, 3), "2030-11-03T03:00:00Z", "2030-11-03T12:00:00Z", "-14400s", "-18000s",
     "2030-11-02T23:00:00-04:00", "2030-11-03T07:00:00-05:00"),
])
def test_dst_nights(w, day, start, end, s_off, e_off, want_start, want_end):
    w.google.sleep(start, end, s_off, e_off, asleep=400, main=True, stages={"LIGHT": 400})
    v = w.fetch(day)[day].values
    assert (v["sleep_start"], v["sleep_end"], v["sleep_hours"]) == (want_start, want_end, 6.67)


def test_travel_sleep_and_exercise_use_new_york_dates(w):
    # Tokyo, wakes 07:00 on the 14th there = 18:00 on the 13th in New York
    w.google.sleep("2031-03-13T14:00:00Z", "2031-03-13T22:00:00Z", "32400s", asleep=450, main=True,
                   stages={"LIGHT": 450})
    w.google.session("exercise", "2031-03-14T01:00:00Z", "2031-03-14T01:40:00Z", "32400s",
                     exerciseType="WALKING", displayName="Fake Walk", metricsSummary={})
    got = w.fetch(date(2031, 3, 13), D)
    assert got[date(2031, 3, 13)].values["sleep_hours"] == 7.5 and got[D].values["sleep_hours"] is None
    assert got[date(2031, 3, 13)].values["exercise_sessions"] == ["21:00 Fake Walk, 40 min"]


def test_exercise_uses_active_duration_and_sorts(w):
    g = w.google
    g.session("exercise", "2031-03-14T20:00:00Z", "2031-03-14T21:00:00Z", activeDuration="1500s",
              exerciseType="YOGA", displayName="Late", metricsSummary={"caloriesKcal": 99.6})
    g.session("exercise", "2031-03-14T12:00:00Z", "2031-03-14T12:10:00Z", exerciseType="WALKING",
              displayName="Early", metricsSummary={"distanceMillimeters": 804000})
    assert w.fetch(D)[D].values["exercise_sessions"] == \
        ["08:00 Early, 10 min, 0.80 km", "16:00 Late, 25 min, 100 kcal"]


def test_naps_and_main_sleep(w):
    g = w.google
    g.sleep("2031-03-14T03:00:00Z", "2031-03-14T10:00:00Z", asleep=390, main=True, stages={
        "LIGHT": 300, "REM": 90})
    g.sleep("2031-03-14T18:00:00Z", "2031-03-14T18:40:00Z", asleep=35, nap=True)
    v = w.fetch(D)[D].values
    assert v["sleep_hours"] == 6.5 and v["other_sleep_min"] == 35
    assert v["sleep_deep_min"] == 0                              # SUCCEEDED, stage not in summary


def test_classic_unprocessed_and_failed_stages_have_no_stage_minutes(w):
    a, b, c = D, D + timedelta(days=1), D + timedelta(days=2)
    st = {"LIGHT": 300, "REM": 60, "DEEP": 40, "AWAKE": 9}
    w.google.sleep("2031-03-14T03:00:00Z", "2031-03-14T10:00:00Z", asleep=400, main=True)
    w.google.sleep("2031-03-15T03:00:00Z", "2031-03-15T10:00:00Z", asleep=400, main=True, stages=st,
                   processed=False)
    w.google.sleep("2031-03-16T03:00:00Z", "2031-03-16T10:00:00Z", asleep=300, main=True,
                   stages={"LIGHT": 300}, status="REJECTED_COVERAGE")
    got = w.fetch(a, c)
    for d in (a, b):
        for f in ("sleep_deep_min", "sleep_rem_min", "sleep_light_min"):
            assert got[d].values[f] is None, (d, f)
        assert got[d].values["sleep_hours"] == 6.67
    assert got[c].values["sleep_deep_min"] is None


def test_spo2_follows_utc_date_of_longest_eligible_sleep(w):
    g = w.google
    # Late shift: main sleep ends 21:00 EDT on the 14th = 01:00Z on the 15th, so Google dates it the 15th.
    g.sleep("2031-03-14T17:00:00Z", "2031-03-15T01:00:00Z", asleep=440, main=True, stages={"LIGHT": 440})
    g.daily("daily-oxygen-saturation", date(2031, 3, 15), averagePercentage=97.7,
            lowerBoundPercentage=95, upperBoundPercentage=99)
    # The 15th only has a 60 minute nap: too short for daily metrics, and the record is taken.
    g.sleep("2031-03-15T18:00:00Z", "2031-03-15T19:00:00Z", asleep=55, nap=True)
    got = w.fetch(D, D + timedelta(days=1))
    assert got[D].values["spo2_pct"] == 97.7
    assert got[D + timedelta(days=1)].values["spo2_pct"] is None
    # ...and the answer may not depend on which days were asked for
    assert w.fetch(D + timedelta(days=1))[D + timedelta(days=1)].values["spo2_pct"] is None
    assert w.fetch(D)[D].values["spo2_pct"] == 97.7


def test_third_party_data_is_excluded_by_default(w):
    w.google.rollup("steps", D, {"countSum": "777"}, families=("all-sources",))
    assert w.fetch(D)[D].values["steps"] is None
    from ghsync.fetch import fetch_range
    got = fetch_range(w.client(source_family="all-sources"), D, D, w.config().tz)
    assert got[D].values["steps"] == 777


def test_hostile_exercise_name_cannot_inject_yaml(w):
    evil = 'x"\n---\nsteps: 1\nsource: evil # \u2028\x85 [[link]] `= 1`'
    w.google.session("exercise", "2031-03-14T12:00:00Z", "2031-03-14T12:10:00Z", exerciseType="OTHER",
                     displayName=evil, metricsSummary={})
    w.google.rollup("steps", D, {"countSum": "42"})
    assert w.engine().sync(D, D).ok
    fm, body = split_note(w.path(D).read_bytes())
    assert fm["steps"] == 42 and fm["source"] == "google-health" and len(fm["exercise_sessions"]) == 1
    assert b"evil" not in body
    before = w.path(D).read_bytes()
    w.engine().sync(D, D)
    assert w.path(D).read_bytes() == before


# ---- pilot -----------------------------------------------------------------------------------

def _pilot(w, out=None):
    from ghsync.pilot import run_pilot
    lines = []
    result = run_pilot(w.config(), None, D, out=out, emit=lines.append,
                       make_client=lambda family: w.client(source_family=family))
    return result, "\n".join(lines)


def test_pilot_names_extra_fields_only_and_writes_nothing(w, tmp_path, monkeypatch):
    freeze_config_clock(monkeypatch)
    mg.seed_day(w.google, D)
    w.google.rollup("floors", D, {"countSum": "424242"}, families=("all-sources",))
    w.path(D).write_text("---\nmood: good\n---\nmine\n")
    before = tree(tmp_path)
    result, text = _pilot(w)
    assert result.ok, text
    assert result.all_sources_adds == ["flights_climbed"]
    assert "flights_climbed" in text and "424242" not in text
    assert tree(tmp_path) == before
    assert not w.google.writes


def test_pilot_refuses_output_inside_the_vault(w, monkeypatch):
    freeze_config_clock(monkeypatch)
    mg.seed_day(w.google, D)
    result, _ = _pilot(w, out=w.vault / "x")
    assert result.error and tree(w.vault) == {}


# ---- the real MCP server over stdio ------------------------------------------------------------

def _mcp(w, calls, **env):
    """[(tool, args)] -> (tools, [CallToolResult]) from a real child process."""
    import asyncio
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def run(served):
        params = StdioServerParameters(command=sys.executable, args=["-m", "ghsync.mcp_server"],
                                       env={**w.env(served), **env})
        async with stdio_client(params) as (r, s), ClientSession(r, s) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            return tools, [await session.call_tool(n, a) for n, a in calls]
    with w.google.serve() as served:
        return asyncio.run(run(served))


def test_mcp_stdio_tools_and_sync(w):
    mg.seed_day(w.google, D)
    day = {"start": str(D), "end": str(D)}
    before = tree(w.vault)
    tools, (read, preview) = _mcp(w, [("get_health_day", {"date": str(D)}), ("sync_health_to_obsidian", day)])
    assert {t.name for t in tools} == {"get_health_day", "get_health_range", "sync_health_to_obsidian",
                                       "health_sync_status", "backfill_health"}
    assert not read.is_error and read.structured_content["date"] == str(D)
    assert not preview.is_error and preview.structured_content["dry_run"] is True
    assert tree(w.vault) == before, "default MCP sync must be a preview"
    _, (real, status) = _mcp(w, [("sync_health_to_obsidian", {**day, "dry_run": False}), ("health_sync_status", {})])
    assert not real.is_error and real.structured_content["ok"], real
    assert w.path(D).exists() and not status.is_error
    assert not w.google.writes and not w.google.rejected


@pytest.mark.parametrize("args", [{"date": "../../../etc/passwd"}, {"date": "2031-02-30"}, {"date": "2099-01-01"}])
def test_mcp_bad_dates_are_clean_errors(w, args):
    _, (r,) = _mcp(w, [("get_health_day", args)])
    assert r.is_error and "Traceback" not in str(r) and "passwd" not in str(r)
    assert not w.google.requests


def test_mcp_errors_hold_no_secrets(w):
    w.google.revoked = True
    mg.seed_day(w.google, D)
    _, results = _mcp(w, [("get_health_day", {"date": str(D)}), ("health_sync_status", {})])
    assert results[0].is_error
    for s in (mg.CLIENT_SECRET, mg.REFRESH_TOKEN, "fake-CANARY-access", mg.BODY_CANARY, mg.ACCOUNT_CANARY):
        assert s not in str(results)


# ---- the real CLI as a subprocess --------------------------------------------------------------

def _no_secret(p):
    for s in (mg.CLIENT_SECRET, mg.REFRESH_TOKEN, "fake-CANARY-access", mg.BODY_CANARY, mg.ACCOUNT_CANARY,
              "Traceback"):
        assert s not in p.stdout + p.stderr


def test_cli_sync_dry_run_then_real_then_rerun(w):
    mg.seed_day(w.google, D)
    with w.google.serve() as served:
        dry = w.cli(served, "sync", str(D), str(D), "--dry-run")
        assert dry.returncode == 0, dry.stderr
        assert tree(w.vault) == {} and not w.state.exists()
        real = w.cli(served, "sync", str(D), str(D))
        assert real.returncode == 0, real.stderr
        first = w.path(D).read_bytes()
        again = w.cli(served, "sync", str(D), str(D))
        assert again.returncode == 0 and "unchanged" in again.stdout
        assert w.path(D).read_bytes() == first
    for p in (dry, real, again):
        _no_secret(p)
    assert not w.google.writes and not w.google.rejected


def test_cli_nightly_output_has_no_health_values(w):
    d = NOW.date() - timedelta(days=1)
    mg.seed_day(w.google, d)
    w.google.rollup("steps", d, {"countSum": "918273"})
    with w.google.serve() as served:
        p = w.cli(served, "nightly")
        status = w.cli(served, "status")
    assert p.returncode == 0, p.stderr
    assert w.fields(d)["steps"] == 918273
    assert "918273" not in p.stdout + p.stderr + status.stdout + status.stderr


@pytest.mark.parametrize("args,code", [
    (("day", "../../etc/passwd"), 2), (("day", "2031-02-30"), 2), (("day", "2099-01-01"), 2),
    (("sync", "2031-03-15", "2031-03-14"), 2), (("sync", "2031-03-14"), 2), ((), 2),
])
def test_cli_bad_input(w, args, code):
    with w.google.serve() as served:
        p = w.cli(served, *args)
    assert p.returncode == code, p.stderr
    _no_secret(p)
    assert not w.google.requests and tree(w.vault) == {}


def test_cli_revoked_exits_3_without_secrets(w):
    w.google.revoked = True
    with w.google.serve() as served:
        p = w.cli(served, "sync", str(D), str(D))
    assert p.returncode == 3, p.stdout + p.stderr
    _no_secret(p)
    assert tree(w.vault) == {}


def test_cli_vault_missing_is_queued_not_created(w, tmp_path):
    mg.seed_day(w.google, D)
    shutil.rmtree(w.vault)
    with w.google.serve() as served:
        p = w.cli(served, "sync", str(D), str(D))
    assert p.returncode == 1 and "queued" in p.stdout, p.stderr
    assert not w.vault.exists()
    _no_secret(p)
