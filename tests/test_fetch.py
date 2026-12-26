"""fetch_range against the strict fake Google in mock_google.py."""
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest

import mock_google as mg
from ghsync.client import HealthClient
from ghsync.errors import AccountNotLinkedError, ReauthRequiredError
from ghsync.fetch import build_filter, fetch_range
from ghsync.models import DATA_TYPES, METRIC_FIELDS

NY = ZoneInfo("America/New_York")
D = date(2031, 3, 14)
ONE = timedelta(1)
TOKEN = "fake-CANARY-access"


class Tokens:
    def access_token(self, force_refresh=False):
        return TOKEN


def fetch(google, start=D, end=None, **kw):
    google.access_tokens.add(TOKEN)
    client = HealthClient(Tokens(), http=google.client(), sleep=lambda _: None, rng=lambda: 0.5, **kw)
    days = fetch_range(client, start, end or start, NY)
    assert not google.writes
    return days


def night(google, day, **kw):
    google.sleep(f"{day}T03:00:00Z", f"{day}T11:00:00Z", asleep=450, **kw)


def test_no_data_is_none_everywhere_and_complete():
    days = fetch(mg.MockGoogle(), D, D + 2 * ONE)
    assert list(days) == [D, D + ONE, D + 2 * ONE]
    for day in days.values():
        assert day.complete and set(day.values) == set(METRIC_FIELDS) and not day.has_data and day.estimated == ()


@pytest.mark.parametrize("oldest_first", [False, True])
def test_values_land_on_their_dates_whatever_the_order_and_page_size(oldest_first):
    g = mg.MockGoogle(oldest_first=oldest_first, page_cap=1)
    for i in range(3):
        g.rollup("steps", D + i * ONE, {"countSum": str(i * 100)})
        night(g, D + i * ONE)
        g.daily("daily-resting-heart-rate", D + i * ONE, beatsPerMinute=str(50 + i))
    days = fetch(g, D, D + 2 * ONE)
    assert [d.values["steps"] for d in days.values()] == [0, 100, 200]           # a true zero stays 0
    assert [d.values["resting_hr"] for d in days.values()] == [50, 51, 52]
    assert [d.values["sleep_hours"] for d in days.values()] == [7.5] * 3


def test_neighbouring_days_do_not_leak_in():
    g = mg.MockGoogle()
    for day in (D - ONE, D + ONE):
        g.rollup("steps", day, {"countSum": "999"})
        night(g, day)
        g.sample("weight", f"{day}T16:00:00Z", "-14400s", weightGrams=70000)
        g.daily("daily-vo2-max", day, vo2Max=40.0)
    assert not fetch(g)[D].has_data


@pytest.mark.parametrize("day, before, after", [
    (date(2031, 3, 9), "2031-03-10T03:59:00Z", "2031-03-10T04:01:00Z"),    # 23-hour day
    (date(2031, 11, 2), "2031-11-03T04:59:00Z", "2031-11-03T05:01:00Z"),   # 25-hour day
])
def test_last_minute_of_dst_days(day, before, after):
    g = mg.MockGoogle()
    offset = "-14400s" if day.month == 3 else "-18000s"
    g.sample("weight", before, offset, weightGrams=70000)
    g.sample("weight", after, offset, weightGrams=80000)
    days = fetch(g, day, day + ONE)
    assert [d.values["weight_kg"] for d in days.values()] == [70.0, 80.0]


def test_long_range_uses_allowed_chunks():
    g = mg.MockGoogle()
    g.rollup("total-calories", D + 20 * ONE, {"kcalSum": 2000.4})
    days = fetch(g, D, D + 30 * ONE)
    assert days[D + 20 * ONE].values["calories_out_total"] == 2000
    assert not g.rejected and all(d.complete for d in days.values())
    assert sum("total-calories" in url for _, url in g.requests) == 3


def test_estimates_are_named():
    g = mg.MockGoogle()
    g.rollup("total-calories", D, {"kcalSum": 1800.0})
    g.daily("daily-vo2-max", D, vo2Max=41.0, estimated=True)
    assert fetch(g)[D].estimated == ("calories_out_total", "vo2_max")


def test_nap_and_evening_spo2():
    g = mg.MockGoogle()
    night(g, D, main=True)
    g.sleep(f"{D}T23:00:00Z", f"{D + ONE}T00:30:00Z", asleep=80, nap=True)       # 19:00 to 20:30 on D
    g.daily("daily-oxygen-saturation", D, averagePercentage=96.0)
    g.daily("daily-oxygen-saturation", D + ONE, averagePercentage=91.0)
    days = fetch(g, D, D + ONE)
    assert days[D].values["other_sleep_min"] == 80
    assert (days[D].values["spo2_pct"], days[D + ONE].values["spo2_pct"]) == (96.0, 91.0)


def test_missing_scope_degrades():
    g = mg.MockGoogle(granted=(mg.ACTIVITY, mg.METRICS))
    g.rollup("steps", D, {"countSum": "10"})
    g.daily("daily-oxygen-saturation", D, averagePercentage=96.0)
    day = fetch(g)[D]
    assert day.failed == dict.fromkeys(("nutrition-log", "hydration-log", "sleep"), "missing_scope")
    assert day.values["steps"] == 10 and day.values["spo2_pct"] == 96.0
    assert {"sleep_hours", "water_ml"} <= day.unknown_fields


def test_spo2_waits_when_sleep_could_not_be_read():
    g = mg.MockGoogle()
    g.fail(503, times=None, data_type="sleep")
    g.daily("daily-oxygen-saturation", D, averagePercentage=96.0)
    day = fetch(g)[D]
    assert day.failed == {"sleep": "api_error", "daily-oxygen-saturation": "sleep_unavailable"}
    assert day.values["spo2_pct"] is None


def test_malformed_point_fails_only_its_type():
    g = mg.MockGoogle()
    g.rollup("steps", D, {"countSum": "fake"})
    g.rollup("floors", D, {"countSum": "3"})
    day = fetch(g)[D]
    assert day.failed == {"steps": "parse_error"} and day.values["flights_climbed"] == 3


def bad_only_on(days, data_type, dates, code="parse_error"):
    return {d for d, day in days.items() if day.failed.get(data_type) == code} == set(dates)


def test_a_malformed_record_fails_only_its_own_date():
    g = mg.MockGoogle()
    span = [D + i * ONE for i in range(4)]
    for d in span:
        broken = d == D + ONE
        g.rollup("steps", d, {"countSum": "fake" if broken else "7"})
        g.daily("daily-vo2-max", d, vo2Max=-1 if broken else 40.0, estimated=True)
        g.sample("weight", f"{d}T16:00:00Z", "-14400s", weightGrams=-5 if broken else 70000)
        g.session("exercise", f"{d}T16:00:00Z", f"{d}T16:30:00Z", displayName=7 if broken else "Fake")
    g.sample("weight", f"{D + ONE}T12:00:00Z", "-14400s", weightGrams=60000)
    days = fetch(g, D, span[-1])
    for t in ("steps", "daily-vo2-max", "weight", "exercise"):
        assert bad_only_on(days, t, [D + ONE]), t
    broken = days[D + ONE]
    assert not broken.has_data and broken.estimated == ()        # not even the readable older weight
    assert all(days[d].complete and days[d].values["steps"] == 7 for d in span if d != D + ONE)


def test_a_record_without_a_readable_date_fails_the_whole_range(monkeypatch):
    g = mg.MockGoogle()
    monkeypatch.setattr(mg, "_point_time", lambda kind, payload, civil: None)
    monkeypatch.setattr(mg.MockGoogle, "_filter", lambda *a: (None, None, True))
    g.point("weight", {"sampleTime": {"physicalTime": "fake"}, "weightGrams": 70000})
    days = fetch(g, D, D + 2 * ONE)
    assert bad_only_on(days, "weight", days)


def test_bad_sleep_fails_its_wake_date_and_the_spo2_it_could_own():
    g = mg.MockGoogle()
    span = [D + i * ONE for i in range(-2, 3)]
    for d in span:
        night(g, d)
        g.daily("daily-oxygen-saturation", d, averagePercentage=96.0)
    g.points["sleep"][2][0]["summary"]["minutesAsleep"] = "fake"
    days = fetch(g, span[0], span[-1])
    assert bad_only_on(days, "sleep", [D]) and days[D].values["sleep_hours"] is None
    assert bad_only_on(days, "daily-oxygen-saturation", [D - ONE, D], "sleep_unavailable")
    assert days[D + ONE].values["spo2_pct"] == 96.0 and days[D + ONE].values["sleep_hours"] == 7.5


def test_bad_spo2_reading_fails_the_date_it_would_have_filled():
    g = mg.MockGoogle()
    g.sleep(f"{D}T18:00:00Z", f"{D + ONE}T00:30:00Z", asleep=300)        # ends 20:30 on D, next day in UTC
    g.daily("daily-oxygen-saturation", D + ONE, averagePercentage=400)
    days = fetch(g, D - ONE, D + ONE)
    assert bad_only_on(days, "daily-oxygen-saturation", [D])


def test_account_problems_stop_the_run():
    with pytest.raises(AccountNotLinkedError):
        fetch(mg.MockGoogle(linked=False))
    g = mg.MockGoogle()
    g.fail(401, times=None)
    with pytest.raises(ReauthRequiredError):
        fetch(g)


def test_source_family_reaches_google():
    g = mg.MockGoogle()
    g.rollup("steps", D, {"countSum": "5"}, families=("all-sources",))
    assert fetch(g)[D].values["steps"] is None
    assert fetch(g, source_family="all-sources")[D].values["steps"] == 5


def test_every_contract_type_is_read():
    g = mg.MockGoogle()
    fetch(g)
    assert {url.split("/dataTypes/")[1].split("/")[0] for _, url in g.requests} == set(DATA_TYPES)


def test_filters_are_padded_and_snake_case():
    assert build_filter("daily-vo2-max", D, D) == 'daily_vo2_max.date >= "2031-03-13" AND daily_vo2_max.date < "2031-03-16"'
    assert build_filter("body-fat", D, D).startswith("body_fat.sample_time.civil_time >= ")
