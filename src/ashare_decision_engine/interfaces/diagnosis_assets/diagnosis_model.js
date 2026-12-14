/* All inputs are archived observations. Nothing in the paper model can issue an order. */
const Diagnosis = (() => {
  "use strict";
  const finite = Number.isFinite;
  const sum = (xs) => xs.reduce((a, b) => a + b, 0);
  const mean = (xs) => (xs.length && xs.every(finite) ? sum(xs) / xs.length : null);
  const median = (xs) => {
    const vs = xs.filter(finite).sort((a, b) => a - b);
    const mid = vs.length >> 1;
    return !vs.length ? null : vs.length % 2 ? vs[mid] : (vs[mid - 1] + vs[mid]) / 2;
  };
  const norm = (x) =>
    String(x ?? "")
      .normalize("NFKC")
      .toUpperCase()
      .replace(/\s/g, "");
  const moving = (xs, n) => xs.map((_, i) => (i < n - 1 ? null : mean(xs.slice(i + 1 - n, i + 1))));
  const percent = (v, base) => (finite(v) && finite(base) && base > 0 ? 100 * (v / base - 1) : null);
  const eligible = (r) => r.selected === true && r.status === "PASS";
  const safe = (r) =>
    eligible(r) &&
    r.flags.length === 0 &&
    r.name &&
    finite(r.price) &&
    r.price > 0 &&
    r.trading === "1" &&
    r.industry !== "--" &&
    r.rank > 0 &&
    ["accruals", "leverage", "cfo"].every((k) => r.checks[k] === true);
  function decorate(r) {
    const { series: xs } = r;
    const full = xs.length > 0 && xs.every((v) => finite(v) && v > 0);
    const ma5 = moving(xs, 5),
      ma20 = moving(xs, 20);
    const above = (i, ma) => (finite(xs[i]) && finite(ma[i]) ? xs[i] >= ma[i] : null);
    const firstMove = full ? percent(xs.at(-1), xs[0]) : null;
    const over5 = above(xs.length - 1, ma5),
      over20 = above(xs.length - 1, ma20);
    const trend =
      over5 === null || over20 === null
        ? "缺数"
        : over5 && over20
          ? "双线上方"
          : !over5 && !over20
            ? "双线下方"
            : "均线之间";
    return {
      ...r,
      full,
      move: firstMove,
      ma5,
      ma20,
      over5,
      over20,
      trend,
      c: eligible(r),
      paper: !!safe(r),
      value: finite(r.blend3) ? 100 * r.blend3 : null,
      key: norm([r.id, r.name, r.altName].join(" ")),
    };
  }
  function order(items, field, sign = -1) {
    return [...items].sort((a, b) => {
      const x = a[field],
        y = b[field];
      if (x == null || y == null) return (x == null) - (y == null) || a.id.localeCompare(b.id);
      return (
        sign * (typeof x === "string" ? x.localeCompare(y, "zh-CN") : x - y) || a.id.localeCompare(b.id)
      );
    });
  }
  function coverage(items) {
    const n = (test) => items.filter(test).length;
    return {
      total: items.length,
      ranked: n((r) => r.rank != null),
      selected: n((r) => r.selected),
      c: n((r) => r.c),
      paper: n((r) => r.paper),
      full: n((r) => r.full),
      pass: n((r) => r.status === "PASS"),
      fail: n((r) => r.status === "FAIL"),
      unknown: n((r) => r.status === "UNKNOWN"),
      excluded: n((r) => r.status === "EXCLUDED"),
      up: n((r) => r.change > 0),
      down: n((r) => r.change < 0),
      flat: n((r) => r.change === 0),
      quoted: n((r) => finite(r.change)),
    };
  }
  function prepare(data) {
    const stocks = data.stocks.map(decorate);
    const byId = new Map(stocks.map((r) => [r.id, r]));
    const groups = new Map();
    for (const r of stocks) {
      if (!groups.has(r.industry)) groups.set(r.industry, []);
      groups.get(r.industry).push(r);
    }
    const sectors = order(
      [...groups].map(([id, items]) => {
        const count = coverage(items);
        const moves = items.map((r) => r.move);
        return {
          id,
          name: items[0].sector,
          ...count,
          items,
          median: median(moves),
          quality: median(items.map((r) => r.score)),
          pe: median(items.map((r) => r.pe).filter((v) => v > 0)),
          daily: median(items.map((r) => r.change)),
          share: count.ranked ? (100 * count.c) / count.ranked : null,
          best: order(
            items.filter((r) => r.paper),
            "rank",
            1
          )[0],
        };
      }),
      "ranked"
    );
    const full = stocks.filter((r) => r.full);
    const level = data.days.map((_, i) =>
      full.length ? (100 * sum(full.map((r) => r.series[i] / r.series[0]))) / full.length : null
    );
    const breadth = data.days.map((_, i) =>
      i < 4 || !full.length
        ? null
        : (100 * full.filter((r) => r.series[i] >= r.ma5[i]).length) / full.length
    );
    const auto = sectors.filter((g) => g.best).map((g) => g.best);
    return { stocks, byId, sectors, auto, level, breadth, counts: coverage(stocks) };
  }
  function search(stocks, query) {
    const q = norm(query);
    if (!q) return [];
    const priority = (r) =>
      r.id.split(".")[0] === q || norm(r.name) === q
        ? 0
        : r.id.startsWith(q) || norm(r.name).startsWith(q)
          ? 1
          : 2;
    return stocks.filter((r) => r.key.includes(q)).sort((a, b) => priority(a) - priority(b));
  }
  function screen(stocks, filters, watch) {
    const q = norm(filters.term);
    const tests = {
      all: () => true,
      watch: (r) => watch.includes(r.id),
      c: (r) => r.c,
      ready: (r) => r.paper,
      ranked: (r) => r.rank != null,
      value: (r) => r.selected,
      pass: (r) => r.status === "PASS",
      fail: (r) => r.status === "FAIL",
      unknown: (r) => r.status === "UNKNOWN",
      excluded: (r) => r.status === "EXCLUDED",
    };
    return order(
      stocks.filter(
        (r) =>
          tests[filters.pool](r) &&
          (!q || r.key.includes(q) || norm(r.sector).includes(q)) &&
          (!filters.sector || filters.sector === r.industry) &&
          (!filters.trend || r.trend === filters.trend) &&
          (!filters.min || (finite(r.score) && r.score >= filters.min)) &&
          (!filters.noRisk || !r.flags.length)
      ),
      filters.sort,
      filters.sign
    );
  }
  function budget(policy, capital, slots, tier) {
    if (
      !Number.isSafeInteger(capital) ||
      capital < policy.minCapital ||
      capital > policy.maxCapital ||
      !policy.slotOptions.includes(slots) ||
      !policy.tiers.includes(tier)
    ) {
      throw Error("请检查本金、持仓数量和仓位档位");
    }
    const limit = Math.min(10000 - policy.minCashBps, policy.maxNameBps * slots);
    const target = Math.min(tier * 100, limit);
    const cash = capital * 100;
    return { cash, limit, target, per: Math.floor((cash * target) / (10000 * slots)) };
  }
  function size(r, per, p) {
    if (!safe(r)) throw Error("缺少试算条件");
    const unit = Math.round(r.price * 100) * p.lot;
    if (!Number.isSafeInteger(unit) || unit <= 0) throw Error("价格精度无效");
    function cost(lots) {
      const amount = lots * unit;
      const fee = lots ? Math.max(p.minFeeCents, Math.ceil((amount * p.feeBps) / 10000)) : 0;
      const slip = Math.ceil((amount * p.slipBps) / 10000);
      return { amount, fee, slip, total: amount + fee + slip };
    }
    let lo = 0,
      hi = Math.floor(per / unit);
    while (lo < hi) {
      const mid = Math.ceil((lo + hi) / 2);
      if (cost(mid).total <= per) lo = mid;
      else hi = mid - 1;
    }
    return { r, lots: lo, shares: lo * p.lot, min: cost(1).total, ...cost(lo) };
  }
  function plan(policy, universe, capital, slots, tier) {
    const b = budget(policy, capital, slots, tier);
    const chosen = universe.slice(0, slots);
    if (new Set(chosen.map((r) => r.industry)).size !== chosen.length) throw Error("每行业限一个名额");
    const lines = chosen.map((r) => size(r, b.per, policy));
    const amount = sum(lines.map((l) => l.amount)),
      costs = sum(lines.map((l) => l.fee + l.slip));
    const cash = b.cash - amount - costs;
    if (cash * 10000 < b.cash * policy.minCashBps) throw Error("现金下限校验失败");
    return {
      ...b,
      lines,
      amount,
      costs,
      left: cash,
      actual: (100 * amount) / b.cash,
      filled: lines.filter((l) => l.lots).length,
    };
  }
  function curve(path, metric, initial) {
    if (metric === "exposure") return [0, ...path.weights.map((v) => v / 100)];
    if (metric === "budget") return [0, ...path.budgets];
    const nav = [initial, ...path.nav];
    if (metric === "drawdown") {
      let peak = initial;
      return nav.map((n) => {
        peak = Math.max(peak, n);
        return percent(n, peak);
      });
    }
    return nav.map((n) => n / initial);
  }
  function csv(rows) {
    const cell = (x) => {
      let s = String(x ?? "");
      if (typeof x === "string" && /^[\s\u0000-\u001f]*[=+@-]/.test(s)) s = "'" + s;
      return '"' + s.replaceAll('"', '""') + '"';
    };
    return "\ufeff" + rows.map((row) => row.map(cell).join(",")).join("\r\n");
  }
  function inspect(p, byId, book) {
    const validCash = Number.isSafeInteger(book.cash) && book.cash >= 0 && book.cash <= 100 * p.maxCapital;
    if (!validCash || book.items.length > Math.max(...p.slotOptions)) throw Error("请检查现金和股票数量");
    const seen = new Set();
    const lines = book.items.map(({ id, qty }) => {
      const r = byId.get(id);
      if (!r || seen.has(id) || !Number.isSafeInteger(qty) || qty <= 0 || qty > 100000000)
        throw Error("代码需唯一，股数必须是 1 至 1 亿的整数");
      seen.add(id);
      const value = finite(r.price) && r.price > 0 ? Math.round(r.price * 100) * qty : null;
      if (value !== null && !Number.isSafeInteger(value)) throw Error("金额超出精度范围");
      return { r, qty, value };
    });
    const complete = lines.every((l) => finite(l.value));
    const value = complete ? sum(lines.map((l) => l.value)) : null;
    const nav = complete ? book.cash + value : null;
    if (complete && (!Number.isSafeInteger(nav) || nav <= 0))
      throw Error("总资产必须大于零，且在可计算范围内");
    const sectors = new Map();
    const marks = lines.map((l) => {
      const r = l.r;
      const weight = complete ? l.value / nav : null;
      const issues = [...r.flags];
      if (!finite(l.value)) issues.push("缺少价格");
      if (weight !== null && weight > p.maxNameBps / 10000) issues.push("单股集中");
      if (r.status === "FAIL") issues.push("财务未过");
      if (r.status === "UNKNOWN" || r.status === "EXCLUDED") issues.push("财务需另评");
      if (!r.selected && r.status === "PASS") issues.push("未入估值前档");
      if (r.trend === "双线下方") issues.push("低于双均线");
      if (r.trend === "缺数") issues.push("均线缺数");
      if (r.issues.some((t) => t.includes("现金流下降"))) issues.push("利润与现金流背离");
      if (complete) sectors.set(r.sector, (sectors.get(r.sector) || 0) + l.value);
      return { ...l, weight, issues };
    });
    const groups = [...sectors]
      .map(([name, v]) => ({ name, weight: v / nav, over: v / nav > p.maxSectorBps / 10000 }))
      .sort((a, b) => b.weight - a.weight);
    const cashRatio = complete ? book.cash / nav : null;
    return {
      marks,
      complete,
      nav,
      value,
      cash: book.cash,
      cashRatio,
      groups,
      cashLow: complete && cashRatio < p.minCashBps / 10000,
      single: marks.filter((m) => m.issues.includes("单股集中")).length,
      unqualified: marks.filter((m) => !m.r.paper).length,
      weak: marks.filter((m) => m.r.trend === "双线下方").length,
    };
  }
  return {
    inspect,
    prepare,
    decorate,
    coverage,
    search,
    screen,
    plan,
    order,
    median,
    mean,
    percent,
    moving,
    csv,
    curve,
    norm,
  };
})();
if (typeof module !== "undefined" && module.exports) module.exports = Diagnosis;
