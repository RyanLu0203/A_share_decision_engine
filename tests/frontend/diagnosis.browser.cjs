/* Optional Chromium smoke test for a generated sample or a full monthly archive. */
const assert = require("node:assert/strict");
const { pathToFileURL } = require("node:url");
const { chromium } = require("playwright");

async function exercise(browser, file) {
  const page = await browser.newPage({
    offline: true,
    locale: "zh-CN",
    viewport: { width: 1440, height: 960 },
    acceptDownloads: true,
  });
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("request", (r) => {
    if (!/^(file|blob):/.test(r.url())) errors.push("network request");
  });
  const find = (s) => page.locator(s);
  const click = (a, k, root = "#content") =>
    find(root + ' [data-action="' + a + '"]' + (k == null ? "" : '[data-v="' + k + '"]'))
      .first()
      .click();
  const nav = (k) => click("go", k, "#side");
  page.setDefaultTimeout(7000);
  await page.goto(pathToFileURL(file).href);
  await find(".marketplot .graph").waitFor();
  await click("chart", "breadth");
  const { code, hasArchive } = await page.evaluate(() => ({
    code: document.querySelector(".compact [data-stock]")?.dataset.stock,
    hasArchive: !!JSON.parse(document.querySelector("#archive").textContent).history,
  }));
  assert.ok(code, "Use a generated sample or a month with eligible, labelled stocks");
  await page.keyboard.press("Control+k");
  await find("#global").fill(code);
  await page.keyboard.press("Enter");
  await find(".stocktitle").waitFor();
  await click("proof");
  await find("#detail[open]").waitFor();
  await page.keyboard.press("Escape");
  await click("stockChart", "annual");
  await click("star", code);
  await click("addCustom", code);
  await click("mode", "auto");
  await find("#capital").fill("43000");
  await click("tier", 50);
  assert.equal(await find(".plancontrol [data-action=tier].on").innerText(), "50%");
  await click("slots", 5);
  await click("tier", 100);
  await find(".callout.warn").waitFor();
  const pending = page.waitForEvent("download");
  await click("export", "plan");
  const download = await pending;
  assert.equal(await download.failure(), null);
  await click("reviewPlan");
  await click("reviewEdit");
  await click("emptyBook", null, "#detail");
  await find(".bookcode").first().fill(code);
  await find(".bookqty").first().fill("123");
  await click("saveBook", null, "#detail");
  assert.equal(await find(".bookrows tbody tr").count(), 1);
  await nav("pool");
  await find("#scoreSelect").selectOption("80");
  await nav("watch");
  assert.equal(await find(".pooltable tbody tr").count(), 1);
  await nav("pool");
  await click("resetPool");
  await find("[data-pick]").nth(0).click();
  await find("[data-pick]").nth(1).click();
  await click("compare");
  assert.equal(await find("#detail .comparetable th").count(), 3);
  await page.keyboard.press("Escape");
  await nav("history");
  if (hasArchive) {
    await click("metric", "drawdown");
    await click("cost", 2);
    await click("histScreen", "daily");
    await click("jumpDay", "end");
    assert.match(await find("#content").innerText(), /2024-03-29/);
  } else assert.match(await find("#content").innerText(), /未载入历史账本/);
  await nav("sources");
  await click("sourceTab", "methods");
  await page.setViewportSize({ width: 390, height: 844 });
  for (const view of ["home", "stock", "plan", "pool"]) {
    await click("go", view, "#mobile");
    assert(await page.evaluate(() => document.body.scrollWidth <= innerWidth), view);
  }
  assert.deepEqual(errors, []);
}

(async () => {
  if (!process.argv[2]) throw Error("Pass the local HTML file path");
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN, headless: true });
  try {
    await exercise(browser, process.argv[2]);
    console.log("Offline diagnosis flow passed");
  } finally {
    await browser.close();
  }
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
