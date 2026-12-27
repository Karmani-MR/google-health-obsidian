# Google Health for Obsidian

Your Fitbit data in Obsidian, updated by itself: one spreadsheet of every day, up to 15 charts, and an MCP server so an AI assistant can read it. The tool is called `ghsync`.

![Charts of resting heart rate, HRV and sleep in Obsidian](docs/charts.png)

The picture uses invented data.

- **Read-only.** It can't change anything in your Google account.
- **Yours only.** You make your own free Google key. Your data goes from Google to your vault, with no server in between.
- **Honest.** A blank means nothing was recorded. The only estimates are four scores Google keeps out of its API. They are marked with ≈ and never saved.

**Status:** new. Since December 2026 it has been running on one Mac, with one Fitbit. Nobody has reported on other setups yet. This is not a medical device, and it is not affiliated with Google, Fitbit or Obsidian.

## Set it up

You need a Mac, [uv](https://docs.astral.sh/uv/getting-started/installation/), and a Fitbit or Pixel Watch linked to a personal Google Account in the Google Health app. Work and school accounts don't work with Google Health.

### 1. Install

Keep the folder outside Documents, because macOS restricts background access there.

```sh
git clone https://github.com/Karmani-MR/google-health-obsidian ~/Developer/google-health-obsidian
cd ~/Developer/google-health-obsidian
uv sync --frozen --no-dev
```

### 2. Add it to your vault

Use your own vault's path:

```sh
.venv/bin/ghsync init "$HOME/Documents/My Vault"
```

This adds a `Health` folder with three notes, the charts and an empty spreadsheet, and saves your settings. It never overwrites a file. For another folder name or time zone, add `--folder "Areas/Health"` or `--timezone Europe/London`.

Then in Obsidian, install and enable two community plugins:

1. **Dataview**. In its settings, turn on **Enable JavaScript queries**.
2. **Charts**, by phibr0.

### 3. Get your Google key

Follow [docs/GOOGLE_CLOUD_SETUP.md](docs/GOOGLE_CLOUD_SETUP.md). It takes about 10 minutes, once.

### 4. Sign in

```sh
.venv/bin/ghsync auth set-client
.venv/bin/ghsync auth login
```

The first command saves your key in the macOS Keychain. The second opens Google's sign-in page. Never paste the key into a chat.

### 5. Fill in your history

Check one day against the Google Health app first, then choose how far back to go:

```sh
DAY=$(date -v-1d +%F)
.venv/bin/ghsync day $DAY
.venv/bin/ghsync backfill 2026-01-01 $DAY
```

Open the `Health` note in Obsidian.

### 6. Keep it up to date

[scheduler/README.md](scheduler/README.md) turns on two automatic runs a day, at 3:30 AM and 12:30 PM. Nothing is scheduled until you do this. The first run may make macOS ask whether Python can use your Documents folder; choose Allow.

## What you get

| Note | What it shows |
|---|---|
| `Health.md` | The last 7 days compared with the month before |
| `Health Data.md` | The spreadsheet, by day, week or month, plus every workout. Click a column to graph it |
| `Charts.md` | Heart rate, HRV, sleep stages, bedtimes, steps, temperature and more, over 30 days to everything |

A note in `Medical Records/` with a `date` property is marked on the charts, so you can see what changed around it.

The numbers live in `System/daily.json` and `System/workouts.json`. Distances are in kilometres, weight in pounds and skin temperature in °F.

### Scores Google keeps out of its API

Sleep score, readiness, cardio load and load ratio can't be synced. They come from a [Google Takeout](https://takeout.google.com) export of Google Health, and are estimated in between:

1. Set up an export in Takeout, once or on a schedule, and download its zip files.
2. In the `Health` note, click **Import Takeout** and choose every zip from that export. It needs Python 3.9 or newer on your Mac.
3. The real scores fill in and their estimates disappear. Days after the export are estimated until the next one.

You can import as often as you like. Days that aren't in the export are kept. The same import from Terminal, in your vault folder:

```sh
python3 "Health/System/update_health.py" ~/Downloads/takeout-*.zip
```

#### How far off the estimates are

**These are not Google's formulas.** Google doesn't publish all of its settings. The estimates come from a small model that learns from your own past scores, on your computer. They start once you have imported more than 40 scored days, and each note shows the average miss for your own data.

On one person's data (June to December 2026), predicting days the model had not seen and relearning every 30 days:

| Score | Days tested | Average miss | Typical miss | Worst miss | Always guessing the average |
|---|---|---|---|---|---|
| Sleep score | 113 | 3.6 points | 3 | 15 | 6.1 |
| Readiness | 101 | 4.5 points | 3 | 31 | 15.1 |
| Cardio load | 123 | 14% of an average day | 9% | 71% | 70% |
| Load ratio | 107 | 0.08 | 0.05 | 0.46 | 0.18 |

Use them for the trend, not for any single day. Very bad nights tend to be scored too high. Expect different numbers for another person.

A day stays blank when something the estimate needs is missing, or when an export covers it and Google gave no score. Estimates exist only on screen: they are never written to `daily.json` or sent anywhere. The code is in [estimate.js](src/ghsync/vault_template/System/health-view/estimate.js).

## How the numbers are chosen

- **Sleep belongs to the day you woke up.** Sleep from 11 pm Monday to 7 am Tuesday is on Tuesday.
- **Steps** come from the Fitbit when it was worn for 10 hours or more, otherwise from whichever counted more, Fitbit or phone. They are never added together.
- **Calories and activity** are blank on days the Fitbit wasn't worn, because Google fills those days with an estimate.
- **Today** gets last night's sleep only. Its activity is added tomorrow, when the day is complete.
- **An import keeps the larger phone step count**, because an export can miss steps that the sync found.
- **A saved value is never replaced by a blank.** Each run checks the last 7 days again, because Fitbit data often arrives late.

## Connect an AI assistant (MCP)

Add this to your assistant's MCP settings, with your own path. There are no secrets in it, because the server reads them from the Keychain.

```json
{
  "mcpServers": {
    "google-health": {
      "command": "/Users/YOU/Developer/google-health-obsidian/.venv/bin/ghsync-mcp"
    }
  }
}
```

| Tool | Purpose |
|---|---|
| `get_health_day(date)` | One day of data |
| `get_health_range(start, end)` | Several days |
| `sync_health_to_obsidian(start, end, dry_run)` | Update the vault. `dry_run` defaults to **true** |
| `health_sync_status()` | Setup, queue and last run |
| `backfill_health(start, end)` | Write history, up to 92 days per call. This one writes unless `dry_run=true` is added |

An assistant that reads your health data sends it to its provider. ghsync itself sends it nowhere except your vault.

## Commands

| Command | What it does | Writes to the vault? |
|---|---|---|
| `ghsync init VAULT` | Adds the notes, charts and settings | Yes, new files only |
| `ghsync day DATE`, `ghsync range START END` | Shows data, `--json` for machines | No |
| `ghsync sync START END [--dry-run]` | Fetches and writes these dates | Yes, unless `--dry-run` |
| `ghsync backfill START END [--force] [--dry-run]` | Same for history; resumes, skips finished dates | Yes, unless `--dry-run` |
| `ghsync nightly` | Yesterday, the last 7 days, anything queued or missed | Yes |
| `ghsync status` | Setup, queue and last run, offline | No |
| `ghsync doctor --online` | Full check, including Google sign-in | No |
| `ghsync auth set-client`, `login`, `status`, `revoke` | Manage the sign-in | No |

Exit codes: 0 ok, 1 partial or failed, 2 usage or settings, 3 sign in again.

## Settings

In `~/Library/Application Support/ghsync/config.toml`, or as environment variables such as `GHSYNC_VAULT_PATH`. Secrets don't belong there.

| Setting | Written by `init` | If missing | Meaning |
|---|---|---|---|
| `vault_path` | your vault | none | Your vault folder |
| `output` | `spreadsheet` | `notes` | `notes` writes [one note per day](docs/NOTE_FORMAT.md) instead, without the charts |
| `sheet_dir` | `Health/System` | `Health/System` | Where the spreadsheet files are |
| `timezone` | your Mac's | `America/New_York` | Which date a reading belongs to |
| `recheck_days` | | 7 | How many recent days to check again (1 to 14) |
| `source_family` | | `google-sources` | `all-sources` also includes other apps. Phone steps are in the spreadsheet either way |
| `daily_dir` | | `16 Health/Daily` | Folder for daily notes, with `output = "notes"` |

State, logs and run reports are in the same folder. They hold dates, statuses and error codes, never health values.

## Permissions

Four read-only scopes, all starting with `https://www.googleapis.com/auth/googlehealth`:

- `.activity_and_fitness.readonly`
- `.health_metrics_and_measurements.readonly`
- `.nutrition.readonly`
- `.sleep.readonly`

A sign-in that grants anything more is refused. As a second barrier, every request must match a short allowlist of read calls before it can leave your Mac. The findings and remaining risks are in [docs/SECURITY_REVIEW.md](docs/SECURITY_REVIEW.md).

## Google Health API map

Checked on 26 December 2026 against Google's docs and live API schema (revision 20261217). Response fields, limits and Google's own contradictions are in [docs/API_MAP.md](docs/API_MAP.md).

| Data | Google data type | Call | Documentation |
|---|---|---|---|
| steps | `steps` | dailyRollUp | [Steps](https://developers.google.com/health/data-types/steps) |
| distance, floors, active minutes, active zone minutes | `distance`, `floors`, `active-minutes`, `active-zone-minutes` | dailyRollUp | [Data types](https://developers.google.com/health/data-types) |
| calories out | `total-calories`, `active-energy-burned` | dailyRollUp | [Calories](https://developers.google.com/health/data-types/calories) |
| calories in, protein, carbs, fat | `nutrition-log` | dailyRollUp | [Nutrition](https://developers.google.com/health/data-types/nutrition) |
| water | `hydration-log` | dailyRollUp | [Data types](https://developers.google.com/health/data-types) |
| exercise sessions | `exercise` | reconcile | [Workouts](https://developers.google.com/health/data-types/workouts) |
| sleep | `sleep` | reconcile | [Sleep](https://developers.google.com/health/data-types/sleep) |
| weight, body fat | `weight`, `body-fat` | reconcile | [Data types](https://developers.google.com/health/data-types) |
| resting heart rate, HRV, breathing rate | `daily-resting-heart-rate`, `daily-heart-rate-variability`, `daily-respiratory-rate` | reconcile | [Vitals](https://developers.google.com/health/data-types/vitals) |
| SpO2 | `daily-oxygen-saturation` | reconcile | [Sleep](https://developers.google.com/health/data-types/sleep) |
| VO2 max | `daily-vo2-max` | reconcile | [Data types](https://developers.google.com/health/data-types) |

Also relied on: [dailyRollUp](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints/dailyRollUp), [reconcile](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints/reconcile), [getIdentity](https://developers.google.com/health/reference/rest/v4/users/getIdentity), [filters](https://developers.google.com/health/filters), [aggregation](https://developers.google.com/health/aggregate-data), [rate limits](https://developers.google.com/health/rate-limits), [scopes](https://developers.google.com/health/scopes), [setup](https://developers.google.com/health/setup), [errors](https://developers.google.com/health/troubleshooting) and [OAuth for web apps](https://developers.google.com/identity/protocols/oauth2/web-server).

## Known limitations

- **Travel:** steps and heart data follow your device's clock, while sleep, workouts and weight use your `timezone` setting. On a trip, they can fall on neighbouring dates.
- **Active minutes** counts moderate plus vigorous minutes. It may not match the app exactly.
- **Mac only, in practice.** The tests also run on Linux, but the schedule and the setup steps are written for macOS.
- **Google can change its rules** for personal projects or for the API.

## Update

```sh
cd ~/Developer/google-health-obsidian && git pull && uv sync --frozen --no-dev
```

`init` never overwrites your notes. To get new charts or a new import script, move the `health-view` folder and `update_health.py` out of your vault's `System` folder, then run `ghsync init VAULT` again with the same vault and `--folder`. Your data files stay as they are.

## Tests

```sh
uv sync --frozen && uv run --frozen pytest
```

All tests run offline with invented data dated 2031. The tests of the estimates need [Node](https://nodejs.org) and are skipped without it.

## License

[MIT](LICENSE). Copy it, change it, share it.
