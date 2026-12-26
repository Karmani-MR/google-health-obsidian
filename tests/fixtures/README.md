# API fixtures

`api/*.json` are invented response bodies shaped like Google Health API v4 (discovery revision 20261217). They are not recordings. All dates are in 2031 and ids start with `fake-`. File name: `<data-type>.<case>.json`. Unless noted, the day is 2031-01-15 in New York (UTC-5).

## Cases

- `normal`: an ordinary day; values are below.
- `zero`: explicit zeros (`"countSum": "0"`), the documented rollup form. For exercise, the session exists and its metrics are zero.
- `zero_omitted_sum`: the value object is present but its sum is missing. Our contract reads this as 0. Google documents omitted zeros for list records, not for rollups. For nutrition and hydration the quantity objects are present but empty (`"energy": {}`); ghsync reads those as absent.
- `absent`: rollup bucket without the value field, or an empty `dataPoints`. `*.empty` covers empty and omitted lists.
- `page1`, `page2`: follow `fake-page-token-2`. The last page has an empty or omitted token.
- Weight, body fat, sleep and the `daily-*` types have no `zero` file: zero is not a meaningful reading there.

## Values in `normal`

Rounded as ghsync writes them, except where a raw value is given.

- Steps 4321; distance 3.46 km; floors 7; active minutes 33 (22 + 11, light excluded); zone minutes 36
- Calories out 2222 total, 556 active; calories in 2000 (raw 1999.5); protein 99.9 g; carbs 222.2 g; fat 66 g; water 1234 ml (raw 1234.5; Python rounds halves to even)
- Exercise: `07:15 Fake Run`, 32 min active (36 min elapsed), 5.10 km, 320 kcal; then `18:00 Fake Yoga`, 25 min, 80 kcal
- Sleep 23:10 to 07:00, 440 min asleep (7.33 h): deep 70, REM 90, light 280, awake 30
- Weight 77777 g (the 21:30 reading, not 06:30); body fat 22.2 %
- Resting HR 55; HRV 44.4 ms; SpO2 96.6 %; respiratory rate 14.4; VO2 max 44.4 (estimated)

## Sleep edge cases

- `nap_and_main`: nap 14:00 to 14:45 (40 min asleep) plus the normal night. Newest first.
- `classic`: 00:30 to 07:30, 395 min asleep, no stages.
- `no_main_flag`: `mainSleep` and one `nap` flag omitted. The 01:00 session is the main one.
- `processing`: `processed: false`, no stages yet.
- `evening_nap_only`: 18:45 to 20:00, under 3 h, ends on 2031-01-16 in UTC. Pair with `daily-oxygen-saturation.next_utc_date`, which belongs to the following night.
- `travel_tokyo`: wakes 07:00 on 2031-01-15 at UTC+9, which is 17:00 on 2031-01-14 in New York.
- `dst_spring_forward`: 23:00 to 07:00 on 2031-03-09, 420 real minutes. `dst_fall_back`: 23:00 to 07:00 on 2031-11-02, 540 real minutes.

## Errors

`error.*.json` are bodies only; set the HTTP status from `error.code`. `400_account_not_linked` follows Google's documented fields. Google does not publish the JSON for `MISSING_OAUTH_SCOPE`, so both 403 files are guesses. In `400_invalid_filter` the `detailedReasons` code is documented and the outer `reason` is a guess.
