"""Spreadsheet output: one row per day in `daily.json`, one row per workout in `workouts.json`.

Used when `output = "spreadsheet"`. No daily notes are created. The two files are the same ones the vault's
`update_health.py` (Google Takeout import) writes, with the same rules:

- a night of sleep belongs to the date of waking up, in the configured time zone;
- steps and distance use the Fitbit when it was worn 10+ hours, otherwise the larger of the Fitbit and
  Google's merged total, which also contains the phone;
- calories and activity stay blank on days the Fitbit was not worn, because Google fills those days with a
  resting estimate;
- a saved value is never replaced by a blank, and nothing is interpolated;
- today's row gets last night's sleep and vitals only. Its activity is filled in tomorrow, when it is complete.

Google's API has no sleep score, readiness, cardio load or load ratio. Those columns only change when a
Takeout export is imported. Until then the notes show estimates (health-view/estimate.js), which are never saved here.
"""
from __future__ import annotations

import json
import os
import secrets
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import parse
from .errors import AccountNotLinkedError, ApiError, NoteConflictError, NoteError, VaultUnavailableError
from .fetch import ONE_DAY, build_filter, fetch_range
from .models import HealthDay, NoteResult

DAILY, WORKOUTS = "daily.json", "workouts.json"
DAILY_COLUMNS = """date weekday wear_hours
steps distance_km floors active_min light_active_min zone_min sedentary_hours calories_out active_calories
cardio_load load_ratio workouts workout_min
sleep_hours nap_hours bedtime wake_time sleep_efficiency_pct deep_min rem_min light_min awake_min sleep_score
readiness resting_hr hrv_ms avg_hr min_hr max_hr respiratory_rate spo2_pct spo2_low_pct skin_temp_vs_usual_f
weight_lb vo2_max
steps_source steps_fitbit steps_phone distance_fitbit_km distance_phone_km""".split()
WORKOUT_COLUMNS = "date start end type minutes avg_hr max_hr calories logged_by note id".split()
FULL_DAY_HOURS = 10
MAX_WORKOUT_MIN = 300                       # longer than this means the timer was left running
WEARABLES = "google-wearables"
SAME_WORKOUT = timedelta(minutes=5)
# The phone's steps, distance and floors reach Google through Health Connect or Apple Health. A live check on
# 2026-12-26 found them only under all-sources.
WITH_PHONE = ("steps", "distance", "floors")
# Google's API shortens this name; the Takeout export and the saved rows use the long one.
WORKOUT_NAMES = {"Walk": "Outdoor Walk"}

# ghsync field -> spreadsheet column, for values that are copied as they are
COLUMNS = {
    "flights_climbed": "floors", "active_minutes": "active_min", "active_zone_minutes": "zone_min",
    "calories_out_total": "calories_out", "calories_out_active": "active_calories",
    "sleep_hours": "sleep_hours", "sleep_deep_min": "deep_min", "sleep_rem_min": "rem_min",
    "sleep_light_min": "light_min", "sleep_awake_min": "awake_min", "weight_lb": "weight_lb",
    "resting_hr": "resting_hr", "hrv_ms": "hrv_ms", "spo2_pct": "spo2_pct",
    "respiratory_rate": "respiratory_rate", "vo2_max": "vo2_max",
}
# Only meaningful when the Fitbit was on the wrist.
WORN_ONLY = ("active_min", "zone_min", "light_active_min", "sedentary_hours", "calories_out",
             "active_calories")
# What is already final on the morning of the same day.
NIGHT = ("sleep_hours", "nap_hours", "bedtime", "wake_time", "sleep_efficiency_pct", "deep_min", "rem_min",
         "light_min", "awake_min", "resting_hr", "hrv_ms", "respiratory_rate", "spo2_pct", "spo2_low_pct",
         "skin_temp_vs_usual_f", "weight_lb", "vo2_max")


def _plain(v: Any) -> Any:
    return int(v) if isinstance(v, float) and v == int(v) else v


@dataclass
class SheetDay(HealthDay):
    """A HealthDay plus its spreadsheet cells. Cells hold only what Google really returned."""
    cells: dict[str, Any] = field(default_factory=dict)
    workouts: list[dict[str, Any]] = field(default_factory=list)


# -- reading ---------------------------------------------------------------------------------------

class _Tap:
    """Passes reads through and keeps the raw records, so nothing is requested twice."""

    def __init__(self, client):
        self._client, self.raw = client, {}

    def reconcile(self, data_type: str, filter_: str) -> list[dict]:
        self.raw[data_type] = self._client.reconcile(data_type, filter_)
        return self.raw[data_type]

    def daily_rollup(self, data_type: str, start: date, end: date) -> list[dict]:
        self.raw[data_type] = self._client.daily_rollup(
            data_type, start, end, family="all-sources" if data_type in WITH_PHONE else None)
        return self.raw[data_type]


def _midnight(day: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time(), tz).astimezone(timezone.utc)


def parse_minutes(points: list[dict]) -> dict[datetime, float]:
    """{UTC minute: average heart rate}. Minutes without a reading are left out."""
    out: dict[datetime, float] = {}
    for p in points:
        if (p := parse._obj(p, "heartRate")).get("heartRate") is None:
            continue
        bpm = parse._num(parse._obj(p["heartRate"], "heartRate").get("beatsPerMinuteAvg"), "heartRate.beatsPerMinuteAvg")
        if bpm:
            out[parse._time(p.get("startTime"), "startTime").replace(second=0, microsecond=0)] = float(bpm)
    return out


def parse_light(points: list[dict]) -> dict[date, dict[str, Any]]:
    out = {}
    for p in points:
        if p.get("activeMinutes") is not None:
            out[parse._rollup_date(p)] = {"light_active_min": sum(
                parse._count(i.get("activeMinutesSum"), "activeMinutes") or 0
                for i in parse._items(p["activeMinutes"].get("activeMinutesRollupByActivityLevel"), "activeMinutes")
                if i.get("activityLevel") == "LIGHT")}
    return out


def parse_sedentary(points: list[dict]) -> dict[date, dict[str, Any]]:
    out = {}
    for p in points:
        if p.get("sedentaryPeriod") is not None:
            length = parse._duration(p["sedentaryPeriod"].get("durationSum"), "sedentaryPeriod.durationSum")
            if length is not None:
                out[parse._rollup_date(p)] = {"sedentary_hours": round(length.total_seconds() / 3600, 1)}
    return out


def parse_skin(points: list[dict]) -> dict[date, dict[str, Any]]:
    out, key = {}, "dailySleepTemperatureDerivations"
    for p in points:
        v = parse._payload(p, key)
        night, usual = (parse._num(None if v.get(k) == "NaN" else v.get(k), f"{key}.{k}")
                        for k in ("nightlyTemperatureCelsius", "baselineTemperatureCelsius"))
        if night is not None and usual is not None:
            out[parse._date(v.get("date"), f"{key}.date")] = {"skin_temp_vs_usual_f": round((night - usual) * 1.8, 1)}
    return out


def parse_efficiency(points: list[dict], tz: ZoneInfo) -> dict[date, dict[str, Any]]:
    """Share of the main sleep that was spent asleep."""
    best: dict[date, tuple] = {}
    for p in points:
        v = parse._payload(p, "sleep")
        s = parse.parse_sleep([p])[0]
        span = parse._count(parse._obj(v.get("summary") or {}, "sleep.summary").get("minutesInSleepPeriod"),
                            "sleep.summary.minutesInSleepPeriod") or round(s.length.total_seconds() / 60)
        if s.asleep_min and span:
            rank = (s.main, not s.nap, s.length, s.end)
            day = parse.civil_date(s.end, tz)
            if day not in best or rank > best[day][0]:
                best[day] = (rank, min(100, round(100 * s.asleep_min / span)))
    return {d: {"sleep_efficiency_pct": pct} for d, (_, pct) in best.items()}


def parse_spo2_low(points: list[dict], sleep: list[dict], tz: ZoneInfo) -> dict[date, dict[str, Any]]:
    key, low = "dailyOxygenSaturation", {}
    for p in points:
        v = parse._payload(p, key)
        low[parse._date(v.get("date"), f"{key}.date")] = parse.Daily(
            parse._round(parse._num(v.get("lowerBoundPercentage"), f"{key}.lowerBoundPercentage", high=100), 1))
    return {d: {"spo2_low_pct": item.value} for d, item in
            parse.attribute_spo2(low, parse.parse_sleep(sleep), tz).items() if item.value is not None}


def parse_workouts(points: list[dict], listed: list[dict], minutes: dict[datetime, float],
                   tz: ZoneInfo) -> dict[date, list[dict[str, Any]]]:
    """`points` are Google's de-duplicated workouts. `listed` is the raw list, which also says how each one
    was recorded."""
    how = {}
    for p in listed:
        start = parse._span(parse._payload(p, "exercise").get("interval"), "exercise.interval")[0]
        how[start] = str(parse._obj(p.get("dataSource") or {}, "dataSource").get("recordingMethod") or "")
    out: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for p in points:
        v = parse._payload(p, "exercise")
        start, end = parse._span(v.get("interval"), "exercise.interval")
        summary = parse._obj(v.get("metricsSummary") or {}, "exercise.metricsSummary")
        length = (end - start).total_seconds() / 60
        hr = [bpm for t, bpm in minutes.items() if start.replace(second=0, microsecond=0) <= t <= end]
        avg = sum(hr) / len(hr) if hr else parse._count(
            summary.get("averageHeartRateBeatsPerMinute"), "exercise.metricsSummary.averageHeartRateBeatsPerMinute")
        method = how.get(start, "")
        out[parse.civil_date(start, tz)].append({
            "date": parse.civil_date(start, tz).isoformat(),
            "start": f"{start.astimezone(tz):%H:%M}", "end": f"{end.astimezone(tz):%H:%M}",
            "type": WORKOUT_NAMES.get(parse._exercise_name(v), parse._exercise_name(v)), "minutes": round(length),
            "avg_hr": parse._whole(avg), "max_hr": round(max(hr)) if hr else None,
            "calories": parse._whole(parse._num(summary.get("caloriesKcal"), "exercise.metricsSummary.caloriesKcal")) or None,
            "logged_by": {"ACTIVELY_MEASURED": "Fitbit", "MANUAL": "You"}.get(method, "Auto-detected" if method else None),
            "note": "Timer left running" if length > MAX_WORKOUT_MIN else None,
            "id": str(p.get("dataPointName") or "").rsplit("/", 1)[-1] or f"{start:%Y%m%dT%H%M%SZ}"})
    return dict(out)


def fetch_sheet(client, start: date, end: date, tz: ZoneInfo) -> dict[date, SheetDay]:
    """fetch_range plus the columns only the spreadsheet has. Failures are recorded the same way."""
    tap = _Tap(client)
    base = fetch_range(tap, start, end, tz)
    days = {d: SheetDay(d, h.values, h.failed, h.estimated) for d, h in base.items()}

    def attempt(name: str, read: Callable[[], Any], empty: Any) -> Any:
        try:
            return read()
        except AccountNotLinkedError:
            raise
        except (ApiError, parse.ParseError) as e:
            code = e.code
        except httpx.TransportError:
            code = ApiError.code
        for d in days.values():
            d.failed.setdefault(name, code)
        return empty

    def rollup(t: str, family: str | None = None) -> list[dict]:
        return client.daily_rollup(t, start, end + ONE_DAY, family=family)

    # A few hours past the last day, for a workout that crosses midnight.
    minutes = attempt("heart-rate", lambda: parse_minutes(client.minute_heart_rate(
        _midnight(start, tz), _midnight(end + ONE_DAY, tz) + timedelta(hours=6))), None)
    worn: dict[date, list[float]] = defaultdict(list)
    for t, bpm in (minutes or {}).items():
        worn[parse.civil_date(t, tz)].append(bpm)
    fitbit = {t: attempt(t, lambda t=t: parse.parse_rollup(t, rollup(t, WEARABLES)), None) for t in ("steps", "distance")}
    raw = tap.raw
    extra = [
        attempt("active-minutes", lambda: parse_light(raw.get("active-minutes", [])), {}),
        attempt("sedentary-period", lambda: parse_sedentary(rollup("sedentary-period")), {}),
        attempt("daily-sleep-temperature-derivations", lambda: parse_skin(client.reconcile(
            "daily-sleep-temperature-derivations",
            build_filter("daily-sleep-temperature-derivations", start, end))), {}),
        attempt("sleep", lambda: parse_efficiency(raw.get("sleep", []), tz), {}),
        attempt("daily-oxygen-saturation", lambda: parse_spo2_low(
            raw.get("daily-oxygen-saturation", []), raw.get("sleep", []), tz), {}),
    ]
    listed = attempt("exercise", lambda: client.list_exercise(build_filter("exercise", start, end)), [])
    workouts = attempt("exercise", lambda: parse_workouts(raw.get("exercise", []), listed, minutes or {}, tz), {})

    for d, day in days.items():
        if "exercise" not in day.failed:
            day.workouts = workouts.get(d, [])
        c = {col: day.values[f] for f, col in COLUMNS.items()}
        for part in extra:
            c.update(part.get(d, {}))
        for f, col in (("sleep_start", "bedtime"), ("sleep_end", "wake_time")):
            c[col] = day.values[f][11:16] if day.values[f] else None
        if c.get("deep_min") is None:       # a night without stages has no awake stage either
            c["awake_min"] = None
        if day.values["other_sleep_min"]:
            c["nap_hours"] = round(day.values["other_sleep_min"] / 60, 2)

        hr = worn.get(d)
        if hr:
            c.update(wear_hours=round(len(hr) / 60, 1), avg_hr=round(sum(hr) / len(hr)),
                     min_hr=round(min(hr)), max_hr=round(max(hr)))
        for t, f in (("steps", "steps"), ("distance", "distance_km")):
            fit, phone = ("steps_fitbit", "steps_phone") if t == "steps" else ("distance_fitbit_km", "distance_phone_km")
            mine = (fitbit[t] or {}).get(d, {}).get(f)
            if mine:        # a zero while the phone counted steps means the Fitbit did not count, not a still day
                c[fit] = mine
            # Without both reads it is unknown which device the merged total came from.
            if minutes is not None and fitbit[t] is not None and (not mine or len(hr or ()) < FULL_DAY_HOURS * 60) \
                    and (day.values[f] or 0) > (mine or 0):
                c[phone] = day.values[f]
        if hr or c.get("steps_fitbit"):
            for col, t in (("zone_min", "active-zone-minutes"), ("active_min", "active-minutes")):
                if c.get(col) is None and t not in day.failed:
                    c[col] = 0
        else:
            for col in WORN_ONLY:
                c.pop(col, None)
        day.cells = {k: _plain(v) for k, v in c.items() if v is not None}
    return days


# -- writing ---------------------------------------------------------------------------------------

@dataclass
class _File:
    path: Path
    before: bytes
    columns: list[str]
    rows: list[dict[str, Any]]


def dump(columns: list[str], rows: list[dict[str, Any]]) -> bytes:
    """One row per line, so git history shows exactly which days changed. Same bytes as update_health.py."""
    lines = [json.dumps([r.get(c) for c in columns]) for r in rows]
    return ('{"columns": ' + json.dumps(columns) + ',\n"rows": [\n' + ",\n".join(lines) + "\n]}\n").encode()


def derive(rows: dict[str, dict], workouts: list[dict]) -> list[dict]:
    """Fill the columns that depend on others and add empty rows for missing days."""
    if not rows:
        return []
    done: dict[str, list] = defaultdict(list)
    for w in workouts:
        if w["logged_by"] != "Auto-detected":
            done[w["date"]].append(0 if w["note"] else w["minutes"] or 0)
    day, last, out = date.fromisoformat(min(rows)), date.fromisoformat(max(rows)), []
    while day <= last:
        key = day.isoformat()
        r = rows.get(key, {})
        r.update(date=key, weekday=f"{day:%a}")
        fit, phone = r.get("steps_fitbit"), r.get("steps_phone")
        worn = (r.get("wear_hours") or 0) >= FULL_DAY_HOURS
        use = "fitbit" if fit is not None and (worn or phone is None or fit >= phone) else \
              "phone" if phone is not None else None
        r["steps_source"] = use and use.capitalize()
        r["steps"] = r.get(f"steps_{use}") if use else None
        r["distance_km"] = r.get(f"distance_{use}_km") if use else None
        r["workouts"] = len(done[key]) or None
        r["workout_min"] = _plain(sum(done[key])) or None
        out.append(r)
        day += ONE_DAY
    return out


def _same_workout(a: dict, b: dict) -> bool:
    if a["id"] == b["id"]:
        return True
    start_a, start_b = (datetime.fromisoformat(f"{w['date']}T{w['start']}") for w in (a, b))
    return abs(start_a - start_b) <= SAME_WORKOUT


def merge_workouts(saved: list[dict], fresh: list[dict]) -> list[dict]:
    out = [dict(w) for w in saved]
    for w in fresh:
        old = next((o for o in out if _same_workout(o, w)), None)
        if old is None:
            out.append(w)
            continue
        # The saved id, name and origin stay: names corrected by hand must survive, and ids must not change.
        keep = {k: old[k] for k in ("id", "type", "logged_by") if old.get(k)}
        old.update({k: v for k, v in w.items() if v is not None} | keep)
    return sorted(out, key=lambda w: (w["date"], w["start"]))


class SheetWriter:
    """Same interface as notes.NoteWriter: check_vault, plan, write."""

    def __init__(self, vault: Path, sheet_dir: str, *, now: Callable[[], datetime],
                 backup_dir: Path | None = None):
        self.vault, self.folder = Path(vault), Path(vault) / sheet_dir
        self.relative = str(PurePosixPath(sheet_dir) / DAILY)
        self.now, self.backup_dir = now, backup_dir

    def check_vault(self) -> None:
        if not self.vault.is_dir():
            raise VaultUnavailableError("The vault folder was not found.")
        if not self.folder.is_dir() or not self.folder.resolve().is_relative_to(self.vault.resolve()):
            raise VaultUnavailableError("The spreadsheet folder was not found in the vault.",
                                        hint="Run: ghsync init VAULT")

    def has_day(self, day: date) -> bool:
        return bool(self.row(day))

    def row(self, day: date) -> dict[str, Any]:
        """The saved values of one day, without blanks."""
        return next(({k: v for k, v in r.items() if v is not None}
                     for r in self._read(DAILY).rows if r["date"] == day.isoformat()), {})

    def plan(self, day: SheetDay) -> NoteResult:
        return self._draft(day)[0]

    def write(self, day: SheetDay) -> NoteResult:
        result, changes = self._draft(day)
        if result.status == "unchanged":
            return result
        try:
            self._back_up([f for f, _ in changes])
            for f, after in changes:
                self._replace(f, after)
        except OSError as e:
            raise NoteError(f"The spreadsheet could not be written ({type(e).__name__}).") from None
        result.status = {"would_create": "created", "would_update": "updated"}[result.status]
        return result

    # -- internals

    def _read(self, name: str) -> _File:
        self.check_vault()
        path = self.folder / name
        try:
            before = path.read_bytes()
            table = json.loads(before)
            columns = table["columns"]
            rows = [dict(zip(columns, r, strict=True)) for r in table["rows"]]
        except OSError as e:
            raise NoteError(f"{name} could not be read ({type(e).__name__}).") from None
        except (ValueError, KeyError, TypeError):
            raise NoteError(f"{name} is not in the expected format, so it was left alone.") from None
        return _File(path, before, columns, rows)

    def _draft(self, day: SheetDay) -> tuple[NoteResult, list[tuple[_File, bytes]]]:
        daily, sheet = self._read(DAILY), self._read(WORKOUTS)
        key, today = day.day.isoformat(), self.now().date()
        cells, fresh = day.cells, day.workouts
        if day.day >= today:
            cells, fresh = {k: v for k, v in cells.items() if k in NIGHT}, []
        unknown = set(cells) - set(daily.columns)
        if unknown:
            raise NoteError(f"{DAILY} has no column for: {', '.join(sorted(unknown))}.")
        workouts = merge_workouts(sheet.rows, fresh) if fresh else sheet.rows
        rows = {r["date"]: r for r in daily.rows}
        old = dict(rows.get(key, {}))
        if cells or fresh:
            rows.setdefault(key, {}).update(cells)
        table = derive(rows, workouts)
        after = {daily.path: dump(daily.columns, table), sheet.path: dump(sheet.columns, workouts)}
        # Workouts first: the day's totals are derived from them, so a crash in between repairs itself.
        changes = [(f, after[f.path]) for f in (sheet, daily) if after[f.path] != f.before]
        if not changes:
            return NoteResult(day.day, self.relative, "unchanged"), []
        new = rows.get(key, {})
        lines = [f"  {c}: {old.get(c)} -> {new.get(c)}" for c in daily.columns if old.get(c) != new.get(c)]
        if workouts != sheet.rows:
            lines.append(f"  workouts.json: {len(sheet.rows)} -> {len(workouts)} rows")
        return NoteResult(day.day, self.relative, "would_update" if old else "would_create", "\n".join(lines)), changes

    def _back_up(self, files: list[_File]) -> None:
        """The state before the first change of each day, kept outside the vault."""
        if self.backup_dir is None:
            return
        self.backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for f in files:
            target = self.backup_dir / f"{self.now():%Y-%m-%d}-{f.path.name}"
            if not target.exists():
                target.write_bytes(f.before)
                target.chmod(0o600)

    @staticmethod
    def _replace(f: _File, after: bytes) -> None:
        temp = f.path.with_name(f".ghsync-{f.path.name}-{secrets.token_hex(4)}.tmp")
        try:
            with open(temp, "xb") as h:
                h.write(after)
                h.flush()
                os.fsync(h.fileno())
            temp.chmod(f.path.stat().st_mode & 0o777)
            if f.path.read_bytes() != f.before:
                raise NoteConflictError(f"{f.path.name} changed while it was being updated.",
                                        hint="It was left as it is and will be retried.")
            os.replace(temp, f.path)
        finally:
            temp.unlink(missing_ok=True)
