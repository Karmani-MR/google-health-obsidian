---
type: dashboard
summary: "Health data home: the last week at a glance, the spreadsheet, the charts and medical records."
cssclasses: [health-view]
tags: [health, dashboard]
---

# Health

[[Health Data]] is the spreadsheet of every day. [[Charts]] shows the trends.

## Last 7 days

```dataviewjs
await dv.view("__FOLDER__/System/health-view", { mode: "summary" })
```

## Medical records

```dataview
TABLE WITHOUT ID file.link AS Record, date AS Date
FROM "__FOLDER__/Medical Records"
WHERE date
SORT date DESC
```

Add a note named `YYYY-MM-DD - what happened` with a `date` property to `Medical Records/`, and it is marked on the charts.

## Rules for people and AI assistants

- Health numbers live only in `System/daily.json` and `System/workouts.json`, written by ghsync and `update_health.py`.
- A blank means nothing was recorded. Never fill in or carry forward a value in these files.
- Sleep score, readiness, cardio load and load ratio are not in Google's API. Values marked ≈ are estimates, shown on screen only. Never save them or quote them as Fitbit scores.
- To replace the estimates with real scores, export Google Health from [Google Takeout](https://takeout.google.com), then click **Import Takeout** and choose every zip. Or run `python3 "__FOLDER__/System/update_health.py" ~/Downloads/takeout-*.zip` from the vault folder.
