# Daily notes output

This is the older of ghsync's two outputs: one note per day instead of one spreadsheet. The charts don't use it, and it has only been tested with fake data. To use it, leave `output` out of `config.toml`, or set `output = "notes"`. `scripts/pilot.sh` previews one day's note without writing it.

One note per date: `16 Health/Daily/YYYY-MM-DD.md`. ghsync owns the frontmatter keys below and nothing else. It never edits the body or any other key.

An empty value (`steps:`) means Google has no data. `0` means Google reported zero.

## Fields

| Key | Unit or type |
|---|---|
| `date` | date, same as the file name |
| `source` | `google-health` |
| `steps`, `flights_climbed` | count |
| `distance_km` | km |
| `active_minutes`, `active_zone_minutes` | minutes |
| `exercise_sessions` | list of text: start time, name, duration, distance, kcal |
| `calories_out_total`, `calories_out_active` | kcal |
| `calories_in` | kcal |
| `protein_g`, `carbs_g`, `fat_g` | grams |
| `water_ml` | ml |
| `sleep_hours` | hours asleep |
| `sleep_start`, `sleep_end` | date and time with UTC offset |
| `sleep_deep_min`, `sleep_rem_min`, `sleep_light_min`, `sleep_awake_min` | minutes |
| `other_sleep_min` | minutes asleep in naps and other sessions |
| `weight_lb`, `weight_kg` | latest reading of the day |
| `body_fat_pct`, `spo2_pct` | percent |
| `resting_hr` | beats per minute |
| `hrv_ms` | ms |
| `respiratory_rate` | breaths per minute |
| `vo2_max` | ml/kg/min |

Sleep belongs to the date you woke up. Sleep from Monday 23:00 to Tuesday 06:40 is in Tuesday's note.

## Where values came from

| Key | Meaning |
|---|---|
| `source_activity`, `source_energy`, `source_nutrition`, `source_sleep`, `source_body`, `source_vitals` | `google-health` when at least one value in that group came from Google |
| `estimated_fields` | values Google estimates rather than measures |
| `retained_fields` | values that were already in the note and that Google has no data for. They are not from Google, even if the group's `source_…` says `google-health` |
| `synced_at` | when ghsync last changed the note, not when it last checked |

## Merge rule

| Google says | What happens to the value in the note |
|---|---|
| Has a value | Google's value is written, replacing any existing one |
| No data, and ghsync wrote the existing value | Cleared |
| No data, and the existing value was not written by ghsync | Kept, and listed in `retained_fields` |
| Could not be read this time | Left as it is |

- If nothing changed, the file is not rewritten.
- A note without frontmatter gets a block added in front of its text.
- A note with broken frontmatter, a duplicate key, a `date` that differs from its file name, or text that is not UTF-8 is reported and left untouched.
- If the note changes while ghsync is merging it, ghsync leaves it alone.
- The original is copied to the `backups` folder in ghsync's state folder before ghsync first changes a note it did not create, and again before it clears a value.

## Typing values in by hand

Put your own notes in the body or in keys that are not listed above. Those are always safe.

A listed key is safe to fill in by hand only while its whole group is empty. If the group already has Google data, ghsync cannot tell your number from one of its own. Example: Google has body fat but no weight, and you type in a weight. The next check clears it, after saving a copy to `backups`. To keep it, add the key yourself: `retained_fields: [weight_lb]`.

## Example (fake data)

The summary lines are [Dataview inline queries](https://blacksmithgu.github.io/obsidian-dataview/queries/dql-js-inline/) that read the frontmatter, so they stay current without the body being edited. Without the Dataview plugin they show as code.

````markdown
---
date: 2031-01-08
source: google-health
steps: 2222
distance_km: 2.22
flights_climbed: 0
active_minutes: 22
active_zone_minutes: 12
exercise_sessions:
  - "07:00 Fake run, 22 min, 2.20 km, 202 kcal"
calories_out_total: 2002
calories_out_active: 202
calories_in: 1222
protein_g: 22.2
carbs_g: 122.0
fat_g: 12.2
water_ml: 1200
sleep_hours: 7.22
sleep_start: 2031-01-07T23:02:00-05:00
sleep_end: 2031-01-08T06:42:30-05:00
sleep_deep_min: 62
sleep_rem_min: 82
sleep_light_min: 289
sleep_awake_min: 27
other_sleep_min: 22
weight_lb:
weight_kg:
body_fat_pct:
resting_hr: 52
hrv_ms: 42.2
spo2_pct: 96.2
respiratory_rate: 12.2
vo2_max: 42.0
source_activity: google-health
source_energy: google-health
source_nutrition: google-health
source_sleep: google-health
source_body:
source_vitals: google-health
estimated_fields: [calories_out_total, vo2_max]
retained_fields:
synced_at: 2031-02-01T03:00:00-05:00
---
# Health — 2031-01-08

- **Activity:** `= default(this.steps, "–")` steps · `= default(this.distance_km, "–")` km · `= default(this.flights_climbed, "–")` floors · `= default(this.active_minutes, "–")` active min
- **Exercise:** `= join(ldefault(this.exercise_sessions, "–"), "; ")`
- **Sleep:** `= default(this.sleep_hours, "–")` h · `= default(dateformat(this.sleep_start, "HH:mm"), "–")` to `= default(dateformat(this.sleep_end, "HH:mm"), "–")` · deep `= default(this.sleep_deep_min, "–")` / REM `= default(this.sleep_rem_min, "–")` / light `= default(this.sleep_light_min, "–")` min
- **Body:** `= default(this.weight_lb, "–")` lb · `= default(this.body_fat_pct, "–")` % fat
- **Vitals:** resting `= default(this.resting_hr, "–")` bpm · HRV `= default(this.hrv_ms, "–")` ms · SpO2 `= default(this.spo2_pct, "–")` % · `= default(this.respiratory_rate, "–")` breaths/min
- **Nutrition:** `= default(this.calories_in, "–")` kcal in · `= default(this.calories_out_total, "–")` kcal out · protein `= default(this.protein_g, "–")` g · carbs `= default(this.carbs_g, "–")` g · fat `= default(this.fat_g, "–")` g · water `= default(this.water_ml, "–")` ml

## Notes
````
