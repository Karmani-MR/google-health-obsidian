"""Fetch a range of civil dates and assemble one HealthDay per date."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import parse
from .client import RECONCILE_TYPES, ROLLUP_TYPES, HealthClient
from .config import Config, check_range, days_between
from .errors import AccountNotLinkedError, ApiError, MissingScopeError
from .models import HealthDay

ONE_DAY = timedelta(days=1)
_TIME_FIELD = {
    "sleep": "sleep.interval.civil_end_time",
    "exercise": "exercise.interval.civil_start_time",
    "weight": "weight.sample_time.civil_time",
    "body-fat": "body_fat.sample_time.civil_time",
}


def build_filter(data_type: str, start: date, end: date) -> str:
    """Civil-time filter padded by one day on each side; exact attribution happens in parse.py."""
    field = _TIME_FIELD.get(data_type) or f"{data_type.replace('-', '_')}.date"
    return f'{field} >= "{start - ONE_DAY}" AND {field} < "{end + 2 * ONE_DAY}"'


def fetch_range(client, start: date, end: date, tz: ZoneInfo) -> dict[date, HealthDay]:
    """Every date from start to end (inclusive) is in the result.

    A data type that cannot be read is recorded in `failed` for every date of the range. A malformed record
    fails its data type only on the date it belongs to, or on every date if that date is unreadable.
    AuthError, ReadOnlyViolation and AccountNotLinkedError concern the whole account and propagate.
    """
    days = {d: HealthDay(d) for d in days_between(start, end)}
    estimated: dict[date, list[str]] = {d: [] for d in days}

    def fail(data_type: str, dates: Iterable[date], code: str = parse.ParseError.code) -> None:
        for d in dates:
            if d in days:
                days[d].failed[data_type] = code

    def attempt(data_type: str, read: Callable[[], Any]) -> Any:
        try:
            return read()
        except AccountNotLinkedError:
            raise
        except (ApiError, parse.ParseError) as e:
            code = e.code
        except httpx.TransportError:
            code = ApiError.code
        fail(data_type, days, code)
        return None

    def reconcile(data_type: str) -> list[dict]:
        return client.reconcile(data_type, build_filter(data_type, start, end))

    def store(values_by_date: dict[date, dict[str, Any]] | None) -> None:
        for d, values in (values_by_date or {}).items():
            if d in days:
                days[d].values.update(values)

    def load(data_type: str, read: Callable[[set[date]], dict[date, dict[str, Any]]]) -> None:
        bad: set[date] = set()
        store(attempt(data_type, lambda: read(bad)))
        if data_type not in days[start].failed:
            fail(data_type, bad)

    for t in ROLLUP_TYPES:
        load(t, lambda bad, t=t: parse.parse_rollup(t, client.daily_rollup(t, start, end + ONE_DAY), bad))
    load("exercise", lambda bad: parse.parse_exercise(reconcile("exercise"), tz, bad))
    load("weight", lambda bad: parse.parse_weight(reconcile("weight"), tz, bad))
    load("body-fat", lambda bad: parse.parse_body_fat(reconcile("body-fat"), tz, bad))

    bad_sleep_ends: set[datetime] = set()
    sessions = attempt("sleep", lambda: parse.parse_sleep(reconcile("sleep"), bad_sleep_ends))
    sleep_error = None if sessions is not None else days[start].failed["sleep"]
    if sessions is not None:
        bad_dates = {parse.civil_date(e, tz) for e in bad_sleep_ends}
        store({d: parse.sleep_values(ss, tz) for d, ss in parse.sleep_by_wake_date(sessions, tz).items()
               if d in days and d not in bad_dates})
        fail("sleep", bad_dates)

    for t in RECONCILE_TYPES:
        if not t.startswith("daily-"):
            continue
        bad: set[date] = set()
        records = attempt(t, lambda t=t, bad=bad: parse.parse_daily(t, reconcile(t), bad))
        if records is None:
            continue
        unsure: set[date] = set()
        if t == "daily-oxygen-saturation":
            if sleep_error and sleep_error != MissingScopeError.code:
                # Which night a reading belongs to depends on the sleep data. Unknown now, retried later.
                fail(t, days, "sleep_unavailable")
                continue
            # Sleep permission not granted: Google's own date is the best available, and right for any
            # sleep that ends before 19:00 EST / 20:00 EDT.
            # Malformed readings are attributed too, to learn which note they would have filled.
            located = parse.attribute_spo2(records | dict.fromkeys(bad, parse.Daily(None)), sessions or [], tz)
            records = {d: item for d, item in located.items() if item.value is not None}
            bad = set(located) - set(records)
            if sleep_error is None:
                unsure = set().union(*(parse.spo2_dates_touched(e, tz) for e in bad_sleep_ends))
        fail(t, bad)
        fail(t, unsure, "sleep_unavailable")
        field = parse.DAILY_FIELDS[t]
        for d, item in records.items():
            if d in days and t not in days[d].failed:
                days[d].values[field] = item.value
                if item.estimated and item.value is not None:
                    estimated[d].append(field)

    for d, day in days.items():
        if day.values["calories_out_total"] is not None:
            estimated[d].insert(0, "calories_out_total")
        day.estimated = tuple(estimated[d])
    return days


def read_range(config: Config, store, start: date, end: date) -> dict[date, HealthDay]:
    """Read-only: fetch dates with the configured account. Touches neither the vault nor the ledger."""
    from .auth import TokenProvider
    check_range(start, end, today=config.today())
    with HealthClient(TokenProvider(store), source_family=config.source_family) as client:
        return fetch_range(client, start, end, config.tz)
