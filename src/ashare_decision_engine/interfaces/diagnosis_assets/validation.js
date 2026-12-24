"use strict";
const {
  report: R,
  development: D,
  standalone,
  session,
  live,
  edition,
} = JSON.parse(document.getElementById("data").textContent);
const root = session ? "/" : "./离线诊股.html";
const tabs = {
  overview: "跟踪总览",
  monthly: "每月复盘",
  ...(D ? { history: "历史对照" } : {}),
  news: "新闻样本",
  evidence: "核验记录",
};
const labels = {
  base: "基准",
  TECH: "严格择时",
  ENTER: "只择买点",
  NEWS: "新闻",
  TECH_NEWS: "新闻＋择时",
  TREND: "趋势",
  VOLUME: "量价",
  ZONES: "支撑压力",
  EXIT: "只择卖点",
};
const state = {
  page: Object.hasOwn(tabs, location.hash.slice(1)) ? location.hash.slice(1) : "overview",
  base: "R6",
  cost: 1,
  slots: 5,
  series: "TECH",
  line: "nav",
  month: R?.months.at(-1)?.month || "",
  period: D?.end.slice(0, 7),
};
// Only display settings survive an automatic refresh. No token or report enters history.
function restoreView(saved) {
  if (!saved || saved.page !== state.page) return;
  const allowed = {
    base: ["C", "R6"],
    cost: [1, 2],
    slots: [5, 8],
    line: ["nav", "dd"],
    series:
      state.page === "history"
        ? ["TECH", "ENTER", "EXIT", "TREND", "VOLUME", "ZONES"]
        : ["TECH", "ENTER", "NEWS", "TECH_NEWS"],
    month: R?.months.map((v) => v.month) || [],
    period: D?.monthly?.map((v) => v.month) || [],
  };
  for (const [key, values] of Object.entries(allowed)) {
    if (values.includes(saved[key])) state[key] = saved[key];
  }
}
if (session) restoreView(history.state?.view);
const $ = (id) => document.getElementById(id);
const esc = (v) =>
  String(v ?? "").replace(
    /[&<>"']/g,
    (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[m],
  );
const num = (v, n = 2) =>
  Number.isFinite(v)
    ? v.toLocaleString("zh-CN", { minimumFractionDigits: n, maximumFractionDigits: n })
    : "—";
const pct = (v, n = 2) => (Number.isFinite(v) ? num(v * 100, n) + "%" : "—");
const pp = (v, n = 2) => (Number.isFinite(v) ? (v > 0 ? "+" : "") + num(v * 100, n) : "—");
const ink = (v, format = pct) => `<span class="${v > 0 ? "up" : v < 0 ? "down" : ""}">${format(v)}</span>`;
const money = (v) => (Number.isFinite(v) ? "¥" + num(v) : "—");
const clock = (v) =>
  v
    ? new Intl.DateTimeFormat("zh-CN", {
        timeZone: "Asia/Shanghai",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
      }).format(new Date(v))
    : "—";
const label = (rule) => {
  let [a, ...rest] = rule.split("_");
  return a + " · " + labels[rest.join("_") || "base"];
};
const target = () => state.base + "_" + state.series;
const seg = (key, items) =>
  `<div class="seg">${Object.entries(items)
    .map(
      ([id, t]) =>
        `<button data-field="${key}" data-val="${id}" aria-pressed="${String(state[key]) === id}" class="${String(state[key]) === id ? "on" : ""}">${t}</button>`,
    )
    .join("")}</div>`;
const dropdown = (key, items, caption) =>
  `<label>${caption}<select data-sel="${key}">${Object.entries(items)
    .map(
      ([id, t]) =>
        `<option value="${esc(id)}" ${String(state[key]) === id ? "selected" : ""}>${esc(t)}</option>`,
    )
    .join("")}</select></label>`;
const monthsOf = (values) => Object.fromEntries([...values].reverse().map((d) => [d, d]));
const card = (name, value, sub = "", style = "") =>
  `<div class="card ${style}"><span>${name}</span><b>${value}</b><small>${sub}</small></div>`;
const panel = (heading, body, right = "", style = "") =>
  `<section class="panel ${style}"><div class="line"><h2>${heading}</h2>${right}</div>${body}</section>`;
const foot = (text) => `<p class="foot">${text}</p>`;
const pill = (text, mode = "pill") => `<span class="${mode}">${text}</span>`;
const next = (page, name) => `<button data-page="${page}">${name} →</button>`;
const row = (x, y) => `<div class="pair"><span>${x}</span><b>${y}</b></div>`;
const table = (head, values, emphasis = () => false) =>
  `<div class="scroll" tabindex="0"><table><thead><tr>${head.map((x) => `<th scope="col">${x}</th>`).join("")}</tr></thead><tbody>${values.map((cells, i) => `<tr class="${emphasis(i) ? "emph" : ""}">${cells.map((x) => `<td>${x}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
const stock = (sym, name) =>
  standalone
    ? esc(name) + "<small>" + esc(sym) + "</small>"
    : `<a href="${root}#stock/${encodeURIComponent(sym)}">${esc(name)} ↗</a><small>${esc(sym)}</small>`;

function controls() {
  const { page } = state;
  if (!R || page === "news" || page === "evidence") return "";
  const days =
    page === "monthly" && R.months.length
      ? dropdown("month", monthsOf(R.months.map((x) => x.month)), "月份")
      : "";
  return `<div class="bar"><div class="row">${seg("base", { C: "C 组", R6: "R6" })}
 ${page === "history" ? seg("slots", { 5: "5 个名额", 8: "8 个名额" }) : ""}
 ${days}${page === "monthly" ? "" : dropdown("series", Object.fromEntries((page === "history" ? ["TECH", "ENTER", "EXIT", "TREND", "VOLUME", "ZONES"] : ["TECH", "ENTER", "NEWS", "TECH_NEWS"]).map((k) => [k, labels[k]])), "对照")}</div>
 ${seg("cost", { 1: "标准成本", 2: "双倍成本" })}</div>`;
}
function show() {
  $("desk").href = $("back").href = standalone ? "#overview" : root;
  if (standalone) $("back").textContent = "返回总览";
  $("clock").textContent = (session ? "本机 · " : "离线 · ") + (R ? "截至 " + R.through : "等待登记");
  $("subtitle").textContent = R
    ? `V2.1　·　${R.start} 启动　·　每组 10 万元　·　${R.cumulative?.days || 0} 个交易日已结算`
    : "V2.1　·　C 组与 R6 独立研究账户";
  if (edition) $("subtitle").textContent += "　·　" + edition + " 版";
  $("tabs").innerHTML = Object.entries(tabs)
    .map(
      ([k, v]) =>
        `<button data-page="${k}" class="${k === state.page ? "on" : ""}" ${k === state.page ? 'aria-current="page"' : ""}>${v}</button>`,
    )
    .join("");
  $("controls").innerHTML = controls();

  const pages = { overview, monthly, history: development, news: eventsPage, evidence: evidencePage };
  $("main").innerHTML =
    R || state.page === "history"
      ? pages[state.page]()
      : panel(
          "等待首次登记",
          "<p>尚无可核验的模拟记录。页面保持可见时会检查公开行情。数据缺失时保留最后一次有效记录。</p>",
        );
  displayStatus(live);
  $("main").querySelectorAll(".plot").forEach(draw);
  document.querySelector('[data-act="csv"]').disabled = !$("main").querySelector("table");
  document.title = tabs[state.page] + " · 模拟验证" + (edition ? " " + edition : "") + " · A / SHARE";
}
function needsRefresh(previous, current) {
  if (!current) return false;
  if (current.receipt && current.receipt !== previous?.receipt) return true;
  return (
    !current.busy && (current.completed !== previous?.completed || current.opinions !== previous?.opinions)
  );
}
function progressText(status) {
  if (status?.phase === "PEERS") return "今日信号已登记。正在补充同行资料，已登记的名单和仓位保持不变。";
  if (status?.phase === "SIGNAL" && status.through && !status.registered)
    return "已结算至 " + status.through + "，正在核验下一交易日的信号。";
  if (status?.phase === "CLOSE") return "正在逐笔核对模拟成交、持仓和现金。完成前保留上一份账本。";
  return "正在核验公开行情和模拟账本，保留上一版结果。";
}
function reloadReview() {
  history.replaceState({ view: { ...state } }, "", location.href);
  location.reload();
}
function displayStatus(status, failure = false, pause = null) {
  const updates = $("updates");
  if (pause?.provider === "baostock") {
    const time = Date.parse(pause.retryAfter);
    const when = Number.isFinite(time) ? "访问受限，最早 " + clock(Math.ceil(time / 60000) * 60000) + " 再核验" : "访问状态异常";
    updates.innerHTML = `<div class="notice warn">BaoStock ${esc(when)}。未核验的收盘暂不结算。</div>`;
    return;
  }
  $("updates").innerHTML = "";
  const warning = status?.error || failure || ["BLOCKED", "PARTIAL"].includes(R?.latestRun?.status);
  if (warning)
    $("updates").innerHTML =
      `<div class="notice warn">最新核验未完成 · 上次有效数据保留。${esc(status?.reason || R?.latestRun?.reason || "请查看工作台数据状态。")}</div>`;
  if (R && !R.registered && !warning)
    $("updates").innerHTML =
      `<div class="notice warn">已结算至 ${R.through}，最近一次登记在 ${R.signal.day}。当日新信号尚未冻结。</div>`;
}
function change(page) {
  if (!Object.hasOwn(tabs, page)) return;
  state.page = page;
  if (page === "history" && state.series.includes("NEWS")) state.series = "TECH";
  if (page !== "history" && !["TECH", "NEWS", "TECH_NEWS", "ENTER"].includes(state.series))
    state.series = "TECH";
  if (location.hash !== "#" + page) history.replaceState(null, "", "#" + page);
  show();
  window.scrollTo(0, 0);
}
function download() {
  const safe = (s) => {
    let text = s.trim().replace(/\s+/g, " ");
    if (/^[=+\-@]/.test(text) && !/^[-+][0-9.,%]+$/.test(text)) text = "'" + text;
    return '"' + text.replaceAll('"', '""') + '"';
  };
  const lines = [
    [
      tabs[state.page],
      R?.through || "",
      state.base,
      state.cost === 1 ? "标准成本" : "双倍成本",
      state.page === "history" ? state.slots + " 个名额" : "5 个名额",
    ]
      .map(safe)
      .join(","),
  ];
  $("main")
    .querySelectorAll("table")
    .forEach((t) => {
      lines.push("", safe(t.closest(".panel")?.querySelector("h2")?.innerText || ""));
      for (const tr of t.rows) lines.push(Array.from(tr.cells, (x) => safe(x.innerText)).join(","));
    });
  const url = URL.createObjectURL(
    new Blob(["\uFEFF" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" }),
  );
  const el = document.createElement("a");
  el.href = url;
  el.download = `${tabs[state.page]}_${state.base}_${state.page === "monthly" ? state.month : R?.through || ""}.csv`;
  el.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}
document.addEventListener("click", (e) => {
  const el = e.target.closest("button");
  if (!el) return;
  const { page, field, val, act, month } = el.dataset;
  if (page) return change(page);
  if (field) {
    state[field] = ["cost", "slots"].includes(field) ? Number(val) : val;
    show();
    return;
  }
  if (month) {
    state.period = month;
    show();
    $("detailsMonth").scrollIntoView({ block: "nearest" });
    return;
  }
  if (act === "print") window.print();
  if (act === "csv") download();
});
document.addEventListener("change", (e) => {
  let k = e.target.dataset.sel;
  if (k) {
    state[k] = e.target.value;
    show();
    document.querySelector('[data-sel="' + k + '"]')?.focus({ preventScroll: true });
  }
});
window.addEventListener("hashchange", () => change(location.hash.slice(1)));
let resize;
window.addEventListener("resize", () => {
  clearTimeout(resize);
  resize = setTimeout(() => $("main").querySelectorAll(".plot").forEach(draw), 100);
});
let busy = false,
  timer;
async function refresh() {
  if (!session || busy || document.hidden) return;
  busy = true;
  clearTimeout(timer);
  let short = false;
  try {
    const r = await fetch("/local/refresh", {
      method: "POST",
      headers: { "X-Research-Session": session },
      cache: "no-store",
    });
    if (r.status === 403) {
      reloadReview();
      return;
    }
    if (!r.ok) throw Error();
    const p = await r.json(),
      v = p.validation;
    if (needsRefresh(live, v)) {
      reloadReview();
      return;
    }
    short = !!(p.busy || v?.busy);
    if (short) $("updates").innerHTML = '<div class="notice">' + esc(progressText(v)) + "</div>";
    else displayStatus(v, !!p.failure, p.sourcePause);
  } catch {
    $("updates").innerHTML = '<div class="notice warn">暂时无法连接本机工作台，仍可查看已载入的资料。</div>';
  } finally {
    busy = false;
    if (!document.hidden) timer = setTimeout(refresh, short ? 4500 : 60000);
  }
}
show();
if (session) {
  refresh();
  document.addEventListener("visibilitychange", refresh);
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) reloadReview();
  });
}
