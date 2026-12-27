#!/usr/bin/env python3
"""Build or refresh the health spreadsheet from a Google Takeout export.

    python3 "__FOLDER__/System/update_health.py" ~/Downloads/takeout-*.zip

Writes the two data files next to this script, the only place health numbers live:
    daily.json      one row per day
    workouts.json   one row per workout
Read them in Obsidian: [[Health Data]] is the spreadsheet and [[Charts]] is the trends.

Running it again is safe. Days in the new export are refreshed, days that are not in it are
kept, and a value already saved is never replaced by a blank. Phone steps and distance keep the
larger value, because an export can miss some that the sync found.

Sleep score, readiness, cardio load and load ratio come only from here. Until a day is imported,
the notes show an estimate for it, marked with ≈. Estimates are never saved in these files.

Rules
- Days are dates in your own time zone. A night of sleep belongs to the day you woke up.
- Google stores each night twice, once per algorithm. The current one (v2) is used; the older
  one (v1) only fills in nights v2 missed.
- steps/distance_km use the Fitbit when it was worn 10+ hours, otherwise the larger of Fitbit
  and phone. They are never added together.
- Days the Fitbit wasn't worn have blank calories and activity. Google fills those days with a
  resting estimate, which is not a measurement.
- The day of the export is skipped because it is incomplete.
- Workouts over 5 hours are kept but noted as a timer left running, and their minutes don't count.
- Nothing is interpolated or carried forward.
"""
import csv, datetime as dt, io, json, os, re, sys, zipfile
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo("__TIMEZONE__")
HERE = Path(__file__).resolve().parent
DAILY, WORKOUTS = HERE / "daily.json", HERE / "workouts.json"
FULL_DAY_HOURS = 10
MAX_WORKOUT_MIN = 300  # longer than this means the timer was left running

COLS = """date weekday wear_hours
steps distance_km floors active_min light_active_min zone_min sedentary_hours calories_out active_calories cardio_load load_ratio workouts workout_min
sleep_hours nap_hours bedtime wake_time sleep_efficiency_pct deep_min rem_min light_min awake_min sleep_score
readiness resting_hr hrv_ms avg_hr min_hr max_hr respiratory_rate spo2_pct spo2_low_pct skin_temp_vs_usual_f
weight_lb vo2_max
steps_source steps_fitbit steps_phone distance_fitbit_km distance_phone_km""".split()
SCORES = "sleep_score readiness cardio_load load_ratio".split()  # only Takeout has these
WCOLS = "date start end type minutes avg_hr max_hr calories logged_by note id".split()


def utc(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def local_day(s, cache={}):
    """Local date of a UTC timestamp, cached by hour because there are millions of rows."""
    k = s[:13]
    if k not in cache:
        cache[k] = dt.datetime.fromisoformat(k + ":00:00+00:00").astimezone(LOCAL).date().isoformat()
    return cache[k]


def local(s, offset):
    m = re.fullmatch(r"([+-]?)(\d+):(\d+)", offset.strip())
    if not m:
        return utc(s).astimezone(LOCAL)
    sign = -1 if m[1] == "-" else 1
    return utc(s).astimezone(dt.timezone(sign * dt.timedelta(hours=int(m[2]), minutes=int(m[3]))))


def fmt(v, nd=0):
    if v is None or v == "" or v != v:
        return ""
    if isinstance(v, str):
        return v
    v = round(v, nd)
    return str(int(v)) if v == int(v) else str(v)


class Export:
    def __init__(self, paths):
        self.files = []
        for p in paths:
            z = zipfile.ZipFile(p)
            self.files += [(z, n) for n in z.namelist() if n.endswith(".csv")]

    def rows(self, stem):
        """Rows of every file called <stem>.csv or <stem>_YYYY-MM-DD.csv."""
        pat = re.compile(re.escape(stem) + r"(_\d{4}-\d\d-\d\d)?\.csv$")
        for z, n in self.files:
            if pat.fullmatch(n.rsplit("/", 1)[-1]):
                with z.open(n) as h:
                    yield from csv.DictReader(io.TextIOWrapper(h, "utf-8-sig", newline=""))


def number(s):
    try:
        v = float(s)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def read_export(x):
    day = defaultdict(dict)

    def per_minute(stem, col):
        """{timestamp: value}; a repeated minute keeps its larger value instead of adding up."""
        m = {}
        for r in x.rows(stem):
            v = number(r[col])
            if v is not None:
                m[r["timestamp"]] = max(v, m.get(r["timestamp"], v))
        return m

    def total(m):
        t = defaultdict(float)
        for k, v in m.items():
            t[local_day(k)] += v
        return t

    # Heart rate is first: it shows when the Fitbit was on the wrist.
    minute_hr = {}
    for r in x.rows("heart_rate"):
        v = number(r["beats per minute"])
        if v:
            a = minute_hr.setdefault(r["timestamp"][:16], [0, 0])
            a[0] += v
            a[1] += 1
    minute_hr = {k: a[0] / a[1] for k, a in minute_hr.items()}
    by_day = defaultdict(list)
    for k, v in minute_hr.items():
        by_day[local_day(k)].append(v)
    for d, v in by_day.items():
        day[d].update(wear_hours=fmt(len(v) / 60, 1), avg_hr=fmt(sum(v) / len(v)), min_hr=fmt(min(v)), max_hr=fmt(max(v)))

    for stem, col, name, scale, nd in [("steps", "steps", "steps", 1, 0), ("distance", "distance", "distance", 0.001, 2)]:
        t = defaultdict(float)
        for r in x.rows(stem):
            who = "phone" if "Phone" in r["data source"] else "fitbit" if "Fitbit" in r["data source"] else None
            if who and number(r[col]) is not None:
                t[local_day(r["timestamp"]), who] += number(r[col]) * scale
        for (d, who), v in t.items():
            day[d][f"{name}_{who}" + ("_km" if name == "distance" else "")] = fmt(v, nd)
    for d, v in total(per_minute("floors", "floors")).items():
        day[d]["floors"] = fmt(v)

    calories = per_minute("calories", "calories")
    worn = {
        "calories_out": total(calories),
        "active_calories": total(per_minute("active_energy_burned", "Kilocalories")),
        "light_active_min": total(per_minute("active_minutes", "light")),
        "zone_min": total(per_minute("active_zone_minutes", "total minutes")),
        "cardio_load": total(per_minute("cardio_load", "total")),
    }
    moderate, very = total(per_minute("active_minutes", "moderate")), total(per_minute("active_minutes", "very"))
    worn["active_min"] = {d: moderate[d] + very[d] for d in set(moderate) | set(very)}
    still = defaultdict(float)
    for a, b in sorted({(r["start time"], r["end time"]) for r in x.rows("sedentary_period")}):
        a, b = utc(a).astimezone(LOCAL), utc(b).astimezone(LOCAL)
        while a.date() < b.date():
            midnight = dt.datetime.combine(a.date() + dt.timedelta(1), dt.time(), LOCAL)
            still[a.date().isoformat()] += (midnight.astimezone(dt.timezone.utc) - a.astimezone(dt.timezone.utc)).total_seconds() / 3600
            a = midnight
        still[a.date().isoformat()] += (b.astimezone(dt.timezone.utc) - a.astimezone(dt.timezone.utc)).total_seconds() / 3600
    worn["sedentary_hours"] = still
    for d in set(by_day) | {d for d, r in day.items() if "steps_fitbit" in r}:
        for k, t in worn.items():
            if d in t:
                day[d][k] = fmt(t[d], 1 if k in ("cardio_load", "sedentary_hours") else 0)
            elif k in ("zone_min", "active_min"):
                day[d][k] = "0"

    for stem, col, name, nd in [
        ("daily_resting_heart_rate", "beats per minute", "resting_hr", 0),
        ("daily_heart_rate_variability", "average heart rate variability milliseconds", "hrv_ms", 1),
        ("daily_respiratory_rate", "breaths per minute", "respiratory_rate", 1),
        ("daily_oxygen_saturation", "average percentage", "spo2_pct", 1),
        ("daily_oxygen_saturation", "lower bound percentage", "spo2_low_pct", 1),
        ("daily_readiness", "score", "readiness", 0),
        ("cardio_acute_chronic_workload_ratio", "ratio", "load_ratio", 2),
    ]:
        for r in x.rows(stem):
            v = number(r[col])
            if v:
                day[r["timestamp"][:10]][name] = fmt(v, nd)
    for r in x.rows("daily_sleep_temperature_derivations"):
        a, b = number(r["nightly temperature celsius"]), number(r["baseline temperature celsius"])
        if a is not None and b is not None:
            day[r["timestamp"][:10]]["skin_temp_vs_usual_f"] = fmt((a - b) * 1.8, 1)
    for r in x.rows("weight"):
        day[local_day(r["timestamp"])]["weight_lb"] = fmt(number(r["weight grams"]) / 453.59237, 1)
    for r in x.rows("vo2_max"):
        day[local_day(r["timestamp"])]["vo2_max"] = fmt(number(r["vo2 max value"]), 1)

    read_sleep(x, day)
    workouts = read_workouts(x, minute_hr, calories)
    return day, workouts


def read_sleep(x, day):
    stages, scores = defaultdict(lambda: defaultdict(float)), {}
    for r in x.rows("UserSleepStages"):
        stages[r["sleep_id"]][r["sleep_stage_type"]] += (utc(r["sleep_stage_end"]) - utc(r["sleep_stage_start"])).total_seconds() / 60
    for r in x.rows("UserSleepScores"):
        scores[r["sleep_id"]] = number(r["overall_score"])
    sessions = []
    for r in {r["sleep_id"]: r for r in x.rows("UserSleeps")}.values():
        sessions.append(dict(id=r["sleep_id"], v2=r["algorithm_version"].endswith("v2"), a=utc(r["sleep_start"]), b=utc(r["sleep_end"]),
                             bed=local(r["sleep_start"], r["start_utc_offset"]), up=local(r["sleep_end"], r["end_utc_offset"]),
                             asleep=int(r["minutes_asleep"]), span=int(r["minutes_in_sleep_period"])))
    kept = []
    for s in sorted(sessions, key=lambda s: (not s["v2"], -s["asleep"])):
        if all(s["b"] <= k["a"] or s["a"] >= k["b"] for k in kept):
            kept.append(s)
    nights = defaultdict(list)
    for s in kept:
        nights[s["up"].date().isoformat()].append(s)
    for d, v in nights.items():
        main = max(v, key=lambda s: s["asleep"])
        naps = sum(s["asleep"] for s in v) - main["asleep"]
        st = stages[main["id"]]
        day[d].update(sleep_hours=fmt(main["asleep"] / 60, 2), nap_hours=fmt(naps / 60, 2) if naps else "",
                      bedtime=main["bed"].strftime("%H:%M"), wake_time=main["up"].strftime("%H:%M"),
                      sleep_efficiency_pct=fmt(100 * main["asleep"] / main["span"]) if main["span"] else "",
                      sleep_score=fmt(scores.get(main["id"])))
        if "DEEP" in st or "REM" in st:
            day[d].update({f"{k.lower()}_min": fmt(st[k]) for k in ("DEEP", "REM", "LIGHT", "AWAKE")})


def read_workouts(x, minute_hr, calories):
    names = {}
    for r in x.rows("WorkoutSummariesAndRounds"):
        if r["workout_name"] and r["interval_start"]:
            names[utc(r["interval_start"])] = r["workout_name"]
    out = {}
    for r in x.rows("UserExercises"):
        if r["deletion_reason"] not in ("", "UNSPECIFIED"):
            continue
        a, b = utc(r["exercise_start"]), utc(r["exercise_end"])
        kind = r["activity_name"]
        if kind == "Structured Workout":
            near = [(abs((t - a).total_seconds()), n) for t, n in names.items()]
            if near and min(near)[0] <= 120:
                kind = min(near)[1]
        t, hr, kcal = a.replace(second=0), [], 0
        while t <= b:
            k = t.strftime("%Y-%m-%dT%H:%M")
            if k in minute_hr:
                hr.append(minute_hr[k])
            kcal += calories.get(k + ":00Z", 0)
            t += dt.timedelta(minutes=1)
        la, lb = local(r["exercise_start"], r["utc_offset"]), local(r["exercise_end"], r["utc_offset"])
        by = {"TRACKER": "Fitbit", "MANUAL": "You"}.get(r["log_type"], "Auto-detected")
        if r["autodetected_confirmed"] == "true":
            by = "Auto-detected, confirmed"
        out[r["exercise_id"]] = dict(
            date=la.date().isoformat(), start=la.strftime("%H:%M"), end=lb.strftime("%H:%M"), type=kind,
            minutes=fmt((b - a).total_seconds() / 60), avg_hr=fmt(sum(hr) / len(hr)) if hr else "", max_hr=fmt(max(hr)) if hr else "",
            calories=fmt(number(r["tracker_total_calories"]) or number(r["manually_logged_total_calories"]) or (kcal if hr else None)),
            logged_by=by, note="Timer left running" if (b - a).total_seconds() / 60 > MAX_WORKOUT_MIN else "", id=r["exercise_id"])
    return out


def load(path, key):
    if not path.exists():
        return {}
    t = json.loads(path.read_text("utf-8"))
    rows = [{c: "" if v is None else str(v) for c, v in zip(t["columns"], r)} for r in t["rows"]]
    return {r[key]: r for r in rows}


def save(path, cols, rows):
    """One row per line, so git history shows exactly which days changed."""
    def cell(c, v):
        n = None if c == "id" else number(v)
        return None if v in ("", None) else v if n is None else int(n) if n == int(n) else n
    lines = [json.dumps([cell(c, r.get(c)) for c in cols]) for r in rows]
    tmp = path.with_suffix(".tmp")
    tmp.write_text('{"columns": ' + json.dumps(cols) + ',\n"rows": [\n' + ",\n".join(lines) + "\n]}\n", "utf-8")
    os.replace(tmp, path)


def finish(rows, workouts):
    """Fill the columns that depend on other columns, and add empty rows for missing days."""
    if not rows:
        return []
    a, b = dt.date.fromisoformat(min(rows)), dt.date.fromisoformat(max(rows))
    done = defaultdict(list)
    for w in workouts.values():
        if w["logged_by"] != "Auto-detected":
            done[w["date"]].append(0 if w["note"] else float(w["minutes"]))
    out = []
    while a <= b:
        d = a.isoformat()
        r = rows.get(d, {})
        r.update(date=d, weekday=a.strftime("%a"))
        wear, f, p = number(r.get("wear_hours")) or 0, number(r.get("steps_fitbit")), number(r.get("steps_phone"))
        use = "fitbit" if f is not None and (wear >= FULL_DAY_HOURS or p is None or f >= p) else "phone" if p is not None else ""
        r["steps_source"] = {"fitbit": "Fitbit", "phone": "Phone", "": ""}[use]
        r["steps"] = r.get(f"steps_{use}", "") if use else ""
        r["distance_km"] = r.get(f"distance_{use}_km", "") if use else ""
        r["workouts"] = str(len(done[d])) if done[d] else ""
        r["workout_min"] = fmt(sum(done[d])) if sum(done[d]) else ""
        out.append(r)
        a += dt.timedelta(1)
    return out


def main(paths):
    if not paths:
        sys.exit(__doc__)
    fresh, fresh_w = read_export(Export(paths))
    if not fresh:
        sys.exit("No Google Health data found in those files.")
    fresh.pop(max(fresh), None)  # the export day is incomplete
    last = max(fresh)
    rows, workouts = load(DAILY, "date"), load(WORKOUTS, "id")
    before = len(rows)
    for d, r in fresh.items():
        for c in ("steps_phone", "distance_phone_km"):
            if (number(rows.get(d, {}).get(c)) or 0) > (number(r.get(c)) or 0):
                r.pop(c, None)
        rows.setdefault(d, {}).update({k: v for k, v in r.items() if v != ""})
    workouts.update({k: w for k, w in fresh_w.items() if w["date"] <= last})
    table = finish(rows, workouts)
    save(DAILY, COLS, table)
    save(WORKOUTS, WCOLS, sorted(workouts.values(), key=lambda w: (w["date"], w["start"])))
    print(f"{DAILY.name}: {len(table)} days, {table[0]['date']} to {table[-1]['date']} ({before} before)")
    print(f"{WORKOUTS.name}: {len(workouts)} workouts")
    scored = [r["date"] for r in table if any(r.get(c) for c in SCORES)]
    print(f"Imported. Real scores through {scored[-1]}." if scored else "Imported. The export has no scores yet.")


if __name__ == "__main__":
    main([Path(p).expanduser() for p in sys.argv[1:]])
