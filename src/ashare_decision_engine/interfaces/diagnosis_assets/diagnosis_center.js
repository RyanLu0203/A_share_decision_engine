/* Stock search and diagnosis routes. All modeled results are calculated in Python. */
const Center = (() => {
  const L = D.center,
    market = L.market,
    daily = L.rows,
    R = L.reports;
  const states = {
    VETO: ["风险回避", "bad"],
    SPECIAL: ["行业另评", ""],
    UNVERIFIED: ["待核对", "warn"],
    WATCH: ["继续观察", "blue"],
    WAIT: ["等待时机", "blue"],
    PAPER: ["模拟候选", "good"],
  };
  const titles = {
    VETO: "风险条件未通过",
    SPECIAL: "需使用行业专属模型",
    UNVERIFIED: "证据不足，暂缓判断",
    WATCH: "继续观察，价值条件未齐",
    WAIT: "价值达标，等待入场条件",
    PAPER: "满足模拟候选条件",
  };
  const links = {},
    active = {},
    recent = [],
    errors = {};
  const view = { tab: "overview", chart: "day", scope: "examples" };
  let displayCount = 6;
  const stored = () => Object.keys(L.details);
  const statusTag = (id) => tag(...states[FocusLists.effective(id)]);
  const score = (r) =>
    exists(r.score) ? num(r.score, 1) : exists(r.low) ? num(r.low, 1) + "–" + num(r.high, 1) : "—";
  const offline = !D.session;
  function archivedNotice() {
    if (D.session && D.workbench)
      return tip('<span class="deskExpiry" role="status">数据已归档，等待核对最新收盘。</span>', "warn");
    if (D.session && D.diary) return tip("该诊断已归档，刷新本页可检查最新收盘数据。", "warn");
    return tip("这是已归档的收盘诊断。请重新启动联网版核对最近交易日。", "warn");
  }
  function stale() {
    if (D.sample) return false;
    const cutoff = Date.parse(L.through + "T15:30:00+08:00") + 86400000;
    return Date.now() >= cutoff;
  }
  // Keep an open review from silently crossing the next Shanghai cutoff.
  if (!D.sample && !stale()) {
    const remaining = Date.parse(L.through + "T15:30:00+08:00") + 86400000 - Date.now();
    setTimeout(
      () => {
        if (!stale()) return;
        if (S.page === "stock") patch(S.id);
        if (S.page === "find") FocusLists.patch(true);
        if (S.page === "find" && !$(".lensExpiry"))
          $(".lensHero")?.insertAdjacentHTML(
            "afterend",
            '<div class="lensExpiry">' +
              archivedNotice() +
              "</div>",
          );
      },
      Math.max(0, Math.min(remaining + 250, 2147483647)),
    );
  }
  function header() {
    const target = $("#top .topright");
    target.innerHTML = `${button("lensMethod", icon("layers", 16) + " 诊断规则", "", "guidebtn")}<i class="bar"></i>
      ${button("lensSource", icon("calendar", 16) + `<span>${stageLabel()}</span><b>${dateStamp().replaceAll("-", ".")}</b>`, "", "clockbtn")}`;
    if (S.page === "find")
      $("#top .searchbox").insertAdjacentHTML(
        "beforebegin",
        `<div class="lensCrumb">${icon("search", 19)} 单股诊断 <i></i><span>沪深主板</span></div>`,
      );
  }
  function mount() {
    const box = $("#top .searchbox");
    $("#lensInput").append(box);
    box.querySelector("#global").placeholder = "输入股票名称或代码";
    box.insertAdjacentHTML(
      "beforeend",
      button("lensSubmit", "开始诊断 " + icon("go", 18), "", "btn primary"),
    );
  }
  function enter(id) {
    S.monthly = false;
    view.tab = "overview";
    view.chart = D.session || Candles.part(U.byId.get(id)) ? "day" : "trend";
    const i = recent.indexOf(id);
    if (i >= 0) recent.splice(i, 1);
    recent.unshift(id);
    if (!offline && !stale() && !D.workbench?.reviews[id] && !L.agents?.[id] && !L.checklists?.[id]) CenterNet.load(id, false);
  }
  function patch(id) {
    if (S.page === "find") {
      FocusLists.patch(stale());
      const tr = $$(".lensList [data-stock]").find((row) => row.dataset.stock === id);
      if (tr) {
        tr.cells[3].textContent = score(R[id].value);
        tr.cells[4].textContent = score(R[id].timing);
        tr.cells[5].innerHTML = errors[id] ? tag("核对失败", "warn") : statusTag(id);
      }
      return;
    }
    if (S.page !== "stock" || id !== S.id || S.monthly) return;
    charts = [];
    $("#tip").hidden = true;
    $("#content").innerHTML = stockPage();
    drawCharts();
    Candles.mount();
  }
  function scopeExamples(ready) {
    const examples = [];
    for (const k of ["PAPER", "WAIT", "VETO", "SPECIAL", "UNVERIFIED", "WATCH"]) {
      const found = ready.find((id) => FocusLists.effective(id) === k);
      if (found) examples.push(found);
    }
    return Array.from(new Set([...examples, ...ready]));
  }
  function scope() {
    const ids = scopeExamples(stored().length ? stored() : Object.keys(R));
    return view.scope === "recent" ? recent : view.scope === "watch" ? S.watch : ids;
  }
  const curves = U.stocks.map((r) => daily[r.id].tech?.index).filter(Boolean);
  const plot = market.days.map((_, i) => M.mean(curves.map((r) => r[i])));
  function home() {
    const m = market,
      known = stored(),
      t = scope();
    const sub = D.sample
      ? "虚构数据用于体验。不会查询真实证券。"
      : offline
        ? `${num(m.total)} 只基础报告 · ${known.length} 只附逐股核对记录`
        : "选定股票后并发核对公开行情、估值、两融、资金与公告。";
    const examples = known.length ? scopeExamples(known) : U.auto.map((r) => r.id);
    const cases = [...Object.keys(L.agents || {}), ...Object.keys(L.checklists || {})].filter(
      (id) => AgentPanel.evidence(id),
    );
    const pres = [...new Set([...cases.slice(0, 1), ...(D.workbench ? Object.keys(D.workbench.reviews).sort((a,b)=>D.workbench.reviews[b].dossier.eventCount-D.workbench.reviews[a].dossier.eventCount).slice(0,1) : []), ...examples])].slice(0, 4);
    const rows = t
      .slice(0, displayCount)
      .map((id) => {
        const s = U.byId.get(id),
          o = daily[id],
          r = R[id];
        return `<tr data-stock="${esc(id)}"><td>${stockLink(s)}</td><td>${num(o.close, 2)}<small>${signed(o.daily)}</small></td><td>${spark(o.tech?.index || [])}</td>
            <td>${score(r.value)}</td><td>${score(r.timing)}</td><td>${active[id] ? tag("核对中", "warn") : errors[id] ? tag("核对失败", "warn") : statusTag(id)}</td><td>${star(s)}</td></tr>`;
      })
      .join("");
    const tile = (name, val, note) =>
      `<div><small>${name}</small><b>${val}</b><p>${note}</p></div>`;
    return `<section class="lensHero researchHero"><div class="lensQuestion">
      <div class="lensStamp">${D.sample ? "虚构样本" : offline ? "离线快照" : "本机查询"}<i></i>${day(m.day)} 收盘</div>
      <h1>股票研究台 <small class="researchVersion">V2.2</small></h1></div>
      <div id="lensInput"></div>
      <div class="boardTape"><div><small>主板样本 · 60 日</small><b>${signed(medianReturn(), 2)}</b></div>${sparkHero(plot)}</div>
      </section>
      ${stale() ? archivedNotice() : ""}
      ${m.issues.length ? tip("市场评分暂停。" + esc(m.issues.join("。")) + "。", "warn") : ""}
      ${FocusLists.show(stale())}
      ${D.workbench ? Desk.status() : ""}
      <div class="researchHints"><span>${sub}</span><div>${pres.map((id) => button("stock", esc(U.byId.get(id).name || id) + (cases.includes(id) ? " · 研究五问" : ""), id, "link")).join("")}</div></div>
      <section class="panel lensWeather">
       ${tile("当日上涨占比", pct(m.dailyUp, 1), num(m.quoted) + " 只有效行情")}
       ${tile("20 日均线上方", pct(m.breadth20, 1), "五个交易日前 " + pct(m.priorBreadth, 1))}
       ${tile("60 日均线上方", pct(m.breadth60, 1), "样本中位涨跌 · 20 日 " + signed(m.median20, 1))}
       ${tile("市盈率中位数", num(m.positivePE, 2) + " 倍", num(m.peN) + " 只正市盈率样本")}
       ${tile("中债 10 年期", pct(m.cn, 2), "美债 10 年期 " + pct(m.us, 2) + " · " + shortDay(m.days.at(-2)))}
      </section>
      <div class="lensLower">
       <section class="panel flush lensList">${cardTitle("查看诊断", "", seg("lensScope", { examples: "案例", recent: "最近查看", watch: "我的自选" }, view.scope))}
       ${rows ? `<div class="scroll"><table><thead><tr><th>股票</th><th>收盘</th><th>60 日走势</th><th>价值分</th><th>择时分</th><th>研究判断</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : empty("这里还没有股票", "搜索股票后可在这里继续查看。", button("lensInput", "搜索股票"))}
       <div class="lensNote"><span>${view.scope === "examples" ? "按判断类型展示，顺序与收益无关。" : ""}缺项以区间显示。</span>
       ${t.length > displayCount ? button("lensMore", displayCount + 20 >= t.length ? "展开全部 " + num(t.length) + " 只" : "再看 20 只", "", "link") : ""}
       ${displayCount > 10 && t.length > 6 ? button("lensLess", "收起列表", "", "link") : ""}
       ${go("pool", "月末股票池 " + icon("go", 15))}</div></section>
       <section class="panel lensHow">${cardTitle("如何读这份诊断")}
       ${[
         ["01", "先看投资价值", "按诊断日市值重算同行估值，结合财务质量、成长与行业景气。"],
         ["02", "再看入场条件", "核对趋势、市场环境、行业动量和资金行为，列出尚未满足的条件。"],
         ["03", "最后检查风险", "交易状态、财务门槛和流动性可以否决高分。证据不足时暂停判断。"],
       ]
         .map(([n, t, b]) => `<div><b>${n}</b><article><h3>${t}</h3><p>${b}</p></article></div>`)
         .join("")}
       <footer>${button("lensMethod", "评分规则 " + icon("go", 14), "", "link")}${button("lensSource", "数据与时间 " + icon("go", 14), "", "link")}</footer>
       </section></div>`;
  }
  function medianReturn() {
    return exists(plot.at(-1)) ? plot.at(-1) - 100 : null;
  }
  function sparkHero(vs) {
    if (!vs.every(exists)) return '<div class="muted">未取得连续样本</div>';
    const lo = Math.min(...vs),
      hi = Math.max(...vs),
      n = vs.length - 1;
    const y = (v) => 95 - (84 * (v - lo)) / (hi - lo || 1),
      x = (i) => 6 + (i * 388) / n,
      d = pathLine(vs, x, y);
    return `<svg viewBox="0 0 400 104" preserveAspectRatio="none" role="img" aria-label="主板样本相对走势">
        <defs><linearGradient id="heroFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#4ae3c7" stop-opacity=".4"/><stop offset="100%" stop-color="#4ae3c7" stop-opacity="0"/></linearGradient></defs>
        ${[20, 52, 84].map((j) => `<path d="M0 ${j}H400" stroke="#a5f2ea" opacity=".17" stroke-dasharray="3 4"/>`).join("")}
        <path d="${d} L394 104 H6 Z" fill="url(#heroFill)"/><path d="${d}" fill="none" stroke="#62e1c6" stroke-linejoin="round" stroke-width="2.3" vector-effect="non-scaling-stroke"/>
        <circle cx="394" cy="${y(vs[n])}" r="4" stroke="#164858" stroke-width="2" fill="#65f3d0"/></svg>`;
  }

  function context() {
    const s = U.byId.get(S.id),
      r = R[S.id],
      o = daily[S.id],
      d = L.details[S.id],
      t = o.tech,
      f = r.activity;
    return { s, r, o, d, t, f, sector: L.sectors[s.industry], market };
  }
  function stockPage() {
    const { s, r, o, d, t } = context(),
      progress = active[s.id],
      failure = errors[s.id],
      old = stale() || FocusLists.expired();
    if (S.monthly)
      return (
        `<div class="lensMonthly">${button("lensToday", icon("left") + " 返回收盘诊断", "", "link")}<span>以下试算与走势使用 ${day(D.date)} 月末价格，独立于 ${day(market.day)} 的诊断。</span></div>` +
        stock()
      );
    const saved = !!d,
      mode = progress
        ? "多源核对中"
        : failure
          ? "本轮核对未完成"
          : old
            ? "历史快照"
            : D.sample
              ? "虚构示范"
              : !saved
                ? "基础快照"
                : links[s.id]?.cached
                  ? "已复用核对记录"
                  : links[s.id]
                    ? "已更新核对记录"
                    : "已附核对记录";
    const block = progress || failure;
    const disputed =
      d?.conflicts?.close_cny || r.gaps.some((x) => x.includes("收盘价与市场样本不符"));
    const finalState = FocusLists.effective(s.id);
    const canPaper = !block && !disputed && !old && s.paper && finalState === "PAPER" && FocusLists.selected("PAPER").includes(s.id);
    const opinion = L.opinions?.[s.id];
    const gate = opinion?.baseline === r.state && opinion?.state === finalState ? opinion : null;
    const held = L.opinions && !gate && finalState === "UNVERIFIED";
    const override = gate && gate.state !== r.state && r.state !== "SPECIAL";
    const badge = block
      ? tag(mode, "warn")
      : old
        ? tag("归档 · " + states[finalState][0], "warn")
        : override
          ? tag(gate.label, "warn")
          : statusTag(s.id);
    const first = block
      ? failure || "正在核对逐股证据。预览值不参与评分，完成后再显示最终判断。"
      : r.state === "SPECIAL"
        ? "本模型使用非金融企业财务口径，保留行情与事件供参考。"
        : r.veto[0] ||
          r.gaps[0] ||
          r.waiting[0] ||
          "月末 C 条件与诊断日重算均通过，择时下界已达标。请复核未覆盖的风险。";
    const sbar = (label, p, note) => `<div><small>${label} · 满分 100</small><b>${score(p)}</b>
        <div class="lensMeter"><i style="width:${p.low || 0}%"></i><i style="width:${(p.high || 0) - (p.low || 0)}%"></i></div><p>${note}</p></div>`;
    const risk = (gate || r).veto.length
      ? "触发否决"
      : r.state === "SPECIAL"
        ? "行业另评"
        : held || (gate || r).gaps.length
          ? "证据待补"
          : "未触发否决";
    const missing = Object.entries({ ...r.value.parts, ...r.timing.parts })
      .filter(([, v]) => !exists(v))
      .map(([k]) => names[k]);
    const days = market.days;
    return `<div class="lensHead">
      <div>${go("find", icon("left", 15) + " 返回搜索", "link muted")}<div class="stocktitle"><h1>${esc(s.name || s.id)}</h1><span>${esc(s.id)}</span>${badge}</div><p>${esc(s.sector)}　·　${day(market.day)} 收盘　·　${esc(D.period.slice(0, 4))} 财年${L.quarterly?.rows[s.id] ? "　·　最新财报 " + day(L.quarterly.rows[s.id].period) : ""}</p></div>
      <div class="actions">${star(s)}${button("lensSource", icon("layers", 16) + " 查来源")}${button("lensDownload", icon("download", 16) + " 报告", "", "btn", block ? "核对完成后可导出" : "导出当前诊断 JSON", block ? "disabled" : "")}
      ${offline ? button("print", icon("print", 16) + " 打印", "", "btn primary") : button("lensRefresh", icon("reset", 16) + " 重新核对", "", "btn primary", "", progress || old ? "disabled" : "")}</div>
    </div>
    <section class="panel lensSummary">
      <div class="lensJudge">
       <div><small>${tag(mode, progress || failure ? "warn" : "blue")}　${saved ? "最新证据 " + esc(clock(AgentPanel.asOf(s.id))) : "当前股票未附逐股回执"}</small>
       <h2>${block ? mode : (old ? "当时判断 · " : "") + (override ? gate.label : titles[finalState])}</h2><p>${esc(!block && held ? "独立复核尚未完成，暂不列为模拟候选。" : !block && override ? (gate.veto[0] || gate.gaps[0] || gate.waiting[0] || "复核结论已更新") + "。原始量化结论为" + titles[r.state] : first)}</p></div>
       <div class="lensPrice"><small>${disputed ? "收盘价存在分歧" : "收盘价 · 人民币"}</small><b>${disputed ? "待核" : money(o.close)}</b>${disputed ? "" : signed(o.daily)}</div>
      </div>
      ${ResearchBoard.brief(r,gate,finalState,block||disputed,held,old||D.sample)}
      <details class="briefEvidence"><summary>评分明细与独立复核 ${icon("right",13)}</summary>
      <div class="lensScores">
        ${sbar("投资价值", r.value, r.value.score === null ? "资料不足，保留可计算范围" : r.value.score >= L.policy.minValue ? "达到研究门槛 " + L.policy.minValue + " 分" : "低于研究门槛 " + L.policy.minValue + " 分")}
        ${sbar("入场时机", r.timing, r.timing.known + " / " + r.timing.total + " 权重可核 · 下界需达 " + L.policy.minTiming + " 分")}
        <div><small>风险检查</small><b class="lensRisk ${r.veto.length ? "bad" : ""}">${block ? "等待核对" : risk}</b>
        <p>${(gate || r).veto.length} 项否决 · ${(gate || r).gaps.length} 项核对限制 · ${(gate || r).waiting.length} 项等待</p>${missing.length ? `<p class="lensShort">评分缺项　${esc(missing.join("、"))}</p>` : ""}</div>
      </div>
       ${!block && L.opinions ? AgentPanel.strip(s.id) : ""}
      </details>
      ${ResearchBoard.strip(s,block||disputed)}
      ${D.workbench ? Desk.stock(s.id, block || old) : ""}
      ${progress ? `<div class="lensProgress" role="status" id="netProgress">${progressText(progress)}</div>` : ""}
      ${old ? archivedNotice() : ""}
      ${D.diary?.[0]?.error && !(old && D.session && D.workbench) ? tip("最近一次更新未通过校验，仍显示上次有效的归档。详见查来源。", "warn") : ""}
      ${failure ? tip("下方仅保留上次存档，新的判断已暂停。", "warn") : ""}
      ${!saved && !block && offline && !D.sample ? tip("离线包未包含该股的逐股证据。用本机联网版搜索同一代码，可核对行情、订单资金、融资与公告。", "warn") : ""}
    </section>
    <div class="lensNav">${seg("lensTab", { overview: "诊断依据", ...(D.workbench ? { enterprise: "企业估值" } : {}), ...(L.opinions ? { agent: "研究判断" } : {}), ...(L.quarterly ? { filing: "季度财报" } : {}), scores: "评分拆解", events: "资金与公告", news: "新闻情绪" }, view.tab)}
      <div class="actions">${button("lensMonthly", "月末财报 " + icon("right", 14), "", "link")}${canPaper ? button("lensTrial", "查看月末试算", "", "btn secondary") : ""}</div>
    </div>
    ${view.tab === "overview" ? overview() : view.tab === "scores" ? scorePanel() : view.tab === "enterprise" && D.workbench ? EquityReview.show(s.id) : view.tab === "news" ? Stories.show(s) : view.tab === "agent" ? (D.workbench ? EquityReview.dossier(s.id) : "") + AgentPanel.show(s.id) : view.tab === "filing" ? Disclosures.filing(s) : Disclosures.finance(s.id) + events()}
    <section class="lensMeta"><span>${L.policy.version}　·　${day(D.date)} 股票池　·　${days.length} 个交易日　·　研究观察</span><div class="actions">${button("lensMethod", "规则与局限", "", "link")}${button("print", "打印当前页", "", "link")}</div></section>`;
  }
  function progressText(p) {
    return `<i></i> 核对中　${esc(p.labels.join("　") || "等待首份有效数据")}`;
  }
  const list = (items, cls) =>
    `<ul class="lensBullets ${cls}">${items.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`;
  const techNames = [
    "收盘不低于 MA20",
    "MA5 不低于 MA20",
    "MA20 高于五日前",
    "收盘不低于 MA60",
    "近五日涨幅为正",
  ];
  function trendText(t) {
    if (!t) return "走势资料不足";
    if (t.stretch > L.policy.maxStretch || t.rsi >= L.policy.maxRsi) return "短线偏热";
    if (t.lost) return "刚跌破 20 日线";
    if (t.crossed) return "刚回到 20 日线";
    if (t.score === 100) return "趋势条件均成立";
    if (t.checks[0] && !t.checks[1]) return "修复待确认";
    if (!t.checks[0] && !t.checks[2]) return "20 日趋势偏弱";
    return "多项信号分化";
  }
  function overview() {
    const { r, s, o, t, market: m, sector: g, f, d } = context();
    const lines = t
      ? [
          { name: "个股", values: t.index, area: true },
          ...(view.chart === "trend"
            ? [
                { name: "MA5", values: M.moving(t.index, 5), weight: 1.6 },
                { name: "MA20", values: M.moving(t.index, 20), weight: 1.8 },
              ]
            : [{ name: "样本等权", values: plot, weight: 2 }]),
        ]
      : [];
    const match = (v) => (v === true ? "达标" : v === false ? "未达标" : "待核");
    const wait = [...r.veto, ...r.gaps, ...r.waiting];
    const evidence = [];
    if (o.selected) evidence.push(`按当日市值估值排在同行第 ${o.position} / ${o.peers}，进入前档`);
    if (s.status === "PASS") evidence.push("经营现金流、应计比率与负债率均通过门槛");
    if (t?.score >= 60) evidence.push(`五项趋势条件有 ${t.score / 20} 项成立`);
    if (g.momentum >= 60) evidence.push("行业相对强度与上涨扩散合成分达到 60 分");
    if (f.marginChange > 0) evidence.push("截至前一交易日，三日融资余额上升");
    const tile = (title, score, content, action = "lensScores") =>
      button(
        action,
        `<div>${esc(title)}${icon("right", 15)}</div><strong>${esc(score)}</strong><p>${content}</p>`,
        "",
        "lensDimension",
      );
    const moneyScore = weightedFunding(r.timing);
    const invalid =
      "若财务门槛、正常交易状态或流动性不再满足，暂停模拟。跌破 20 日线或择时下界低于 65 分时重新评估。";
    return `<div class="lensAnalysis">
      <section class="panel lensPlot">${Candles.panel(s, view.chart, lines)}
        <div class="lensTech">${[
          ["5 日涨跌", signed(t?.return5)],
          ["20 日涨跌", signed(t?.return20)],
          ["偏离 MA20", signed(t?.stretch)],
          ["RSI 14", num(t?.rsi, 1)],
        ]
          .map(([k, v]) => `<div><small>${k}</small><b>${v}</b></div>`)
          .join("")}</div>
      </section>
      <section class="panel lensReasons">${cardTitle("支持与限制", trendText(t), button("lensScores", "看评分 " + icon("right", 14), "", "link"))}
       <h3>有利证据</h3>${list(evidence.slice(0, 3).length ? evidence.slice(0, 3) : ["当前可核对的支持证据不足"], "")}
       <h3>${wait.length ? "仍需核对或等待" : "何时失效"}</h3>${list(wait.length ? wait : [invalid], "flag")}
      </section></div>
      <section class="panel lensEvidence">${cardTitle("七项诊断", "点击查看来源与计算依据", button("lensSource", "核对记录 " + icon("right", 14), "", "link"))}
       <div class="lensDimensions">
        ${tile("相对估值", exists(o.valuation) ? num(o.valuation, 1) + " 分" : "未排名", o.position ? `当日排名 ${o.position} / ${o.peers}<br>月末排名 ${s.rank || "—"} / ${s.count || "—"}` : "缺少可比口径")}
        ${tile("基本面", exists(s.score) ? num(s.score, 1) + " 分" : "待另评", `财务 ${esc(STATUS[s.status])}<br>成长分 ${num(o.growth, 1)}`, "lensFund")}
        ${tile("宏观与市场", num(m.score, 1) + " 分", `中债 10 年 ${pct(m.cn)}<br>20 日宽度 ${pct(m.breadth20, 1)}`)}
        ${tile("行业环境", num(g.momentum, 1) + " 分", `行业动量 · 20 日涨跌 ${signed(g.median20, 1)}<br>基本面景气 ${num(g.climate, 1)}`)}
        ${tile("技术趋势", t ? t.score + " 分" : "缺数", `MA20 ${match(t?.checks[0])}<br>MA60 ${match(t?.checks[3])}`)}
        ${tile("资金行为", moneyScore, `上涨日成交占比 ${pct(f.share, 1)}<br>融资变化 ${signed(f.marginChange, 1)}`, "lensEvents")}
        ${tile("事件与情绪", Stories.mini(s.id), `市场上涨 ${pct(m.dailyUp, 1)}<br>标题情绪独立展示`, "lensNews")}
        <div class="lensDimension lensReset"><div>失效条件</div><p>${invalid}</p></div>
      </div></section>`;
  }
  function weightedFunding(t) {
    const keys = ["participation", "margin", "orders"],
      weights = L.policy.timing;
    const score = keys.reduce((x, k) => x + ((t.parts[k] ?? 0) * weights[k]) / 20, 0);
    const missed = keys.reduce((x, k) => x + (exists(t.parts[k]) ? 0 : weights[k]), 0);
    return missed === 20
      ? "待核对"
      : missed
        ? num(score, 1) + "–" + num(score + missed * 5, 1)
        : num(score, 1) + " 分";
  }

  const names = {
    valuation: "同行估值",
    quality: "财务质量",
    growth: "公司成长",
    climate: "行业景气",
    trend: "技术趋势",
    market: "市场环境",
    sector: "行业动量",
    participation: "量价配合",
    margin: "融资变化",
    orders: "订单净额",
  };
  function breakdown(title, current, weights) {
    const parts = Object.entries(weights)
      .map(([k, w]) => {
        const n = current.parts[k];
        return `<div class="lensFactor"><div><b>${names[k]}</b><small>权重 ${w} / ${current.total}</small></div>
        <div>${bar(n)}<span>${exists(n) ? num(n, 1) : "缺失"}</span></div>
        <strong>${exists(n) ? num((n * w) / current.total, 2) : "0–" + num((100 * w) / current.total, 2)}</strong></div>`;
      })
      .join("");
    return `<section class="panel">${cardTitle(title, "右列为加权贡献，单位为分", `<strong class="lensBig">${score(current)}</strong>`)}
     ${parts}<div class="lensLegend">${current.known === current.total ? "各项按原始精度求和，再统一显示。" : "可核权重 " + current.known + " / " + current.total + "，缺项按可能取值计算范围。"}</div></section>`;
  }
  const kvs = (items) =>
    `<div class="lensPairs">${items.map(([label, v]) => `<div><span>${esc(label)}</span><b>${v}</b></div>`).join("")}</div>`;
  function scorePanel() {
    const { s, o, t, r, market: m, sector: g } = context();
    const annual = s.annual;
    const checks = t
      ? techNames.map((name, i) => [
          name,
          tag(t.checks[i] ? "成立" : "未成立", t.checks[i] ? "good" : "warn"),
        ])
      : [];
    return `<div class="lensTwin">${breakdown("投资价值", r.value, L.policy.value)}${breakdown("入场时机", r.timing, L.policy.timing)}</div>
      <div class="lensTwin"><section class="panel">
      ${cardTitle("公司与同行", "使用年报数值除以当日总市值", button("lensFund", "财报证据 " + icon("right", 14), "", "link"))}
      ${kvs([
        ["当日总市值", yi(o.cap)],
        ["市盈率 TTM / 市净率 MRQ", num(o.pe, 2) + " / " + num(o.pb, 2)],
        ["净资产 / 市值", pct(o.factors[0])],
        ["归母净利润 / 市值", pct(o.factors[1])],
        ["经营现金流 / 市值", pct(o.factors[2])],
        ["营收同比", signed(o.growthPair?.[0])],
        ["净利对称变化", signed(o.growthPair?.[1])],
        ["行业营收增速中位数", signed(g.revenue)],
        ["行业净利对称变化中位数", signed(g.profit)],
        ["同行成长样本", num(g.growthN) + " 家"],
      ])}
      <p class="lensLegend">财年 ${annual.map((q) => q.year).join(" / ")}。月末 C 条件 ${r.monthlyC ? "通过" : "未通过"}，诊断日重算 ${r.dailyC ? "通过" : "未通过"}。</p></section>
      <section class="panel">${cardTitle("市场、行业与趋势", esc(s.sector))}
      ${kvs([
        ["20 日 / 60 日市场宽度", pct(m.breadth20, 1) + " / " + pct(m.breadth60, 1)],
        ["正市盈率中位数", num(m.positivePE, 2) + " 倍"],
        ["盈利收益率与中债利差", num(m.gap, 2) + " 个百分点"],
        ["中债 1 年 / 10 年", pct(m.cnShort) + " / " + pct(m.cn)],
        ["前五个交易日中债 10 年", pct(m.cnPrior)],
        ["美债 2 年 / 10 年 · " + shortDay(m.days.at(-2)), pct(m.usShort) + " / " + pct(m.us)],
        ["行业 20 日线上方", pct(g.breadth, 1)],
        ["行业 / 主板 20 日中位涨跌", signed(g.median20) + " / " + signed(m.median20)],
        ...checks,
      ])}</section></div>
      ${tip("成长采用营收同比与净利润对称变化的同行分位。三个估值因子沿用年报口径，TTM 与 MRQ 单独展示。" + button("lensMethod", "查看完整公式", "", "link"))}`;
  }
  function events() {
    const { d, f, r, o, s } = context();
    if (!d)
      return empty(
        "尚未取得逐股资金和公告",
        "联网版选定股票后会自动查询。缺失的交易和事件证据不会当作中性。",
        button("lensSource", "查看已有来源"),
      );
    const days = d.days;
    const vals = d.fields;
    const field = (k) => (vals[k] ? Number(vals[k].value) : null);
    return `<div class="lensTwin"><section class="panel">${cardTitle("量价与订单", "成交额采用未复权日线 · 不推断交易者身份", tag(f.flowSessions + " / 5 天订单记录", f.flowSessions === 5 ? "good" : "warn"))}
      ${kvs([
        ["当日成交额", yi(field("amount_cny"))],
        ["20 日成交额中位数", yi(f.medianAmount)],
        ["当日 / 20 日中位", num(f.amountRatio, 2) + " 倍"],
        ["换手率", pct(field("turnover_pct"))],
        ["五日上涨日成交额占比", pct(f.share)],
        ["五日大单类净额", yi(f.net5)],
        ["净额占同期成交额", pct(f.netShare)],
      ])}
       <div class="scroll"><table><thead><tr><th>日期</th><th>涨跌</th><th>成交额</th><th>大单类净额</th></tr></thead><tbody>
       ${days
         .slice(-5)
         .map(
           (day, i) =>
             `<tr><td>${shortDay(day)}</td><td>${signed(o.recentChanges[i])}</td><td>${yi(Number(d.bars[day]?.amount_cny ?? (D.workbench?.reviews[s.id]?.confirmation?.added?.includes(day) ? L.research[s.id]?.prices?.trades[day]?.amount : undefined)))}</td><td>${yi(Number(d.flow[day]?.main_net_cny))}</td></tr>`,
         )
         .join("")}</tbody></table></div></section>
      <section class="panel">${cardTitle("融资与风险检查", "余额按前一交易日截止，使用固定的三日变化")}
       ${kvs([
         ...[days.at(-5), days.at(-2)].map((day) => [
           "融资余额 · " + shortDay(day),
           yi(Number(d.margin[day]?.values?.financing_balance_cny)),
         ]),
         ["三日融资变化", signed(f.marginChange)],
         ["诊断日融资买入 · 仅展示", yi(field("financing_buy_cny"))],
         ["诊断日融资余额 · 仅展示", yi(field("financing_balance_cny"))],
         ["成交历史", f.volumeSessions + " / 20 天"],
         [
           "跨源收盘价差异",
           f.closeDifferences.length
             ? esc(f.closeDifferences.join("、"))
             : f.volumeSessions === 20
               ? "未见差异"
               : "覆盖不全",
         ],
       ])}
       ${r.gaps.length ? list(r.gaps, "flag") : tip("资金行为在 90 份择时权重中占 20 份。融资和订单净额各占 6 份，量价占 8 份。")}
       </section></div>
       <section class="panel">${cardTitle("近七个自然日公告", D.workbench ? "巨潮资讯 · 本表只用索引和标题，已核验原文见研究判断" : "巨潮资讯 · 仅索引及标题风险词复核，未读取正文", tag("新闻语义不计分"))}
       ${d.disclosures?.length ? d.disclosures.map((a) => `<article class="lensEvent"><small>${day(a.day)}</small><b>${esc(a.title)}</b>${a.url?.startsWith("https://static.cninfo.com.cn/finalpage/") ? `<a target="_blank" rel="noopener noreferrer" href="${esc(a.url)}">查看原文 ↗</a>` : ""}</article>`).join("") : tip(d.disclosures === null ? "公告索引未取得，无法确认是否有重大事项。" : D.sample ? "虚构示范，未查询公告。" : "索引查询成功，在可核对窗口内没有返回公告。该结果不能排除其他事件。")}
       <p class="lensLegend">交易情绪参考市场上涨占比、行业扩散和量价配合。公告与新闻情绪不参与双评分。发布日尚未结束时会排除当天的公告。</p></section>`;
  }

  function guide() {
    const sections = [
      [
        "投资价值 · 70 分门槛",
        "同行估值 35%、财务质量 30%、公司成长 20%、行业景气 15%。估值用最近年报的净资产、归母利润与经营现金流分别除以诊断日市值，取行业分位均值。至少 10 家可比。财务分沿用月报的 ROE、应计、杠杆和利润率波动。",
      ],
      [
        "成长与行业",
        "公司成长取营收同比、净利润对称变化的行业分位均值。净利润对称变化为两期净利差的两倍除以两期绝对值之和，分母为零则留空。行业景气按两个指标的行业中位数做跨行业排名。行业动量由 20 日行业涨跌中位数的跨行业分位和 20 日线上方占比等权合成。",
      ],
      [
        "入场时机 · 下界 65 分",
        "趋势 30 份、市场 25 份、资金 20 份、行业动量 15 份。新闻语义权重为零，已有 90 份等比例折算至百分制。缺失项只用于计算理论上下界。可核权重不足 84 份时，暂停判断。区间不代表概率。",
      ],
      [
        "趋势与市场",
        "日涨跌幅逐日连乘，基期为 100。实现五项趋势条件各得 20 分，至少三项成立，且收盘、MA5 均不低于 MA20。市场分取 20 日宽度的 40%、60 日宽度的 30%，正市盈率中位数倒数与中债 10 年期利差达到 2 个百分点、利率不高于五个交易日前各得 15 分。美债使用前一 A 股交易日对应的当地报价，仅作背景。",
      ],
      [
        "资金与情绪",
        "8 份来自近五日上涨日成交额占比，平盘成交额计半。6 份来自截至前一交易日的三日融资余额变化，正负 5% 对应 100 与 0 分。6 份来自五日大单类净额与成交额之比，正负 10% 对应 100 与 0 分，区间内线性插值。公告风险词仅提示人工核验。事件分析需另行授权，结果独立记录。",
      ],
      [
        "独立复核与新闻证据",
        "原始量化结果保留作为对照。独立复核可因净资产、盈利、现金流或数据冲突收紧结论。新闻情绪权重为零。公告原文在本机解析，金额不符时需进一步核对。没有预期基准或订单贡献时不判定超预期。",
      ],
      [
        "哪些情况不进入模拟",
        "风险标识、非正常交易、三项财务门槛未通过或 20 日成交额中位数低于 3,000 万元会触发否决。金融企业另评。关键证据缺失或冲突时需补核。月末股票池超过 31 日须更新。",
      ],
      [
        "哪些情况需要等待",
        "月末与当日重算均须满足 C 条件，价值、择时、趋势同时达标，市场分至少 40。偏离 MA20 超过 10%、RSI 达 80 或单日涨跌绝对值达 9.8% 时等待复核。上述阈值为研究假设，尚未通过独立样本验证。",
      ],
      [
        "使用范围",
        "观察日与资料取得日分开记录。当前快照不能证明收盘当时已知全部资料。收盘走势使用供应商涨跌幅，不属于校验过的复权行情。原 C 组和 R6 仅供月末与历史对照，组合试算仍用月末价格。没有自动买卖或下单权限。",
      ],
    ];
    modal(
      "诊断方法 · V1.5",
      `<div class="lensDocs">${sections.map(([k, t]) => `<h3>${k}</h3><p>${t}</p>`).join("")}<code>${esc(L.policy.version)}</code></div>`,
    );
  }
  const provider = (id) =>
    ({
      baostock: "BaoStock 日线",
      baostock_names: "BaoStock 交易状态",
      sina: "新浪财经",
      tencent: "腾讯证券",
      eastmoney: "东方财富日线",
      baostock_valuation: "BaoStock 估值",
      eastmoney_valuation: "东方财富估值",
      chinabond: "中债",
      us_treasury: "美国财政部",
      sse_margin: "上交所两融",
      szse_margin: "深交所两融",
      eastmoney_flow: "东方财富资金",
      cninfo: "巨潮资讯",
      baostock_calendar: "BaoStock 日历",
      szse_calendar: "深交所日历",
      eastmoney_daily: "东方财富涨跌",
      eastmoney_cross_section: "东方财富市场快照",
    })[id] || id;
  function source() {
    const s = S.page === "stock" ? U.byId.get(S.id) : null,
      d = s ? L.details[s.id] : null;
    const sourceList = (rows) =>
      rows
        .map(
          (
            a,
          ) => `<article><b>${esc(provider(a.provider))}　${esc(a.day || market.day)}</b> ${tag(a.error || (a.fallback ? "复用同日定盘数据" : "取得"), a.error || a.fallback ? "warn" : "good")}${a.fallback ? `<p>本次获取 ${esc(clock(a.fallback.observed))} · ${esc(a.fallback.error)}</p><code>${esc(a.fallback.sha)}</code>` : ""}
      <p>${esc(a.endpoint)}<br>${esc(clock(a.started || a.started_at))} → ${esc(clock(a.observed || a.observed_at))} 上海时间</p>${a.sha ? `<code>${esc(a.sha)}</code>` : ""}</article>`,
        )
        .join("");
    const fields = d
      ? Object.entries(d.fields)
          .map(
            ([k, v]) => `<article><b>${esc(k)}　${esc(v.value)}</b>
       <p>采用 ${esc(provider(v.provider))}　·　支持 ${esc(v.support.map(provider).join(" / "))}</p></article>`,
          )
          .join("")
      : "";
    const margins =
      d && !D.sample ? Object.entries(d.margin).map(([day, a]) => ({ ...a, day })) : [];
    const held = links[S.id]?.receipt;
    modal(
      "数据来源与核对记录",
      `<div class="lensDocs">
      ${tip("行情所属日 " + market.day + "，月末股票池 " + D.date + "，财年截止 " + D.period + "。市场资料核对至 " + clock(L.observed) + "。所有时间为上海时间。")}
      ${D.sample ? "<p>本页全部为虚构数据。</p>" : ""}
      ${s && (active[s.id] || errors[s.id]) ? tip("本轮核对未完成。这里展示已存档的来源，完成后请重新打开。", "warn") : ""}
      ${s ? `<h3>${esc(s.name || s.id)}　${esc(s.id)}</h3>${button("proof", "月末财报凭据 " + icon("go", 15), s.id, "link")}` : ""}
      ${
        d
          ? `<p>逐股资料核对至 ${esc(clock(d.decision_time))}　·　${esc(d.status)}　·　行情 ${esc(d.quote_status)}</p>
      <p>未取得　${esc(d.missing.join("、") || "无")}</p>
      <p>被隔离　${esc(Object.keys(d.conflicts).join("、") || "无")}<br>对比后补全　${esc(d.filled.join("、") || "无")}<br>替换预览　${esc(d.replaced.join("、") || "无")}</p>
      ${Object.entries(d.conflicts)
        .map(
          ([field, values]) =>
            `<p>${esc(field)}　${esc(
              Object.entries(values)
                .map(([name, val]) => provider(name) + " " + val)
                .join(" / "),
            )}</p>`,
        )
        .join("")}
      ${held ? `<p>诊断回执</p><code>${esc(held)}</code>` : ""}<p>逐股明细</p><code>${esc(d.sha)}</code>
      <details><summary>逐股接口与前期融资 · ${d.attempts.length + margins.length} 项</summary>${sourceList([...d.attempts, ...margins])}</details>
      <details><summary>逐项采用依据 · ${Object.keys(d.fields).length} 项</summary>${fields}</details>`
          : s
            ? "<p>没有载入这只股票的逐股核对回执。</p>"
            : ""
      }
      ${s ? Stories.audit(s.id) : ""}
      ${Disclosures.audit(s?.id)}
      <h3>市场与外部环境</h3><code>${esc(L.panel)}</code>
      ${market.issues.length ? list(market.issues, "flag") : ""}
      <details><summary>交易日、日行情与利率 · ${L.sources.length} 项</summary>${sourceList(L.sources)}</details>
      <p>同日美债数据不用于 A 股收盘判断。宏观卡片展示前一 A 股交易日的美国本地值。来源失败不会自动填零。</p>
      ${go("sources", "月报来源与研究档案 " + icon("go", 15))}</div>`,
    );
  }
  function download() {
    const { s, r, o, d, market, sector } = context();
    const payload = {
      title: "单股诊断研究报告",
      version: L.version,
      symbol: s.id,
      name: s.name,
      day: market.day,
      month: D.date,
      annualPeriod: D.period,
      status: titles[FocusLists.effective(s.id)],
      originalStatus: titles[r.state],
      time: AgentPanel.asOf(s.id),
      marketObserved: L.observed,
      through: L.through,
      archived: stale(),
      latestAttempt: d ? "STORED" : "BASE_ONLY",
      risk: (L.opinions?.[s.id] || r).veto,
      missing: (L.opinions?.[s.id] || r).gaps,
      waitFor: (L.opinions?.[s.id] || r).waiting,
      analysis: r,
      policy: L.policy,
      stock: o,
      market,
      sector,
      monthly: D.stocks.find((x) => x.id === s.id),
      panel: L.panel,
      refs: D.refs,
      sources: [...L.sources, ...D.sources],
      detail: d || null,
      research: Stories.get(s.id) || null,
      ...Disclosures.exportData(s.id),
      contextStatus: Stories.pending[s.id]
        ? "PENDING"
        : Stories.errors[s.id]
          ? "ARCHIVED"
          : Stories.get(s.id)
            ? "PINNED"
            : "NOT_LOADED",
      marketHeat: ResearchBoard.exportHeat(s),
      viewVersion: D.workbench ? "2.0" : "1.5",
      ...(D.workbench ? {workspace:D.workbench.sha, enterprise:D.workbench.enterprise?.rows[s.id]||null, enterpriseSources:D.workbench.enterprise?.sources||[], enterpriseReceipt:D.workbench.enterprise?.sha||null, yieldCheck:D.workbench.curve||null, continuityReceipt:D.workbench.continuity?.sha||null, evidenceReview:D.workbench.reviews[s.id]||null} : {}),
      receipt: links[s.id]?.receipt || null,
      sample: D.sample,
      actionable: false,
      execution_authorized: false,
      policy_use_authorized: false,
      historical_signal_authorized: false,
    };
    const url = URL.createObjectURL(
      new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" }),
    );
    const a = document.createElement("a");
    a.href = url;
    a.download = `诊断-${s.id}-${market.day}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  }
  function action(a, v) {
    if (a === "lensHeat") return ResearchBoard.open(v);
    if (a === "lensHeatSort") return ResearchBoard.sort(v);
    if (["lensFocusHelp", "lensPage", "lensFilter", "lensMonthlyMode"].includes(a))
      return FocusLists.action(a, v, stale());
    if (a === "lensBatch") return FocusLists.batch();
    if (a === "lensLevels") return Candles.method(U.byId.get(S.id), view.chart);
    if (a === "lensZoom") Candles.zoom(view.chart, v);
    if (a === "lensPeriod" && view.chart === "day") Candles.periodMode(v);
    if (a === "lensNews") view.tab = "news";
    if (a === "lensJump") {
      view.tab = v;
      render();
      $(".lensNav")?.scrollIntoView({ block: "start" });
      return;
    }
    if (!offline && a.startsWith("lensAgent") && L.opinions) {
      const route = {
        lensAgentAnalyze: "analyze",
        lensAgentHistory: "history",
        lensAgentSave: "save",
        lensAgentDocuments: "documents",
      }[a];
      if (route) return AgentNet.call(S.id, route, v);
      return;
    }
    if (a === "lensAnalyze" && !offline && !L.opinions && !stale())
      return CenterNet.analyzeTitles(v);
    if (a === "lensInput") {
      $("#global").focus();
      return;
    }
    if (a === "lensSubmit") {
      if (!$("#global").value.trim()) {
        $("#global").focus();
        return;
      }
      searchResults();
      if (matches[highlight]) navigate("stock", matches[highlight].id);
      else showToast("未在本期沪深主板范围内找到匹配股票");
      return;
    }
    if (a === "lensSource") return source();
    if (a === "lensMethod") return guide();
    if (a === "lensFund") return evidence(S.id);
    if (a === "lensRefresh" && !offline && !stale()) return CenterNet.load(S.id, true);
    if (a === "lensDownload") return active[S.id] || errors[S.id] ? undefined : download();
    if (a === "lensMonthly" || a === "lensToday") {
      S.monthly = a === "lensMonthly";
      return render(true);
    }
    if (a === "lensTrial") {
      if (
        active[S.id] ||
        errors[S.id] ||
        stale() ||
        !FocusLists.selected("PAPER").includes(S.id)
      )
        return;
      S.monthly = true;
      render(true);
      return showToast("月末试算采用 " + D.date + " 收盘价");
    }
    if (a === "lensScope") {
      view.scope = v;
      displayCount = v === "examples" ? 6 : 10;
    }
    if (a === "lensMore") displayCount += 20;
    if (a === "lensLess") displayCount = view.scope === "examples" ? 6 : 10;
    if (a === "lensTab") view.tab = v;
    if (a === "lensChart") view.chart = v;
    if (a === "lensScores" || a === "lensEvents")
      view.tab = a === "lensScores" ? "scores" : "events";
    render();
    if (a === "lensLess") $(".lensList")?.scrollIntoView({ block: "start" });
    if (a === "lensScores" || a === "lensEvents" || a === "lensNews")
      $(".lensNav")?.scrollIntoView({ block: "start" });
  }
  return {
    home,
    enter,
    header,
    mount,
    stockPage,
    action,
    guide,
    patch,
    active,
    links,
    errors,
    provider,
    progressText,
    stale,
  };
})();
