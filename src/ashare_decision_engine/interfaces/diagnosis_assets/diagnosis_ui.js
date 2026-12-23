"use strict";
const D = JSON.parse(document.getElementById("archive").textContent);
const M = Diagnosis,
  P = D.policy,
  U = M.prepare(D),
  H = D.history,
  C = U.counts;
const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => [...root.querySelectorAll(s)];
const exists = Number.isFinite;
const esc = (v) =>
  String(v ?? "").replace(
    /[&<>"']/g,
    (s) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[s]
  );
const num = (v, n = 0) =>
  exists(v) ? v.toLocaleString("zh-CN", { minimumFractionDigits: n, maximumFractionDigits: n }) : "—";
const pct = (v, n = 2, sign = false) => (exists(v) ? (sign && v > 0 ? "+" : "") + num(v, n) + "%" : "—");
const ratio = (v, n = 2, sign = false) => (exists(v) ? pct(100 * v, n, sign) : "—");
const money = (v, n = 2) => (exists(v) ? "¥" + num(v, n) : "—");
const yi = (v) => (exists(v) ? num(v / 1e8, 2) + " 亿" : "—");
const day = (d) => (d ? esc(d.slice(0, 10)) : "—");
const shortDay = (d) => (d ? esc(d.slice(5, 10)).replace("-", "/") : "—");
const clock = (d) =>
  d ? new Date(Date.parse(d) + 8 * 3600000).toISOString().slice(0, 19).replace("T", " ") : "未载入";
const signed = (v, n = 2) =>
  `<span class="${v > 0 ? "up" : v < 0 ? "down" : "muted"}">${pct(v, n, true)}</span>`;
const inCenter = () => D.center && ((D.workbench && ["paper", "trials", "health"].includes(S.page)) || S.page === "find" || (S.page === "stock" && !S.monthly));
const dateStamp = () => inCenter() ? D.center.market.day : (S.page === "history" && H ? H.asOf.slice(0, 10) : D.date);
const HELP = {
  c: "估值取 B/P、E/P、经营现金流／市值三个行业分位的均值，再对估值前档应用财务门槛。质量分仅用于解释。估值与质量各占一半的是研究对照组 E。",
  quality:
    "按同行比较 ROE、应计比率、资产负债率和三年净利率波动。四项等权，分数越高代表同行中的相对质量越好。门槛与分数分开判断。",
  paper:
    "仅用月末收盘价演示整手预算。现金、个股和行业名额约束已计入，未校验真实持仓、流动性、相关性和次日成交。",
};
const icons = {
  home: "M3 4h7v7H3z M14 4h7v4h-7z M3 15h7v5H3z M14 12h7v8h-7z",
  sectors: "M3 18v-6h4v6z M10 18V5h4v13z M17 18V9h4v9z M2 21h20",
  pool: "M4 5h16M4 10h10M4 15h8M4 20h6M15 16l2 2 4-5",
  stock: "M15.6 15.6 21 21M3 10a7 7 0 1 0 14 0 7 7 0 1 0-14 0M5.7 10H8l1.3-3 2.1 6 1.3-3H15",
  trials: "M3 20h18M4 16l5-6 4 3 7-9M15 4h5v5",
  paper: "M3 7h18v13H3zM7 7V4h10v3M3 12h18M10 12v2h4v-2",
  health: "M3 3v18h18M5 13h4l2-7 3 11 2-6h5",
  plan: "M10 3a9 9 0 1 0 11 11H10z M14 2v8h8a9 9 0 0 0-8-8z",
  review: "M5 3h14v18H5z M9 7h6M9 11h5M9 15l2 2 5-5",
  history: "M3 4v5h5M4 8a9 9 0 1 1-.3 7M12 7v5l3 2",
  sources: "M4 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0M4 6v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0",
  star: "m12 3 2.8 5.6 6.2.9-4.5 4.4 1.1 6.1-5.6-2.9L6.4 20l1.1-6.1L3 9.5l6.2-.9z",
  go: "M4 12h16m-6-6 6 6-6 6",
  left: "m15 6-6 6 6 6",
  right: "m9 6 6 6-6 6",
  back: "M20 12H4m6 6-6-6 6-6",
  down: "m6 9 6 6 6-6",
  close: "M6 6l12 12M18 6 6 18",
  calendar: "M4 6h16v15H4zM4 10h16M8 3v5m8-5v5",
  search: "M16 16l5 5M3 10.5a7.5 7.5 0 1 0 15 0 7.5 7.5 0 1 0-15 0",
  filter: "M3 6h5m4 0h9M3 17h10m4 0h4M8 4h4v4H8zM13 15h4v4h-4z",
  print: "M7 8V3h10v5M7 17H3V8h18v9h-4M7 14h10v7H7zM17 11h1",
  download: "M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
  info: "M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 11v5m0-9v.5",
  ok: "m5 12 4 4L19 6",
  add: "M5 12h14M12 5v14",
  menu: "M3 5h18M3 12h18M3 19h18",
  trend: "M3 18l6-6 4 3 8-10M15 5h6v6",
  shield: "M12 3 4 6v6c0 5 6 8 8 9 2-1 8-4 8-9V6zM8 12l3 3 5-6",
  book: "M12 6Q7 3 3 5v14q4-2 9 1 5-3 9-1V5q-4-2-9 1v14",
  compare: "M3 7h17l-4-4m4 14H3l4 4M3 7l4 4m13 6-4-4",
  layers: "m12 3 10 5-10 5L2 8z M2 12l10 5 10-5 M2 16l10 5 10-5",
  alert: "M12 3 2 20h20zM12 9v4m0 3v.4",
  reset: "M3 4v5h5M4 8a9 9 0 1 1-.3 7",
  clock: "M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 7v5l3 2",
};
function icon(k, size = 17, filled = false) {
  return `<svg class="ico" width="${size}" height="${size}" viewBox="0 0 24 24" fill="${filled ? "currentColor" : "none"}" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[k] || icons.info}"/></svg>`;
}
const NAV = {
  find: "诊股首页",
  home: D.center ? "月末总览" : "研究总览",
  sectors: "行业观察",
  pool: "股票筛选",
  stock: "个股诊断",
  watch: "我的自选",
  plan: D.workbench ? "预算试算" : "模拟建仓",
  paper: "模拟账户",
  trials: "模型对照",
  health: "更新记录",
  review: "持仓体检",
  history: D.workbench ? "策略回放" : "策略复盘",
  sources: "数据与方法",
};
const EMPTY = {
  pool: "c",
  term: "",
  sector: "",
  min: 0,
  trend: "",
  sort: "value",
  sign: -1,
  noRisk: false,
  page: 1,
};
const KEY = "ashare.v1." + D.date + "." + (D.refs["monthly-quality"] || "sample");
let memoryOnly = false,
  saved = {};
try {
  saved = JSON.parse(localStorage.getItem(KEY) || "{}") || {};
} catch {
  memoryOnly = true;
}
const known = (xs) => (Array.isArray(xs) ? [...new Set(xs.filter((id) => U.byId.has(id)))] : []);
const customIds = known(saved.custom)
  .filter((id) => U.byId.get(id).paper)
  .slice(0, 8);
const defaultStock = U.auto[0] || U.stocks.find((r) => r.c) || U.stocks[0];
const S = {
  page: "home",
  id: U.byId.has(saved.id) ? saved.id : defaultStock.id,
  watch: known(saved.watch),
  custom: customIds.filter(
    (id, i, arr) => arr.findIndex((c) => U.byId.get(c).industry === U.byId.get(id).industry) === i
  ),
  compare: [],
  filters: { ...EMPTY },
  sectorQuery: "",
  sectorSort: "ranked",
  sectorDir: -1,
  sectorPage: 1,
  chart: "level",
  stockChart: "price",
  capital:
    Number.isSafeInteger(saved.capital) && saved.capital >= P.minCapital && saved.capital <= P.maxCapital
      ? saved.capital
      : P.capital,
  slots: P.slotOptions.includes(saved.slots) ? saved.slots : 8,
  tier: P.tiers.includes(saved.tier) ? saved.tier : 75,
  mode: saved.mode === "custom" ? "custom" : "auto",
  historyMode: H?.capped.length ? "capped" : "original",
  histScreen: "matrix",
  dayIndex: H
    ? Math.max(
        0,
        H.context.findIndex((c) => c.signal_day === H.events[0]?.signal)
      )
    : 0,
  histSlots: 8,
  cost: 1,
  metric: "nav",
  rule: "F2",
  eventIndex: 0,
  sourceTab: "audit",
};
function persist() {
  const { watch, custom, mode, capital, slots, tier, id } = S;
  try {
    localStorage.setItem(KEY, JSON.stringify({ watch, custom, mode, capital, slots, tier, id }));
  } catch {
    memoryOnly = true;
  }
}
function button(action, label, v = "", cls = "btn", title = "", extra = "") {
  return `<button type="button" class="${cls}" data-action="${action}" data-v="${esc(v)}" ${title ? `title="${esc(title)}" aria-label="${esc(title)}"` : ""} ${extra}>${label}</button>`;
}
const go = (page, label, cls = "link") => button("go", label, page, cls);
const tag = (text, kind = "") => `<span class="tag ${kind}">${esc(text)}</span>`;
const seg = (act, opts, cur, label = "切换视图") =>
  `<div class="seg" role="group" aria-label="${label}">${Object.entries(opts)
    .map(([k, v]) =>
      button(act, esc(v), k, String(cur) === k ? "on" : "", "", `aria-pressed="${String(cur) === k}"`)
    )
    .join("")}</div>`;
const star = (r) =>
  button(
    "star",
    icon("star", 17, S.watch.includes(r.id)),
    r.id,
    "iconbtn fav" + (S.watch.includes(r.id) ? " active" : ""),
    (S.watch.includes(r.id) ? "移出自选 " : "加入自选 ") + (r.name || r.id)
  );
const heading = (title, small = "", actions = "") =>
  `<div class="heading"><div><h1>${title}</h1>${small ? `<p>${small}</p>` : ""}</div><div class="actions">${actions}</div></div>`;
const cardTitle = (t, sub = "", right = "") =>
  `<div class="cardtitle"><div><h2>${t}</h2>${sub ? `<p>${sub}</p>` : ""}</div>${right}</div>`;
const tip = (t, kind = "") =>
  `<div class="callout ${kind}">${icon(kind === "warn" ? "alert" : "info", 16)}<div>${t}</div></div>`;
const empty = (t, s, b = "") =>
  `<div class="empty">${icon("layers", 29)}<h3>${t}</h3><p>${s}</p>${b}</div>`;
const stockLink = (r, compact = false) =>
  button(
    "stock",
    `<strong>${esc(r.name || r.id)}</strong>${compact ? "" : `<small>${esc(r.id)}</small>`}`,
    r.id,
    "stocklink"
  );
const stageLabel = () => (D.sample ? "虚构样本" : inCenter() ? "诊断日" : S.page === "history" && H ? "回测截止" : "月末快照");
function showToast(text) {
  const el = $("#toast");
  el.textContent = text;
  el.hidden = false;
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => (el.hidden = true), 3200);
}
function modal(title, body, cls = "") {
  const el = $("#detail");
  el.className = cls;
  el.innerHTML = `<div class="modalhead"><h2 id="detailTitle">${title}</h2>${button("close", icon("close", 20), "", "iconbtn", "关闭")}</div><div class="modalbody">${body}</div>`;
  if (!el.open) el.showModal();
  el.scrollTop = 0;
}
function shell() {
  const navItem = (k) =>
    button(
      "go",
      icon(k === "watch" ? "star" : k === "find" ? "search" : k, 19) +
        `<span>${NAV[k]}</span>` +
        (k === "watch" ? `<em>${S.watch.length}</em>` : ""),
      k,
      S.page === k ? "current" : "",
      "",
      S.page === k ? 'aria-current="page"' : ""
    );
  $("#side").innerHTML =
    `<div class="brand"><svg width="36" height="36" viewBox="0 0 38 38" aria-hidden="true"><path d="M2 32 16 5h6l-4 9-9 18z" fill="#3ed6bd"/><path d="m21 17 4-8 12 23h-8zM14 32l5-10 5 10z" fill="#ecf8fa"/></svg><div><b>A<span>/</span>SHARE</b><small>诊股研究台</small></div></div>
  <nav><h5>研究</h5>${(D.center ? ["find", "stock", "watch", "home", "sectors", "pool"] : ["home", "sectors", "pool", "stock", "watch"]).map(navItem).join("")}
  <h5>组合</h5>${(D.workbench ? ["paper", "trials", "plan", "review", "history"] : ["plan","review","history"]).map(navItem).join("")}
  <h5>管理</h5>${D.workbench ? navItem("health") : ""}${navItem("sources")}</nav>
  <div class="sidefoot">${button("guide", icon("book") + " 使用指南", "", "guidebtn")}<div class="offline"><i></i>${D.session ? "本机联网" : "本地离线"}<span>${D.workbench ? "V2" : D.center ? "V1.5" : "V1 Demo"}</span></div></div>`;
  $("#top").innerHTML = `${button("menu", icon("menu", 20), "", "iconbtn menubtn", "切换菜单")}
    <div class="searchbox">${icon("search", 18)}<input type="search" id="global" autocomplete="off" aria-label="搜索股票代码或名称" role="combobox" aria-expanded="false" aria-controls="matches" placeholder="搜索股票代码或名称"><kbd>⌘ K</kbd>
      <div id="matches" hidden role="listbox" aria-label="匹配的股票"></div></div>
    <div class="topright">${D.status === "PARTIAL" && S.page !== "history" ? button("go", "<i></i> 部分数据待核", "sources", "incomplete", "查看数据缺项") : ""}${button("go", icon("calendar", 16) + `<span>${stageLabel()}</span><b>${dateStamp().replaceAll("-", ".")}</b>`, "sources", "clockbtn", "查看研究时点与来源")}<i class="bar"></i>${button("guide", icon("info", 18) + "<span>研究说明</span>", "", "guidebtn", "研究说明")}</div>`;
  $("#mobile").innerHTML =
    (D.workbench ? ["find","stock","paper","trials"] : D.center ? ["find", "stock", "watch", "pool"] : ["home", "pool", "stock", "plan"])
      .map((k) => button("go", icon(k==="find"?"search":k==="watch"?"star":k, 19) + NAV[k], k, S.page === k ? "current" : ""))
      .join("") + button("menu", icon("menu", 19) + "更多");
  if (inCenter()) Center.header();
  $("#notice").hidden = !D.sample;
  $("#notice").textContent = "虚构数据示范 · 本页不含真实证券与实证结果";
  $("#footer").innerHTML =
    `<span>${icon("shield", 15)} 历史研究与预算试算 · 无实盘交易权限</span><span>${D.sample ? "虚构样本" : S.page === "history" && H ? "历史开发样本 " + dateStamp() : "资料核对 " + clock(D.center && S.page === "stock" && S.id ? AgentPanel.asOf(S.id) : D.center?.observed || D.asOf).slice(0, 10)}　·　A / SHARE ${D.workbench ? "V2" : D.center ? "V1.5" : "V1"}</span>`;
}
