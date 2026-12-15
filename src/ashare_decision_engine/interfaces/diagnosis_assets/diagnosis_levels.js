/* Display-only. No ranking, forecast, fills or orders depend on these calculations. */
const PriceLevels = (() => {
  const version = "retrospective-price-levels.v1", windowSize = 20;
  const valid = (bar) =>
    Array.isArray(bar) && bar.length === 5 &&
    /^\d{4}-\d\d-\d\d$/.test(bar[0]) &&
    bar.slice(1).every((v) => Number.isFinite(v) && v > 0) &&
    bar[3] <= Math.min(bar[1], bar[4]) && Math.max(bar[1], bar[4]) <= bar[2];

  function pivot(anchor) {
    if (!valid(anchor)) return null;
    const [stamp, , high, low, close] = anchor;
    if (high <= low) return null;
    const p = (high + low + close) / 3;
    return {
      anchor: stamp, pivot: p,
      s1: 2 * p - high, r1: 2 * p - low,
      s2: p - (high - low), r2: p + (high - low),
    };
  }

  // One-fen prices, fractional reference levels. An exact equality is not a reversal.
  function relation(price, level) {
    return Math.abs(price - level) < 1e-8 ? 0 : Math.sign(price - level);
  }
  function interaction(bar, kind, line) {
    if (!valid(bar) || !Number.isFinite(line) || line <= 0 || !["s", "r"].includes(kind))
      return "unknown";
    const sign = kind === "s" ? 1 : -1;
    if (relation(bar[1], line) * sign <= 0) return "opened";
    if (relation(kind === "s" ? bar[3] : bar[2], line) * sign > 0) return "missed";
    const side = relation(bar[4], line) * sign;
    return side === 0 ? "equal" : side > 0 ? "returned" : "through";
  }

  function adjacent(a, b, mode, days) {
    if (!valid(a) || !valid(b) || a[0] >= b[0]) return false;
    if (mode === "day") return a[0] === days.at(-2) && b[0] === days.at(-1);
    const month = (d) => Number(d.slice(0, 4)) * 12 + Number(d.slice(5, 7));
    if (mode === "month") return month(a[0]) + 1 === month(b[0]);
    return mode === "year" && Number(a[0].slice(0, 4)) + 1 === Number(b[0].slice(0, 4));
  }
  function reference(src, mode, days, next = false) {
    if (!src?.current || !src.levels || !Array.isArray(days)) return null;
    const current = src.bars.at(-1), prior = src.bars.at(-2);
    if (!adjacent(prior, current, mode, days) || current[0] !== days.at(-1)) return null;
    const size = { day: 10, month: 7, year: 4 }[mode];
    if (src.skipped.some((d) => d >= prior[0].slice(0, size))) return null;
    const priorKeys = pivot(prior);
    if (!priorKeys || priorKeys.anchor !== src.levels.anchor ||
        ["pivot", "s1", "r1", "s2", "r2"].some(
          (k) => !Number.isFinite(src.levels[k]) || relation(priorKeys[k], src.levels[k]) !== 0,
        ))
      return null;
    if (next && mode !== "day") return null;
    const prices = next ? pivot(current) : src.levels;
    if (!prices) return null;
    return {
      prices, next, current, anchor: next ? current : prior,
      source: src.attribution.at(next ? -1 : -2),
    };
  }

  function aligned(src, dates) {
    if (!src?.current || dates.at(-1) !== src.bars.at(-1)?.[0] ||
        dates.some((d, i) => i && d <= dates[i - 1])) return [];
    const rows = new Map(), bad = new Set(src.skipped);
    for (const [idx, bar] of src.bars.entries()) {
      if (!valid(bar)) continue;
      if (rows.has(bar[0])) bad.add(bar[0]);
      const sources = (src.attribution[idx] || "").split("+");
      const dual = ["tencent_day", "sina_day"].every((key) => sources.includes(key));
      const precise = bar.slice(1).every((v) => Math.abs(Math.round(v * 100) - v * 100) < 1e-6);
      rows.set(bar[0], dual && precise ? bar : null);
    }
    return dates.map((d) => bad.has(d) ? null : rows.get(d));
  }

  // For the displayed session use the 20 bars ending yesterday. For the next one use today's close.
  function channel(src, days, next) {
    const rows = aligned(src, days);
    if (!next) rows.pop();
    const prior = rows.slice(-windowSize);
    if (prior.length !== windowSize || !prior.every(Boolean)) return null;
    const high = prior.reduce((a, b) => a[2] > b[2] ? a : b);
    const low = prior.reduce((a, b) => a[3] < b[3] ? a : b);
    return { high: high[2], low: low[3], highDay: high[0], lowDay: low[0],
      start: prior[0][0], end: prior.at(-1)[0] };
  }

  // Raw, selected-sample counts only. Same exclusions as scripts/level_study.py.
  function statistics(src, days) {
    const rows = aligned(src, days), methods = ["pivot", "half_range", "prior_extreme", "channel20"];
    const counters = () => ({ opened: 0, missed: 0, equal: 0, through: 0, returned: 0 });
    const results = Object.fromEntries(methods.map((k) => [k, { s: counters(), r: counters() }]));
    let n = 0, start, end;
    for (let i = windowSize; i < rows.length; i++) {
      const prior = rows.slice(i - windowSize, i), bar = rows[i];
      if (!bar || bar[2] === bar[3] || !prior.every(Boolean)) continue;
      const prev = prior.at(-1), p = pivot(prev);
      if (!p) continue;
      const radius = (prev[2] - prev[3]) / 2;
      const lines = {
        pivot: [p.s1, p.r1], half_range: [prev[4] - radius, prev[4] + radius],
        prior_extreme: [prev[3], prev[2]],
        channel20: [Math.min(...prior.map((x) => x[3])), Math.max(...prior.map((x) => x[2]))],
      };
      if (Object.values(lines).some(([s, r]) => s <= 0 || r <= 0)) continue;
      n++;
      start ??= bar[0];
      end = bar[0];
      for (const k of methods) {
        results[k].s[interaction(bar, "s", lines[k][0])]++;
        results[k].r[interaction(bar, "r", lines[k][1])]++;
      }
    }
    return { version, start, end, n, results };
  }
  return { pivot, reference, interaction, relation, channel, statistics };
})();
