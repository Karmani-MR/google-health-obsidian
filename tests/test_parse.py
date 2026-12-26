"""Raw Google JSON -> values. Fixtures are described in tests/fixtures/README.md."""
import json
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ghsync import parse
from ghsync.parse import ParseError

NY = ZoneInfo("America/New_York")
D = date(2031, 1, 15)
API = Path(__file__).parent / "fixtures" / "api"


def load(name):
    body = json.loads((API / f"{name}.json").read_text())
    return body.get("rollupDataPoints") or body.get("dataPoints") or []


def sleep_day(name, day=D):
    by_date = parse.sleep_by_wake_date(parse.parse_sleep(load(f"sleep.{name}")), NY)
    return parse.sleep_values(by_date[day], NY)


def session(start, end, **extra):
    return {"sleep": {"interval": {"startTime": start, "endTime": end}, **extra}}


def rollup(key, value, day=D):
    return {"civilStartTime": {"date": {"year": day.year, "month": day.month, "day": day.day}}, key: value}


# -- rollups ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("data_type, expected", [
    ("steps", {"steps": 4321}), ("distance", {"distance_km": 3.46}), ("floors", {"flights_climbed": 7}),
    ("active-minutes", {"active_minutes": 33}), ("active-zone-minutes", {"active_zone_minutes": 36}),
    ("total-calories", {"calories_out_total": 2222}), ("active-energy-burned", {"calories_out_active": 556}),
    ("nutrition-log", {"calories_in": 2000, "protein_g": 99.9, "carbs_g": 222.2, "fat_g": 66.0}),
    ("hydration-log", {"water_ml": 1234}),
])
def test_rollup_normal_zero_absent(data_type, expected):
    assert parse.parse_rollup(data_type, load(f"{data_type}.normal"))[D] == expected
    zero = parse.parse_rollup(data_type, load(f"{data_type}.zero"))[D]
    assert zero == dict.fromkeys(expected, 0)
    assert D not in parse.parse_rollup(data_type, load(f"{data_type}.absent"))


@pytest.mark.parametrize("data_type", ["steps", "distance", "floors", "active-minutes", "active-zone-minutes",
                                       "total-calories", "active-energy-burned"])
def test_value_object_without_a_sum_is_zero(data_type):
    assert set(parse.parse_rollup(data_type, load(f"{data_type}.zero_omitted_sum"))[D].values()) == {0}


@pytest.mark.parametrize("data_type", ["nutrition-log", "hydration-log"])
def test_empty_quantity_is_absent_not_zero(data_type):
    assert set(parse.parse_rollup(data_type, load(f"{data_type}.zero_omitted_sum"))[D].values()) == {None}


def test_light_activity_does_not_count_and_missing_nutrients_stay_none():
    assert parse.parse_rollup("active-minutes", load("active-minutes.light_only"))[D] == {"active_minutes": 0}
    values = parse.parse_rollup("nutrition-log", load("nutrition-log.energy_only"))[D]
    assert values["calories_in"] is not None and values["protein_g"] is None and values["fat_g"] is None


def test_unknown_enum_is_ignored():
    levels = [{"activityLevel": "FAKE_NEW_LEVEL", "activeMinutesSum": "50"},
              {"activityLevel": "VIGOROUS", "activeMinutesSum": "5"}]
    point = rollup("activeMinutes", {"activeMinutesRollupByActivityLevel": levels})
    assert parse.parse_rollup("active-minutes", [point])[D] == {"active_minutes": 5}


@pytest.mark.parametrize("bad", [
    rollup("steps", {"countSum": "fake"}), rollup("steps", {"countSum": -1}), rollup("steps", {"countSum": True}),
    rollup("steps", {"countSum": "1.5"}), rollup("steps", {"countSum": float("nan")}), rollup("steps", []),
    {"steps": {"countSum": "1"}}, {"civilStartTime": {"date": {"year": 2031, "month": 13, "day": 1}}}, "fake",
])
def test_malformed_rollup_is_an_error_not_none(bad):
    with pytest.raises(ParseError) as e:
        parse.parse_rollup("steps", [bad])
    assert e.value.code == "parse_error" and "fake" not in str(e.value)


def test_two_totals_for_one_date_are_refused():
    one = rollup("steps", {"countSum": "1"})
    assert parse.parse_rollup("steps", [one, one])[D] == {"steps": 1}
    with pytest.raises(ParseError):
        parse.parse_rollup("steps", [one, rollup("steps", {"countSum": "2"})])


# -- daily values, weight, exercise ----------------------------------------------------------------

@pytest.mark.parametrize("data_type, value, estimated", [
    ("daily-resting-heart-rate", 55, False), ("daily-heart-rate-variability", 44.4, False),
    ("daily-oxygen-saturation", 96.6, False), ("daily-respiratory-rate", 14.4, False),
    ("daily-vo2-max", 44.4, True),
])
def test_daily_values(data_type, value, estimated):
    assert parse.parse_daily(data_type, load(f"{data_type}.normal"))[D] == parse.Daily(value, estimated)


def test_daily_optional_and_required_values():
    assert parse.parse_daily("daily-heart-rate-variability",
                             load("daily-heart-rate-variability.missing_average"))[D].value is None
    assert not parse.parse_daily("daily-vo2-max", load("daily-vo2-max.measured"))[D].estimated
    day = {"date": {"year": 2031, "month": 1, "day": 15}}
    with pytest.raises(ParseError):
        parse.parse_daily("daily-resting-heart-rate", [{"dailyRestingHeartRate": day}])
    with pytest.raises(ParseError):
        parse.parse_daily("daily-oxygen-saturation", [{"dailyOxygenSaturation": {**day, "averagePercentage": 101}}])


def test_latest_weight_of_the_new_york_day_wins_in_any_order():
    points = load("weight.normal")
    for order in (points, points[::-1]):
        assert parse.parse_weight(order, NY)[D] == {"weight_lb": 171.5, "weight_kg": 77.8}
    assert parse.parse_body_fat(load("body-fat.normal"), NY)[D] == {"body_fat_pct": 22.2}


@pytest.mark.parametrize("instant, day", [
    ("2031-01-16T04:59:00Z", D), ("2031-01-16T05:01:00Z", date(2031, 1, 16)),          # 23:59 / 00:01 EST
    ("2031-07-16T03:59:00Z", date(2031, 7, 15)), ("2031-07-16T04:01:00Z", date(2031, 7, 16)),   # EDT
    ("2031-03-09T04:59:00Z", date(2031, 3, 8)), ("2031-03-10T03:59:00Z", date(2031, 3, 9)),     # 23 h day
    ("2031-11-02T03:59:00Z", date(2031, 11, 1)), ("2031-11-03T04:59:00Z", date(2031, 11, 2)),   # 25 h day
])
def test_day_boundaries(instant, day):
    weight = {"weight": {"sampleTime": {"physicalTime": instant}, "weightGrams": 70000}}
    assert list(parse.parse_weight([weight], NY)) == [day]
    start = datetime.fromisoformat(instant)
    run = {"exercise": {"interval": {"startTime": instant, "endTime": start.replace(day=start.day + 1).isoformat()}}}
    assert list(parse.parse_exercise([run], NY)) == [day]


def test_exercise_uses_active_duration_and_leaves_out_missing_parts():
    assert parse.parse_exercise(load("exercise.normal"), NY)[D] == {"exercise_sessions": [
        "07:15 Fake Run, 32 min, 5.10 km, 320 kcal", "18:00 Fake Yoga, 25 min, 80 kcal"]}
    (text,) = parse.parse_exercise(load("exercise.missing_optional"), NY)[D]["exercise_sessions"]
    assert " min" in text and "km" not in text and "kcal" not in text and "None" not in text


def test_exercise_name_is_one_line():
    run = {"exercise": {"interval": {"startTime": "2031-01-15T15:00:00Z", "endTime": "2031-01-15T15:30:00Z"},
                        "displayName": "Fake\n---\nrun\u2028x"}}
    assert parse.parse_exercise([run], NY)[D]["exercise_sessions"] == ["10:00 Fake --- run x, 30 min"]


# -- sleep -----------------------------------------------------------------------------------------

def test_sleep_normal():
    assert sleep_day("normal") == {
        "sleep_hours": 7.33, "sleep_start": "2031-01-14T23:10:00-05:00", "sleep_end": "2031-01-15T07:00:00-05:00",
        "sleep_deep_min": 70, "sleep_rem_min": 90, "sleep_light_min": 280, "sleep_awake_min": 30,
        "other_sleep_min": None}


def test_nap_is_reported_separately():
    values = sleep_day("nap_and_main")
    assert (values["sleep_hours"], values["other_sleep_min"]) == (7.33, 40)
    assert sleep_day("evening_nap_only")["sleep_hours"] == 1.25     # the only sleep there is


def test_classic_and_processing_sleep_have_no_stages():
    classic = sleep_day("classic")
    assert classic["sleep_hours"] == 6.58
    processing = sleep_day("processing")
    for values in (classic, processing):
        assert [values[f"sleep_{s}_min"] for s in ("deep", "rem", "light")] == [None] * 3
    assert processing["sleep_awake_min"] is None and processing["sleep_hours"] == 7.83


def test_main_sleep_without_a_flag_is_the_longest_non_nap():
    assert sleep_day("no_main_flag")["sleep_start"].startswith("2031-01-15T01:00")


def test_wake_date_in_new_york():
    assert sleep_day("travel_tokyo", date(2031, 1, 14))["sleep_end"] == "2031-01-14T17:00:00-05:00"


@pytest.mark.parametrize("name, day, start, end", [
    ("dst_spring_forward", date(2031, 3, 9), "2031-03-08T23:00:00-05:00", "2031-03-09T07:00:00-04:00"),
    ("dst_fall_back", date(2031, 11, 2), "2031-11-01T23:00:00-04:00", "2031-11-02T07:00:00-05:00"),
])
def test_dst_nights_keep_both_offsets(name, day, start, end):
    values = sleep_day(name, day)
    assert (values["sleep_start"], values["sleep_end"]) == (start, end)


@pytest.mark.parametrize("status, rem", [("SUCCEEDED", 0), (None, None), ("FAKE_NEW_STATUS", None)])
def test_unlisted_stage_is_zero_only_when_staging_succeeded(status, rem):
    point = session("2031-01-15T04:00:00Z", "2031-01-15T12:00:00Z", type="STAGES",
                    metadata={"processed": True, **({"stagesStatus": status} if status else {})},
                    summary={"minutesAsleep": "400", "stagesSummary": [{"type": "DEEP", "minutes": "60"}]})
    (s,) = parse.parse_sleep([point])
    assert (s.deep_min, s.rem_min) == (60, rem)


def test_sleep_without_totals_stays_unknown():
    point = session("2031-01-15T04:00:00Z", "2031-01-15T12:00:00Z")
    assert parse.sleep_values(parse.parse_sleep([point]), NY)["sleep_hours"] is None


@pytest.mark.parametrize("point", [
    {}, {"sleep": {}}, session("2031-01-15T04:00:00Z", "2031-01-15T03:00:00Z"),
    session("2031-01-15T04:00:00", "2031-01-15T12:00:00Z"),
    session("2031-01-15T04:00:00Z", "2031-01-15T12:00:00Z", summary={"minutesAsleep": "fake"}),
])
def test_malformed_sleep(point):
    with pytest.raises(ParseError):
        parse.parse_sleep([point])


# -- SpO2 ------------------------------------------------------------------------------------------

def spo2(sessions, records):
    return parse.attribute_spo2({d: parse.Daily(v) for d, v in records.items()}, parse.parse_sleep(sessions), NY)


def test_spo2_of_an_evening_wake_up_belongs_to_that_new_york_date():
    evening = session("2031-01-15T20:00:00Z", "2031-01-16T01:00:00Z")      # ends 20:00 on the 15th
    assert spo2([evening], {date(2031, 1, 16): 95.0}) == {D: parse.Daily(95.0)}


def test_short_sleep_never_claims_the_next_reading():
    records = parse.parse_daily("daily-oxygen-saturation", load("daily-oxygen-saturation.next_utc_date"))
    assert D not in parse.attribute_spo2(records, parse.parse_sleep(load("sleep.evening_nap_only")), NY)


def test_spo2_normal_night_and_no_sleep_use_googles_date():
    night = session("2031-01-15T04:00:00Z", "2031-01-15T12:00:00Z")
    assert spo2([night], {D: 96.0}) == {D: parse.Daily(96.0)} == spo2([], {D: 96.0})


def test_one_reading_never_lands_in_two_notes():
    evening = session("2031-01-15T19:00:00Z", "2031-01-16T01:00:00Z")
    night = session("2031-01-16T05:00:00Z", "2031-01-16T12:00:00Z")
    assert spo2([evening, night], {date(2031, 1, 16): 95.0}) == {date(2031, 1, 16): parse.Daily(95.0)}


def test_civil_date_is_utc_aware():
    assert parse.civil_date(datetime(2031, 1, 16, 4, 59, tzinfo=timezone.utc), NY) == D


@pytest.mark.parametrize("name, plain", [
    ("Morning Run - 5K (easy) & stretch", "Morning Run - 5K (easy) & stretch"),
    ("L\u00e4ufe \u8dd1\u6b65 \U0001f3c3", "L\u00e4ufe \u8dd1\u6b65 \U0001f3c3"),
    ("<% x %> [[a|b]] `$= y` {{z}} \\ #t", "x a b y z t"),
    ("<%%>", "Exercise"), ("a" * 200, "a" * 80),
])
def test_exercise_names_are_plain_text(name, plain):
    assert parse._exercise_name({"displayName": name}) == plain


def test_exercise_type_is_cleaned_too():
    assert parse._exercise_name({"exerciseType": "FAKE_<%X%>"}) == "Fake x"
