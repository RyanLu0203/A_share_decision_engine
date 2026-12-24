const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const root = path.join(__dirname, "../../src/ashare_decision_engine/interfaces/diagnosis_assets");
const board = fs.readFileSync(path.join(root, "research_board.js"), "utf8");
const focus = fs.readFileSync(path.join(root, "diagnosis_focus.js"), "utf8");

function setup(update = () => {}) {
  const day = "2025-12-09";
  const stock = { id: "A", industry: "Z", name: "Example", sector: "Industry" };
  const members = ["C", "B", "A", "D", "E"];
  const make = (fn) => Object.fromEntries(members.map((id) => [id, fn(id)]));
  const reports = make(() => ({
    state: "PAPER",
    monthlyC: true,
    dailyC: true,
    value: { score: 72 },
    timing: { low: 67, high: 73, known: 84, total: 90 },
    veto: [],
    gaps: [],
    waiting: [],
  }));
  const details = make((symbol) => ({ symbol, trade_date: day }));
  const opinions = make(() => ({ baseline: "PAPER", state: "PAPER", veto: [], gaps: [], waiting: [] }));
  const pulse = {
    total: 12,
    valid: 11,
    above: 2,
    rising: 3,
    series: [...Array(20).fill(65), 23],
    phase: "COOLING",
    consecutive: 1,
    atLeast: false,
    change: -42,
    name: "<Industry>",
  };
  const symbol = {
    industry: "Z",
    series: [...Array(20).fill(50), 80],
    phase: "WARMING",
    consecutive: 1,
    atLeast: false,
    change: 30,
    return5: -1.3,
    return20: -2.4,
    rank5: 90,
    rank20: 70,
    peers: 10,
  };
  const policy = { minPeers: 10, minCoverage: 0.8, fast: 5, slow: 20, low: 30, high: 70, move: 10 };
  const D = {
    date: "2025-11-30",
    focus: { monthly: members.map((symbol, i) => ({ symbol, points: 91 - i })), batch: 5, queue: [] },
    center: {
      market: { day },
      through: day,
      panel: "panel",
      observed: "asof",
      opinions,
      reports,
      details,
      policy: { minValue: 70, minTiming: 65, minimumTimingWeight: 84, maxMonthAge: 31 },
    },
    marketHeat: {
      policy,
      version: "industry-participation.v1",
      panel: "panel",
      through: day,
      observed: "asof",
      formation: "2025-11-30",
      days: Array(21).fill(day),
      status: "OBSERVED",
      sectors: { Z: pulse, S: { valid: 7, total: 11 } },
      stocks: { A: symbol, B: symbol },
      market: pulse,
    },
  };
  update(D);
  const news = { symbol: "A", day, news: { fingerprint: "abc", items: [] } };
  const AgentPanel = { labels: () => null, busy: {}, errors: {} };
  const Center = { stale: () => false, active: {}, errors: {} };
  const Stories = { get: () => news, paying: {}, pending: {}, errors: {}, modelErrors: {} };
  const str = (x) => String(x);
  const env = {
    D,
    Center,
    Stories,
    AgentPanel,
    exists: Number.isFinite,
    day: str,
    shortDay: str,
    pct: (v) => v + "%",
    num: str,
    U: { byId: new Map(members.map((id) => [id, { ...stock, id }])) },
    icon: () => "",
    go: () => "",
    star: () => "",
    stockLink: (s) => s.id,
    tag: str,
    tip: str,
    button: (a, t) => t,
    seg: (_a, opts, cur) => opts[cur],
    esc: (v) => String(v).replaceAll("<", "&lt;"),
    $: () => null,
    $$: () => [],
  };
  const [r, f] = vm.runInNewContext(board + "\n" + focus + "\n[ResearchBoard,FocusLists]", env);
  return { r, f, D, stock, reports, opinions, details, news, Center, Stories, AgentPanel };
}

test("the monthly priority names keep formation order and never inherit the timing sort", () => {
  const { f, D, reports, opinions, details, Center } = setup();
  const raw = JSON.stringify(D.focus);
  reports.A.timing.low = 82;
  opinions.B.state = "WAIT";
  opinions.B.waiting = ["evidence"];
  assert.deepEqual([...f.selected("PAPER")], ["A", "C", "D", "E"]);
  assert.deepEqual(
    [...f.priority()].map((x) => x.symbol),
    ["C", "B", "A", "D", "E"],
  );
  opinions.A.gaps = ["stale"];
  opinions.B.veto = ["hazard"];
  details.C.conflicts = { close_cny: true };
  Center.active.D = true;
  Center.errors.E = "failed";
  assert.deepEqual([...f.priority()], []);
  assert.equal(f.effective("A"), "UNVERIFIED");
  assert.equal(f.effective("B"), "VETO");
  assert.match(f.show(false), /暂时没有通过逐股复核/);
  assert.match(f.show(false), /12 月完整名单/);
  f.action("lensMonthlyMode", "short", false);
  assert.match(f.show(false), /暂无通过复核的公司/);
  assert.doesNotMatch(f.show(false), /data-stock=/);
  assert.equal(JSON.stringify(D.focus), raw);
  assert.equal(f.csv(true).length, 1);
  assert.equal(f.csv(false).length, D.focus.monthly.length+1);
  assert.deepEqual([...f.csv(false)[1].slice(0,5)],["2025-11-30","2025-12-09","全榜",1,"C"]);
});

test("an expired cohort is only a retrospective list and cannot launch a review", async () => {
  const { f, D } = setup((d) => {
    d.date = "2025-10-30";
  });
  D.session = "local";
  assert.deepEqual([...f.priority()], []);
  assert.deepEqual([...f.selected("PAPER")], []);
  await f.batch();
  assert.match(f.show(false), /月度回看/);
  assert.doesNotMatch(f.show(false), /核对下|月重点研究/);
});

test("the three-line summary exposes timing bounds, incomplete information and vetoes", () => {
  const { r, reports, opinions } = setup();
  const a = reports.A;
  const brief = (state, block = false, held = false, old = false) =>
    r.brief(a, opinions.A, state, block, held, old);
  assert.match(brief("PAPER"), /满足模拟条件/);
  assert.match(brief("PAPER"), /67–73/);
  assert.match(brief("PAPER", false, false, true), /当时 · 满足模拟条件/);
  assert.doesNotMatch(brief("PAPER", true), /满足模拟条件|价值达标|未触发否决/);
  assert.match(brief("UNVERIFIED", false, true), /证据不足/);
  assert.match(brief("SPECIAL"), /行业另评/);
  a.timing.low = 59;
  assert.match(brief("WAIT"), /还差 6 分/);
  a.value.score = null;
  assert.match(brief("WATCH"), /资料不足/);
  opinions.A.veto = ["<unsafe>"];
  assert.match(brief("VETO"), /风险否决/);
  assert.match(brief("VETO"), /&lt;unsafe>/);
  assert.doesNotMatch(brief("VETO"), /满足模拟条件|<unsafe>/);
});

test("news counts refer to events from the same archive, never duplicate titles or missing rows", () => {
  const { r, stock, news, AgentPanel, Stories } = setup();
  const html = () => r.strip(stock, false);
  assert.match(html(), /暂无判断/);
  news.news.items = Array(8).fill({});
  assert.match(html(), /未分析/);
  const result = { events: 4, counts: { 正向: 1, 负向: 0, 中性: 3, 不确定: 0 } };
  news.sentiment = { fingerprint: "wrong", result };
  assert.match(html(), /待核对/);
  news.sentiment.fingerprint = "abc";
  assert.match(html(), /正 1 · 负 0 · 中性 3/);
  news.sentiment.result.events = 8;
  assert.match(html(), /待核对/);
  AgentPanel.labels = () => ({ result: { ...result, events: 4 } });
  assert.match(html(), /正 1 · 负 0 · 中性 3/);
  Stories.modelErrors.A = "failure";
  assert.doesNotMatch(html(), /正 1/);
  AgentPanel.busy.A = "analyze";
  assert.match(html(), /分析中/);
  delete AgentPanel.busy.A;
  delete Stories.modelErrors.A;
  news.day = "other";
  assert.doesNotMatch(html(), /正 1/);
});

test("the proxy separates sector cooling from a strong stock with negative returns", () => {
  const { r, stock, Center } = setup();
  const html = r.strip(stock, false);
  assert.match(html, /降温 23/);
  assert.match(html, /升温 80/);
  assert.match(html, /-1.3%/);
  assert.match(html, /排名上升，近 5 日仍下跌/);
  assert.match(html, /5 日前 50/);
  assert.doesNotMatch(html, /NaN|undefined|Infinity/);
  assert.doesNotMatch(r.strip(stock, true), /升温 80/);
  assert.match(r.why({ valid: 10, total: 11 }, true), /排除本股/);
  assert.match(r.why({ valid: 11, total: 15 }), /覆盖/);
  assert.match(r.why(null), /行业归属/);
  assert.match(r.why({ valid: 9, total: 9 }), /至少需要/);
  assert.match(r.ranking(), /暂无合格行业/);
  r.sort("down");
  assert.match(r.ranking(), /&lt;Industry>/);
  Center.stale = () => true;
  assert.match(r.ranking(), /归档/);
  assert.match(r.strip(stock, false), /归档/);
  const output = r.exportHeat(stock);
  assert.equal(output.stock.peers, 10);
  assert.equal(output.sector.phase, "COOLING");
  const [observed,thin] = r.industryRows([{id:"Z"},{id:"S"}]);
  assert.equal(observed.heat,23);
  assert.equal(observed.heatChange,-42);
  assert.equal(thin.heat,null);
  assert.equal(thin.heatValid,7);
  assert.ok(!("stocks" in output || "sectors" in output));
});

test("a mismatched panel, membership, date or observation never borrows another score", () => {
  for (const field of ["panel", "formation", "observed", "through", "version"]) {
    const { r, stock } = setup((d) => (d.marketHeat[field] = "wrong"));
    assert.equal(r.exportHeat(stock).status, "MISMATCH");
    assert.doesNotMatch(r.strip(stock, false), /升温 80|降温 23/);
    assert.match(r.ranking(), /暂停展示/);
  }
});
