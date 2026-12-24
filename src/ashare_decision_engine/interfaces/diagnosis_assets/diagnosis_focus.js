/* Monthly evidence never changes on a daily refresh. The daily list is an ordering of
 * existing, validated reports. No local portfolio, API text or partial preview is a score. */
const FocusLists = (() => {
  const F = D.focus,
    L = D.center;
  const page = { month: 0, daily: 0 };
  const members = new Map(F.monthly.map((x, i) => [x.symbol, i + 1]));
  const monthAge = (Date.parse(L.market.day) - Date.parse(D.date)) / 86400000;
  const expired = () => monthAge < 0 || monthAge > L.policy.maxMonthAge;
  let preferred = "auto",
    filter = "PAPER",
    running = null;
  function queued() {
    return F.queue
      .filter((id) => !L.details[id] && !Center.active[id] && !Center.errors[id])
      .slice(0, F.batch);
  }
  async function batch() {
    if (!D.session || running || Center.stale() || expired()) return;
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
    if (!D.session || old || expired() || (!running && !queued().length)) return "";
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
    if (!r) return "UNVERIFIED";
    if (r.state === "SPECIAL" || r.state === "VETO") return r.state;
    const g = L.opinions?.[id];
    if (r.veto?.length || g?.veto?.length || g?.state === "VETO") return "VETO";
    if (r.gaps?.length || g?.gaps?.length) return "UNVERIFIED";
    if (!L.opinions) return r.state;
    if (!g || g.baseline !== r.state) return "UNVERIFIED";
    if (g.state === "PAPER" && (r.state !== "PAPER" || g.waiting?.length)) return "UNVERIFIED";
    return g.state;
  };
  function selected(state) {
    if (expired() || !["WAIT", "PAPER"].includes(state)) return [];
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
          !d.conflicts?.close_cny &&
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
  // Current evidence gates the priority view; the original monthly scores and
  // ordering never change. Do not substitute an unchecked name to fill five rows.
  function priority(paper = selected("PAPER"), wait = selected("WAIT")) {
    const eligible = new Set([...paper, ...wait]);
    return F.monthly.filter((x) => eligible.has(x.symbol));
  }
  const stateLabels = {
    VETO: "风险否决",
    UNVERIFIED: "待核对",
    PAPER: "模拟候选",
    WAIT: "等待时机",
    WATCH: "观察",
    SPECIAL: "另评",
  };
  function verdict(id) {
    if (Center.active[id]) return { state: "UNVERIFIED", stamp: "核对中", next: "本次核对完成后再看" };
    if (Center.errors[id]) return { state: "UNVERIFIED", stamp: "核对失败", next: "需要重新核对" };
    const opinion = L.opinions?.[id];
    const state = effective(id);
    const report = opinion?.state === state ? opinion : L.reports[id];
    const next =
      state === "PAPER"
        ? "仅供模拟研究"
        : report?.veto?.[0] || report?.gaps?.[0] || report?.waiting?.[0] || "查看诊断依据";
    return { state, stamp: stateLabels[state], next };
  }
  function csv(short) {
    const list = short ? priority() : F.monthly;
    const history = Center.stale() || D.sample || expired();
    return [
      [
        "月末形成日",
        "收盘复核日",
        "名单",
        "原月榜名次",
        "代码",
        "简称",
        "行业",
        "同行估值名次",
        "同行样本",
        "月度分",
        "财务质量分",
        "诊断状态",
        "依据",
        "规则版本",
      ],
      ...list.map(({ symbol: id, points }) => {
        const s = U.byId.get(id);
        const { stamp, next } = verdict(id);
        return [
          D.date,
          L.market.day,
          short ? "优先" : "全榜",
          members.get(id),
          id,
          s.name,
          s.sector,
          s.rank,
          s.count,
          points,
          s.score,
          (history ? "当时" : "") + stamp,
          next,
          F.version,
        ];
      }),
    ];
  }
  function monthRows(items, history) {
    const start = page.month * F.batch;
    return items
      .slice(start, start + F.batch)
      .map((item, i) => {
        const id = item.symbol,
          s = U.byId.get(id);
        const { state, stamp, next } = verdict(id);
        const status =
          state === "PAPER" && !history
            ? "good"
            : state === "VETO"
              ? "bad"
              : state === "WAIT"
                ? "blue"
                : state === "UNVERIFIED"
                  ? "warn"
                  : "";
        const why = `同行估值第 ${num(s.rank)} / ${num(s.count)}`;
        return `<div class="researchRow" data-stock="${esc(id)}">
        <span class="researchRank" title="原月榜第 ${members.get(id)} 名">${String(start + i + 1).padStart(2, "0")}</span>
        <div class="researchName">${stockLink(s, true)}<small>${esc(id.slice(0, 6))}</small></div>
        <div class="researchThesis"><b title="${esc(s.sector)}">${esc(s.sector)}</b><small>${esc(why)}</small></div>
        <div class="researchGrade"><b>${num(item.points, 1)}</b><small>质量 ${num(s.score, 1)}</small></div>
        <div class="researchState" title="${esc(next)}">${tag((history ? "当时" : "") + stamp, status)}<small>${esc(next)}</small></div>
        ${star(s)}</div>`;
      })
      .join("");
  }
  function dailyRows(items) {
    const start = page.daily * F.batch;
    return items
      .slice(start, start + F.batch)
      .map((id) => {
        const s = U.byId.get(id),
          r = L.reports[id];
        const reason =
          filter === "WAIT"
            ? L.opinions?.[id]?.waiting?.[0] || r.waiting[0] || "待复核"
            : "条件已满足 · 只用于模拟";
        return `<div class="researchDailyRow" data-stock="${esc(id)}">
        <div>${stockLink(s, true)}<small>${esc(id.slice(0, 6))}</small></div>
        <span>价值 <b>${num(r.value.score, 1)}</b></span>
        <span>择时 <b>${ResearchBoard.range(r.timing)}</b></span>
        <span>${esc(reason)}</span>${star(s)}</div>`;
      })
      .join("");
  }
  function body(old) {
    const paper = selected("PAPER"),
      wait = selected("WAIT");
    const shortlist = priority(paper, wait);
    const staleMonth = expired();
    const fallback = preferred === "auto" && shortlist.length === 0;
    const mode = staleMonth || fallback || preferred === "all" ? "all" : "short";
    const monthly = mode === "short" ? shortlist : F.monthly;
    const daily = filter === "PAPER" ? paper : wait;
    const mNav = control("month", monthly),
      dNav = control("daily", daily);

    const history = old || D.sample || staleMonth;
    const checked = Object.keys(L.details).filter(
      (id) =>
        members.has(id) &&
        !Center.errors[id] &&
        !Center.active[id] &&
        L.details[id]?.symbol === id &&
        L.details[id]?.trade_date === L.market.day,
    ).length;
    const title = history
      ? "月度回看"
      : Number(L.market.day.slice(5, 7)) + (mode === "short" ? " 月重点研究" : " 月完整名单");
    const hint = history ? "仅回顾当时的证据。" : "只列月榜中通过逐股核对的公司。";
    const info =
      mode === "short" && !monthly.length
        ? `<div class="researchBlank"><h3>暂无通过复核的公司</h3><p>完整月榜保留所有月末入池公司。风险否决和证据不足不会进入重点名单。</p>${button("lensMonthlyMode", "查看完整月榜", "all", "btn secondary")}</div>`
        : `<div class="researchBlank">本期没有通过月末条件的公司</div>`;
    return `<section class="panel focusBox researchMonth">
      <header><div><h2>${title}</h2><p>${day(D.date)} 形成 · ${shortDay(L.market.day)} 收盘复核</p></div>
      ${staleMonth ? tag("归档 " + F.monthly.length + " 只", "warn") : seg("lensMonthlyMode", { short: (history ? "当时 " : "优先 ") + shortlist.length, all: "全榜 " + F.monthly.length }, mode, "月度名单")}</header>
      ${staleMonth ? tip("月末底稿超出 " + L.policy.maxMonthAge + " 天的可用窗口，只作历史回看。", "warn") : ""}
      ${!staleMonth && fallback && monthly.length ? tip("暂时没有通过逐股复核的优先公司，以下是月末入池名单。", "warn") : ""}
      <div class="researchLabels"><span>股票</span><span>行业 / 依据</span><span>月度分</span><span>收盘判断</span></div>
      ${monthRows(monthly, history) || info}
      <footer><span>月榜已查 ${checked} / ${F.monthly.length} 只</span>${launch(old)}${mNav}
        ${monthly.length ? button("export", icon("download", 13) + " 导出", mode === "short" ? "month_priority" : "month_all", "link", "导出当前名单所有页 CSV") : ""}
        ${button("lensFocusHelp", "入选规则 " + icon("right", 12), "", "link")}</footer>
    </section>
    <section class="panel pulseBox" id="heatRank">${ResearchBoard.ranking()}</section>
    <section class="panel focusBox focusDaily researchToday">
      <header><div><h2>${history ? "收盘回看" : "当日观察"} <small>${shortDay(L.market.day)} 收盘</small></h2><p>${hint} 按择时分下限排序。</p></div>
      ${seg("lensFilter", { PAPER: "模拟候选 " + paper.length, WAIT: "等时机 " + wait.length }, filter, "按诊断状态切换")}</header>
      ${dailyRows(daily) || `<p class="noTrades">${filter === "PAPER" ? "本期暂无满足全部入场条件的模拟候选。" : "本期暂无等待条件的公司。"}${filter === "PAPER" && wait.length ? button("lensFilter", "查看 " + wait.length + " 只等待时机的股票 " + icon("right", 12), "WAIT", "link") : ""}</p>`}
      ${dNav ? `<footer><span>只统计有逐股回执的月榜公司</span>${dNav}</footer>` : ""}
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
    <p>「优先」只展示全榜中逐股回执完整、通过当日价值和风险门槛且独立复核为模拟候选或等待时机的公司。每页最多 ${F.batch} 只，少于五只不补位。全榜保留原月末入池结果。两个视图都按原月度分排序，不能据此判断今天可以买入。</p>
    <h3>本次收盘有哪些条件已经满足？</h3>
    <p>当日列表只在上述范围内有同日逐股回执的公司中排序。月末和当日估值均在前档、价值至少 ${L.policy.minValue} 且风险通过，才进入时机检查。模拟候选须择时下界至少 ${L.policy.minTiming}，证据至少 ${L.policy.minimumTimingWeight}/90，趋势、市场、流动性与风险均达标。如有独立复核，模拟候选还须通过季度财务和数据一致性检查。未通过独立复核的公司不能递补。有明确等待条件的公司另列。核对中、失败、有争议、缺关键数据的股票都不补位。</p>
    <p>按择时下界、价值分从高到低排序，并列时按代码升序。区间保留未取得的权重。已归档的名单仅回顾当时的判断，显示日期以证据为准。</p>
    <p>预先按月榜靠前和价值门槛选择核对范围，不能当作全市场排名。情绪与 K 线标注均不参与原评分。${F.version}</p>
    ${button("lensMethod", "查看双评分及风险规则 " + icon("go", 14), "", "link")}</div>`,
      );
    if (a === "lensMonthlyMode") {
      if (!["short", "all"].includes(v)) return;
      preferred = v;
      page.month = 0;
    } else if (a === "lensFilter") {
      if (!["PAPER", "WAIT"].includes(v)) return;
      filter = v;
      page.daily = 0;
    } else if (a === "lensPage" && /^(month|daily)[+-]$/.test(v))
      page[v.slice(0, -1)] += v.endsWith("+") ? 1 : -1;
    patch(old);
    const controls = $$("#shortlists button");
    controls
      .find((b) => b.dataset.action === a && b.dataset.v === v && !b.disabled)
      ?.focus({ preventScroll: true });
  }
  return { show, patch, action, selected, priority, batch, effective, expired, csv };
})();
