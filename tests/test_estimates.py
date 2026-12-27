"""Estimated scores and the Takeout import that replaces them. Invented data; the JavaScript runs in Node."""
from __future__ import annotations

import csv
import io
import json
import math
import random
import shutil
import subprocess
import sys
import zipfile
from datetime import date, timedelta
from importlib.resources import files

import pytest

from ghsync.setup_vault import init_vault
from ghsync.sheet import DAILY_COLUMNS, dump

SCORES = ("sleep_score", "readiness", "cardio_load", "load_ratio")
START, DAYS = date(2031, 1, 1), 120
SCRIPT = files("ghsync") / "vault_template/System/health-view/estimate.js"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def history(scored: int, days: int = DAYS) -> list[dict]:
    """Days whose scores follow a made-up rule, with real scores on the first `scored` of them."""
    rng, rows = random.Random(7), []
    for i in range(days):
        hours, hrv, rhr, zone = rng.uniform(5, 9), rng.uniform(40, 100), rng.uniform(52, 66), rng.randint(0, 90)
        r = {"date": str(START + timedelta(i)), "sleep_hours": round(hours, 2), "deep_min": round(hours * 9),
             "rem_min": round(hours * 13), "light_min": round(hours * 38), "awake_min": rng.randint(10, 60),
             "sleep_efficiency_pct": rng.randint(85, 98), "hrv_ms": round(hrv, 1), "resting_hr": round(rhr),
             "zone_min": zone, "active_min": zone // 2, "light_active_min": 180, "active_calories": 300 + 8 * zone,
             "avg_hr": 70 + zone // 10, "max_hr": 110 + zone // 2, "wear_hours": 23, "steps_fitbit": 4000 + 60 * zone}
        if i < scored:
            r |= {"sleep_score": round(20 + 8 * hours), "readiness": round(hrv * 0.9), "cardio_load": 2.0 * zone + 5,
                  "load_ratio": 1.0}
        rows.append(r)
    return rows


def estimate(rows: list[dict]) -> dict:
    code = f"{SCRIPT.read_text('utf-8')}\nconst rows = JSON.parse(require('fs').readFileSync(0, 'utf8'));" \
           "console.log(JSON.stringify(estimate(rows)));"
    return json.loads(subprocess.run(["node", "-e", code], input=json.dumps(rows), capture_output=True, text=True,
                                     check=True, timeout=60).stdout)


@needs_node
def test_only_days_after_the_last_real_score_are_estimated():
    rows = history(scored=100)
    rows[50]["readiness"] = None                    # Google left this one blank: it stays blank
    out = estimate(rows)
    assert out["through"] == rows[99]["date"]
    assert sorted(out["days"]) == [r["date"] for r in rows[100:]]
    assert all(set(d) == set(SCORES) for d in out["days"].values())
    assert estimate(rows) == out                    # the same data always gives the same estimate


@needs_node
def test_estimates_follow_the_scores_and_report_their_error():
    rows = history(scored=100)
    out = estimate(rows)
    miss = [abs(out["days"][r["date"]]["readiness"] - r["hrv_ms"] * 0.9) for r in rows[100:]]
    assert sum(miss) / len(miss) < 6                # guessing the average would miss by about 13
    assert out["error"]["readiness"]["days"] == 53  # 100 days, less 7 without a baseline and 40 to learn from
    assert 0 < out["error"]["readiness"]["miss"] < 6


@needs_node
def test_error_never_uses_later_days():
    rows = history(scored=60)
    early = estimate(rows[:60])["error"]
    assert estimate(rows)["error"] == early         # unscored later days change nothing


@needs_node
@pytest.mark.parametrize("scored", [0, 39])
def test_too_little_history_gives_no_estimate(scored):
    assert estimate(history(scored))["days"] == {}


@needs_node
def test_a_day_with_a_missing_input_stays_blank():
    rows = history(scored=100)
    rows[110]["hrv_ms"] = rows[111]["sleep_hours"] = None
    days = estimate(rows)["days"]
    assert "readiness" not in days[rows[110]["date"]] and "sleep_score" in days[rows[110]["date"]]
    assert "sleep_score" not in days[rows[111]["date"]] and "cardio_load" in days[rows[111]["date"]]


@needs_node
def test_empty_spreadsheet():
    assert estimate([]) == {"through": None, "days": {}, "error": {}}


def takeout(path, rows: list[dict]) -> None:
    """A small Google Takeout export holding the readiness and phone steps of these days."""
    def table(name, header, body):
        text = io.StringIO()
        csv.writer(text).writerows([header, *body])
        z.writestr(f"Takeout/Google Health/{name}.csv", text.getvalue())
    with zipfile.ZipFile(path, "w") as z:
        table("daily_readiness", ["timestamp", "score"], [(f"{r['date']}T00:00:00Z", r["readiness"]) for r in rows])
        table("steps_2031-04-01", ["timestamp", "steps", "data source"],
              [(f"{r['date']}T12:00:00Z", 5000, "Phone") for r in rows])


def test_import_replaces_estimates_with_real_scores(tmp_path, monkeypatch):
    monkeypatch.setenv("GHSYNC_CONFIG", str(tmp_path / "config.toml"))
    init_vault(tmp_path, timezone="UTC")
    system = tmp_path / "Health/System"
    rows = history(scored=100)
    rows[105]["steps_phone"], rows[106]["steps_phone"] = 9000, 100
    (system / "daily.json").write_bytes(dump(DAILY_COLUMNS, rows))

    def saved():
        t = json.loads((system / "daily.json").read_text())
        return [{k: v for k, v in zip(t["columns"], r) if v is not None} for r in t["rows"]]

    if shutil.which("node"):
        assert len(estimate(saved())["days"]) == 20
    assert not any("readiness" in r for r in saved()[100:])     # an estimate is never in the file

    truth = [r | {"readiness": math.floor(r["hrv_ms"])} for r in rows[90:]]
    takeout(tmp_path / "takeout-1.zip", truth)
    done = subprocess.run([sys.executable, system / "update_health.py", tmp_path / "takeout-1.zip"],
                          capture_output=True, text=True, check=True)
    assert done.stdout.strip().endswith(f"Real scores through {rows[-2]['date']}.")
    after = saved()
    assert [r["readiness"] for r in after[90:-1]] == [r["readiness"] for r in truth[:-1]]
    assert (after[105]["steps_phone"], after[106]["steps_phone"]) == (9000, 5000)      # the larger count stays
    if shutil.which("node"):    # only the export day, which is incomplete, is still estimated
        assert list(estimate(after)["days"]) == [rows[-1]["date"]]
