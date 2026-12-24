/* Optional Chromium acceptance test for an offline single-stock archive. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { pathToFileURL } = require("node:url");
const { chromium } = require("playwright");

async function exercise(browser, file) {
  const page = await browser.newPage({
    offline: true,
    locale: "zh-CN",
    viewport: { width: 1440, height: 960 },
    acceptDownloads: true,
  });
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("request", (r) => {
    if (!/^(file|blob):/.test(r.url())) errors.push("external request");
  });
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (m) => {
    if (m.type() === "error") errors.push(m.text().slice(0, 100));
  });
  const find = (selector) => page.locator(selector);
  const click = (act, val, base = "#content") =>
    find(base + ' [data-action="' + act + '"]' + (val ? '[data-v="' + val + '"]' : ""))
      .first()
      .click();
  const fits = async () => {
    const [w, v] = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
    assert(w <= v, "viewport overflow " + w + " / " + v);
    assert.doesNotMatch(
      await find("#content").innerText(),
      /NaN|undefined|Infinity|\[object Object\]/,
    );
  };
  const search = async (q) => {
    await page.keyboard.press("Control+k");
    await find("#global").fill(q);
    await find("#global").press("Enter");
    await find(".lensHead").waitFor();
  };
  await page.goto(pathToFileURL(file).href);
  await find(".lensHero").waitFor();
  await page.goto(pathToFileURL(file).href + "#stock/not-a-member");
  await find(".lensHero").waitFor();
  const { symbol, name, ready, day, sample, firstOther } = await page.evaluate(() => {
    const ids = Object.keys(D.center.details);
    const symbol = ids[0] || D.stocks[0].id;
    return {
      symbol,
      name: D.stocks.find((s) => s.id === symbol).name,
      ready: ids.length,
      day: D.center.market.day,
      sample: D.sample,
      firstOther: D.stocks.find((s) => !D.center.details[s.id])?.id,
    };
  });
  await fits();
  await find("#shortlists").waitFor();
  assert.equal(await find(".focusBox").count(), 2);
  const ids = async () => find(".researchMonth [data-stock]").evaluateAll((rows) =>
    rows.map((r) => r.dataset.stock)
  );
  const month = await page.evaluate(() => ({
    priority: FocusLists.priority().map((item) => item.symbol),
    all: D.focus.monthly.map((item) => item.symbol),
    size: D.focus.batch,
  }));
  const first = month.priority.length ? month.priority : month.all;
  assert.deepEqual(await ids(), first.slice(0, month.size));
  if (first.length) {
    const csv = page.waitForEvent("download");
    await find(".researchMonth [data-action=export]").click();
    const data = fs.readFileSync(await (await csv).path(), "utf8").split("\r\n");
    assert.equal(data.length, first.length + 1);
    assert.match(data[0], /原月榜名次/);
    assert.ok(data[1].includes(first[0]) && data[1].includes(day));
  }
  if (await find('[data-action=lensMonthlyMode][data-v=all]').count()) {
    await click("lensMonthlyMode", "all");
    assert.deepEqual(await ids(), month.all.slice(0, month.size));
    if (month.all.length > month.size) {
      await click("lensPage", "month+");
      assert.deepEqual(await ids(), month.all.slice(month.size, 2 * month.size));
    }
    await click("lensMonthlyMode", "short");
    assert.deepEqual(await ids(), month.priority.slice(0, month.size));
  }
  for (const sort of ["down", "level", "change"]) {
    await click("lensHeatSort", sort);
    assert.equal(await find('#heatRank [aria-pressed=true]').getAttribute("data-v"), sort);
    if (await find("#heatRank .heatRow").count()) {
      await click("lensHeat");
      await find("#detail[open] .heatSheet").waitFor();
      assert.equal(await find("#detail .heatPath").count(), 1);
      await find("#detail .heatMethod summary").click();
      assert.match(await find("#detail").innerText(), /不计入选股评分/);
      await click("close", "", "#detail");
    }
    await fits();
  }
  await click("lensFilter", "WAIT");
  await fits();
  await click("lensFilter", "PAPER");
  if (ready > 6) {
    await click("lensMore");
    assert.equal(await find(".lensList [data-stock]").count(), Math.min(26, ready));
    await click("lensLess");
  }
  await find("#global").fill("missing-symbol-99999999");
  await find("#matches .nomatch").waitFor();
  await find("#global").fill(name || symbol);
  await click("lensSubmit");
  assert.match(await find(".lensHead").innerText(), new RegExp(symbol));
  await click("star", symbol);
  assert.equal(await find(".briefCard").count(), 3);
  assert.match(await find(".briefCard").allTextContents().then((text) => text.join("")), /入场时机.*投资价值.*风险检查/s);
  assert.equal(await find(".briefEvidence[open]").count(), 0);
  await find(".briefEvidence summary").first().click();
  assert.equal(await find(".briefEvidence[open] .lensScores").count(), 1);
  await find(".briefEvidence summary").first().click();
  await find(".moodOpen").click();
  assert.equal(await find(".moodFigures article").count(), 2);
  await fits();
  await find(".moodOpen").click();
  assert.equal(await find(".lensDimensions button").count(), 7);
  for (const period of ["day", "month", "year"]) {
    await click("lensChart", period);
    const available = await page.evaluate(
      (period) => Candles.part(U.byId.get(S.id), period)?.bars.length || 0,
      period,
    );
    if (available) {
      await find("#ohlcChart [data-bar]").first().waitFor();
      assert.equal(
        await find("#ohlcChart [data-bar]").count(),
        Math.min(available, { day: 60, month: 36, year: 50 }[period]),
      );
      assert.doesNotMatch(await find("#ohlcChart").innerHTML(), /NaN|undefined|Infinity/);
      await find("#ohlcChart").press("ArrowLeft");
      await fits();
    }
  }
  if (await find('[data-action="lensTab"][data-v="agent"]').count()) {
    await click("lensTab", "agent");
    assert.equal(await find(".agentQA article").count(), 5);
    assert.equal(await find('[data-action="lensAgentPaid"]').count(), 0);
    if (sample) {
      assert.match(await find(".agentEvents").innerText(), /虚构/);
      assert.doesNotMatch(await find(".agentEvents").innerText(), /confirm|计费一次/);
    } else {
      const counts = await page.evaluate(() => {
        const c = D.center;
        const m = c.agents?.[S.id];
        const old = c.research?.[S.id]?.sentiment;
        const docs = c.documents?.[S.id]?.sources || [];
        return [
          m && old?.result && old.fingerprint === m.fingerprint ? 1 : 0,
          docs.filter((s) => s.checks?.relatedSales).length,
        ];
      });
      assert.equal(await find(".eventComparison").count(), counts[0]);
      assert.equal(await find(".salesProof").count(), counts[1]);
      if (counts[0])
        assert.match(await find(".eventComparison").innerText(), /标题分类[\s\S]+事件研究/);
      if (counts[1]) assert.match(await find(".disclosurePDF").innerText(), /未经审计/);
    }
    await fits();
    await click("lensTab", "filing");
    assert.match(await find("#content").innerText(), /财报/);
    await fits();
  }
  await click("lensTab", "news");
  assert.equal(await find('[data-action="lensAnalyze"]').count(), 0);
  await fits();
  await click("lensTab", "overview");
  await click("lensChart", "relative");
  await find(".lensPlot .graph").first().waitFor();
  await click("lensFund");
  await find("#detail[open]").waitFor();
  await page.keyboard.press("Escape");
  await click("lensSource");
  assert.match(await find("#detail[open]").innerText(), /核对记录/);
  await page.keyboard.press("Escape");
  await click("lensMethod");
  assert.match(await find("#detail[open]").innerText(), /研究假设/);
  await page.keyboard.press("Escape");
  await click("lensTab", "scores");
  assert.equal(await find(".lensFactor").count(), 10);
  await click("lensTab", "events");
  assert.match(await find("#content").innerText(), /公告/);
  const pending = page.waitForEvent("download");
  await click("lensDownload");
  const download = await pending;
  const out = JSON.parse(fs.readFileSync(await download.path(), "utf8"));
  assert.equal(out.symbol, symbol);
  assert.equal(out.sample, sample);
  assert.equal(out.day, day);
  assert.equal(out.actionable, false);
  assert.equal(out.analysis.execution_authorized, false);
  assert.equal(out.analysis.historical_signal_authorized, false);
  assert.equal(out.analysis.policy_use_authorized, false);
  assert.equal(out.policy.newsWeight, 0);
  if (out.marketHeat.status === "OBSERVED") {
    assert.equal(out.marketHeat.through, day);
    assert.equal(out.marketHeat.execution_authorized, false);
    assert.ok(!("stocks" in out.marketHeat || "sectors" in out.marketHeat));
  }
  if (ready) assert.equal(out.detail.symbol, symbol);
  if (out.opinion) {
    assert.equal(out.opinion.answers.length, 5);
    assert.equal(out.opinion.newsWeight, 0);
  }
  await click("lensMonthly");
  await find(".lensMonthly").waitFor();
  await click("lensToday");
  await click("go", "sectors", "#side");
  await click("sectorSort", "heat");
  if (await find(".heatLink").count()) {
    await find(".heatLink").first().click();
    await find("#detail[open]").waitFor();
    await click("close", "", "#detail");
  }
  await click("sectorSort", "heatChange");
  const sectorsCsv = page.waitForEvent("download");
  await click("export", "sectors");
  const exportText = fs.readFileSync(await (await sectorsCsv).path(), "utf8");
  assert.match(exportText, /热度收盘日/);
  assert.ok(exportText.includes(day));
  await click("go", "find", "#side");
  await click("lensScope", "watch");
  assert.equal(await find(".lensList [data-stock]").count(), 1);
  await click("lensScope", "recent");
  assert.equal(await find(".lensList [data-stock]").count(), 1);
  if (firstOther) {
    await search(firstOther);
    assert.match(await find("#content").innerText(), /离线包未包含/);
  }
  for (const width of [1024, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await page.goto(pathToFileURL(file).href + "#find");
    await find(".lensHero").waitFor();
    await fits();
    await search(symbol);
    for (const tab of await page.evaluate(() =>
      Array.from(document.querySelectorAll('[data-action="lensTab"]'), (el) => el.dataset.v),
    )) {
      await click("lensTab", tab);
      await fits();
    }
  }
  await click("lensTab", "overview");
  await page.emulateMedia({ media: "print" });
  await page.pdf({ format: "A4", printBackground: true });
  assert.deepEqual(errors, []);
  await page.close();
  console.log("Single-stock center checked", day, ready, sample ? "fictional" : "observed");
}
(async () => {
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.CHROME_BIN || undefined,
  });
  try {
    assert(process.argv.length > 2, "provide generated HTML paths");
    for (const file of process.argv.slice(2)) await exercise(browser, file);
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
