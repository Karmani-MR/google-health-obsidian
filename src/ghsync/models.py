"""Shared data model. The single source of truth for field names, order and grouping."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

SOURCE = "google-health"

# group -> ordered metric fields. Order here is the frontmatter order.
FIELD_GROUPS: dict[str, tuple[str, ...]] = {
    "activity": (
        "steps", "distance_km", "flights_climbed", "active_minutes",
        "active_zone_minutes", "exercise_sessions",
    ),
    "energy": ("calories_out_total", "calories_out_active"),
    "nutrition": ("calories_in", "protein_g", "carbs_g", "fat_g", "water_ml"),
    "sleep": (
        "sleep_hours", "sleep_start", "sleep_end", "sleep_deep_min", "sleep_rem_min",
        "sleep_light_min", "sleep_awake_min", "other_sleep_min",
    ),
    "body": ("weight_lb", "weight_kg", "body_fat_pct"),
    "vitals": ("resting_hr", "hrv_ms", "spo2_pct", "respiratory_rate", "vo2_max"),
}
METRIC_FIELDS: tuple[str, ...] = tuple(f for fs in FIELD_GROUPS.values() for f in fs)
FIELD_TO_GROUP: dict[str, str] = {f: g for g, fs in FIELD_GROUPS.items() for f in fs}

# Provenance keys, one per group, e.g. source_sleep: google-health
PROVENANCE_FIELDS: tuple[str, ...] = tuple(f"source_{g}" for g in FIELD_GROUPS)

# Bookkeeping keys the machine also owns.
#   estimated_fields: values Google itself models/estimates (total calories incl. BMR; VO2 max flagged estimated)
#   retained_fields:  pre-existing values Google had no data for; kept, NOT from google-health
#   synced_at:        time the machine-owned content last CHANGED (not last checked; see ledger)
META_FIELDS: tuple[str, ...] = ("estimated_fields", "retained_fields", "synced_at")

MACHINE_FIELDS: tuple[str, ...] = ("date", "source") + METRIC_FIELDS + PROVENANCE_FIELDS + META_FIELDS

# Metric field -> Google data type(s) it comes from.
FIELD_TO_DATA_TYPE: dict[str, str] = {
    "steps": "steps",
    "distance_km": "distance",
    "flights_climbed": "floors",
    "active_minutes": "active-minutes",
    "active_zone_minutes": "active-zone-minutes",
    "exercise_sessions": "exercise",
    "calories_out_total": "total-calories",
    "calories_out_active": "active-energy-burned",
    "calories_in": "nutrition-log",
    "protein_g": "nutrition-log",
    "carbs_g": "nutrition-log",
    "fat_g": "nutrition-log",
    "water_ml": "hydration-log",
    "sleep_hours": "sleep", "sleep_start": "sleep", "sleep_end": "sleep",
    "sleep_deep_min": "sleep", "sleep_rem_min": "sleep", "sleep_light_min": "sleep",
    "sleep_awake_min": "sleep", "other_sleep_min": "sleep",
    "weight_lb": "weight", "weight_kg": "weight",
    "body_fat_pct": "body-fat",
    "resting_hr": "daily-resting-heart-rate",
    "hrv_ms": "daily-heart-rate-variability",
    "spo2_pct": "daily-oxygen-saturation",
    "respiratory_rate": "daily-respiratory-rate",
    "vo2_max": "daily-vo2-max",
}
DATA_TYPES: tuple[str, ...] = tuple(dict.fromkeys(FIELD_TO_DATA_TYPE.values()))


@dataclass
class HealthDay:
    """One civil date of data.

    values: every METRIC_FIELDS key is present. None = Google confirmed no data (absent).
            0 = a true zero reported by Google. exercise_sessions is a list[str] or None.
    failed: data type -> error code, for data types that could NOT be read. Their fields are None in
            `values` but mean "unknown", never "absent": the note writer must leave them untouched.
    estimated: metric fields Google itself estimates.
    """
    day: date
    values: dict[str, Any] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    estimated: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for f in METRIC_FIELDS:
            self.values.setdefault(f, None)
        unknown = set(self.values) - set(METRIC_FIELDS)
        if unknown:
            raise ValueError(f"unknown metric fields: {sorted(unknown)}")

    @property
    def unknown_fields(self) -> frozenset[str]:
        return frozenset(f for f, t in FIELD_TO_DATA_TYPE.items() if t in self.failed)

    @property
    def complete(self) -> bool:
        return not self.failed

    @property
    def has_data(self) -> bool:
        return any(v is not None for v in self.values.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.day.isoformat(),
            "source": SOURCE,
            "groups": {g: {f: self.values[f] for f in fs} for g, fs in FIELD_GROUPS.items()},
            "estimated_fields": list(self.estimated),
            "failed_data_types": dict(self.failed),
            "complete": self.complete,
        }


@dataclass
class NoteResult:
    """Outcome of planning/writing one note. status: created | updated | unchanged | would_create | would_update"""
    day: date
    path: str            # vault-relative
    status: str
    diff: str = ""       # unified diff; empty when unchanged


@dataclass
class DayOutcome:
    """status: ok | partial | failed | queued"""
    day: date
    status: str
    note: NoteResult | None = None
    error: dict | None = None      # GhsyncError.to_dict()
    failed_data_types: dict[str, str] = field(default_factory=dict)


@dataclass
class RunReport:
    run_id: str
    kind: str                       # sync | backfill | nightly | pilot
    start: date
    end: date
    dry_run: bool
    started_at: str
    finished_at: str = ""
    outcomes: list[DayOutcome] = field(default_factory=list)
    error: dict | None = None       # run-level failure (e.g. reauth_required)

    @property
    def ok(self) -> bool:
        return self.error is None and all(o.status == "ok" for o in self.outcomes)
