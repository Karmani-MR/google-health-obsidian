"""Offline check: fixtures, endpoints and field paths against a trimmed Google discovery schema."""
from __future__ import annotations

import ast
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from ghsync import client, fetch, parse
from ghsync.models import DATA_TYPES

HERE = Path(__file__).parent
SPEC = json.loads((HERE / "schema" / "v4-subset.json").read_text())
SCHEMAS = SPEC["schemas"]
FIXTURES = sorted((HERE / "fixtures" / "api").glob("*.json"))

ROLLUP = "DailyRollUpDataPointsResponse"
RECONCILE = "ReconcileDataPointsResponse"

# Response paths the project reads. `[]` steps into an array.
ROLLUP_PATHS = {
    "steps": ["steps.countSum"],
    "distance": ["distance.millimetersSum"],
    "floors": ["floors.countSum"],
    "active-minutes": [
        "activeMinutes.activeMinutesRollupByActivityLevel[].activityLevel",
        "activeMinutes.activeMinutesRollupByActivityLevel[].activeMinutesSum",
    ],
    "active-zone-minutes": [
        "activeZoneMinutes.sumInFatBurnHeartZone",
        "activeZoneMinutes.sumInCardioHeartZone",
        "activeZoneMinutes.sumInPeakHeartZone",
    ],
    "total-calories": ["totalCalories.kcalSum"],
    "active-energy-burned": ["activeEnergyBurned.kcalSum"],
    "nutrition-log": [
        "nutritionLog.energy.kcalSum",
        "nutritionLog.totalCarbohydrate.gramsSum",
        "nutritionLog.totalFat.gramsSum",
        "nutritionLog.nutrients[].nutrient",
        "nutritionLog.nutrients[].quantity.gramsSum",
    ],
    "hydration-log": ["hydrationLog.amountConsumed.millilitersSum"],
}
INTERVAL = ["startTime", "startUtcOffset", "endTime", "endUtcOffset", "civilStartTime", "civilEndTime"]
RECONCILE_PATHS = {
    "exercise": [f"exercise.interval.{f}" for f in INTERVAL] + [
        "exercise.exerciseType", "exercise.displayName", "exercise.activeDuration",
        "exercise.metricsSummary.caloriesKcal", "exercise.metricsSummary.distanceMillimeters",
    ],
    "sleep": [f"sleep.interval.{f}" for f in INTERVAL] + [
        "sleep.type", "sleep.metadata.mainSleep", "sleep.metadata.nap", "sleep.metadata.processed",
        "sleep.metadata.stagesStatus", "sleep.summary.minutesAsleep", "sleep.summary.minutesAwake",
        "sleep.summary.stagesSummary[].type", "sleep.summary.stagesSummary[].minutes",
        "sleep.stages[].type", "sleep.stages[].startTime", "sleep.stages[].endTime",
    ],
    "weight": ["weight.sampleTime.physicalTime", "weight.sampleTime.utcOffset", "weight.weightGrams"],
    "body-fat": ["bodyFat.sampleTime.physicalTime", "bodyFat.sampleTime.utcOffset", "bodyFat.percentage"],
    "daily-resting-heart-rate": ["dailyRestingHeartRate.date", "dailyRestingHeartRate.beatsPerMinute"],
    "daily-heart-rate-variability": [
        "dailyHeartRateVariability.date",
        "dailyHeartRateVariability.averageHeartRateVariabilityMilliseconds",
    ],
    "daily-oxygen-saturation": ["dailyOxygenSaturation.date", "dailyOxygenSaturation.averagePercentage"],
    "daily-respiratory-rate": ["dailyRespiratoryRate.date", "dailyRespiratoryRate.breathsPerMinute"],
    "daily-vo2-max": ["dailyVo2Max.date", "dailyVo2Max.vo2Max", "dailyVo2Max.estimated"],
}
FILTER_FIELDS = [
    "sleep.interval.civil_end_time", "exercise.interval.civil_start_time",
    "weight.sample_time.civil_time", "body_fat.sample_time.civil_time",
    "daily_resting_heart_rate.date", "daily_heart_rate_variability.date",
    "daily_oxygen_saturation.date", "daily_respiratory_rate.date", "daily_vo2_max.date",
]


def camel(text: str) -> str:
    return re.sub(r"[-_](.)", lambda m: m[1].upper(), text)


def resolve(schema: str, path: str) -> dict:
    node = {"$ref": schema}
    for part in path.split("."):
        name = part.removesuffix("[]")
        props = SCHEMAS[node["$ref"]]["properties"]
        assert name in props, f"{schema}.{path}: {name} is not in {node['$ref']}"
        node = props[name]
        assert part.endswith("[]") == (node.get("type") == "array"), f"{path}: array mismatch at {name}"
        node = node.get("items", node)
    return node


def check(value, spec: dict, where: str) -> None:
    if "$ref" in spec:
        spec = SCHEMAS[spec["$ref"]]
    kind, fmt = spec.get("type"), spec.get("format")
    if kind == "object":
        assert isinstance(value, dict), where
        extra = spec.get("additionalProperties")
        for key, item in value.items():
            sub = spec.get("properties", {}).get(key, extra)
            assert sub is not None, f"{where}.{key} is not in the schema"
            check(item, sub, f"{where}.{key}")
    elif kind == "array":
        assert isinstance(value, list), where
        for i, item in enumerate(value):
            check(item, spec["items"], f"{where}[{i}]")
    elif kind == "string":
        assert isinstance(value, str), f"{where}: expected a string"
        if "enum" in spec:
            assert value in spec["enum"], f"{where}: unknown enum {value}"
        if fmt == "int64":
            assert re.fullmatch(r"-?\d+", value), where
        elif fmt == "google-datetime":
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        elif fmt == "google-duration":
            assert re.fullmatch(r"-?\d+(\.\d+)?s", value), where
    elif kind == "boolean":
        assert isinstance(value, bool), where
    elif kind == "integer":
        assert isinstance(value, int) and not isinstance(value, bool), where
    elif kind == "number":
        assert isinstance(value, (int, float)) and not isinstance(value, bool), where
    else:
        assert kind == "any", f"{where}: unhandled schema type {kind}"


def fixture_kind(path: Path, body: dict) -> str:
    if path.name.startswith("error."):
        return "error"
    if path.name.startswith("identity."):
        return "Identity"
    return ROLLUP if "rollupDataPoints" in body else RECONCILE


def test_revision_and_host():
    assert SPEC["revision"] == "20261217"
    assert SPEC["version"] == "v4"
    assert SPEC["rootUrl"] == "https://health.googleapis.com/"


@pytest.mark.parametrize("name,http,path", [
    ("getIdentity", "GET", "v4/users/{usersId}/identity"),
    ("reconcile", "GET", "v4/users/{usersId}/dataTypes/{dataTypesId}/dataPoints:reconcile"),
    ("dailyRollUp", "POST", "v4/users/{usersId}/dataTypes/{dataTypesId}/dataPoints:dailyRollUp"),
])
def test_endpoints(name, http, path):
    assert SPEC["methods"][name]["httpMethod"] == http
    assert SPEC["methods"][name]["flatPath"] == path


def test_request_parameters():
    query = {k for k, v in SPEC["methods"]["reconcile"]["parameters"].items() if v["location"] == "query"}
    assert query == {"filter", "pageSize", "pageToken", "dataSourceFamily"}
    for path in ("range.start.date.year", "range.end.date.day", "range.start.time.hours",
                 "windowSizeDays", "pageSize", "pageToken", "dataSourceFamily"):
        resolve("DailyRollUpDataPointsRequest", path)


def test_every_data_type_is_covered_once():
    assert sorted([*ROLLUP_PATHS, *RECONCILE_PATHS]) == sorted(DATA_TYPES)


@pytest.mark.parametrize("schema,prefix,data_type,path", [
    *((ROLLUP, "rollupDataPoints[]", t, p) for t, ps in ROLLUP_PATHS.items() for p in ps),
    *((RECONCILE, "dataPoints[]", t, p) for t, ps in RECONCILE_PATHS.items() for p in ps),
])
def test_response_path_exists(schema, prefix, data_type, path):
    assert path.split(".")[0] == camel(data_type)
    resolve(schema, f"{prefix}.{path}")


def test_shared_response_paths():
    for schema in (ROLLUP, RECONCILE):
        resolve(schema, "nextPageToken")
    for path in ("civilStartTime.date.year", "civilStartTime.date.month", "civilStartTime.date.day"):
        resolve(ROLLUP, f"rollupDataPoints[].{path}")
    resolve(RECONCILE, "dataPoints[].dataPointName")
    resolve("Identity", "healthUserId")


@pytest.mark.parametrize("field", FILTER_FIELDS)
def test_filter_field_maps_to_schema(field):
    resolve("ReconciledDataPoint", camel(field))


def test_known_scope_gap():
    """Discovery omits nutrition.readonly although Google's Scopes page lists it. See docs/API_MAP.md.

    If this fails after a schema refresh, the gap is fixed: update the doc.
    """
    prefix = "https://www.googleapis.com/auth/googlehealth."
    for scope in ("activity_and_fitness", "sleep", "health_metrics_and_measurements"):
        assert f"{prefix}{scope}.readonly" in SPEC["scopes"]
    assert f"{prefix}nutrition.readonly" not in SPEC["scopes"]


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_fixture_matches_schema(path):
    body = json.loads(path.read_text())
    kind = fixture_kind(path, body)
    if kind == "error":
        error = body["error"]
        assert set(error) <= {"code", "message", "status", "details"}
        # The HTTP JSON envelope adds `status`, which the discovery Status schema does not list.
        check({k: v for k, v in error.items() if k != "status"}, {"$ref": "Status"}, path.name)
    else:
        check(body, {"$ref": kind}, path.name)


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_fixture_is_obviously_fake(path):
    text = path.read_text()
    assert set(re.findall(r'"year": (\d+)', text)) <= {"2031"}
    assert set(re.findall(r"(\d{4})-\d\d-\d\dT", text)) <= {"2031"}
    for name in re.findall(r'"dataPointName": "([^"]+)"', text):
        assert name.rsplit("/", 1)[1].startswith("fake-")


@pytest.mark.parametrize("data_type", DATA_TYPES)
def test_fixture_cases_exist(data_type):
    names = {p.stem for p in FIXTURES}
    assert {f"{data_type}.normal", f"{data_type}.absent"} <= names
    if data_type in ROLLUP_PATHS:
        assert {f"{data_type}.zero", f"{data_type}.zero_omitted_sum"} <= names


@pytest.mark.parametrize("path", [p for p in FIXTURES if p.name.startswith("sleep.")], ids=lambda p: p.stem)
def test_sleep_fixture_is_consistent(path):
    def when(text):
        return datetime.fromisoformat(text.replace("Z", "+00:00"))

    for point in json.loads(path.read_text())["dataPoints"]:
        sleep = point["sleep"]
        span, summary = sleep["interval"], sleep["summary"]
        minutes = (when(span["endTime"]) - when(span["startTime"])) / timedelta(minutes=1)
        assert int(summary["minutesInSleepPeriod"]) == minutes
        assert int(summary["minutesAsleep"]) + int(summary["minutesAwake"]) == minutes
        if "stages" in sleep:
            stages = sleep["stages"]
            assert stages[0]["startTime"] == span["startTime"]
            assert stages[-1]["endTime"] == span["endTime"]
            assert all(a["endTime"] == b["startTime"] for a, b in zip(stages, stages[1:]))
            assert sum(int(s["minutes"]) for s in summary["stagesSummary"]) == minutes


# -- the code itself -------------------------------------------------------------------------------

def test_parser_only_names_fields_in_the_schema():
    """Every camelCase string in parse.py must be a property Google defines."""
    known = {name for s in SCHEMAS.values() for name in s.get("properties", {})}
    used = {
        part
        for node in ast.walk(ast.parse(Path(parse.__file__).read_text()))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and re.fullmatch(r"[A-Za-z0-9]+(\.[A-Za-z0-9]+)*", node.value)
        for part in node.value.split(".")
        if re.fullmatch(r"[a-z0-9]+([A-Z][A-Za-z0-9]*)+", part)
    }
    assert len(used) > 20, "the scan found too little to be meaningful"
    assert used <= known, f"not in the schema: {sorted(used - known)}"


def test_client_uses_each_type_on_the_mapped_endpoint():
    assert set(client.ROLLUP_TYPES) == set(ROLLUP_PATHS)
    assert set(client.RECONCILE_TYPES) == set(RECONCILE_PATHS)


@pytest.mark.parametrize("data_type", RECONCILE_PATHS)
def test_filters_the_code_builds(data_type):
    text = fetch.build_filter(data_type, date(2031, 1, 15), date(2031, 1, 15))
    match = re.fullmatch(r'(\S+) >= "2031-01-14" AND (\S+) < "2031-01-17"', text)
    assert match and match[1] == match[2]
    assert match[1] in FILTER_FIELDS
