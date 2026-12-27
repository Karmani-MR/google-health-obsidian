/*
 * Health views. Used by [[Health]], [[Health Data]] and [[Charts]]:
 *   await dv.view("__FOLDER__/System/health-view", { mode: "table" | "charts" | "summary" })
 *
 * Reads System/daily.json and System/workouts.json (written by ghsync and System/update_health.py) and the
 * dates of notes in "__FOLDER__/Medical Records", which show up as markers on the charts.
 *
 * Scores Google keeps out of its API are estimated by estimate.js until the next Takeout import. They are marked
 * with ≈, exist only on screen, and are never written to a file.
 */
const app = dv.app, { DateTime } = dv.luxon;
const mode = (input && input.mode) || "charts";
const SYS = "__FOLDER__/System", box = dv.container;
// Dataview can start this again while an earlier run is still loading; only the newest run draws.
const run = box.healthRun = (box.healthRun || 0) + 1;
// Obsidian keeps a hidden copy of each note for its other view (reading or editing). Draw only when seen.
if (!box.offsetParent) await new Promise(seen => { const o = new IntersectionObserver(e => { if (e.some(x => x.isIntersecting)) { o.disconnect(); seen(); } }); o.observe(box); });
if (run !== box.healthRun) return;

// ---------- metrics ----------
// good: which direction is better ("up" / "down"); left out when neither is.
const M = {
  steps: { label: "Steps", group: "Activity", good: "up" },
  distance_km: { label: "Distance", unit: "km", dec: 1, group: "Activity" },
  floors: { label: "Floors", group: "Activity" },
  active_min: { label: "Active", unit: "min", group: "Activity", tip: "Moderate and very active minutes" },
  light_active_min: { label: "Light activity", unit: "min", group: "Activity" },
  zone_min: { label: "Zone minutes", group: "Activity", tip: "Minutes with a raised heart rate; harder zones count double" },
  sedentary_hours: { label: "Sitting still", unit: "h", dec: 1, group: "Activity" },
  calories_out: { label: "Calories burned", unit: "kcal", group: "Activity" },
  active_calories: { label: "Active calories", unit: "kcal", group: "Activity" },
  cardio_load: { label: "Cardio load", dec: 0, group: "Activity", tip: "How hard your heart worked across the day" },
  load_ratio: { label: "Load ratio", dec: 2, group: "Activity", tip: "Recent cardio load compared with your usual" },
  workouts: { label: "Workouts", group: "Activity", tip: "Workouts you started, logged or confirmed" },
  workout_min: { label: "Workout time", unit: "min", group: "Activity" },
  sleep_hours: { label: "Sleep", unit: "h", dec: 1, group: "Sleep", good: "up" },
  nap_hours: { label: "Naps", unit: "h", dec: 1, group: "Sleep" },
  bedtime: { label: "Bedtime", clock: true, group: "Sleep" },
  wake_time: { label: "Wake-up", clock: true, group: "Sleep" },
  sleep_efficiency_pct: { label: "Efficiency", unit: "%", group: "Sleep", tip: "Share of the night actually asleep" },
  deep_min: { label: "Deep", unit: "min", group: "Sleep" },
  rem_min: { label: "REM", unit: "min", group: "Sleep" },
  light_min: { label: "Light sleep", unit: "min", group: "Sleep" },
  awake_min: { label: "Awake", unit: "min", group: "Sleep" },
  sleep_score: { label: "Sleep score", group: "Sleep", good: "up" },
  readiness: { label: "Readiness", group: "Recovery", good: "up" },
  resting_hr: { label: "Resting HR", unit: "bpm", group: "Recovery", good: "down" },
  hrv_ms: { label: "HRV", unit: "ms", dec: 0, group: "Recovery", good: "up", tip: "Heart rate variability during sleep" },
  avg_hr: { label: "Average HR", unit: "bpm", group: "Recovery" },
  min_hr: { label: "Lowest HR", unit: "bpm", group: "Recovery" },
  max_hr: { label: "Highest HR", unit: "bpm", group: "Recovery" },
  respiratory_rate: { label: "Breathing rate", unit: "/min", dec: 1, group: "Recovery" },
  spo2_pct: { label: "Blood oxygen", unit: "%", dec: 1, group: "Recovery" },
  spo2_low_pct: { label: "Oxygen low", unit: "%", dec: 1, group: "Recovery" },
  skin_temp_vs_usual_f: { label: "Skin temp vs usual", unit: "°F", dec: 1, plus: true, group: "Recovery" },
  weight_lb: { label: "Weight", unit: "lb", dec: 1, group: "Body" },
  vo2_max: { label: "VO₂ max", dec: 1, group: "Body" },
  wear_hours: { label: "Fitbit worn", unit: "h", dec: 0, group: "Body" },
};
const COLOR = { Activity: "#3ecf9b", Sleep: "#7c8cff", Recovery: "#38bdd8", Body: "#e0a94a" };
const C = { cyan: "#38bdd8", blue: "#4f8ef7", indigo: "#7c8cff", violet: "#b18cff", green: "#3ecf9b", amber: "#e0a94a", coral: "#f0776c", grey: "#7b8794" };
const alpha = (hex, a) => hex + Math.round(a * 255).toString(16).padStart(2, "0");

// ---------- helpers ----------
const el = (tag, cls, text, parent) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; if (parent) parent.appendChild(e); return e; };
const mean = a => { const v = a.filter(x => typeof x === "number"); return v.length ? v.reduce((s, x) => s + x, 0) / v.length : null; };
// Bedtimes become hours after noon, so 23:00 and 01:00 average to midnight. Wake-ups are hours after midnight.
const clockNum = (t, k) => { if (!t) return null; const [h, m] = t.split(":").map(Number), x = h + m / 60; return k === "bedtime" ? (x + 12) % 24 : x; };
const clockText = (x, k) => { let m = Math.round((k === "bedtime" ? (x + 12) % 24 : x) * 60) % 1440; const h = Math.floor(m / 60); return `${h % 12 || 12}:${String(m % 60).padStart(2, "0")} ${h < 12 ? "am" : "pm"}`; };
const num = (r, k) => M[k].clock ? clockNum(r[k], k) : r[k];
const formats = {}, format = n => (formats[n] ||= new Intl.NumberFormat("en-US", { minimumFractionDigits: n, maximumFractionDigits: n }));
const show = (v, k, unit) => {
  if (v == null) return "";
  const m = M[k]; if (m.clock) return clockText(v, k);
  const s = format(m.dec || 0).format(v);
  return (m.plus && v > 0 ? "+" : "") + s + (unit && m.unit ? (/^[%°/]/.test(m.unit) ? "" : " ") + m.unit : "");
};
const day = (d, f = "MMM d") => DateTime.fromISO(d).toFormat(f);
const pref = { get: (k, d) => { try { return localStorage.getItem("health-" + k) || d; } catch { return d; } }, set: (k, v) => { try { localStorage.setItem("health-" + k, v); } catch {} } };
const choice = (parent, key, options, current, pick) => {
  const g = el("div", "hv-seg", null, parent); g.setAttribute("role", "group"); g.setAttribute("aria-label", key);
  for (const [v, label] of options) {
    const b = el("button", v === current ? "is-on" : "", label, g); b.setAttribute("aria-pressed", v === current);
    b.onclick = () => { for (const o of g.children) { o.classList.toggle("is-on", o === b); o.setAttribute("aria-pressed", o === b); } pref.set(key, v); pick(v); };
  }
  return g;
};

// ---------- data ----------
const files = [`${SYS}/daily.json`, `${SYS}/workouts.json`];
const stats = await Promise.all(files.map(f => app.vault.adapter.stat(f)));
if (stats.some(s => !s)) { el("p", "hv-note", "The health data files are missing. Run ghsync init in Terminal.", box); return; }
const events = dv.pages('"__FOLDER__/Medical Records"').where(p => p.date && p.date.toISODate).array()
  .map(p => ({ date: p.date.toISODate(), name: p.file.name.replace(/^\d{4}-\d\d-\d\d\s*-\s*/, ""), path: p.file.path }));

// Dataview re-runs this on every vault change. If nothing here changed, put the same view back untouched.
const views = (window.__healthViews ||= {});
const code = await Promise.all(["view.js", "estimate.js"].map(f => app.vault.adapter.stat(`${SYS}/health-view/${f}`)));
const stamp = [...code.map(s => s && s.mtime), ...stats.map(s => s.mtime), JSON.stringify(events), document.body.classList.contains("theme-dark")].join("|");
const viewId = `${mode}:${(dv.current() || { file: {} }).file.path}`, old = views[viewId];
if (run !== box.healthRun) return;
if (old && old.stamp === stamp && !old.root.isConnected) { box.appendChild(old.root); return; }
if (old && !old.root.isConnected) old.charts.forEach(c => c && c.destroy());

const [daily, workouts] = (await Promise.all(files.map(f => app.vault.adapter.read(f)))).map(t => {
  const j = JSON.parse(t); return j.rows.map(r => Object.fromEntries(j.columns.map((c, i) => [c, r[i]])));
});
const estimate = code[1] && new Function(`${await app.vault.adapter.read(`${SYS}/health-view/estimate.js`)}\nreturn estimate;`)();
if (run !== box.healthRun) return;
box.querySelectorAll(":scope > .hv").forEach(x => x.remove());
const root = el("div", "hv", null, box), charts = [];
if (!old || !old.root.isConnected) views[viewId] = { root, stamp, charts };
if (!daily.length) { el("p", "hv-note", "No health data yet. Run ghsync backfill, or wait for the next scheduled sync.", root); return; }
const last = daily[daily.length - 1].date;
// Today has only last night's sleep until its activity syncs tomorrow, so sleep counts as worn too.
const worn = r => r.wear_hours != null || r.steps_fitbit != null || r.sleep_hours != null;
// Estimates fill blanks in this copy of the rows only. r.est names the scores that are estimates.
const guessed = estimate ? estimate(daily) : { through: null, days: {}, error: {} };
for (const r of daily) if (guessed.days[r.date]) { r.est = guessed.days[r.date]; Object.assign(r, r.est); }
const isEst = (rows, k) => rows.some(r => r.est && r.est[k] != null);
const off = k => { const e = guessed.error[k]; return e ? `off by ${show(e.miss, k === "cardio_load" ? "readiness" : k)} on average` : "accuracy not known yet"; };
const firstWorn = (daily.find(worn) || { date: "9999-12-31" }).date;

// ---------- charts ----------
const css = getComputedStyle(document.body), ink = v => css.getPropertyValue(v).trim();
const text = ink("--text-muted") || "#9aa4b2", line = ink("--background-modifier-border") || "#33404d";
async function chartsReady() { for (let i = 0; i < 40 && !window.renderChart; i++) await new Promise(r => setTimeout(r, 200)); return !!window.renderChart; }

const marks = rows => ({
  id: "healthMarks",
  beforeDatasetsDraw(ch) {
    const { ctx, chartArea: a, scales: { x } } = ch; ctx.save();
    ctx.font = "11px " + (ink("--font-interface") || "sans-serif");
    const w = rows.length > 1 ? x.getPixelForValue(1) - x.getPixelForValue(0) : 0;
    for (let i = 0; i < rows.length; i++) {
      if (rows[i].date < firstWorn || worn(rows[i])) continue;
      let j = i; while (j + 1 < rows.length && !worn(rows[j + 1])) j++;
      if (j - i >= 2) {
        const l = Math.max(a.left, x.getPixelForValue(i) - w / 2), r = Math.min(a.right, x.getPixelForValue(j) + w / 2);
        ctx.fillStyle = alpha(C.grey, 0.13); ctx.fillRect(l, a.top, r - l, a.bottom - a.top);
        if (r - l > 70) { ctx.fillStyle = text; ctx.textAlign = "center"; ctx.fillText("Not worn", (l + r) / 2, a.bottom - 8); }
      }
      i = j;
    }
    ctx.restore();
  },
  afterDatasetsDraw(ch) {
    const { ctx, chartArea: a, scales: { x } } = ch; ctx.save(); ctx.font = "11px " + (ink("--font-interface") || "sans-serif");
    for (const e of events) {
      const i = rows.findIndex(r => r.date === e.date); if (i < 0) continue;
      const px = x.getPixelForValue(i), right = px + ctx.measureText(e.name).width + 8 > a.right;
      ctx.strokeStyle = C.coral; ctx.setLineDash([4, 3]); ctx.beginPath(); ctx.moveTo(px, a.top - 12); ctx.lineTo(px, a.bottom); ctx.stroke();
      ctx.fillStyle = C.coral; ctx.textAlign = right ? "right" : "left"; ctx.fillText(e.name, px + (right ? -5 : 5), a.top - 5);
    }
    ctx.restore();
  },
});
// Average of the last 7 calendar days, shown only when at least 3 of them, and today or yesterday, have a value.
const rolling = (all, k) => { const v = all.map(r => typeof k === "function" ? k(r) : num(r, k)); return v.map((_, i) => { const w = v.slice(Math.max(0, i - 6), i + 1).filter(x => x != null); return w.length >= 3 && (v[i] != null || v[i - 1] != null) ? mean(w) : null; }); };
const lineSet = (label, data, color, o = {}) => ({ type: "line", label, data, borderColor: color, backgroundColor: color, borderWidth: 2.25, pointRadius: 0, pointHoverRadius: 4, tension: 0.25, spanGaps: false, order: 0, ...o });
const dotSet = (label, data, color, o = {}) => ({ type: "line", label, data, showLine: false, borderColor: alpha(color, 0.5), backgroundColor: alpha(color, 0.5), pointRadius: data.length > 120 ? 1.8 : 2.6, pointHoverRadius: 4, order: 1, ...o });
const barSet = (label, data, color, o = {}) => ({ type: "bar", label, data, backgroundColor: color, borderWidth: 0, borderRadius: 2, categoryPercentage: 0.9, barPercentage: 0.95, order: 2, ...o });
const real = (rows, k) => rows.map(r => r.est && r.est[k] != null ? null : num(r, k));
// Hollow dots are estimates.
const daySets = (rows, k, color) => [dotSet("Each day", real(rows, k), color), ...(isEst(rows, k) ? [dotSet("Estimate", rows.map(r => r.est ? r.est[k] : null), color, { backgroundColor: "transparent", borderColor: color, borderWidth: 1.5, pointRadius: 3.5 })] : [])];

function draw(host, rows, datasets, o = {}) {
  const tick = o.tick || (v => v.toLocaleString("en-US"));
  const config = {
    type: "bar",
    data: { labels: o.labels || rows.map(r => day(r.date)), datasets },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false, layout: { padding: { top: 14 } },
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: datasets.length > 1, position: "bottom", labels: { color: text, boxWidth: 10, boxHeight: 10, padding: 12, font: { size: 11 } } },
        tooltip: { filter: i => i.raw != null, callbacks: { title: i => o.labels ? i[0].label : day(rows[i[0].dataIndex].date, "ccc, MMM d yyyy"), label: i => `${i.dataset.label}: ${o.tip ? o.tip(i) : tick(Math.round(i.parsed.y * 10) / 10)}` } },
      },
      scales: {
        x: { stacked: !!o.stacked, grid: { display: false }, ticks: { color: text, maxTicksLimit: 8, maxRotation: 0, autoSkip: true, font: { size: 11 } } },
        y: { stacked: !!o.stacked, beginAtZero: !!o.zero, reverse: !!o.reverse, min: o.min, max: o.max, grid: { color: line, drawBorder: false }, ticks: { color: text, maxTicksLimit: o.step ? 12 : 6, stepSize: o.step, callback: v => tick(v), font: { size: 11 } } },
      },
    },
    plugins: o.labels ? [] : [marks(rows)],
  };
  const c = window.renderChart(config, host); charts.push(c); return c;
}

// ---------- the last week against the month before it ----------
function change(k) {
  const end = daily.length, v = daily.map(r => num(r, k));
  const now = v.slice(end - 7).filter(x => x != null), base = v.slice(Math.max(0, end - 37), end - 7).filter(x => x != null);
  if (now.length < 4 || base.length < 7) return null;
  const a = mean(now), b = mean(base), sd = Math.sqrt(mean(base.map(x => (x - b) ** 2)));
  return { est: isEst(daily.slice(end - 7), k), now: a, base: b, diff: a - b, steady: Math.abs(a - b) < 0.35 * sd };
}
function summary(host) {
  const g = el("div", "hv-cards", null, host);
  for (const k of ["sleep_hours", "bedtime", "resting_hr", "hrv_ms", "readiness", "steps"]) {
    const c = change(k), card = el("div", "hv-card", null, g); el("div", "hv-k", M[k].label, card);
    if (!c) { el("div", "hv-v", "–", card); el("div", "hv-d", "Not enough recent days", card); continue; }
    const v = el("div", "hv-v" + (c.est ? " is-est" : ""), (c.est ? "≈ " : "") + show(c.now, k, true), card); if (c.est) v.title = `Includes estimated days, ${off(k)}`;
    const up = c.diff > 0, good = M[k].good && (up ? "up" : "down") === M[k].good;
    const size = M[k].clock ? `${Math.round(Math.abs(c.diff) * 60)} min` : show(Math.abs(c.diff), k, true).replace("+", "");
    const word = c.steady ? "About the same as before" : M[k].clock ? `${size} ${up ? "later" : "earlier"}` : `${up ? "▲" : "▼"} ${size}`;
    el("div", "hv-d" + (c.steady || !M[k].good ? "" : good ? " is-good" : " is-bad"), word, card);
  }
  el("p", "hv-note", `Average of the 7 days to ${day(last)}, compared with the 30 days before. Days without data are left out.`, host);
  scores(host);
}

// ---------- estimated scores and the Takeout import ----------
const SCORES = ["readiness", "sleep_score", "cardio_load", "load_ratio"];
function scores(host) {
  const bar = el("div", "hv-import", null, host), note = el("p", "hv-note", null, bar), known = SCORES.filter(k => guessed.error[k]);
  note.textContent = !guessed.through ? "Readiness, sleep score, cardio load and load ratio come from Google Takeout. Import an export to add them."
    : `Real scores through ${day(guessed.through)}. ` + (known.length ? `Later ones marked ≈ are estimates, replaced at the next import. Average miss on your past days: ${known.map(k => `${M[k].label.toLowerCase()} ${show(guessed.error[k].miss, k === "cardio_load" ? "readiness" : k)}`).join(", ")}.` : "Estimates start once there are more than 40 scored days.");
  if (app.isMobile) return;
  const pick = el("input", null, null, bar), b = el("button", "hv-go", "Import Takeout", bar), status = el("p", "hv-note", null, bar);
  Object.assign(pick, { type: "file", accept: ".zip", multiple: true, hidden: true }); status.setAttribute("role", "status");
  b.title = "Choose every takeout-….zip file from one Google Takeout export";
  b.onclick = () => { pick.value = ""; pick.click(); };
  pick.onchange = () => {
    if (!pick.files.length) return;
    const say = (t, bad) => { status.textContent = t; status.classList.toggle("is-bad", !!bad); };
    try {
      const { webUtils } = require("electron"), { execFile } = require("child_process"), fs = require("fs");
      const zips = [...pick.files].map(f => webUtils ? webUtils.getPathForFile(f) : f.path);
      const python = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"].find(p => fs.existsSync(p)) || "python3";
      b.disabled = true; say("Importing. This can take a minute.");
      execFile(python, [app.vault.adapter.getFullPath(`${SYS}/update_health.py`), ...zips], (e, out, err) => {
        b.disabled = false;
        const last = t => t.trim().split("\n").pop();
        say(e ? `Nothing was imported. ${last(err) || e.message}` : last(out), !!e);
        if (!e) new Notice(last(out), 8000);
      });
    } catch (e) { b.disabled = false; say(`Nothing was imported. ${e.message}`, true); }
  };
}

// ---------- modes ----------
if (mode === "summary") summary(root);

if (mode === "charts") {
  summary(root);
  const bar = el("div", "hv-bar", null, root), grid = el("div", "hv-grid", null, root);
  const ready = await chartsReady();
  if (!ready) { el("p", "hv-note is-bad", "The Charts plugin is off. Turn it on in Settings → Community plugins, then reopen this note.", grid); }
  const card = (title, note, wide) => { const c = el("section", "hv-panel" + (wide ? " is-wide" : ""), null, grid); el("h4", null, title, c); if (note) el("p", "hv-note", note, c); return el("div", "hv-chart", null, c); };
  const render = range => {
    charts.splice(0).forEach(c => c && c.destroy()); grid.replaceChildren();
    const n = { "30": 30, "90": 90, "180": 180 }[range] || daily.length, from = Math.max(0, daily.length - n), rows = daily.slice(from);
    const get = k => rows.map(r => num(r, k)), avg = k => rolling(daily, k).slice(from), has = k => rows.some(r => r[k] != null);
    const trend = (title, k, color, note, o = {}) => { if (has(k)) draw(card(title, note), rows, [...daySets(rows, k, color), lineSet("7-day average", avg(k), color)], { tip: i => show(i.parsed.y, k, true), ...o }); };

    trend("Resting heart rate", "resting_hr", C.coral, "Lower usually means better recovered. It often rises with illness, short sleep or alcohol.");
    trend("Heart rate variability", "hrv_ms", C.cyan, "Compare it with your own usual level. A drop often means strain or illness.");
    if (has("sleep_hours")) {
      const hr = k => rows.map(r => r[k] == null ? null : r[k] / 60), t = v => `${v} h`;
      draw(card("Sleep by stage", "Main sleep each night, dated by the morning you woke up.", true), rows, [
        barSet("Deep", hr("deep_min"), C.blue, { stack: "s" }), barSet("REM", hr("rem_min"), C.violet, { stack: "s" }),
        barSet("Light", hr("light_min"), alpha(C.indigo, 0.45), { stack: "s" }),
        barSet("Stages not recorded", rows.map(r => r.deep_min == null ? r.sleep_hours : null), alpha(C.grey, 0.6), { stack: "s" }),
        lineSet("7-day average", avg("sleep_hours"), C.amber, { stack: "avg" }),
      ], { stacked: true, zero: true, step: 2, tick: t });
      // [bedtime, wake-up] in hours after midnight; evening bedtimes are negative.
      const spans = rows.map(r => { if (!r.bedtime) return null; const b = num(r, "bedtime") - 12; return [b, b + (num(r, "wake_time") - b + 48) % 24]; }), real = spans.filter(Boolean);
      const lab = v => clockText((v + 48) % 24, "wake_time").replace(":00", "");
      if (real.length) draw(card("When you sleep", "Each bar runs from bedtime to wake-up. A ragged top edge means an irregular bedtime.", true), rows, [
        barSet("Asleep", spans, alpha(C.indigo, 0.75)),
      ], { reverse: true, step: 3, min: Math.floor(Math.min(...real.map(x => x[0])) / 3) * 3, max: Math.ceil(Math.max(...real.map(x => x[1])) / 3) * 3, tick: lab, tip: i => { const r = rows[i.dataIndex]; return `${show(num(r, "bedtime"), "bedtime")} to ${show(num(r, "wake_time"), "wake_time")}`; } });
    }
    trend("Sleep score", "sleep_score", C.indigo, null);
    trend("Readiness", "readiness", C.green, "Google's 1–100 score from sleep, HRV and resting heart rate.");
    if (has("steps")) draw(card("Steps", "Fitbit when worn 10+ hours, otherwise your phone.", true), rows, [barSet("Fitbit", rows.map(r => r.steps_source === "Fitbit" ? r.steps : null), alpha(C.green, 0.55), { stack: "s" }), barSet("Phone", rows.map(r => r.steps_source === "Phone" ? r.steps : null), alpha(C.grey, 0.55), { stack: "s" }), lineSet("7-day average", avg("steps"), C.amber, { stack: "avg" })], { zero: true, stacked: true, tip: i => Math.round(i.parsed.y).toLocaleString("en-US") });
    if (has("cardio_load")) draw(card("Cardio load", "How hard your heart worked each day."), rows, [barSet("Each day", real(rows, "cardio_load"), alpha(C.coral, 0.5), { stack: "s" }), ...(isEst(rows, "cardio_load") ? [barSet("Estimate", rows.map(r => r.est ? r.est.cardio_load : null), alpha(C.coral, 0.22), { stack: "s" })] : []), lineSet("7-day average", avg("cardio_load"), C.amber, { stack: "avg" })], { zero: true, stacked: true });
    if (has("calories_out")) {
      const full = r => r.calories_out != null && (r.wear_hours == null || r.wear_hours >= 10);
      draw(card("Calories burned", "Fitbit estimates, on days worn 10+ hours."), rows, [
        barSet("Resting", rows.map(r => full(r) ? r.calories_out - (r.active_calories || 0) : null), alpha(C.grey, 0.5), { stack: "s" }), barSet("Active", rows.map(r => full(r) ? r.active_calories : null), alpha(C.amber, 0.8), { stack: "s" }),
      ], { stacked: true, zero: true });
    }
    if (has("skin_temp_vs_usual_f")) { const t = get("skin_temp_vs_usual_f"); draw(card("Skin temperature vs your usual", "Zero is your own 30-day normal. Several warm nights in a row can be an early sign of illness."), rows, [barSet("Difference", t, t.map(v => alpha(v > 0 ? C.coral : C.cyan, 0.7)))], { tip: i => show(i.parsed.y, "skin_temp_vs_usual_f", true), tick: v => `${v > 0 ? "+" : ""}${v}°` }); }
    trend("Breathing rate", "respiratory_rate", C.violet, "Breaths per minute while asleep. Usually very stable for one person.");
    trend("Blood oxygen", "spo2_pct", C.blue, "Average while asleep.", { max: 100 });
    const wd = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], by = k => wd.map(d => mean(rows.filter(r => r.weekday === d).map(r => num(r, k))));
    draw(card("Steps by day of the week", "Average over the range picked above."), rows, [barSet("Steps", by("steps"), alpha(C.green, 0.65))], { labels: wd, zero: true, tip: i => Math.round(i.parsed.y).toLocaleString("en-US") });
    if (has("sleep_hours")) draw(card("Sleep by day of the week", "Named for the morning you woke up."), rows, [barSet("Sleep", by("sleep_hours"), alpha(C.indigo, 0.75))], { labels: wd, zero: true, tick: v => `${v} h`, tip: i => show(i.parsed.y, "sleep_hours", true) });
    const kg = daily.filter(r => r.weight_lb != null);
    if (kg.length > 1) draw(card("Weight", `All ${kg.length} weigh-ins on record; the latest is ${day(kg[kg.length - 1].date, "MMM d, yyyy")}. New ones appear after the next sync.`), kg, [lineSet("Weight", kg.map(r => r.weight_lb), C.amber, { pointRadius: 4 })], { labels: kg.map(r => day(r.date)), tip: i => show(i.parsed.y, "weight_lb", true) });
  };
  const start = pref.get("range", "90");
  choice(bar, "range", [["30", "30 days"], ["90", "90 days"], ["180", "6 months"], ["all", "All"]], start, r => ready && render(r));
  el("span", "hv-note", "Days or averages with too little data are left as gaps.", bar);
  if (ready) render(start);
}

if (mode === "table") {
  const bar = el("div", "hv-bar", null, root), panel = el("section", "hv-panel", null, root), scroll = el("div", "hv-scroll", null, root), foot = el("p", "hv-note", null, root);
  const s = { by: pref.get("by", "Days"), group: pref.get("group", "All"), metric: pref.get("metric", "steps"), sort: "date", asc: false };
  if (!M[s.metric]) s.metric = "steps";
  const keys = Object.keys(M).filter(k => daily.some(r => r[k] != null));
  const groupBar = document.createElement("span"); groupBar.className = "hv-groups";

  const grouped = () => {
    if (s.by === "Days") return daily.map(r => ({ id: r.date, name: day(r.date, "ccc MMM d, yyyy"), row: r, off: r.date >= firstWorn && !worn(r) }));
    const m = new Map();
    for (const r of daily) { const d = DateTime.fromISO(r.date), id = s.by === "Weeks" ? d.startOf("week").toISODate() : r.date.slice(0, 7); if (!m.has(id)) m.set(id, []); m.get(id).push(r); }
    return [...m].map(([id, rs]) => ({ id, name: s.by === "Weeks" ? `Week of ${day(id, "MMM d, yyyy")}` : day(id + "-01", "MMMM yyyy"), rows: rs }));
  };
  const value = (g, k) => g.row ? num(g.row, k) : ["workouts", "workout_min"].includes(k) ? (g.rows.some(r => r[k] != null) ? g.rows.reduce((t, r) => t + (r[k] || 0), 0) : null) : mean(g.rows.map(r => num(r, k)));

  const plot = async () => {
    if (!(await chartsReady())) { panel.replaceChildren(); el("p", "hv-note is-bad", "The Charts plugin is off. Turn it on in Settings → Community plugins to see the graph.", panel); return; }
    charts.splice(0).forEach(c => c && c.destroy()); panel.replaceChildren();
    const k = s.metric, color = COLOR[M[k].group]; el("h4", null, M[k].label + (M[k].unit ? ` (${M[k].unit})` : ""), panel);
    if (M[k].tip) el("p", "hv-note", M[k].tip, panel);
    const a = daily.findIndex(r => r[k] != null); let b = daily.length; while (b && daily[b - 1][k] == null) b--;
    const rows = daily.slice(a, b), few = rows.filter(r => r[k] != null).length < 12;
    draw(el("div", "hv-chart", null, panel), rows, few ? [dotSet(M[k].label, rows.map(r => num(r, k)), color, { pointRadius: 5 })] : [...daySets(rows, k, color), lineSet("7-day average", rolling(daily, k).slice(a, b), color)],
      { tick: v => show(v, k), tip: i => show(i.parsed.y, k, true) });
  };
  const header = (tr, label, sortKey, title, click, cls) => {
    const th = el("th", cls || "", null, tr), b = el("button", "hv-h", label, th); if (title) b.title = title; b.onclick = click;
    const a = el("button", "hv-sort" + (s.sort === sortKey ? " is-on" : ""), s.sort === sortKey ? (s.asc ? "↑" : "↓") : "↕", th); a.setAttribute("aria-label", `Sort by ${label}`);
    a.onclick = () => { if (s.sort === sortKey) s.asc = !s.asc; else { s.sort = sortKey; s.asc = false; } table(); };
  };
  const sorted = (list, get) => list.sort((a, b) => { const x = get(a), y = get(b); if (x == null || y == null) return x == null ? (y == null ? 0 : 1) : -1; return (x < y ? -1 : x > y ? 1 : 0) * (s.asc ? 1 : -1); });

  const table = () => {
    const keep = scroll.scrollLeft; const t = el("table", "hv-table"), hr = el("tr", null, null, el("thead", null, null, t)), body = el("tbody", null, null, t);
    const isW = s.by === "Workouts"; panel.style.display = groupBar.style.display = isW ? "none" : "";
    if (isW) {
      const cols = [["date", "Date"], ["start", "Start"], ["type", "Type"], ["minutes", "Minutes"], ["avg_hr", "Average HR"], ["max_hr", "Highest HR"], ["calories", "Calories"], ["logged_by", "Logged by"], ["note", "Note"]];
      if (!cols.some(c => c[0] === s.sort)) { s.sort = "date"; s.asc = false; }
      cols.forEach(([k, l], i) => header(hr, l, k, "Sort", () => { if (s.sort === k) s.asc = !s.asc; else { s.sort = k; s.asc = false; } table(); }, i ? "" : "hv-first"));
      for (const w of sorted([...workouts], w => s.sort === "date" ? w.date + w.start : w[s.sort])) {
        const tr = el("tr", w.logged_by === "Auto-detected" ? "is-dim" : "", null, body);
        cols.forEach(([k], i) => el("td", i ? (typeof w[k] === "number" ? "is-num" : "") : "hv-first", w[k] == null ? "" : k === "date" ? day(w.date, "ccc MMM d, yyyy") : k === "start" ? clockText(clockNum(w[k]), "wake_time") : typeof w[k] === "number" ? w[k].toLocaleString("en-US") : w[k], tr));
      }
      scroll.replaceChildren(t);
      foot.textContent = `${workouts.length} workouts. Faded rows are ones Fitbit guessed from movement and you never confirmed, so they don't count in the daily totals.`;
      return;
    }
    const cols = keys.filter(k => s.group === "All" || M[k].group === s.group), list = grouped();
    if (s.sort !== "date" && !cols.includes(s.sort)) { s.sort = "date"; s.asc = false; }
    header(hr, s.by === "Days" ? "Day" : s.by.slice(0, -1), "date", "Sort by date", () => { s.asc = s.sort === "date" ? !s.asc : false; s.sort = "date"; table(); }, "hv-first");
    for (const k of cols) header(hr, M[k].label, k, `${M[k].tip ? M[k].tip + ". " : ""}Click to graph`, () => { s.metric = k; pref.set("metric", k); plot(); for (const c of t.querySelectorAll("[data-k]")) c.classList.toggle("is-sel", c.dataset.k === k); }, "is-num");
    [...hr.children].slice(1).forEach((th, i) => { th.dataset.k = cols[i]; th.style.setProperty("--g", COLOR[M[cols[i]].group]); if (cols[i] === s.metric) th.classList.add("is-sel"); if (M[cols[i]].unit) el("span", "hv-unit", M[cols[i]].unit, th.firstChild); });
    for (const g of sorted(list, g => s.sort === "date" ? g.id : value(g, s.sort))) {
      const tr = el("tr", g.off ? "is-off" : "", null, body), first = el("td", "hv-first", g.name, tr);
      for (const e of events) if (g.row ? e.date === g.id : g.rows.some(r => r.date === e.date)) { const a = el("a", "hv-event internal-link", e.name, first); a.dataset.href = a.href = e.path; }
      for (const k of cols) { const v = value(g, k), est = v != null && isEst(g.row ? [g.row] : g.rows, k), td = el("td", "is-num" + (k === s.metric ? " is-sel" : "") + (est ? " is-est" : ""), (est ? "≈ " : "") + show(v, k), tr); td.dataset.k = k; if (est) td.title = `${g.row ? "Estimate" : "Includes estimated days"}, ${off(k)}`; }
    }
    scroll.replaceChildren(t); scroll.scrollLeft = keep;
    const unworn = daily.filter(r => r.date >= firstWorn && !worn(r)).length;
    foot.textContent = `${daily.length} days, ${day(daily[0].date, "MMM d")} to ${day(last, "MMM d, yyyy")}. ${s.by === "Days" ? `Blank means nothing was recorded; ${unworn} faded days are when the Fitbit wasn't worn. ${firstWorn < "9999" ? `Before ${day(firstWorn)} there is only phone data.` : ""}` : "Weeks and months show daily averages; workouts are totals."}${Object.keys(guessed.days).length ? " ≈ marks an estimate; the real score replaces it at the next Takeout import." : ""}`;
  };
  choice(bar, "by", ["Days", "Weeks", "Months", "Workouts"].map(x => [x, x]), s.by, v => { s.by = v; s.sort = "date"; s.asc = false; table(); });
  bar.appendChild(groupBar); choice(groupBar, "group", ["All", "Activity", "Sleep", "Recovery", "Body"].map(x => [x, x]), s.group, v => { s.group = v; table(); });
  scores(root); table(); plot();
}
