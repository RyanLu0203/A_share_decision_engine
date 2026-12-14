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
    ["B", "C"]
  );
  assert.equal(u.counts.quoted, 2);
  assert.equal(u.counts.full, 2);
  assert.equal(u.byId.get("C").move, null);
  assert.equal(u.level.at(-1), 120);
  assert.deepEqual(M.moving([1, 2, null, 3, 5], 2), [null, 1.5, null, null, 4]);
  assert.equal(M.median([1, 2, 3, 4, null]), 2.5);
  assert.deepEqual(
    M.search(u.stocks, "示例 ｂ").map((r) => r.id),
    ["B"]
  );
  const f = { sort: "score", sign: 1, pool: "all", term: "" };
  assert.equal(M.screen(u.stocks, f, []).at(-1).id, "C");
  assert.equal(M.screen(u.stocks, { ...f, min: 45 }, []).length, 2);
  assert.deepEqual(
    M.screen(u.stocks, { ...f, pool: "watch" }, ["B"]).map((r) => r.id),
    ["B"]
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
          p.lines.every((l) => l.total <= p.per && l.total <= 0.15 * p.cash && l.shares % 100 === 0)
        );
      }
  for (const val of [NaN, 0, 10.05, Infinity, 100000001])
    assert.throws(() => M.plan(policy, stocks, val, 5, 50));
  assert.throws(() => M.plan(policy, [stocks[0], stocks[0]], 10000, 5, 50));
  assert.throws(() => M.plan(policy, [row("x", { status: "FAIL" })], 10000, 5, 50));
});
test("paper holding audit admits excluded stocks but blocks missing prices and duplicates", () => {
  const u = M.prepare({
    stocks: [row("A", { status: "FAIL" }), row("B", { sector: "行业A" }), row("N", { price: null })],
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
    ])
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
    '\ufeff"\'=1","\'+SUM(""x"")","-3","\' -x","\'@y",""'
  );
});
