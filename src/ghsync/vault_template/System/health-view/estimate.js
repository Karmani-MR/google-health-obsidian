/*
 * Estimates for the four scores Google leaves out of its API: sleep score, readiness, cardio load and load ratio.
 *
 *   estimate(rows) -> { through, days: { "2031-03-14": { readiness: 62 } }, error: { readiness: { miss, days } } }
 *
 * `rows` are the rows of daily.json, one per calendar day, oldest first. Nothing is saved: the view works this out
 * each time the data changes, so a real score replaces its estimate as soon as a Takeout export is imported.
 *
 * - The model learns from your own real scores and needs MIN_DAYS of them. This is not Google's formula.
 * - Only days after the last imported score are estimated. A day inside an import that Google left blank stays blank.
 * - A day with a missing input is left blank.
 * - `miss` is the average error on days the model had not seen, learning only from earlier days and catching up every
 *   30 days, as it would with a monthly import.
 */
const estimate = rows => {
  const MIN_DAYS = 40, TREES = 120, RATE = 0.05, MIN_LEAF = 4, REFRESH = 30;
  const SCORES = ["sleep_score", "readiness", "cardio_load", "load_ratio"];
  const ok = v => typeof v === "number" && Number.isFinite(v);
  const mean = a => a.reduce((s, x) => s + x, 0) / a.length;
  const spread = a => { const m = mean(a); return Math.sqrt(mean(a.map(x => (x - m) ** 2))); };
  const recent = (i, k, n) => rows.slice(Math.max(0, i - n + 1), i + 1).map(r => r[k]).filter(ok);

  // ---------- what each score is estimated from ----------
  const inputs = {
    sleep_score: i => ["sleep_hours", "deep_min", "rem_min", "light_min", "awake_min", "sleep_efficiency_pct"].map(k => rows[i][k]),
    // Last night's HRV and resting heart rate against the 30 days before, and the past week of sleep.
    readiness: i => {
      const x = [];
      for (const k of ["hrv_ms", "resting_hr"]) {
        const before = recent(i - 1, k, 30), v = rows[i][k];
        if (!ok(v) || before.length < 7) return [null];
        x.push(v, mean(before), (v - mean(before)) / (spread(before) + 1e-6));
      }
      const week = recent(i, "sleep_hours", 7);
      return week.length < 4 ? [null] : [...x, rows[i].sleep_hours, mean(week), spread(week)];
    },
    cardio_load: i => ["zone_min", "active_min", "light_active_min", "active_calories", "avg_hr", "max_hr", "resting_hr", "wear_hours", "steps_fitbit"].map(k => rows[i][k]),
  };
  const limit = { sleep_score: v => Math.min(100, Math.max(1, Math.round(v))), readiness: v => Math.min(100, Math.max(1, Math.round(v))), cardio_load: v => Math.max(0, Math.round(v * 10) / 10) };

  // ---------- the model: many small decision trees, each correcting the ones before (gradient boosting) ----------
  function split(X, left, ids) {
    let best = null, total = 0;
    for (const i of ids) total += left[i];
    for (let f = 0; f < X[0].length; f++) {
      const s = [...ids].sort((a, b) => X[a][f] - X[b][f]);
      let sum = 0;
      for (let n = 1; n < s.length; n++) {
        sum += left[s[n - 1]];
        const a = X[s[n - 1]][f], b = X[s[n]][f];
        if (a === b || n < MIN_LEAF || s.length - n < MIN_LEAF) continue;
        const gain = sum * sum / n + (total - sum) ** 2 / (s.length - n);
        if (!best || gain > best.gain) best = { gain, f, at: (a + b) / 2 };
      }
    }
    return best;
  }
  function grow(X, left, ids, depth) {
    const s = depth && split(X, left, ids);
    if (!s) return { value: mean(ids.map(i => left[i])) };
    return { ...s, low: grow(X, left, ids.filter(i => X[i][s.f] <= s.at), depth - 1), high: grow(X, left, ids.filter(i => X[i][s.f] > s.at), depth - 1) };
  }
  const read = (t, x) => { while (t.f !== undefined) t = x[t.f] <= t.at ? t.low : t.high; return t.value; };
  function fit(X, y) {
    const start = mean(y), left = y.map(v => v - start), ids = y.map((_, i) => i), trees = [];
    for (let n = 0; n < TREES; n++) {
      const t = grow(X, left, ids, 2);
      trees.push(t);
      for (const i of ids) left[i] -= RATE * read(t, X[i]);
    }
    return x => trees.reduce((s, t) => s + RATE * read(t, x), start);
  }

  // The last 7 days against the last 28, over the days that have a load.
  const ratio = (i, load) => {
    const take = n => { const v = []; for (let q = Math.max(0, i - n + 1); q <= i; q++) if (ok(load(q))) v.push(load(q)); return v; };
    const week = take(7), month = take(28);
    return ok(load(i)) && week.length >= 4 && month.length >= 14 && mean(month) > 0 ? Math.round(mean(week) / mean(month) * 100) / 100 : null;
  };

  // ---------- run ----------
  let end = rows.length - 1;
  while (end >= 0 && !SCORES.some(k => ok(rows[end][k]))) end--;
  const out = { through: end < 0 ? null : rows[end].date, days: {}, error: {} }, guess = {}, tried = {};
  const put = (i, k, v) => { (out.days[rows[i].date] ||= {})[k] = v; };
  for (const k of ["sleep_score", "readiness", "cardio_load"]) {
    const known = [], next = [];
    guess[k] = {}; tried[k] = {};
    rows.forEach((r, i) => { const x = inputs[k](i); if (x.every(ok)) { if (ok(r[k])) known.push({ i, x, y: r[k] }); else if (i > end) next.push({ i, x }); } });
    if (known.length < MIN_DAYS) continue;
    const learn = n => fit(known.slice(0, n).map(d => d.x), known.slice(0, n).map(d => d.y));
    let model, since = -Infinity;
    const misses = [];
    for (let n = MIN_DAYS; n < known.length; n++) {
      if (known[n].i - since >= REFRESH) { model = learn(n); since = known[n].i; }
      tried[k][known[n].i] = limit[k](model(known[n].x));
      misses.push(Math.abs(tried[k][known[n].i] - known[n].y));
    }
    if (misses.length) out.error[k] = { miss: mean(misses), days: misses.length };
    if (!next.length) continue;
    model = learn(known.length);
    for (const d of next) { guess[k][d.i] = limit[k](model(d.x)); put(d.i, k, guess[k][d.i]); }
  }
  const misses = [];
  rows.forEach((r, i) => {
    if (ok(r.load_ratio)) {
      const v = ratio(i, q => tried.cardio_load[q] ?? rows[q].cardio_load);
      if (i in tried.cardio_load && v != null) misses.push(Math.abs(v - r.load_ratio));
    } else if (i > end && i in guess.cardio_load) {
      const v = ratio(i, q => rows[q].cardio_load ?? guess.cardio_load[q]);
      if (v != null) put(i, "load_ratio", v);
    }
  });
  if (misses.length) out.error.load_ratio = { miss: mean(misses), days: misses.length };
  return out;
};
