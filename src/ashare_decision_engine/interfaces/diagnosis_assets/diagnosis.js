const pages = {
  ...(D.center ? {find: Center.home} : {}),
  ...(D.workbench ? {paper: PaperReview.page, trials: TrialReview.page, health: Desk.health} : {}),
  home,
  sectors,
  pool,
  watch: pool,
  stock: D.center ? Center.stockPage : stock,
  plan: portfolio,
  review: reviewBook,
  history: historyPage,
  sources,
};
const listState = { pool: S.filters, watch: { ...EMPTY, pool: "watch" } };
let previousList = "pool",
  matches = [],
  highlight = 0;
function render(scroll = false, focusId = "") {
  charts = [];
  $("#tip").hidden = true;
  const oldY = window.scrollY,
    field = focusId ? document.getElementById(focusId) : null;
  const pos = field?.selectionStart;
  const scrolls = scroll ? [] : $$(".scroll").map((el) => el.scrollLeft);
  document.body.dataset.page = S.page;
  document.body.dataset.asof = D.sample
    ? "虚构样本"
    : S.page === "history" && H
      ? "历史研究 · " + H.asOf.slice(0, 10)
      : inCenter() ? "诊断日 · " + dateStamp() : "月末观察 · " + D.date;
  document.title = NAV[S.page] + " · A / SHARE 诊股研究台";
  shell();
  $("#content").innerHTML = pages[S.page]();
  if (D.center && S.page === "find") Center.mount();
  $$(".scroll").forEach((el, i) => (el.scrollLeft = scrolls[i] || 0));
  drawCharts();
  if (D.center) Candles.mount();
  if (D.workbench) Desk.mount();
  if (scroll) window.scrollTo(0, 0);
  else if (window.scrollY !== oldY) window.scrollTo(0, oldY);
  if (field) {
    const fresh = document.getElementById(focusId);
    fresh?.focus({ preventScroll: true });
    if (pos !== null && fresh?.setSelectionRange) fresh.setSelectionRange(pos, pos);
  }
}
function navigate(page, id = "", fromHash = false) {
  if (!Object.hasOwn(pages, page)) page = D.center ? "find" : "home";
  if (D.center && page === "stock" && id && !U.byId.has(id)) page = "find";
  if ($("#detail").open) $("#detail").close();
  menu(false);
  closeSearch();
  if (["find", "pool", "watch", "sectors", "home"].includes(S.page) && page === "stock") previousList = S.page;
  if (page === "stock" && U.byId.has(id)) {
    S.id = id;
    S.stockChart = "price";
    persist();
  }
  if (Object.hasOwn(listState, S.page)) listState[S.page] = S.filters;
  if (Object.hasOwn(listState, page)) S.filters = listState[page];
  S.page = page;
  if (D.center && page === "stock") Center.enter(S.id);
  const hash = "#" + page + (page === "stock" ? "/" + encodeURIComponent(S.id) : "");
  if (!fromHash && location.hash !== hash) window.history.pushState(null, "", hash);
  render(true);
}
function readRoute() {
  const [page, id] = location.hash.slice(1).split("/");
  navigate(page || (D.center ? "find" : "home"), id, true);
}
function menu(on) {
  document.body.classList.toggle("menuopen", on);
  $("#shade").hidden = !on;
}
function closeSearch() {
  const el = $("#matches");
  if (!el) return;
  el.hidden = true;
  $("#global").setAttribute("aria-expanded", "false");
  $("#global").removeAttribute("aria-activedescendant");
}
function searchResults() {
  const input = $("#global"),
    query = input.value.trim(),
    p = $("#matches");
  matches = (
    query
      ? M.search(U.stocks, query)
      : S.watch.length
        ? S.watch.map((id) => U.byId.get(id))
        : U.auto.length
          ? U.auto
          : U.stocks
  ).slice(0, 7);
  highlight = Math.min(Math.max(highlight, 0), Math.max(0, matches.length - 1));
  p.hidden = false;
  input.setAttribute("aria-expanded", "true");
  if (matches.length) input.setAttribute("aria-activedescendant", "result" + highlight);
  else input.removeAttribute("aria-activedescendant");
  p.innerHTML =
    `<div class="resulthead">${query ? "搜索结果" : S.watch.length ? "我的自选" : "本期样本"}<small>↑ ↓ 选择　回车查看</small></div>` +
    matches
      .map((r, i) =>
        button(
          "stock",
          `<b>${esc(r.name || r.id)}</b><span>${esc(r.id)}</span><small>${esc(r.sector)}</small>`,
          r.id,
          i === highlight ? "match on" : "match",
          "",
          `role="option" id="result${i}" aria-selected="${i === highlight}"`
        )
      )
      .join("") +
    (!matches.length ? '<div class="nomatch">本期主板样本未找到匹配股票</div>' : "");
}
function openPool(poolKey, sector = "") {
  listState.pool = { ...EMPTY, pool: poolKey, sector };
  if (S.page === "pool") S.filters = listState.pool;
  navigate("pool");
}
function toggleCompare(id) {
  if (S.compare.includes(id)) S.compare = S.compare.filter((x) => x !== id);
  else if (S.compare.length >= 3) showToast("最多同时对比 3 只股票");
  else S.compare.push(id);
  render();
}
function updateCapital(input, commit = true) {
  const amount = Number(input.value);
  if (!Number.isSafeInteger(amount) || amount < P.minCapital || amount > P.maxCapital) {
    if (!commit) return;
    input.value = S.capital;
    showToast("本金请输入 " + num(P.minCapital) + " 至 " + num(P.maxCapital) + " 的整数");
    return;
  }
  if (S.capital === amount) return;
  S.capital = amount;
  persist();
  // Preserve controls while typing and when blur precedes a tier click.
  $("#estimates").innerHTML = estimates(scenario());
}
function act(a, v) {
  if (D.workbench && a.startsWith("desk")) return Desk.act(a, v);
  if (D.center && a.startsWith("lens")) return Center.action(a, v);
  switch (a) {
    case "go":
      return navigate(v);
    case "menu":
      return menu(!document.body.classList.contains("menuopen"));
    case "close":
      return $("#detail").close();
    case "guide":
      return inCenter() ? Center.guide() : guide();
    case "print":
      return window.print();
    case "export":
      return exportRows(v);
    case "method":
      S.sourceTab = "methods";
      return navigate("sources");
    case "stock":
      return navigate("stock", v);
    case "proof":
      return evidence(v);
    case "pool":
      return openPool(v);
    case "sector":
      return openPool("all", v);
    case "backPool":
      return navigate(previousList);
    case "star": {
      const add = !S.watch.includes(v);
      S.watch = add ? [...S.watch, v] : S.watch.filter((id) => id !== v);
      persist();
      showToast((add ? "已加入自选" : "已移出自选") + (memoryOnly ? " · 仅本窗口有效" : ""));
      break;
    }
    case "tabPool":
      S.filters.pool = v;
      S.filters.page = 1;
      break;
    case "clearCompare":
      S.compare = [];
      break;
    case "compare":
      return compareStocks();
    case "comparePeer":
      S.compare = [S.id, v];
      return compareStocks();
    case "pick":
      return toggleCompare(v);
    case "resetPool":
      S.filters = { ...EMPTY, pool: "all" };
      break;
    case "clearIndustry":
      S.sectorQuery = "";
      S.sectorPage = 1;
      break;
    case "sort":
      S.filters.sign = S.filters.sort === v ? -S.filters.sign : -1;
      S.filters.sort = v;
      S.filters.page = 1;
      break;
    case "sectorSort":
      S.sectorDir = S.sectorSort === v ? -S.sectorDir : -1;
      S.sectorSort = v;
      S.sectorPage = 1;
      break;
    case "poolPage":
      S.filters.page = +v;
      return render(true);
    case "sectorPage":
      S.sectorPage = +v;
      return render(true);
    case "chart":
    case "stockChart":
    case "sourceTab":
    case "metric":
      S[a] = v;
      break;
    case "histScreen":
      S.histScreen = v;
      break;
    case "stepDay":
      S.dayIndex = Math.max(0, Math.min(H.days.length - 1, S.dayIndex + +v));
      break;
    case "jumpDay":
      return jumpDay(v);
    case "eventDay":
      S.dayIndex = H.context.findIndex((c) => c.signal_day === v);
      S.histScreen = "daily";
      return render(true);
    case "historyMode":
      S.historyMode = v;
      S.rule = "F2";
      break;
    case "histSlots":
    case "cost":
      S[a] = +v;
      S.eventIndex = 0;
      break;
    case "blocked":
      return blockedDialog(v);
    case "reviewPlan":
      return reviewPlan();
    case "resetBook":
      editedBook = null;
      return navigate("review");
    case "reviewEdit":
      return editBook();
    case "saveBook":
      return saveBook();
    case "emptyBook":
      return $$(".editrow").forEach((_, i) => clearLine(i));
    case "emptyBookLine":
      return clearLine(+v);
    case "addCustom":
      return addCustom(v);
    case "openCustom":
      S.mode = "custom";
      persist();
      return navigate("plan");
    case "replaceCustom":
      S.custom = S.custom.map((id) => (U.byId.get(id).industry === U.byId.get(v).industry ? v : id));
      return addCustom(v);
    case "copyPlan":
      if (S.custom.length)
        return modal(
          "替换我的试算名单",
          `<p>复制当前 ${S.slots} 只容量下的示例名单，将覆盖已有 ${S.custom.length} 个试算名额。自选保持不变。</p><div class="actions">${button("close", "取消")}${button("confirmCopy", "确认替换", "", "btn primary")}</div>`
        );
      return act("confirmCopy", "");
    case "confirmCopy":
      $("#detail").close();
      S.custom = U.auto.slice(0, S.slots).map((r) => r.id);
      S.mode = "custom";
      persist();
      break;
    case "remove":
      S.custom = S.custom.filter((id) => id !== v);
      persist();
      break;
    case "mode":
      S.mode = v;
      persist();
      break;
    case "tier":
    case "slots":
      S[a] = +v;
      persist();
      break;
    case "resetPlan":
      S.mode = "auto";
      S.tier = 75;
      S.slots = 8;
      S.capital = P.capital;
      persist();
      break;
    default:
      return;
  }
  render();
}
document.addEventListener("click", (e) => {
  const el = e.target.closest("button[data-action]");
  if (!e.target.closest(".searchbox")) closeSearch();
  if (el && !el.disabled) return act(el.dataset.action, el.dataset.v);
  if (e.target.closest("input,select,button,summary,label")) return;
  const row = e.target.closest("[data-stock]");
  if (row) return navigate("stock", row.dataset.stock);
  if (e.target === $("#detail")) {
    const r = e.target.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
      e.target.close();
  }
});
document.addEventListener("focusin", (e) => {
  if (e.target.id === "global") {
    highlight = 0;
    searchResults();
  } else if (!e.target.closest(".searchbox")) closeSearch();
});
document.addEventListener("keydown", (e) => {
  if (e.isComposing) return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k" && !$("#detail").open) {
    e.preventDefault();
    menu(false);
    $("#global").focus();
    $("#global").select();
    searchResults();
    return;
  }
  if (e.key === "Escape") {
    menu(false);
    closeSearch();
    $("#tip").hidden = true;
  }
  if (e.target.id === "capital" && e.key === "Enter") {
    e.preventDefault();
    e.target.blur();
  }
  if (e.target.id !== "global" || $("#matches").hidden) return;
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    highlight += e.key === "ArrowDown" ? 1 : -1;
    searchResults();
  }
  if (e.key === "Enter" && matches[highlight]) {
    e.preventDefault();
    navigate("stock", matches[highlight].id);
  }
});
function inputChange(input) {
  if (input.id === "capital") return updateCapital(input, false);
  if (input.classList.contains("bookcode")) {
    const r = lookupCode(input.value);
    $("small", input.parentElement).textContent = r ? r.name || r.id : input.value ? "未唯一匹配" : "";
  }
  if (input.id === "global") {
    highlight = 0;
    searchResults();
  }
  if (input.id === "poolQuery") {
    S.filters.term = input.value;
    S.filters.page = 1;
    render(false, input.id);
  }
  if (input.id === "sectorQuery") {
    S.sectorQuery = input.value;
    S.sectorPage = 1;
    render(false, input.id);
  }
}
document.addEventListener("input", (e) => {
  if (!e.isComposing) inputChange(e.target);
});
document.addEventListener("compositionend", (e) => inputChange(e.target));
document.addEventListener("change", (e) => {
  const input = e.target,
    value = input.value;
  if (input.dataset.pick) return toggleCompare(input.dataset.pick);
  if (input.id === "capital") return updateCapital(input);
  const filterKeys = {
    poolSelect: "pool",
    sectorSelect: "sector",
    scoreSelect: "min",
    trendSelect: "trend",
    hideRisk: "noRisk",
  };
  if (filterKeys[input.id]) {
    S.filters[filterKeys[input.id]] =
      input.id === "hideRisk" ? input.checked : input.id === "scoreSelect" ? +value : value;
    S.filters.page = 1;
  } else if (input.id === "mobileSort") {
    S.filters.sort = value;
    S.filters.sign = -1;
    S.filters.page = 1;
  } else if (input.id === "ruleSelect") S.rule = value;
  else if (input.id === "dayPick") {
    const i = H.context.findIndex((c) => c.signal_day === value);
    if (i < 0) {
      input.value = H.context[S.dayIndex].signal_day;
      return showToast("请选择档案中的交易日");
    }
    S.dayIndex = i;
  } else if (input.id === "eventSelect") S.eventIndex = +value;
  else return;
  render();
});
addEventListener("hashchange", readRoute);
addEventListener("beforeprint", drawCharts);
addEventListener("afterprint", drawCharts);
readRoute();
