"""Spreadsheet output, end to end against the fake Google."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import mock_google as mg
import pytest
from qa_helpers import CREDS, NOW, D, World, freeze_config_clock

from ghsync import sheet
from ghsync.client import check_read_only
from ghsync.errors import ReadOnlyViolation

COLS, WCOLS = sheet.DAILY_COLUMNS, sheet.WORKOUT_COLUMNS
PHONE = ("all-sources",)
DAY = timedelta(days=1)


class SheetWorld(World):
    def __init__(self, tmp):
        super().__init__(tmp)
        self.daily.rmdir()
        self.folder = self.vault / "16 Health" / "System"
        self.folder.mkdir()
        self.put([{"date": str(D - DAY), "weekday": "Thu", "readiness": 80, "sleep_score": 90}], [])

    def put(self, days, workouts):
        (self.folder / "daily.json").write_bytes(sheet.dump(COLS, days))
        (self.folder / "workouts.json").write_bytes(sheet.dump(WCOLS, workouts))

    def config(self):
        return replace(super().config(), output="spreadsheet", sheet_dir="16 Health/System")

    def writer(self):
        from ghsync.engine import make_writer
        return make_writer(self.config(), lambda: self.now)

    def table(self, name="daily.json"):
        t = json.loads((self.folder / name).read_bytes())
        return [dict(zip(t["columns"], r)) for r in t["rows"]]

    def row(self, d):
        return next(r for r in self.table() if r["date"] == str(d))

    def seed(self, d, *, hours=24):
        mg.seed_day(self.google, d)
        self.google.rollup("sedentary-period", d, {"durationSum": "41400s"})
        self.google.daily("daily-sleep-temperature-derivations", d,
                          nightlyTemperatureCelsius=33.5, baselineTemperatureCelsius=34.0)
        self.wear(d, hours)

    def wear(self, d, hours):
        start = datetime(d.year, d.month, d.day, 4, tzinfo=timezone.utc)      # midnight in New York
        for m in range(hours * 60):
            self.google.heart[start + timedelta(minutes=m)] = 150 if 17 * 60 + 30 <= m <= 18 * 60 + 2 else 60


@pytest.fixture
def world(tmp_path, monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    freeze_config_clock(monkeypatch)
    return SheetWorld(tmp_path)


def test_full_day_becomes_one_row_and_no_note(world):
    world.seed(D)
    report = world.engine().sync(D, D)
    assert report.ok and not world.google.writes and not world.google.rejected
    r = world.row(D)
    n = D.toordinal() % 10
    assert {k: r[k] for k in r if r[k] is not None} == {
        "date": str(D), "weekday": "Fri", "wear_hours": 24, "steps": 11110 + n, "distance_km": 7.65, "floors": 0,
        "active_min": 33, "light_active_min": 200, "zone_min": 33, "sedentary_hours": 11.5, "calories_out": 2222,
        "active_calories": 778, "workouts": 1, "workout_min": 32, "sleep_hours": 7, "bedtime": "23:00",
        "wake_time": "06:30", "sleep_efficiency_pct": 93, "deep_min": 80, "rem_min": 100, "light_min": 240,
        "awake_min": 30, "resting_hr": 55, "hrv_ms": 44.4, "avg_hr": 62, "min_hr": 60, "max_hr": 150,
        "respiratory_rate": 14.4, "spo2_pct": 96.6, "spo2_low_pct": 94, "skin_temp_vs_usual_f": -0.9,
        "weight_lb": 176.4, "vo2_max": 45.6, "steps_source": "Fitbit", "steps_fitbit": 11110 + n,
        "distance_fitbit_km": 7.65}
    (w,) = world.table("workouts.json")
    assert (w["start"], w["end"], w["type"], w["minutes"], w["avg_hr"], w["max_hr"], w["calories"], w["logged_by"]) \
        == ("17:30", "18:02", "Fake Run", 32, 150, 150, 320, "Fitbit")
    assert sorted(p.name for p in world.vault.rglob("*") if p.is_file()) == ["daily.json", "workouts.json"]


def test_second_run_changes_nothing(world):
    world.seed(D)
    world.engine().sync(D, D)
    before = [(p, p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(world.folder.iterdir())]
    report = world.engine().sync(D, D)
    assert report.outcomes[0].note.status == "unchanged"
    assert before == [(p, p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(world.folder.iterdir())]


def test_blank_never_replaces_a_saved_value(world):
    world.seed(D - DAY)
    world.google.rollups.pop(("total-calories", D - DAY))
    world.put([{"date": str(D - DAY), "calories_out": 2500, "readiness": 80, "sleep_score": 90, "load_ratio": 1.1}], [])
    world.engine().sync(D - DAY, D - DAY)
    r = world.row(D - DAY)
    assert (r["calories_out"], r["readiness"], r["sleep_score"], r["load_ratio"], r["hrv_ms"]) == (2500, 80, 90, 1.1, 44.4)


def test_unworn_day_keeps_phone_steps_and_drops_the_resting_estimate(world):
    world.google.rollup("total-calories", D, {"kcalSum": 1900})
    world.google.rollup("active-energy-burned", D, {"kcalSum": 0})
    world.google.rollup("steps", D, {"countSum": "4321"}, families=PHONE)
    world.google.rollup("distance", D, {"millimetersSum": "3000000"}, families=PHONE)
    world.google.rollup("floors", D, {"countSum": "9"}, families=PHONE)
    assert world.engine().sync(D, D).ok
    r = world.row(D)
    assert r["floors"] == 9
    assert (r["steps"], r["steps_source"], r["steps_phone"], r["steps_fitbit"], r["distance_km"]) == (4321, "Phone", 4321, None, 3)
    assert r["calories_out"] is None and r["active_calories"] is None and r["wear_hours"] is None


def test_zero_fitbit_steps_do_not_hide_the_phone(world):
    world.seed(D)
    world.google.rollup("steps", D, {"countSum": "5555"}, families=PHONE)
    assert world.engine().sync(D, D).ok
    r = world.row(D)
    assert (r["wear_hours"], r["steps"], r["steps_source"]) == (24, 5555, "Phone")


def test_today_gets_the_night_but_not_unfinished_activity(world):
    today = NOW.astimezone(world.config().tz).date()
    world.seed(today, hours=8)
    report = world.engine().nightly()
    assert report.end == today
    r = world.row(today)
    assert r["sleep_hours"] == 7 and r["resting_hr"] == 55
    assert r["steps"] is None and r["calories_out"] is None and r["wear_hours"] is None
    assert world.table("workouts.json") == []


def test_unreadable_heart_rate_is_partial_and_retried(world):
    world.seed(D)
    world.google.fail(400, times=None, data_type="heart-rate")
    report = world.engine().sync(D, D)
    assert report.outcomes[0].status == "partial" and "heart-rate" in report.outcomes[0].failed_data_types
    r = world.row(D)
    assert r["wear_hours"] is None and r["steps_phone"] is None and r["sleep_hours"] == 7
    world.google.rules.clear()
    assert world.engine().sync(D, D).ok and world.row(D)["wear_hours"] == 24


def test_skin_temperature_without_a_baseline_yet_is_blank(world):
    world.seed(D)
    world.google.daily("daily-sleep-temperature-derivations", D + DAY,
                       nightlyTemperatureCelsius=33.0, baselineTemperatureCelsius="NaN")
    world.seed(D - DAY)
    assert world.engine().sync(D - DAY, D + DAY).ok
    assert world.row(D)["skin_temp_vs_usual_f"] == -0.9


def test_known_workout_keeps_its_name_and_id(world):
    world.seed(D)
    world.put([{"date": str(D)}], [{"date": str(D), "start": "17:29", "end": "18:01", "type": "Basketball", "minutes": 32,
                                    "logged_by": "Auto-detected", "id": "fake-saved-id"}])
    world.engine().sync(D, D)
    (w,) = world.table("workouts.json")
    assert (w["type"], w["id"], w["logged_by"], w["avg_hr"]) == ("Basketball", "fake-saved-id", "Auto-detected", 150)
    assert world.row(D)["workouts"] is None                        # auto-detected ones are not counted


def test_answering_the_macos_prompt_does_not_stop_the_run(world, monkeypatch):
    import errno
    import os
    world.seed(D)
    real, calls = os.scandir, []

    def scandir(path):
        calls.append(path)
        if len(calls) == 1:
            raise InterruptedError(errno.EINTR, "interrupted")
        return real(path)
    monkeypatch.setattr("ghsync.engine.os.scandir", scandir)
    assert world.engine().sync(D, D).ok


def test_dry_run_and_damaged_file_write_nothing(world):
    world.seed(D)
    before = (world.folder / "daily.json").read_bytes()
    report = world.engine().sync(D, D, dry_run=True)
    assert report.outcomes[0].note.status == "would_create" and "steps_fitbit" in report.outcomes[0].note.diff
    assert (world.folder / "daily.json").read_bytes() == before and not world.state.exists()
    (world.folder / "daily.json").write_text("{broken")
    assert world.engine().sync(D, D).outcomes[0].status == "failed"
    assert (world.folder / "daily.json").read_text() == "{broken"


def test_backup_and_missing_days(world):
    world.seed(D + 2 * DAY)
    world.engine().sync(D + 2 * DAY, D + 2 * DAY)
    assert [r["date"] for r in world.table()] == [str(D + n * DAY) for n in (-1, 0, 1, 2)]
    assert (world.state / "backups" / "2031-03-20-daily.json").exists()


def test_backfill_over_several_chunks(world):
    first = date(2031, 2, 1)
    for i in range(40):
        world.seed(first + i * DAY)
    report = world.engine().backfill(first, first + 39 * DAY)
    assert report.ok and all(r["wear_hours"] is not None for r in world.table()[:40])
    assert world.engine().backfill(first, first + 39 * DAY).outcomes[0].note is None      # settled, not read again


def test_pilot_shows_saved_and_new_values_and_writes_nothing(world):
    from ghsync.pilot import run_pilot
    world.seed(D)
    before = (world.folder / "daily.json").read_bytes()
    lines = []
    result = run_pilot(world.config(), None, D, emit=lines.append, make_client=lambda family: world.client())
    assert result.ok and any("hrv_ms" in x and "44.4" in x for x in lines)
    assert (world.folder / "daily.json").read_bytes() == before


@pytest.mark.parametrize("method,path", [
    ("POST", "exercise/dataPoints"), ("DELETE", "exercise/dataPoints"), ("GET", "sleep/dataPoints"),
    ("POST", "steps/dataPoints:rollUp"), ("POST", "exercise/dataPoints:batchDelete"),
])
def test_guard_still_blocks_everything_else(method, path):
    with pytest.raises(ReadOnlyViolation):
        check_read_only(method, f"https://health.googleapis.com/v4/users/me/dataTypes/{path}")
