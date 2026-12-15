const { test } = require("node:test");
const assert = require("node:assert/strict");
const M = require("../../src/ashare_decision_engine/interfaces/diagnosis_assets/diagnosis_model.js");
const policy = {
  slotOptions: [5, 8],
  lot: 100,
  feeBps: 3,
  minFeeCents: 500,
  slipBps: 5,
  maxNameBps: 1500,
  maxSectorBps: 3500,
  minCashBps: 1000,
  minCapital: 1000,
  maxCapital: 100000000,
  tiers: [0, 25, 50, 75, 100],
};
const row = (id, overrides = {}) => ({
  id,
  name: "示例" + id,
  series: [10, 11, 12],
  price: 10,
  trading: "1",
  checks: { cfo: true, accruals: true, leverage: true },
  status: "PASS",
  selected: true,
  issues: [],
  flags: [],
  industry: id,
  sector: "行业" + id,
  rank: 1,
  score: 50,
  blend3: 0.91,
  change: 1,
  ...overrides,
});
const stocks = Array.from({ length: 8 }, (_, i) => row("DEMO" + i));
test("value selection plus three gates, no 50/50 composite", () => {
  const pass = M.decorate(row("a", { score: 2 }));
  assert.equal(pass.value, 91);
  assert.equal(pass.c, true);
  assert.equal(pass.paper, true);
  assert.equal(M.decorate(row("b", { selected: false, score: 99 })).c, false);
  const risky = M.decorate(row("c", { flags: ["名称冲突"] }));
  assert.equal(risky.c, true);
  assert.equal(risky.paper, false);
  for (const status of ["UNKNOWN", "FAIL", "EXCLUDED"]) {
    assert.equal(M.decorate(row("d", { status })).paper, false);
  }
});
test("selection, membership, peer ties and gaps", () => {
  const a = row("A", { rank: 2 }),
    b = row("B", { rank: 1, industry: "A", sector: a.sector }),
    c = row("C", { score: null, series: [10, null, 12], change: null });
  const u = M.prepare({ stocks: [a, b, c], days: ["A", "B", "C"] });
  assert.deepEqual(
    u.auto.map((r) => r.id),
    ["B", "C"],
  );
  assert.equal(u.counts.quoted, 2);
  assert.equal(u.counts.full, 2);
  assert.equal(u.byId.get("C").move, null);
  assert.equal(u.level.at(-1), 120);
  assert.deepEqual(M.moving([1, 2, null, 3, 5], 2), [null, 1.5, null, null, 4]);
  assert.equal(M.median([1, 2, 3, 4, null]), 2.5);
  assert.deepEqual(
    M.search(u.stocks, "示例 ｂ").map((r) => r.id),
    ["B"],
  );
  const f = { sort: "score", sign: 1, pool: "all", term: "" };
  assert.equal(M.screen(u.stocks, f, []).at(-1).id, "C");
  assert.equal(M.screen(u.stocks, { ...f, min: 45 }, []).length, 2);
  assert.deepEqual(
    M.screen(u.stocks, { ...f, pool: "watch" }, ["B"]).map((r) => r.id),
    ["B"],
  );
});
test("integer cents, fees, lot cliffs and caps", () => {
  const a = M.plan(policy, stocks, 100000, 5, 75);
  assert.deepEqual(a, M.plan(policy, stocks, 100000, 5, 100));
  assert.equal(a.target, 7500);
  assert.equal(a.lines[0].lots, 14);
  assert.equal(a.lines[0].fee, 500);
  assert.equal(a.lines[0].slip, 700);
  const one = M.plan(policy, stocks, 10000, 5, 50);
  assert.equal(one.filled, 0);
  assert.equal(one.left, one.cash);
  assert.equal(one.lines[0].min - one.per, 550);
  const full = M.plan(policy, stocks, 100000, 8, 100);
  assert.equal(full.target, 9000);
  for (const amount of [1000, 10001, 105543, 99999999])
    for (const n of [5, 8])
      for (const t of policy.tiers) {
        const p = M.plan(policy, stocks, amount, n, t);
        assert.equal(p.left + p.amount + p.costs, p.cash);
        assert.ok(p.left >= 0.1 * p.cash);
        assert.ok(
          p.lines.every(
            (l) => l.total <= p.per && l.total <= 0.15 * p.cash && l.shares % 100 === 0,
          ),
        );
      }
  for (const val of [NaN, 0, 10.05, Infinity, 100000001])
    assert.throws(() => M.plan(policy, stocks, val, 5, 50));
  assert.throws(() => M.plan(policy, [stocks[0], stocks[0]], 10000, 5, 50));
  assert.throws(() => M.plan(policy, [row("x", { status: "FAIL" })], 10000, 5, 50));
});
test("paper holding audit admits excluded stocks but blocks missing prices and duplicates", () => {
  const u = M.prepare({
    stocks: [
      row("A", { status: "FAIL" }),
      row("B", { sector: "行业A" }),
      row("N", { price: null }),
    ],
    days: ["1", "2", "3"],
  });
  const audit = (items) => M.inspect(policy, u.byId, { cash: 1000, items });
  const a = audit([
    { id: "A", qty: 10 },
    { id: "B", qty: 20 },
  ]);
  assert.ok(a.cashLow);
  assert.equal(a.groups.length, 1);
  assert.ok(a.groups[0].over);
  assert.equal(a.single, 2);
  assert.equal(a.unqualified, 1);
  const broken = audit([
    { id: "A", qty: 1 },
    { id: "N", qty: 1 },
  ]);
  assert.equal(broken.nav, null);
  assert.equal(broken.marks[0].weight, null);
  assert.deepEqual(broken.groups, []);
  assert.throws(() =>
    audit([
      { id: "A", qty: 1 },
      { id: "A", qty: 1 },
    ]),
  );
  assert.throws(() => audit([{ id: "Z", qty: 1 }]));
  assert.throws(() => audit([{ id: "A", qty: 0 }]));
});
test("drawdown uses the initial mark, CSV protects formula prefixes", () => {
  const curve = M.curve({ nav: [900, 1200, 600] }, "drawdown", 1000);
  assert.ok(Math.abs(curve[1] + 10) < 1e-8);
  assert.equal(curve[3], -50);
  assert.equal(
    M.csv([["=1", '+SUM("x")', -3, " -x", "@y", null]]),
    '\ufeff"\'=1","\'+SUM(""x"")","-3","\' -x","\'@y",""',
  );
});

function loadResearch(file, name, globals) {
  const fs = require("node:fs");
  const vm = require("node:vm");
  const path = require("node:path");
  const source = fs.readFileSync(
    path.join(__dirname, "../../src/ashare_decision_engine/interfaces/diagnosis_assets", file),
    "utf8",
  );
  return vm.runInNewContext(source + "\n" + name, globals);
}

test("dated shortlist requires membership, a final matching review and the lower timing bound", () => {
  const day = "2026-01-21";
  const ids = [..."ABCDEFGHJKLMNOPQR"];
  const details = Object.fromEntries(ids.map((symbol) => [symbol, { symbol, trade_date: day }]));
  const reports = Object.fromEntries(
    ids.map((id) => [
      id,
      {
        dailyC: true,
        monthlyC: true,
        state: "PAPER",
        veto: [],
        gaps: [],
        waiting: [],
        value: { score: 85 },
        timing: { low: 70, high: 88, known: 84 },
      },
    ]),
  );
  reports.B.timing.low = 59;
  reports.C.value.score = 90;
  reports.D.veto.push("halted");
  reports.E.gaps.push("filing");
  details.F.trade_date = "2026-01-20";
  details.G.symbol = "I";
  reports.H.timing.known = 43;
  reports.J.monthlyC = false;
  reports.K.dailyC = false;
  reports.L.value.score = 42;
  reports.M.timing.low = 73;
  reports.N.state = "WAIT";
  reports.N.waiting = ["trend"];
  reports.N.timing.low = 40;
  reports.O.waiting = ["pending"];
  const D = {
    focus: { monthly: ids.slice(0, -1).map((symbol) => ({ symbol })) },
    center: {
      details,
      reports,
      market: { day },
      policy: { minTiming: 60, minValue: 65, minimumTimingWeight: 70 },
    },
  };
  const lists = loadResearch("diagnosis_focus.js", "FocusLists", {
    D,
    Center: { active: { P: true }, errors: { Q: "incomplete" } },
    exists: Number.isFinite,
  });
  assert.deepEqual([...lists.selected("PAPER")], ["M", "C", "A"]);
  assert.deepEqual([...lists.selected("WAIT")], ["N"]);
  D.center.opinions = {
    A: { baseline: "PAPER", state: "WAIT" },
    M: { baseline: "PAPER", state: "VETO" },
    C: { baseline: "PAPER", state: "PAPER" },
    N: { baseline: "WAIT", state: "PAPER" },
  };
  assert.deepEqual([...lists.selected("PAPER")], ["C"]);
  assert.deepEqual([...lists.selected("WAIT")], ["A"]);
  assert.equal(lists.effective("M"), "VETO");
  delete D.center.opinions;
  // A lagging report must leave the list as soon as the market day changes.
  D.center.market.day = "2026-01-22";
  assert.deepEqual([...lists.selected("PAPER")], []);
});

test("no fabricated charts from a close-only detail or from another trading day", () => {
  const s = { id: "DEMO1" },
    bar = { open_cny: "10", high_cny: "13", low_cny: "9", close_cny: "12" };
  const bars = { "2026-01-21": bar };
  const center = {
    market: { day: "2026-01-21" },
    details: { DEMO1: { bars } },
    rows: { DEMO1: { close: 12 } },
  };
  const charts = loadResearch("diagnosis_candles.js", "Candles", {
    D: { center },
    exists: Number.isFinite,
  });
  assert.equal(charts.part(s).bars.length, 1);
  assert.equal(charts.part(s).levels, null);
  for (const k of ["month", "year"]) assert.equal(charts.part(s, k), null);
  center.market.day = "2026-01-22";
  assert.equal(charts.part(s), null);
  bars[center.market.day] = { close_cny: 12 };
  assert.equal(charts.part(s), null);
});

function analysisFixture(previous = null) {
  const id = "DEMO1", day = "2026-01-21";
  const items = [{ id: 1, title: "虚构公告", time: day, kind: "notice", media: "示例", source: "demo" }];
  const news = { symbol: id, name: "示例", items, fingerprint: "f".repeat(64), cutoff: day + "T15:00:00+08:00" };
  const record = { news, detail: "d".repeat(64), sha: "c".repeat(64) };
  const c = { market: { day }, reports: { [id]: { state: "WAIT" } }, details: { [id]: { sha: record.detail } } };
  const snapshot = {
    symbol: id, request: "a".repeat(64), external: false, previous,
    public: { symbol: id, name: news.name, items: items.map((r) => ({ ...r })), facts: { closeDay: day } },
  };
  const S = { id, page: "stock" }, calls = [], messages = [];
  const AgentPanel = { busy: {}, errors: {}, saved: {}, labels: () => c.agents?.[id] };
  const perms = { actionable: false, execution_authorized: false, historical_signal_authorized: false, policy_use_authorized: false };
  const model = { sha: "b".repeat(64), request: snapshot.request, weight: 0, fingerprint: news.fingerprint };
  const result = { ...perms, newsWeight: 0, baseline: "WAIT" };
  const history = {
    ...perms, symbol: id, day, sha: "e".repeat(64), result, detail: record.detail,
    context: record.sha, documents: null, eventReceipt: model.sha,
  };
  const reply = { symbol: id, history, model };
  const runtime = {
    D: { session: "demo", center: c }, S, AgentPanel,
    Center: { active: {}, errors: {}, stale: () => false, patch: () => {} },
    Stories: { pending: {}, errors: {}, get: () => record },
    AbortSignal: { timeout: () => undefined },
    showToast: (text) => messages.push(text),
    fetch: async (path, opts) => {
      calls.push({ path, ...opts });
      const mode = opts.headers["X-Mode"];
      if (runtime.onRequest) runtime.onRequest(mode);
      return { ok: true, json: async () => (mode === "preview" ? snapshot : reply) };
    },
  };
  const net = loadResearch("diagnosis_research_online.js", "AgentNet", runtime);
  const key = net.key(id);
  return { id, runtime, c, record, snapshot, calls, messages, reply, net, run: () => net.call(id, "analyze", key) };
}

test("one intentional sentiment click validates locally and issues one digest-bound request", async () => {
  const { run, runtime, net, id, c, calls, snapshot, reply } = analysisFixture();
  await net.call(id, "paid");
  await net.call(id, "preview");
  await net.call(id, "analyze", "wrong-stock-or-old-view");
  assert.equal(calls.length, 0);
  await Promise.all([run(), run()]);
  await run();
  assert.deepEqual(calls.map((x) => x.headers["X-Mode"]), ["preview", "paid"]);
  assert.equal(calls[0].headers["X-Consent"], undefined);
  assert.equal(calls[1].headers["X-Consent"], "paid-public-research-v1");
  assert.equal(calls[1].headers["X-Request"], snapshot.request);
  for (const req of calls) {
    assert.equal(req.path, "/local/agent/" + id);
    assert.equal(req.method, "POST");
    assert.equal(req.body, undefined);
    assert.equal(req.redirect, "error");
    assert.equal(req.headers["X-Titles"], reply.model.fingerprint);
    assert.equal(req.headers["X-Detail"], reply.history.detail);
    assert.equal(req.headers["X-Context"], reply.history.context);
  }
  assert.equal(c.agents[id], reply.model);
  assert.equal(runtime.AgentPanel.saved[id], reply.history.sha);
  assert.equal(c.reports[id].state, "WAIT");
  assert.deepEqual(runtime.AgentPanel.errors, {});
});

test("a prior result is attached without payment, rejected and pending claims are terminal", async () => {
  const cached = analysisFixture({ error: null, sha: "b".repeat(64) });
  await cached.run();
  assert.deepEqual(cached.calls.map((x) => x.headers["X-Mode"]), ["preview", "save"]);
  assert(cached.calls.every((x) => !x.headers["X-Consent"]));
  assert.equal(cached.c.agents[cached.id], cached.reply.model);
  const validation = { code: "QUOTE", title: 1 };
  for (const [record, message] of [
    [{ error: "PENDING" }, /未重复调用/],
    [{ error: "VALIDATION" }, /没有记录具体失败项/],
    [{ error: "VALIDATION", validation, usage: { total_tokens: 15 } }, /第 1 条标题.*15 tokens/],
    [{ error: "TRANSPORT" }, /不.*重试/],
  ]) {
    const { run, calls, runtime, id } = analysisFixture(record);
    await run();
    assert.match(runtime.AgentPanel.errors[id], message);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].headers["X-Consent"], undefined);
    assert.deepEqual(runtime.AgentPanel.busy, {});
  }
});

test("changing stock, receipt, cutoff or input during the internal lookup cancels transmission", async () => {
  for (const change of [
    ({ runtime }) => { runtime.S.id = "DEMO2"; },
    ({ runtime }) => { runtime.S.page = "find"; },
    ({ runtime }) => { runtime.Center.stale = () => true; },
    ({ record }) => { record.sha = "0".repeat(64); },
    ({ record }) => { record.news.fingerprint = "0".repeat(64); },
    ({ c, id }) => { c.details[id].sha = "0".repeat(64); },
    ({ snapshot }) => { snapshot.public.items[0].title = "被替换的标题"; },
    ({ snapshot }) => { snapshot.request = "invalid"; },
    ({ snapshot }) => { delete snapshot.previous; },
    ({ snapshot }) => { snapshot.external = true; },
    ({ snapshot }) => { snapshot.public.facts.closeDay = "2026-01-20"; },
  ]) {
    const f = analysisFixture();
    f.runtime.onRequest = () => change(f);
    await f.run();
    assert.equal(f.calls.length, 1);
    assert.equal(f.calls[0].headers["X-Mode"], "preview");
    assert.equal(f.calls[0].headers["X-Consent"], undefined);
    assert.equal(f.c.agents, undefined);
  }
});

test("no retry on connection loss, malformed or mismatched event replies", async () => {
  for (const change of [
    () => { throw Error(); },
    ({ reply }) => { reply.history.context = "expired"; },
    ({ reply }) => { reply.model.request = "other"; },
    ({ reply }) => { reply.model.weight = 1; },
    ({ reply }) => { reply.history.result.actionable = true; },
  ]) {
    const f = analysisFixture();
    f.runtime.onRequest = (mode) => { if (mode === "paid") change(f); };
    await f.run();
    assert.deepEqual(f.calls.map((x) => x.headers["X-Mode"]), ["preview", "paid"]);
    assert.match(f.runtime.AgentPanel.errors[f.id], /不自动重试/);
    assert.equal(f.c.agents, undefined);
  }
});

test("unready, offline, stale or empty pages cannot submit sentiment", async () => {
  for (const change of [
    ({ runtime }) => { runtime.D.session = ""; },
    ({ runtime }) => { runtime.D.sample = true; },
    ({ runtime, id }) => { runtime.Center.active[id] = {}; },
    ({ runtime, id }) => { runtime.Stories.errors[id] = "error"; },
    ({ runtime }) => { runtime.Center.stale = () => true; },
    ({ record }) => { record.news.items = []; },
    ({ record }) => { record.detail = "old"; },
  ]) {
    const f = analysisFixture();
    change(f);
    await f.run();
    assert.equal(f.calls.length, 0);
  }
});

const levelTool = loadResearch("diagnosis_levels.js", "PriceLevels", {});
function chartPair() {
  const a = ["2025-01-08", 10, 12, 9, 9], b = ["2025-01-09", 10, 14, 8, 13];
  const days = [a[0], b[0]];
  const chart = {
    bars: [a, b], skipped: [], current: true, attribution: ["sina_day", "tencent_day"],
    levels: { anchor: a[0], pivot: 10, s1: 8, r1: 11, s2: 7, r2: 13 },
  };
  return { a, b, days, chart };
}

test("fixed first levels never move with the target close, next-session prices cannot leak back", () => {
  const { a, b, days, chart } = chartPair();
  assert.deepEqual({ ...levelTool.pivot(a) }, chart.levels);
  const view = () => levelTool.reference(chart, "day", days);
  const next = () => levelTool.reference(chart, "day", days, true);
  assert.equal(view().prices.r1, 11);
  assert.equal(view().source, "sina_day");
  assert.equal(next().prices.anchor, b[0]);
  assert.equal(next().source, "tencent_day");
  const ahead = next().prices.s1;
  b[4] = 8;
  assert.notEqual(ahead, next().prices.s1);
  assert.equal(view().prices.r1, 11);
  assert.equal(view().prices.s1, 8);
  b[2] = b[3] = b[4] = b[1] = 10;
  assert.equal(next(), null);
});

test("stale, inconsistent, missing and non-adjacent anchors are suppressed", () => {
  for (const mutate of [
    (x) => { x.chart.current = false; },
    (x) => { x.chart.levels.r1 = 1; },
    (x) => { x.chart.levels = null; },
    (x) => { x.chart.skipped = [x.a[0]]; },
    (x) => { x.days.splice(1, 0, "2025-01-08"); x.a[0] = "2025-01-06"; },
    (x) => { x.b[4] = NaN; },
    (x) => { x.days.push("2025-01-10"); },
  ]) {
    const sample = chartPair();
    mutate(sample);
    for (const next of [false, true])
      assert.equal(levelTool.reference(sample.chart, "day", sample.days, next), null);
  }
  const { a, days, chart } = chartPair();
  for (const [k, prior, far] of [["month", "2024-12-31", "2024-11-29"], ["year", "2024-12-31", "2023-12-29"]]) {
    a[0] = chart.levels.anchor = prior;
    assert.equal(levelTool.reference(chart, k, days).prices.r1, 11);
    assert.equal(levelTool.reference(chart, k, days, true), null);
    a[0] = chart.levels.anchor = far;
    assert.equal(levelTool.reference(chart, k, days), null);
  }
});

test("overnight gaps, misses, exact closes and intraday crosses are distinct", () => {
  const status = (op, hi, lo, cl, side, line = 10) =>
    levelTool.interaction(["2025-01-09", op, hi, lo, cl], side, line);
  assert.equal(status(9, 11, 8, 11, "s"), "opened");
  assert.equal(status(10, 11, 9, 11, "r"), "opened");
  assert.equal(status(11, 12, 10.01, 11, "s"), "missed");
  assert.equal(status(11, 12, 10, 10, "s"), "equal");
  assert.equal(status(11, 12, 9, 10.01, "s"), "returned");
  assert.equal(status(9, 11, 9, 10.01, "r"), "through");
  assert.equal(status(9, 10, 8, 9.99, "r"), "returned");
  assert.equal(status(11, 12, 10, 10, "s", 10 - 1 / 300), "missed");
  assert.equal(status(11, 12, 10, 10, "s", 10 + 1 / 300), "through");
});

test("twenty completed bars exclude the scored day, reject single-source and gapped windows", () => {
  const days = Array.from({ length: 21 }, (_, i) => "2025-01-" + String(i+1).padStart(2,"0"));
  const chart = { current: true, skipped: [], bars: days.map(d => [d, 10, 11, 9, 10]),
    attribution: days.map(() => "tencent_day+sina_day") };
  chart.bars[20] = [days[20], 10, 12, 8, 9.5];
  assert.equal(levelTool.channel(chart, days, false).high, 11);
  assert.equal(levelTool.channel(chart, days, true).high, 12);
  const tally = levelTool.statistics(chart, days);
  assert.equal(tally.n, 1);
  assert.equal(tally.results.pivot.s.returned, 1);
  assert.equal(tally.results.pivot.r.returned, 1);
  assert.equal(tally.results.half_range.r.returned, 1);
  chart.attribution[0] = "sina_day";
  assert.equal(levelTool.channel(chart, days, false), null);
  assert.equal(levelTool.statistics(chart, days).n, 0);
  chart.attribution[0] = "tencent_day+sina_day";
  chart.skipped = [days[12]];
  assert.equal(levelTool.channel(chart, days, true), null);
  assert.equal(levelTool.statistics(chart, days).n, 0);
});
