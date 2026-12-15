/* Monthly evidence never changes on a daily refresh. The daily list is an ordering of
 * existing, validated reports. No local portfolio, API text or partial preview is a score. */
const FocusLists = (() => {
  const F = D.focus,
    L = D.center;
  const page = { month: 0, daily: 0 };
  const members = new Set(F.monthly.map((x) => x.symbol));
  let filter = "PAPER",
    running = null;
  function queued() {
    return F.queue
      .filter((id) => !L.details[id] && !Center.active[id] && !Center.errors[id])
      .slice(0, F.batch);
  }
  async function batch() {
    if (!D.session || running || Center.stale()) return;
    const ids = queued();
    running = { current: 0, total: ids.length };
    try {
      for (const id of ids) {
        if (Center.stale()) break;
        running.current++;
        patch(false);
        if (!L.details[id] && !Center.active[id]) await CenterNet.load(id, false);
      }
    } finally {
      running = null;
      patch(Center.stale());
    }
  }
  function launch(old) {
    if (!D.session || old || (!running && !queued().length)) return "";
    if (running) return tag("核对中 " + running.current + " / " + running.total, "blue");
    return button(
      "lensBatch",
      "核对下 " + queued().length + " 只",
      "",
      "link",
      "依次核对公开数据，不调用 DeepSeek",
    );
  }
  const effective = (id) => {
    const r = L.reports[id];
    if (!L.opinions || r?.state === "VETO" || r?.state === "SPECIAL") return r?.state;
    const g = L.opinions[id];
    if (!g || g.baseline !== r?.state || (g.state === "PAPER" && r.state !== "PAPER"))
      return "UNVERIFIED";
    return g.state;
  };
  function selected(state) {
    return Object.keys(L.details)
      .filter((id) => {
        const r = L.reports[id],
          d = L.details[id];
        return (
          members.has(id) &&
          !Center.active[id] &&
          !Center.errors[id] &&
          d?.symbol === id &&
          d.trade_date === L.market.day &&
          effective(id) === state &&
          (r?.state === "PAPER" || r?.state === "WAIT") &&
          r.monthlyC &&
          r.dailyC &&
          !r.veto.length &&
          !r.gaps.length &&
          exists(r.value.score) &&
          exists(r.timing.low) &&
          r.value.score >= L.policy.minValue &&
          r.timing.known >= L.policy.minimumTimingWeight &&
          (state === "WAIT" || (!r.waiting.length && r.timing.low >= L.policy.minTiming))
        );
      })
      .sort(
        (a, b) =>
          L.reports[b].timing.low - L.reports[a].timing.low ||
          L.reports[b].value.score - L.reports[a].value.score ||
          a.localeCompare(b),
      );
  }
  function control(key, items) {
    const max = Math.max(0, Math.ceil(items.length / F.batch) - 1);
    page[key] = Math.min(Math.max(0, page[key]), max);
    const p = page[key];
    return max
      ? `<div class="focusPage">${button("lensPage", icon("left", 14), key + "-", "iconbtn", "上一页", p ? "" : "disabled")}
      <span>${p + 1} / ${max + 1}</span>${button("lensPage", icon("right", 14), key + "+", "iconbtn", "下一页", p < max ? "" : "disabled")}</div>`
      : "";
  }
  function rows(key, items, old) {
    const monthly = key === "month",
      start = page[key] * F.batch;
    const html = items
      .slice(start, start + F.batch)
      .map((item, index) => {
        const id = monthly ? item.symbol : item,
          s = U.byId.get(id),
          r = L.reports[id],
          t = r.timing;
        const range = exists(t.score) ? num(t.score, 1) : num(t.low, 1) + "–" + num(t.high, 1);
        const label = Center.active[id]
          ? "核对中"
          : Center.errors[id]
            ? "核对失败"
            : {
                VETO: "风险否决",
                UNVERIFIED: "待核对",
                PAPER: "模拟候选",
                WAIT: "等待时机",
                WATCH: "观察",
                SPECIAL: "另评",
              }[effective(id)];
        const reason = monthly
          ? s.sector
          : filter === "WAIT"
            ? L.opinions?.[id]?.waiting[0] || r.waiting[0] || "等待复核"
            : `趋势 ${num(r.timing.parts.trend)} · 证据 ${t.known}/${t.total}`;
        const lead = monthly ? num(item.points, 1) : range;
        return `<div class="focusRow" data-stock="${esc(id)}">
        <span class="focusRank">${String(start + index + 1).padStart(2, "0")}</span>
        <div>${stockLink(s, true)}<small title="${esc(reason)}">${esc(id.slice(0, 6))} · ${esc(reason)}</small></div>
        <div class="focusStat"><b>${lead}</b><small>${monthly ? "估<span>值</span> " + num(s.value, 1) + " · 质<span>量</span> " + num(s.score, 1) : "价值 " + num(r.value.score, 1)}</small></div>
        ${monthly ? tag((old ? "当时" : "") + label, label === "风险否决" ? "bad" : label === "模拟候选" ? "good" : "") : tag(filter === "WAIT" ? "等条件" : t.known < t.total ? "有缺项" : "已核对", filter === "WAIT" || t.known < t.total ? "warn" : "good")}
        ${star(s)}
      </div>`;
      })
      .join("");
    if (html) return html;
    return `<div class="focusEmpty"><b>${monthly ? "本期没有通过月末条件的公司" : old ? "当日无匹配记录" : filter === "PAPER" ? "暂无满足全部条件的模拟候选" : "暂无等待时机的公司"}</b>
      <p>${monthly ? "缺少同行或财务证据时不补位。" : filter === "PAPER" ? "仅核对完整且各项达标时才入选，可切换至「等时机」查看差距。" : "未核对的股票不会参与排序。"}</p></div>`;
  }
  function body(old) {
    const paper = selected("PAPER"),
      wait = selected("WAIT");
    const daily = filter === "PAPER" ? paper : wait;
    const mNav = control("month", F.monthly),
      dNav = control("daily", daily);
    const history = old || D.sample;
    const staleMonth =
      (Date.parse(L.market.day) - Date.parse(D.date)) / 86400000 > L.policy.maxMonthAge;
    const label = history || staleMonth ? "月度回看" : "本月精选";
    const monthText = staleMonth
      ? "月末股票池已超过 " + L.policy.maxMonthAge + " 天，需更新"
      : "月末 C 组 · 估值与财务质量";
    const checked = Object.keys(L.details).filter(
      (id) => !Center.errors[id] && !Center.active[id],
    ).length;
    return `<section class="panel focusBox">
      <header><div><h2>${label} <small>${day(D.date)} 底稿</small></h2>
      <p>${monthText}</p></div>${button("lensFocusHelp", "入选规则 " + icon("right", 13), "", "link")}</header>
      <div class="focusLabels"><span>股票 / 行业</span><span>月度参考分</span><span>收盘判断</span></div>
      ${rows("month", F.monthly, old)}
      <footer><span>${num(F.monthly.length)} 只符合月末条件 · 仅供研究</span>${mNav}</footer>
    </section>
    <section class="panel focusBox focusDaily">
      <header><div><h2>${history ? "收盘回看" : "当日观察"} <small>${shortDay(L.market.day)} 收盘</small></h2>
        <p>${L.opinions ? "独立复核后，" : ""}按择时分下界排序</p></div>
        ${seg("lensFilter", { PAPER: "模拟候选 " + paper.length, WAIT: "等时机 " + wait.length }, filter, "按诊断状态切换")}</header>
      <div class="focusLabels"><span>股票 / ${filter === "WAIT" ? "等待条件" : "入选依据"}</span><span>择时分</span><span>证据</span></div>
      ${rows("daily", daily, old)}
      <footer><span>${num(L.market.total)} 只中 ${num(checked)} 只有逐股记录</span>${launch(old)}${dNav || button("lensFocusHelp", "查看范围 " + icon("right", 13), "", "link")}</footer>
    </section>`;
  }
  function show(old) {
    return `<div class="focusGrid" id="shortlists">${body(old)}</div>`;
  }
  function patch(old) {
    const place = $("#shortlists");
    if (place) place.innerHTML = body(old);
  }
  function action(a, v, old) {
    if (a === "lensFocusHelp")
      return modal(
        "两份名单，回答两个问题",
        `<div class="lensDocs">
    <h3>哪些公司值得本月持续跟踪？</h3>
    <p>${day(D.date)} 收盘的 C 组须在同行估值前档，现金流、应计和负债门槛通过，且名称、交易状态和财报完整。沿用价值模型中估值 ${F.valuation} 份、财务质量 ${F.quality} 份，按 ${F.valuation + F.quality} 份折成百分制。月榜不使用之后的行情。收盘判断另列，风险否决优先。</p>
    <h3>本次收盘有哪些条件已经满足？</h3>
    <p>当日列表只在上述范围内有同日逐股回执的公司中排序。月末和当日估值均在前档、价值至少 ${L.policy.minValue} 且风险通过，才进入时机检查。模拟候选须择时下界至少 ${L.policy.minTiming}，证据至少 ${L.policy.minimumTimingWeight}/90，趋势、市场、流动性与风险均达标。如有独立复核，模拟候选还须通过季度财务和数据一致性检查。未通过独立复核的公司不能递补。有明确等待条件的公司另列。核对中、失败、有争议、缺关键数据的股票都不补位。</p>
    <p>按择时下界、价值分从高到低排序，并列时按代码升序。区间保留未取得的权重。已归档的名单仅回顾当时的判断，显示日期以证据为准。</p>
    <p>预先按月榜靠前和价值门槛选择核对范围，不能当作全市场排名。情绪与 K 线标注均不参与原评分。${F.version}</p>
    ${button("lensMethod", "查看双评分及风险规则 " + icon("go", 14), "", "link")}</div>`,
      );
    if (a === "lensFilter") {
      filter = v;
      page.daily = 0;
    } else if (a === "lensPage") page[v.slice(0, -1)] += v.endsWith("+") ? 1 : -1;
    patch(old);
  }
  return { show, patch, action, selected, batch, effective };
})();
