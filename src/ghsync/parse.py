"""Pure functions: raw Google Health API v4 JSON -> note values.

Rules: a missing optional field is None, unknown enum values are ignored, and anything malformed
(wrong type, missing required field, impossible number or time) raises ParseError. Nothing is guessed.
ParseError messages name the field only, never the value.

Parsers take an optional `bad` set. Without it the first malformed record raises. With it, the date of a
malformed record is added to `bad` and the other records are still read; the caller must mark those
dates as failed. A record whose date cannot be read could belong to any day, so it always raises.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .errors import GhsyncError

GRAMS_PER_LB = 453.59237
# https://developers.google.com/health/data-types/sleep : shorter sleeps produce no daily sleep metrics.
MIN_ELIGIBLE_SLEEP = timedelta(hours=3)


class ParseError(GhsyncError):
    """Google returned data in a shape this version does not understand."""
    code = "parse_error"
    hint = "Google may have changed its API format. The affected fields were left untouched."


# -- primitives ------------------------------------------------------------------------------------

def _bad(field: str) -> ParseError:
    return ParseError(f"Unexpected format in field {field}.")


def _obj(value: Any, field: str) -> dict:
    if not isinstance(value, dict):
        raise _bad(field)
    return value


def _items(value: Any, field: str) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _bad(field)
    return [_obj(v, field) for v in value]


def _num(value: Any, field: str, *, high: float = math.inf) -> float | int | None:
    """Non-negative finite number. Accepts JSON numbers and decimal strings (int64 arrives as a string)."""
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"-?\d+(\.\d+)?", value, re.ASCII):
        value = float(value) if "." in value else int(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _bad(field)
    if not math.isfinite(value) or not 0 <= value <= high:
        raise _bad(field)
    return value


def _count(value: Any, field: str) -> int | None:
    n = _num(value, field)
    if n is not None and n != int(n):
        raise _bad(field)
    return None if n is None else int(n)


def _required(value: Any, field: str) -> Any:
    if value is None:
        raise _bad(field)
    return value


def _flag(value: Any, field: str) -> bool | None:
    if value is not None and not isinstance(value, bool):
        raise _bad(field)
    return value


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(float(value), digits)


def _whole(value: float | None) -> int | None:
    return None if value is None else round(value)


def _date(value: Any, field: str) -> date:
    d = _obj(value, field)
    try:
        return date(d["year"], d["month"], d["day"])
    except (KeyError, TypeError, ValueError):
        raise _bad(field) from None


def _time(value: Any, field: str) -> datetime:
    try:
        t = datetime.fromisoformat(value)
        if t.tzinfo is None:
            raise ValueError
        return t.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise _bad(field) from None


def _duration(value: Any, field: str) -> timedelta | None:
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,9}(\.\d{1,9})?s", value, re.ASCII):
        raise _bad(field)
    return timedelta(seconds=float(value[:-1]))


def _span(value: Any, field: str) -> tuple[datetime, datetime]:
    iv = _obj(value, field)
    start, end = _time(iv.get("startTime"), f"{field}.startTime"), _time(iv.get("endTime"), f"{field}.endTime")
    if end < start:
        raise _bad(field)
    return start, end


def _payload(point: Any, key: str) -> dict:
    return _obj(_obj(point, key).get(key), key)


def civil_date(instant: datetime, tz: ZoneInfo) -> date:
    """The one place that decides which note an instant belongs to: its date in the configured timezone.

    This uses the configured zone (America/New_York by default), not the UTC offset Google records with each
    point. The two only differ when travelling. Google's own daily values use the recorded offset.
    """
    return instant.astimezone(tz).date()


def _each(points: Iterable[Any], bad: set | None, read: Callable[[Any], None], where: Callable[[Any], Any]) -> None:
    """Run `read` on every record; note `where` a malformed one belongs, or raise (see module docstring)."""
    for p in points:
        try:
            read(p)
        except ParseError:
            if bad is None:
                raise
            bad.add(where(p))


# -- daily rollups ---------------------------------------------------------------------------------

ROLLUP_KEYS = {
    "steps": "steps", "distance": "distance", "floors": "floors", "active-minutes": "activeMinutes",
    "active-zone-minutes": "activeZoneMinutes", "total-calories": "totalCalories",
    "active-energy-burned": "activeEnergyBurned", "nutrition-log": "nutritionLog",
    "hydration-log": "hydrationLog",
}


def _steps(v: dict) -> dict[str, Any]:
    return {"steps": _count(v.get("countSum"), "steps.countSum") or 0}


def _distance(v: dict) -> dict[str, Any]:
    mm = _num(v.get("millimetersSum"), "distance.millimetersSum") or 0
    return {"distance_km": _round(mm / 1e6, 2)}


def _floors(v: dict) -> dict[str, Any]:
    return {"flights_climbed": _count(v.get("countSum"), "floors.countSum") or 0}


def _active_minutes(v: dict) -> dict[str, Any]:
    f = "activeMinutes.activeMinutesRollupByActivityLevel"
    return {"active_minutes": sum(
        _count(i.get("activeMinutesSum"), f) or 0 for i in _items(v.get("activeMinutesRollupByActivityLevel"), f)
        if i.get("activityLevel") in ("MODERATE", "VIGOROUS"))}


def _active_zone_minutes(v: dict) -> dict[str, Any]:
    keys = ("sumInFatBurnHeartZone", "sumInCardioHeartZone", "sumInPeakHeartZone")
    return {"active_zone_minutes": sum(_count(v.get(k), f"activeZoneMinutes.{k}") or 0 for k in keys)}


def _total_calories(v: dict) -> dict[str, Any]:
    return {"calories_out_total": _whole(_num(v.get("kcalSum"), "totalCalories.kcalSum") or 0)}


def _active_energy(v: dict) -> dict[str, Any]:
    return {"calories_out_active": _whole(_num(v.get("kcalSum"), "activeEnergyBurned.kcalSum") or 0)}


def _sub(v: dict, key: str, unit: str) -> float | None:
    inner = v.get(key)
    return None if inner is None else _num(_obj(inner, key).get(unit), f"{key}.{unit}")


def _nutrition(v: dict) -> dict[str, Any]:
    protein = [i for i in _items(v.get("nutrients"), "nutritionLog.nutrients") if i.get("nutrient") == "PROTEIN"]
    if len(protein) > 1:
        raise _bad("nutritionLog.nutrients")
    return {
        "calories_in": _whole(_sub(v, "energy", "kcalSum")),
        "protein_g": _round(_sub(protein[0], "quantity", "gramsSum") if protein else None, 1),
        "carbs_g": _round(_sub(v, "totalCarbohydrate", "gramsSum"), 1),
        "fat_g": _round(_sub(v, "totalFat", "gramsSum"), 1),
    }


def _hydration(v: dict) -> dict[str, Any]:
    return {"water_ml": _whole(_sub(v, "amountConsumed", "millilitersSum"))}


_ROLLUPS = {
    "steps": _steps, "distance": _distance, "floors": _floors, "active-minutes": _active_minutes,
    "active-zone-minutes": _active_zone_minutes, "total-calories": _total_calories,
    "active-energy-burned": _active_energy, "nutrition-log": _nutrition, "hydration-log": _hydration,
}


def _rollup_date(p: Any) -> date:
    start = _obj(_obj(p, "rollup").get("civilStartTime"), "civilStartTime")
    return _date(start.get("date"), "civilStartTime.date")


def parse_rollup(data_type: str, points: Iterable[Any], bad: set[date] | None = None) -> dict[date, dict[str, Any]]:
    """{civil date: {metric field: value}}. A window without a value object is absent and is left out."""
    key, parse = ROLLUP_KEYS[data_type], _ROLLUPS[data_type]
    out: dict[date, dict[str, Any]] = {}

    def read(p: Any) -> None:
        day = _rollup_date(p)
        if p.get(key) is None:
            return
        value = parse(_obj(p[key], key))
        if out.setdefault(day, value) != value:
            raise _bad("civilStartTime (two different totals for one date)")

    _each(points, bad, read, _rollup_date)
    return {d: v for d, v in out.items() if d not in (bad or ())}


# -- daily values ----------------------------------------------------------------------------------

# data type -> (union key, value key, metric field, digits, required by the schema, upper bound)
_DAILY = {
    "daily-resting-heart-rate": ("dailyRestingHeartRate", "beatsPerMinute", "resting_hr", 0, True, math.inf),
    "daily-heart-rate-variability":
        ("dailyHeartRateVariability", "averageHeartRateVariabilityMilliseconds", "hrv_ms", 1, False, math.inf),
    "daily-oxygen-saturation": ("dailyOxygenSaturation", "averagePercentage", "spo2_pct", 1, True, 100),
    "daily-respiratory-rate": ("dailyRespiratoryRate", "breathsPerMinute", "respiratory_rate", 1, True, math.inf),
    "daily-vo2-max": ("dailyVo2Max", "vo2Max", "vo2_max", 1, True, 100),
}
DAILY_FIELDS: dict[str, str] = {t: spec[2] for t, spec in _DAILY.items()}   # data type -> metric field


@dataclass(frozen=True)
class Daily:
    value: float | int | None
    estimated: bool = False


def parse_daily(data_type: str, points: Iterable[Any], bad: set[date] | None = None) -> dict[date, Daily]:
    """Keyed by the record's own `date`. For SpO2 that is a UTC date: see `attribute_spo2`."""
    key, value_key, _, digits, required, high = _DAILY[data_type]
    out: dict[date, Daily] = {}

    def where(p: Any) -> date:
        return _date(_payload(p, key).get("date"), f"{key}.date")

    def read(p: Any) -> None:
        day, v = where(p), _payload(p, key)
        n = _num(v.get(value_key), f"{key}.{value_key}", high=high)
        if required:
            _required(n, f"{key}.{value_key}")
        item = Daily(_round(n, digits) if digits else _whole(n),
                     bool(_flag(v.get("estimated"), f"{key}.estimated")))
        if out.setdefault(day, item) != item:
            raise _bad(f"{key}.date (two different values for one date)")

    _each(points, bad, read, where)
    return {d: v for d, v in out.items() if d not in (bad or ())}


# -- weight and body fat ---------------------------------------------------------------------------

def _latest_sample(points: Iterable[Any], key: str, value_key: str, tz: ZoneInfo, high: float,
                   bad: set[date] | None) -> dict[date, float]:
    best: dict[date, tuple[datetime, float]] = {}

    def at(p: Any) -> datetime:
        f = f"{key}.sampleTime.physicalTime"
        return _time(_obj(_payload(p, key).get("sampleTime"), f).get("physicalTime"), f)

    def read(p: Any) -> None:
        when = at(p)
        n = _required(_num(_payload(p, key).get(value_key), f"{key}.{value_key}", high=high), f"{key}.{value_key}")
        day = civil_date(when, tz)
        if day not in best or when > best[day][0]:
            best[day] = (when, n)

    _each(points, bad, read, lambda p: civil_date(at(p), tz))
    return {d: n for d, (_, n) in best.items() if d not in (bad or ())}


def parse_weight(points: Iterable[Any], tz: ZoneInfo, bad: set[date] | None = None) -> dict[date, dict[str, Any]]:
    return {d: {"weight_lb": _round(g / GRAMS_PER_LB, 1), "weight_kg": _round(g / 1000, 1)}
            for d, g in _latest_sample(points, "weight", "weightGrams", tz, 1_000_000, bad).items()}


def parse_body_fat(points: Iterable[Any], tz: ZoneInfo, bad: set[date] | None = None) -> dict[date, dict[str, Any]]:
    return {d: {"body_fat_pct": _round(n, 1)}
            for d, n in _latest_sample(points, "bodyFat", "percentage", tz, 100, bad).items()}


# -- exercise --------------------------------------------------------------------------------------

def _plain(text: str) -> str:
    """Letters, digits, symbols such as emoji and simple punctuation, on one line; at most 80 characters.

    Names are free text from Google or another app and end up in a note. Everything that Markdown, HTML,
    Templater or Dataview could act on (< > ` [ ] { } $ % | \\ = * # and so on) becomes a space.
    """
    kept = (c if c.isalnum() or c in " -\u2013\u2014'\u2019&+.,:/()!?" or unicodedata.category(c) in ("Mn", "Mc", "So")
            else " " for c in text)
    return " ".join("".join(kept).split())[:80].rstrip()


def _exercise_name(v: dict) -> str:
    name = v.get("displayName")
    if name is not None and not isinstance(name, str):
        raise _bad("exercise.displayName")
    if name := _plain(name or ""):
        return name
    kind = v.get("exerciseType")
    if isinstance(kind, str) and not kind.endswith("_UNSPECIFIED"):
        return _plain(kind.replace("_", " ")).capitalize() or "Exercise"
    return "Exercise"


def parse_exercise(points: Iterable[Any], tz: ZoneInfo, bad: set[date] | None = None) -> dict[date, dict[str, Any]]:
    """`HH:MM Name, 32 min, 5.10 km, 320 kcal`. Missing parts, and a zero distance, are left out.

    Minutes are activeDuration (pauses excluded), or end minus start when Google did not send it.
    """
    found: dict[date, list[tuple[datetime, str]]] = {}

    def where(p: Any) -> date:
        f = "exercise.interval"
        return civil_date(_time(_obj(_payload(p, "exercise").get("interval"), f).get("startTime"), f), tz)

    def read(p: Any) -> None:
        v = _payload(p, "exercise")
        start, end = _span(v.get("interval"), "exercise.interval")
        length = _duration(v.get("activeDuration"), "exercise.activeDuration")
        summary = _obj(v.get("metricsSummary") or {}, "exercise.metricsSummary")
        mm = _num(summary.get("distanceMillimeters"), "exercise.metricsSummary.distanceMillimeters")
        kcal = _num(summary.get("caloriesKcal"), "exercise.metricsSummary.caloriesKcal")
        minutes = (end - start if length is None else length).total_seconds() / 60
        parts = [f"{start.astimezone(tz):%H:%M} {_exercise_name(v)}", f"{round(minutes)} min"]
        if mm:
            parts.append(f"{mm / 1e6:.2f} km")
        if kcal is not None:
            parts.append(f"{round(kcal)} kcal")
        found.setdefault(civil_date(start, tz), []).append((start, ", ".join(parts)))

    _each(points, bad, read, where)
    return {d: {"exercise_sessions": [text for _, text in sorted(rows)]} for d, rows in found.items()
            if d not in (bad or ())}


# -- sleep -----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Sleep:
    start: datetime            # UTC
    end: datetime              # UTC
    asleep_min: int | None
    awake_min: int | None
    deep_min: int | None
    rem_min: int | None
    light_min: int | None
    main: bool
    nap: bool

    @property
    def length(self) -> timedelta:
        return self.end - self.start


_STAGED = frozenset({"LIGHT", "DEEP", "REM"})


def _stage_minutes(v: dict, summary: dict) -> dict[str, float]:
    """Minutes per stage type: Google's stagesSummary, else added up from the stage segments."""
    rows = _items(summary.get("stagesSummary"), "sleep.summary.stagesSummary")
    out: dict[str, float] = {}
    if rows and all(r.get("minutes") is not None for r in rows):
        for r in rows:
            kind = str(r.get("type"))
            out[kind] = out.get(kind, 0) + (_count(r["minutes"], "sleep.summary.stagesSummary.minutes") or 0)
        return out
    for s in _items(v.get("stages"), "sleep.stages"):
        start, end = _span(s, "sleep.stages")
        kind = str(s.get("type"))
        out[kind] = out.get(kind, 0) + (end - start).total_seconds() / 60
    return out


def parse_sleep(points: Iterable[Any], bad: set[datetime] | None = None) -> list[Sleep]:
    """`bad` collects end times, not dates: a sleep also decides which date an SpO2 reading belongs to."""
    out: list[Sleep] = []

    def where(p: Any) -> datetime:
        return _time(_obj(_payload(p, "sleep").get("interval"), "sleep.interval").get("endTime"), "sleep.interval")

    def read(p: Any) -> None:
        v = _payload(p, "sleep")
        start, end = _span(v.get("interval"), "sleep.interval")
        meta = _obj(v.get("metadata") or {}, "sleep.metadata")
        summary = _obj(v.get("summary") or {}, "sleep.summary")
        stages = _stage_minutes(v, summary)
        kind = v.get("type")
        staged = kind == "STAGES" or (kind != "CLASSIC" and bool(_STAGED & stages.keys()))
        processing = _flag(meta.get("processed"), "sleep.metadata.processed") is False
        # A stage Google does not list is a real zero only once the staging algorithm has succeeded.
        complete = bool(stages) and meta.get("stagesStatus") == "SUCCEEDED"

        def stage(name: str) -> int | None:
            if not staged or processing:
                return None
            return _whole(stages.get(name, 0 if complete else None))

        asleep = _count(summary.get("minutesAsleep"), "sleep.summary.minutesAsleep")
        if asleep is None and (asleep_stages := stages.keys() & (_STAGED | {"ASLEEP"})):
            asleep = _whole(sum(stages[s] for s in asleep_stages))
        awake = stage("AWAKE")
        if awake is None and not processing:
            awake = _count(summary.get("minutesAwake"), "sleep.summary.minutesAwake")
            if awake is None:
                awake = _whole(stages.get("AWAKE"))
        out.append(Sleep(
            start=start, end=end, asleep_min=asleep, awake_min=awake,
            deep_min=stage("DEEP"), rem_min=stage("REM"), light_min=stage("LIGHT"),
            main=bool(_flag(meta.get("mainSleep"), "sleep.metadata.mainSleep")),
            nap=bool(_flag(meta.get("nap"), "sleep.metadata.nap")),
        ))

    _each(points, bad, read, where)
    return out


def _main_sleep(sessions: list[Sleep]) -> Sleep:
    pool = [s for s in sessions if s.main] or [s for s in sessions if not s.nap] or sessions
    return max(pool, key=lambda s: (s.length, s.end))


def sleep_by_wake_date(sessions: Iterable[Sleep], tz: ZoneInfo) -> dict[date, list[Sleep]]:
    out: dict[date, list[Sleep]] = {}
    for s in sessions:
        out.setdefault(civil_date(s.end, tz), []).append(s)
    return out


def sleep_values(sessions: list[Sleep], tz: ZoneInfo) -> dict[str, Any]:
    """Metric values for the sessions of one wake date."""
    main = _main_sleep(sessions)
    others = [s.asleep_min for s in sessions if s is not main]
    # One session without a total makes the sum unknown: None, not an undercount.
    other = sum(others) if others and None not in others else None  # type: ignore[arg-type]
    return {
        "sleep_hours": _round(None if main.asleep_min is None else main.asleep_min / 60, 2),
        "sleep_start": main.start.astimezone(tz).isoformat(timespec="seconds"),
        "sleep_end": main.end.astimezone(tz).isoformat(timespec="seconds"),
        "sleep_deep_min": main.deep_min,
        "sleep_rem_min": main.rem_min,
        "sleep_light_min": main.light_min,
        "sleep_awake_min": main.awake_min,
        "other_sleep_min": other,
    }


def attribute_spo2(records: dict[date, Daily], sessions: Iterable[Sleep], tz: ZoneInfo) -> dict[date, Daily]:
    """Move each SpO2 record from Google's date to the wake date of the sleep it was measured in.

    Google dates daily-oxygen-saturation by the UTC date of the longest eligible sleep's end. In New York a
    sleep ending in the evening is already "tomorrow" in UTC, so a plain date match could file one
    night's reading under two notes. Each record is given to at most one date.
    """
    eligible = [s for s in sessions if s.length >= MIN_ELIGIBLE_SLEEP]
    out: dict[date, Daily] = {}
    longest = {d: max(ss, key=lambda s: (s.length, s.end)) for d, ss in sleep_by_wake_date(eligible, tz).items()}
    for utc_day, record in records.items():
        same_utc = [s for s in eligible if s.end.date() == utc_day]
        if not same_utc:
            if utc_day not in longest:      # no sleep recorded: Google's date is all there is
                out[utc_day] = record
            continue
        owner = max(same_utc, key=lambda s: (s.length, s.end))
        wake = civil_date(owner.end, tz)
        if longest[wake] is owner:
            out[wake] = record
    return out


def spo2_dates_touched(sleep_end: datetime, tz: ZoneInfo) -> set[date]:
    """Dates whose SpO2 value could depend on a sleep that ended at this time but could not be read."""
    utc_midnight = sleep_end.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return {civil_date(t, tz) for t in (sleep_end, utc_midnight, utc_midnight + timedelta(days=1, seconds=-1))}
