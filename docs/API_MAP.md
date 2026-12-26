# Google Health API v4 map

Checked on 2026-12-26 against Google's documentation and the live discovery schema, revision 20261217. Behaviour below is what Google documents. What a live account showed on the same day is in [Seen on a live account](#seen-on-a-live-account).

- [DOC] = stated in Google's docs or schema.
- [INF] = our inference. Confirm in the pilot.

`tests/test_api_contract.py` checks the endpoints, field paths and fixtures here against `tests/schema/v4-subset.json`.

## Endpoints

Base URL: `https://health.googleapis.com/`

| Use | Method and path | Reference |
|---|---|---|
| Check the account is linked | `GET v4/users/me/identity` | [getIdentity](https://developers.google.com/health/reference/rest/v4/users/getIdentity) |
| Sessions, samples and daily values | `GET v4/users/me/dataTypes/{type}/dataPoints:reconcile` | [reconcile](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints/reconcile) |
| Daily totals | `POST v4/users/me/dataTypes/{type}/dataPoints:dailyRollUp` | [dailyRollUp](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints/dailyRollUp) |

`dailyRollUp` only reads, but uses POST because its query is in the body. The read-only guard must allow this path by name.

Data types are kebab-case in paths (`body-fat`), snake_case in filters (`body_fat`) and camelCase in JSON (`bodyFat`).

## Scopes

All start with `https://www.googleapis.com/auth/googlehealth`. The short names are used in the tables below. Source: [Scopes](https://developers.google.com/health/scopes).

| Short name | Scope suffix |
|---|---|
| activity | `.activity_and_fitness.readonly` |
| nutrition | `.nutrition.readonly` |
| sleep | `.sleep.readonly` |
| health | `.health_metrics_and_measurements.readonly` |

`getIdentity` accepts any one of them [DOC].

## Daily totals: dailyRollUp

Paths are inside `rollupDataPoints[]`. "Max days" is both the longest range and the largest page. "True zero" says whether Google lists the type as supporting [true zeros](https://developers.google.com/health/data-presence-and-true-zeros). Every type's operations and scope are on [Data types](https://developers.google.com/health/data-types).

| Type | Record | Value path | Unit | Scope | Max days | True zero | Doc |
|---|---|---|---|---|---|---|---|
| `steps` | Interval | `steps.countSum` | int64 string, count | activity | 90 | yes | [page](https://developers.google.com/health/data-types/steps) |
| `distance` | Interval | `distance.millimetersSum` | int64 string, mm; km = mm / 1,000,000 | activity | 90 | yes | [page](https://developers.google.com/health/data-types) |
| `floors` | Interval | `floors.countSum` | int64 string, count | activity | 90 | yes | [page](https://developers.google.com/health/data-types) |
| `active-minutes` | Interval | `activeMinutes.activeMinutesRollupByActivityLevel[].activeMinutesSum`, by `activityLevel` `LIGHT`, `MODERATE`, `VIGOROUS` | int64 string, min | activity | 14 | not listed | [page](https://developers.google.com/health/data-types) |
| `active-zone-minutes` | Interval | `activeZoneMinutes.sumInFatBurnHeartZone` + `.sumInCardioHeartZone` + `.sumInPeakHeartZone` | int64 strings, min; cardio and peak already count double | activity | 90 | not listed | [page](https://developers.google.com/health/data-types) |
| `total-calories` | Interval | `totalCalories.kcalSum` | number, kcal | activity | 14 | yes | [page](https://developers.google.com/health/data-types/calories) |
| `active-energy-burned` | Interval | `activeEnergyBurned.kcalSum` | number, kcal | activity | 90 | not listed | [page](https://developers.google.com/health/data-types/calories) |
| `nutrition-log` | Session | `nutritionLog.energy.kcalSum`, `.totalCarbohydrate.gramsSum`, `.totalFat.gramsSum`, `.nutrients[]` with `nutrient == PROTEIN` then `.quantity.gramsSum` | numbers, kcal and g | nutrition | 90 | not listed | [page](https://developers.google.com/health/data-types/nutrition) |
| `hydration-log` | Session | `hydrationLog.amountConsumed.millilitersSum` | number, ml | nutrition | 90 | not listed | [page](https://developers.google.com/health/data-types) |

Request body:

```json
{
  "range": {
    "start": {"date": {"year": 2031, "month": 1, "day": 15}, "time": {}},
    "end": {"date": {"year": 2031, "month": 1, "day": 16}, "time": {}}
  },
  "windowSizeDays": 1,
  "dataSourceFamily": "users/me/dataSourceFamilies/google-sources"
}
```

- The end is exclusive, and month and day must not have leading zeros [DOC, [troubleshooting](https://developers.google.com/health/troubleshooting)].
- Results come newest first [DOC, [aggregate data](https://developers.google.com/health/aggregate-data)]. Match on `civilStartTime.date`, never on position.
- `activeZoneMinutes` counting double for cardio and peak comes from the schema's record description. That the rollup sums keep it is [INF], so do not multiply again.

## Sessions, samples and daily values: reconcile

Paths are inside `dataPoints[]`.

| Type | Record | Filter field | Value path | Unit | Scope | Page default / max | Doc |
|---|---|---|---|---|---|---|---|
| `exercise` | Session | `exercise.interval.civil_start_time` | `exercise.displayName`, `.exerciseType`, `.activeDuration`, `.metricsSummary.distanceMillimeters`, `.metricsSummary.caloriesKcal` | duration string such as `"1800s"`; number, mm; number, kcal | activity | 25 / 25 | [page](https://developers.google.com/health/data-types/workouts) |
| `sleep` | Session | `sleep.interval.civil_end_time` or `.end_time` | `sleep.summary.minutesAsleep`, `.summary.stagesSummary[].minutes` by `type`, `.interval`, `.metadata`, `.type` | int64 strings, min; RFC 3339 times plus an offset such as `"-18000s"` | sleep | 25 / 25 | [page](https://developers.google.com/health/data-types/sleep) |
| `weight` | Sample | `weight.sample_time.civil_time` | `weight.weightGrams` | number, g; kg = g / 1000; lb = g / 453.59237 | health | 1440 / 10000 | [page](https://developers.google.com/health/data-types) |
| `body-fat` | Sample | `body_fat.sample_time.civil_time` | `bodyFat.percentage` | number, % | health | 1440 / 10000 | [page](https://developers.google.com/health/data-types) |
| `daily-resting-heart-rate` | Daily | `daily_resting_heart_rate.date` | `dailyRestingHeartRate.beatsPerMinute` | int64 string, bpm | health | 1440 / 10000 | [page](https://developers.google.com/health/data-types/vitals) |
| `daily-heart-rate-variability` | Daily | `daily_heart_rate_variability.date` | `dailyHeartRateVariability.averageHeartRateVariabilityMilliseconds` (optional) | number, ms | health | 1440 / 10000 | [page](https://developers.google.com/health/data-types/vitals) |
| `daily-oxygen-saturation` | Daily | `daily_oxygen_saturation.date` | `dailyOxygenSaturation.averagePercentage` | number, % | health | 1440 / 10000 | [page](https://developers.google.com/health/data-types/sleep) |
| `daily-respiratory-rate` | Daily | `daily_respiratory_rate.date` | `dailyRespiratoryRate.breathsPerMinute` | number, breaths/min | health | 1440 / 10000 | [page](https://developers.google.com/health/data-types/vitals) |
| `daily-vo2-max` | Daily | `daily_vo2_max.date` | `dailyVo2Max.vo2Max`, `.estimated` | number, ml/kg/min [INF]; boolean | activity | 1440 / 10000 | [page](https://developers.google.com/health/data-types) |

- Reconcile has no documented maximum date range; page size is the only documented limit.
- None of these types is on the true-zero list. No session or reading means absent.

### Reconcile or list

`list` returns raw records, so two devices can report the same activity twice. `reconcile` removes overlaps and returns the winning record with its original times; it does not merge them [DOC, [endpoints](https://developers.google.com/health/endpoints)]. `list` also rejects a source family for sleep [DOC, [filters](https://developers.google.com/health/filters)]. ghsync uses only `reconcile`.

### Filters

Source: [Filters](https://developers.google.com/health/filters).

- Operators are `>=` and `<`, joined by `AND`. Do not use `OR`, `>`, `<=` or `=`.
- Civil values look like `"2031-01-15"` or `"2031-01-15T06:30:00"`. Physical values are RFC 3339. Do not mix the two in one filter.
- Sleep can be filtered only by end time. Exercise can be filtered only by civil start time.
- A bad filter returns 400, with the reason in `error.details[].metadata.detailedReasons`.

### Pagination

Send `nextPageToken` back as `pageToken`, with the other parameters unchanged [INF for "unchanged"]. Stop when the token is missing or empty. `dailyRollUp` has had pagination since 2 December 2026 ([release notes](https://developers.google.com/health/release-notes)).

## Absent or zero

| Response | Meaning | Basis |
|---|---|---|
| Rollup bucket without the value field | No data: device not worn and nothing logged | [DOC] [aggregate data](https://developers.google.com/health/aggregate-data) |
| Rollup value is `"0"` | Real zero: worn, no activity | [DOC] same page; the type list is on [true zeros](https://developers.google.com/health/data-presence-and-true-zeros) |
| Rollup value field present, sum missing | Read as 0 | [INF] documented for `list` records, not rollups |
| Empty list, or list field missing | No data | [DOC] for a source family with no match; [INF] otherwise |
| HTTP error | Unknown. Never treat as absent | Project rule |

`total-calories` differs: Google fills gaps with basal metabolic rate, using default body data if none is recorded, and cuts today's total at the current time [DOC, [calories](https://developers.google.com/health/data-types/calories)]. A day without the device may therefore still show calories [INF].

## Data source families

Send the full name, `users/me/dataSourceFamilies/<name>`. A short name returns 400 [DOC, [filters](https://developers.google.com/health/filters)].

| Data | `google-sources` (our default) | `all-sources` (Google's default) |
|---|---|---|
| Fitbit and Pixel Watch devices | Included [DOC] | Included [DOC] |
| Manual entries in Google's own apps | Included [DOC] | Included [DOC] |
| Android Health Connect | Docs conflict, see below | Included [DOC] |
| Apple Health (HealthKit) | Excluded [DOC, [local datastores](https://developers.google.com/health/data-management/sync/local-datastores)] | Included [DOC] |
| Third-party apps writing to the API, such as food apps | Excluded [INF, from "first-party"] | Included [DOC] |

With our default, food or weight that reaches Google Health from Apple Health or another app is probably missing, and looks the same as no data. The pilot compares both settings on one day.

There are two other families: `google-wearables` (devices only) and `self-sources` (only what this client wrote).

## Dates, travel and clock changes

- `dailyRollUp` groups by the UTC offset saved with each point, so a day can be 23 or 25 hours long, or longer or shorter when travelling [DOC, [data types](https://developers.google.com/health/data-types)].
- HRV and respiratory rate are dated by the local wake date, from the sleep's `endTime` and `endUtcOffset` [DOC, [sleep](https://developers.google.com/health/data-types/sleep)].
- ghsync dates sleep, exercise, weight and body fat in the configured time zone. At home this matches Google. When travelling, a sleep can land in a different note from its own HRV. Example: waking at 07:00 on 15 January in Tokyo is 17:00 on 14 January if the time zone is set to New York.

### SpO2 date

`daily-oxygen-saturation` is dated by the UTC date of the sleep's `endTime`, not the local wake date. It uses the longest eligible sleep, and sleeps under 3 hours produce no daily sleep metrics [DOC, [sleep](https://developers.google.com/health/data-types/sleep)].

- A normal New York morning has the same UTC date, so nothing changes.
- A long sleep ending after 19:00 EST (20:00 EDT) belongs to the next UTC date.
- With no eligible sleep, matching the same date is our fallback [INF].

## Sleep and exercise details

- When there is both a night and a nap, HRV and respiratory rate use the sleep with `metadata.mainSleep`; SpO2 uses the longest one [DOC].
- If no session has `mainSleep`, we take the longest non-nap, then the longest [INF].
- `metadata.processed == false` means stages are still being computed. Leave stage fields empty and check again later.
- `CLASSIC` sleep has `ASLEEP`, `RESTLESS` and `AWAKE`, but no deep, light or REM.
- Use `activeDuration` for workout length; it excludes pauses [DOC, [workouts](https://developers.google.com/health/data-types/workouts)].
- For Fitbit and Pixel Watch, daily HRV needs a sleep of 3 hours or more. HRV from Health Connect or Apple Health is a simple average of the day's readings [DOC, [vitals](https://developers.google.com/health/data-types/vitals)].

## Errors and limits

| Response | Action | Basis |
|---|---|---|
| 400 `FAILED_PRECONDITION`, reason `ACCOUNT_NOT_LINKED` | Stop. The user must sign in to the Google Health app or open `metadata.redirect_uri` | [DOC] [troubleshooting](https://developers.google.com/health/troubleshooting) |
| 400, other | Stop. The request is wrong | [DOC] |
| 401 | Refresh the token once, then ask for sign-in | [DOC] for the cause; one retry is our rule |
| 403 with `MISSING_OAUTH_SCOPE` | Ask for the missing permission | [DOC] [filters](https://developers.google.com/health/filters); the exact JSON is not published |
| 403, other | Stop. One documented cause is a legacy Fitbit account | [DOC] [troubleshooting](https://developers.google.com/health/troubleshooting) |
| 429, 503, 504 | Retry with exponential backoff and jitter | [DOC] [rate limits](https://developers.google.com/health/rate-limits) |
| 500, 502 | Retry the same way | [INF] |

Limits: 300 requests a minute per user, 120,000 a minute and 86.4 million a day per project. Unverified apps get 2.5 a second per user [DOC, [rate limits](https://developers.google.com/health/rate-limits)]. `Retry-After` is not documented.

While the Google Cloud project's publishing status is "Testing", refresh tokens expire after 7 days [DOC, [setup](https://developers.google.com/health/setup)]. Unattended sync then needs a new sign-in every week.

## History and shutdown dates

- Reads can go back through the whole recorded history, with no API limit [DOC, [data management](https://developers.google.com/health/data-management)]. Long ranges must be split into 14-day or 90-day requests.
- The old Fitbit Web API lost support on 30 September 2026 and was turned off on 2 November 2026. It now returns 410 [DOC, [about](https://developers.google.com/health/about)].

## Seen on a live account

One account, 26 December 2026, a Fitbit with an iPhone:

- Phone steps, distance and floors appeared only under `all-sources`.
- A skin temperature baseline can arrive as `"NaN"`. ghsync treats it as missing.
- Steps from the wearable can be `0` on a day the phone counted thousands.
- Heart rate, HRV and wear time matched the same account's Google Takeout export on every day compared.

The API has no sleep score, readiness, cardio load or load ratio.

## Contradictions and open questions

Google's pages disagree here:

1. `nutrition.readonly` is on the Scopes, Filters and method pages but missing from the discovery document (revision 20261217), including its method scope lists. We follow the pages. A test records the gap and fails when Google fixes it.
2. Health Connect under `google-sources`: [filters](https://developers.google.com/health/filters), [endpoints](https://developers.google.com/health/endpoints), [aggregate data](https://developers.google.com/health/aggregate-data) and the method pages say included; [local datastores](https://developers.google.com/health/data-management/sync/local-datastores) says excluded.
3. `OR` in sleep filters: the [list reference](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints/list) and discovery document allow it; the filters and sleep pages say it returns 400. We never use it.
4. SpO2 date: the sleep page says UTC date of `endTime`; the schema says the user's timezone. We follow the sleep page, which was updated on 16 December 2026.
5. Daily HRV: the schema calls it an average; the vitals page says median for Fitbit and Pixel Watch.
6. Workout `caloriesKcal`: "total active calories" in the workouts guide, "total calories burned" in the schema.
7. Reconcile example on the endpoints page uses `name` and `metadata.main`; the schema uses `dataPointName` and `metadata.mainSleep`. We follow the schema.
8. Rollup `civilEndTime` appears as 23:59:59 in some examples and as 00:00 the next day in others. We ignore it.
9. Google's sleep example has 57 minutes awake in the summary but 56 in the stage list. We do not require them to match.
10. Discovery lists pregnancy and sexual health scopes that the Scopes page does not. We do not request them.

Only a live read can answer these:

- Does `google-sources` leave out your food, weight or Health Connect data?
- Does any rollup return a value object without its sum?
- What does the JSON for `MISSING_OAUTH_SCOPE` look like?
- Does `active-minutes` MODERATE + VIGOROUS match the app? The [migration guide](https://developers.google.com/health/migration/api-specifications) defines active minutes as `MODERATELY_ACTIVE` + `VERY_ACTIVE`, credited only in streaks of 10 minutes or more. Applying that to this type is our inference.
- Does an unworn day return `total-calories`?
