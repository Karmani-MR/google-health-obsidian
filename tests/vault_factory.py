"""Builds a small fake vault (2031 dates, invented values) inside a test's tmp_path."""
from __future__ import annotations

from datetime import date
from pathlib import Path

from ghsync.config import DAILY_DIR
from ghsync.models import HealthDay

LEGACY_DAY = date(2031, 1, 5)
HANDWRITTEN_DAY = date(2031, 1, 6)
ODD_DAY = date(2031, 1, 7)
EMPTY_DAY = date(2031, 1, 8)    # no note in the fixture vault

LEGACY = """\
---
date: 2031-01-05
source: apple-health
steps: 1111
distance_km: 1.11
flights_climbed: 1
weight_lb: 111.1
sleep_hours: 1.1
resting_hr: 41
calories_in: 1001
---
# Sunday

Imported from an old export.
"""

HANDWRITTEN = """\
# Monday

Felt fine. No frontmatter here.

---

- [ ] buy fake shoes
| a | b |
|---|---|
"""

ODD = """\
---
# typed by hand
"date": 2031-01-07   # quoted key
aliases: ['It''s Tuesday', "tab\\there"]
tags:
- health
-   fake/nested   # odd spacing
steps:   '222'  # text, not a number
mood: {energy: 3, words: [calm, "a: b"]}
exercise_sessions:
  - old session
  # a comment inside the list
  - another
poem: |
  steps: 999
  # not a comment

  last line
weight_lb: 122.2
folded: >-
  one
  two
---
Body with trailing spaces   \n\n---\nsteps: 12345\n---\nno final newline"""

DASHBOARD = """\
# Health

```dataview
TABLE steps, distance_km, flights_climbed, weight_lb, sleep_hours, resting_hr, calories_in
FROM "16 Health/Daily"
WHERE date
SORT date DESC
```
"""


def note_path(vault: Path, day: date) -> Path:
    return vault / DAILY_DIR / f"{day.isoformat()}.md"


def put(vault: Path, day: date, content: str | bytes) -> Path:
    path = note_path(vault, day)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    return path


def build_vault(root: Path) -> Path:
    vault = root / "vault"
    put(vault, LEGACY_DAY, LEGACY)
    put(vault, HANDWRITTEN_DAY, HANDWRITTEN)
    put(vault, ODD_DAY, ODD)
    (vault / "16 Health/Health.md").write_text(DASHBOARD, "utf-8")
    (vault / ".obsidian").mkdir()
    return vault


FULL_VALUES = {
    "steps": 2222, "distance_km": 2.22, "flights_climbed": 0, "active_minutes": 22,
    "active_zone_minutes": 12, "exercise_sessions": ["07:00 Fake run, 22 min, 2.20 km", '18:30 Lift: "A" #1 [[x]]'],
    "calories_out_total": 2002, "calories_out_active": 202,
    "calories_in": 1222, "protein_g": 22.2, "carbs_g": 122.0, "fat_g": 12.2, "water_ml": 1200,
    "sleep_hours": 7.22, "sleep_start": "2031-01-04T23:02:00-05:00", "sleep_end": "2031-01-05T06:42:30-05:00",
    "sleep_deep_min": 62, "sleep_rem_min": 82, "sleep_light_min": 289, "sleep_awake_min": 27, "other_sleep_min": 22,
    "weight_lb": 122.2, "weight_kg": 55.4, "body_fat_pct": 12.2,
    "resting_hr": 52, "hrv_ms": 42.2, "spo2_pct": 96.2, "respiratory_rate": 12.2, "vo2_max": 42.0,
}


def full_day(day: date, *, failed: dict[str, str] | None = None, **changes) -> HealthDay:
    values = {**FULL_VALUES, **changes}
    result = HealthDay(day, values, dict(failed or {}), ("calories_out_total", "vo2_max"))
    for field in result.unknown_fields:
        result.values[field] = None
    return result


def example_day() -> HealthDay:
    """The note shown in docs/NOTE_FORMAT.md."""
    return full_day(EMPTY_DAY, exercise_sessions=["07:00 Fake run, 22 min, 2.20 km, 202 kcal"],
                    sleep_start="2031-01-07T23:02:00-05:00", sleep_end="2031-01-08T06:42:30-05:00",
                    weight_lb=None, weight_kg=None, body_fat_pct=None)
