function candidates() {
  return S.mode === "auto" ? U.auto : S.custom.map((id) => U.byId.get(id));
}
function scenario(tier = S.tier) {
  return M.plan(P, candidates(), S.capital, S.slots, tier);
}
const cny = (cents, d = 2) => money(cents / 100, d);
function portfolio() {
  const plan = scenario();
  return (
    heading(
      "模拟建仓",
      "从空仓估算月末预算，不含真实持仓和成交。每个行业最多一个名额。",
      button("method", icon("info", 16) + " 试算规则", "paper") +
        button(
          "export",
          icon("download") + " 导出试算",
          "plan",
          "btn",
          "",
          plan.lines.length ? "" : "disabled"
        ) +
        button("print", icon("print", 16), "", "btn", "打印方案") +
        button("reviewPlan", "持仓体检 " + icon("go"), "", "btn primary")
    ) +
    `<section class="panel plancontrol">
    <div><label for="capital">试算本金（元）</label><div class="amountinput"><span>¥</span><input type="number" id="capital" min="${P.minCapital}" max="${P.maxCapital}" step="1" inputmode="numeric" value="${S.capital}"></div></div>
    <div><label>组合容量</label>${seg("slots", { 5: "5 只", 8: "8 只" }, S.slots, "组合容量")}</div>
    <div><label>仓位档位</label>${seg("tier", Object.fromEntries(P.tiers.map((t) => [t, t + "%"])), S.tier, "仓位档位")}</div>
    <div><label>名单来源</label>${seg("mode", { auto: "C 条件示例", custom: `我的试算 ${S.custom.length}` }, S.mode, "名单来源")}</div>
    ${button("resetPlan", icon("reset", 16) + " 默认参数", "", "link muted")}</section>
    <div id="estimates">${estimates(plan)}</div>`
  );
}
function estimates(plan) {
  const isAuto = S.mode === "auto";
  const blocked = plan.lines.filter((l) => !l.lots);
  const out = S.mode === "custom" ? S.custom.slice(S.slots) : [];
  return `    ${plan.target < S.tier * 100 ? tip(`原档位 ${S.tier}%，受单股 ${P.maxNameBps / 100}% 和至少 ${P.minCashBps / 100}% 现金约束，本次股票预算上限为 ${pct(plan.target / 100, 0)}。`, "warn") : ""}
    <div class="planpair">
      <section class="panel exposure">
      ${cardTitle("资金分布", "", tag("空仓试算", "blue"))}
      <div class="donutarea"><div class="donut" style="--portion:${plan.actual}%"><div><b>${pct(plan.actual, 2)}</b><small>占初始本金</small></div></div>
      <div class="donuttext">
        ${[
          ["股票市值", cny(plan.amount)],
          ["现金余额", cny(plan.left)],
          ["买入费用与滑点", cny(plan.costs)],
          ["可容纳整手", `${plan.filled} / ${S.slots} 只`],
        ]
          .map(([k, v], i) => `<div><span><i class="key${i}"></i>${k}</span><b>${v}</b></div>`)
          .join("")}
      </div></div></section>
      <section class="panel tiers">
        ${cardTitle("分档比较", "各档均从相同本金、空仓起算", tag(S.slots + " 只容量"))}
        <div class="tierline muted"><span>档位</span><span>受限后</span><span>整手市值占比</span><span>股票只数</span></div>
        ${P.tiers
          .map((t) => {
            const b = scenario(t);
            return button(
              "tier",
              `<b>${t}%</b><span>${pct(b.target / 100, 0)}</span><span>${bar(b.actual)}${pct(b.actual, 2)}</span><span>${b.filled} 只</span>`,
              t,
              "tierline" + (t === S.tier ? " selected" : "")
            );
          })
          .join("")}
      </section>
    </div>
    <section class="panel flush">
      ${cardTitle(
        isAuto ? "跨行业模拟名单" : "我的模拟名单",
        `每个名额含费用上限 ${cny(plan.per)}　·　${day(D.date)} 收盘价`,
        isAuto
          ? button("copyPlan", "复制到我的试算 " + icon("go", 15), "", "btn secondary")
          : button("pool", icon("add", 16) + " 从股票池选择", "ready", "btn secondary")
      )}
      ${
        plan.lines.length
          ? `<div class="scroll"><table class="plantable"><thead><tr><th>股票</th><th class="left">行业</th><th>收盘价</th><th>股数</th><th>市值</th><th>费用及滑点</th><th>占本金</th><th>预算核对</th><th></th></tr></thead>
      <tbody>${plan.lines
        .map(
          (
            l
          ) => `<tr><td>${stockLink(l.r)}</td><td class="left"><span class="truncate" title="${esc(l.r.sector)}">${esc(l.r.sector)}</span></td><td>${num(l.r.price, 2)}</td>
      <td><b>${num(l.shares)}</b></td><td>${cny(l.amount)}</td><td>${cny(l.fee + l.slip)}</td><td>${ratio(l.amount / plan.cash)}</td>
      <td>${l.lots ? tag("容纳 " + l.lots + " 手", "good") : S.tier ? tag("一手差 " + cny(l.min - plan.per), "warn") : tag("零仓档")}</td>
      <td>${isAuto ? button("stock", "诊断", l.r.id, "link") : button("remove", icon("close", 15), l.r.id, "iconbtn", "移除 " + l.r.name)}</td></tr>`
        )
        .join("")}</tbody></table></div>`
          : empty(
              "尚无试算标的",
              "打开符合条件的个股，在诊断页点“加入试算”。",
              button("pool", "选择股票", "ready", "btn primary")
            )
      }
      <div class="panelnote">${isAuto ? "按行业内可比公司数量从多到少排序，每个行业内取可试算且估值排名最靠前者。" : "按手动添加顺序选取，未使用名额保留为现金。"}${blocked.length && S.tier ? ` ${blocked.length} 个名额不足一手，不向其他名额挪用。` : ""}</div>
      ${out.length ? `<div class="comparebar">超出容量，未计入本次试算 ${out.map((id) => button("remove", esc(U.byId.get(id).name) + icon("close", 12), id, "chip")).join("")}</div>` : ""}
    </section>
    ${tip(`${HELP.paper} 采用每手 ${P.lot} 股、费率万分之 ${P.feeBps}、最低 ${P.minFeeCents / 100} 元、滑点万分之 ${P.slipBps} 的示例假设。各档独立计算，不能把档间差额视作交易指令。`)}`;
}
function addCustom(id) {
  const r = U.byId.get(id);
  if (!r?.paper) return showToast("这只股票未通过试算检查");
  const other = S.custom.find((c) => U.byId.get(c).industry === r.industry);
  if (other && other !== id) {
    return modal(
      "同一行业已有样本",
      `<p>${esc(r.sector)} 已有 ${esc(U.byId.get(other).name)}。试算每行业限一个名额。</p>
    <div class="actions">${button("close", "取消")}${button("replaceCustom", "换成 " + esc(r.name), id, "btn primary")}</div>`
    );
  }
  if (!other && S.custom.length >= 8) return showToast("已选满 8 只，请先移除一个名额");
  if (!other) S.custom.push(id);
  if (S.custom.length > S.slots) S.slots = 8;
  S.mode = "custom";
  persist();
  navigate("plan");
  showToast("已加入我的试算");
}
const RULES = ["C", "R6", "F2"];
function studies() {
  if (!H) return [];
  const dataset = S.historyMode === "capped" ? H.capped : H.runs;
  return dataset.filter((p) => p.cost === S.cost && p.slots === S.histSlots);
}
function metricLabel(metric) {
  return { nav: "组合净值", drawdown: "回撤", exposure: "实际仓位", budget: "目标仓位" }[metric];
}
function studyChart(show) {
  const colors = ["#76869c", "#087e77", "#d18a27"];
  const lines = show.map((p, i) => ({
    name: p.rule + (p.rule === "C" ? " · 基准" : p.rule === "R6" ? " · 仓位管理" : ""),
    values: M.curve(p, S.metric, H.capital),
    color: colors[i],
    weight: i === 0 ? 1.55 : 1.9,
  }));
  const isNav = S.metric === "nav",
    isRatio = ["exposure", "budget"].includes(S.metric);
  const opts = {
    height: 268,
    long: true,
    left: 46,
    lo: isRatio ? 0 : undefined,
    hi: isRatio ? 100 : undefined,
    ticks: isRatio ? 4 : undefined,
    ref: isNav ? 1 : 0,
    axis: (v) => (isNav ? num(v, 1) : pct(v, 0)),
    format: (v) => (isNav ? num(v, 4) : pct(v, 2)),
  };
  return `<section class="panel historicplot">${cardTitle("历史" + metricLabel(S.metric), "", seg("metric", { nav: "净值", drawdown: "回撤", exposure: "实仓", budget: "目标仓位" }, S.metric))}
    ${legend(lines)}${chart([H.formation, ...H.days], lines, opts)}
    <div class="plotnote">${icon("info", 14)} 初始本金 ${money(H.capital, 0)} 元 · ${num(H.days.length)} 个交易日 · ${isRatio ? "目标只在决策点约束，实际市值随价格和成交变化" : "按交易日收盘计量，净值以精确到分的资产计算"}</div>
  </section>`;
}
function events() {
  const options = H.events.filter((e) => e.slots === S.histSlots);
  if (!options.length) return "";
  const selected = options[Math.min(S.eventIndex, options.length - 1)],
    c = selected.context;
  const item = (k, v) => `<div class="kv"><span>${k}</span><b>${v}</b></div>`;
  const flag = (k) =>
    c[k] === "True" ? tag("通过", "good") : c[k] === "False" ? tag("未过", "bad") : tag("缺失");
  const leads = options.map((e) => e.lead);
  return `<section class="panel">
    ${cardTitle(
      "F2 回补事件回放",
      "原始 V4 · 标准成本 · " + S.histSlots + " 只，独立于上方试验选择",
      select(
        "eventSelect",
        "信号日期",
        options.map((e, i) => [i, e.signal]),
        S.eventIndex
      )
    )}
    <div class="stats fourevents">${stat("提前回补", options.length + " 次")}${stat("领先中位数", M.median(leads) + " 日")}${stat("10 日内再降档", options.filter((e) => e.recut).length + " 次")}${stat("当次领先", selected.lead + " 日")}</div>
    <div class="eventflow">${[
      ["减仓起点", selected.cut],
      ["回补信号", selected.signal],
      ["模拟成交", selected.execution],
      ["10 日内再降档", selected.recut ? "是" : "否"],
    ]
      .map(([k, v]) => stat(k, esc(v)))
      .join(icon("go", 17))}</div>
    <div class="trio">
      <div><h3>市场与技术</h3>${item("短期修复", flag("fast"))}${item("上涨占比", ratio(+c.up_share))}${item("成交额相对倍数", c.relative_amount ? num(+c.relative_amount, 2) : "—")}${item("量能及方向", flag("turnover_ok"))}</div>
      <div><h3>宏观与估值</h3>${item("利率条件", flag("liquid"))}${item("估值条件", flag("cheap"))}${item("十年期利率", c.ten_year ? ratio(+c.ten_year) : "—")}${item("市场 PE / PB", (c.pe ? num(+c.pe, 2) : "—") + " / " + (c.pb ? num(+c.pb, 2) : "—"))}</div>
      <div><h3>资金与结果</h3>${item("三日融资余额变动", c.balance_change_3 ? yi(+c.balance_change_3) : "—")}${item("R6 收盘仓位", ratio(selected.base))}${item("F2 收盘仓位", ratio(selected.weight))}${item("成交日相对收益", exists(selected.excess) ? signed(100 * selected.excess) : "—")}</div>
    </div>
    ${button("eventDay", "查看该日全部指标 " + icon("go", 14), selected.signal, "link")}
    <p class="note">利率截至 ${day(c.rate_day)} · 估值基准日 ${day(c.review)} · 融资截至 ${day(c.margin_day)}。融资余额仅用于观察，不是 F2 必要条件。旧版本未通过候选晋级验证。</p>
  </section>`;
}
function historyPage() {
  let intro = heading(
    "策略复盘",
    H
      ? `${day(H.formation)} 至 ${day(H.asOf)}　·　历史开发样本　·　与当前月报独立`
      : "原始研究与统一仓位上限对照",
    H ? button("export", icon("download") + " 导出指标", "history") : ""
  );
  if (!H)
    return (
      intro +
      `<section class="panel">${empty("未载入历史账本", "复盘需要已校验的 V4 开发期档案。没有使用模拟行情生成历史成绩。", go("sources", "查看资料边界", "btn"))}</section>` +
      methodCards()
    );
  intro += seg(
    "histScreen",
    { matrix: "账户对照", daily: "逐日回放", events: "回补事件" },
    S.histScreen,
    "复盘内容"
  );
  if (S.histScreen === "daily") return intro + dayReplay();
  if (S.histScreen === "events")
    return (
      intro +
      seg("histSlots", { 5: "5 只", 8: "8 只" }, S.histSlots, "回补容量") +
      (events() || empty("暂无事件", "档案中没有匹配记录。"))
    );
  const runs = studies(),
    capped = S.historyMode === "capped";
  const find = (k) => runs.find((r) => r.rule === k);
  const show = ["C", "R6", S.rule].map(find);
  const r6 = find("R6"),
    study = find(S.rule);
  const diff = (a, b) => `${a - b > 0 ? "+" : ""}${num(100 * (a - b), 2)} 个百分点`;
  const choices = Object.fromEntries(
    runs.filter((r) => !["C", "R6"].includes(r.rule)).map((r) => [r.rule, r.rule + " · " + H.names[r.rule]])
  );
  const matrix = Object.entries({
    original: "原始 V4",
    ...(H.capped.length ? { capped: "统一上限" } : {}),
  });
  return (
    intro +
    `<section class="panel histcontrol">
      ${seg("historyMode", Object.fromEntries(matrix), S.historyMode, "复盘口径")}
      ${seg("histSlots", { 5: "5 只", 8: "8 只" }, S.histSlots, "复盘容量")}
      ${seg("cost", { 1: "标准成本", 2: "双倍成本" }, S.cost, "交易成本")}
      ${capped ? tag("目标上限 " + (S.histSlots === 5 ? "75%" : "90%"), "blue") : select("ruleSelect", "对照策略", Object.entries(choices), S.rule)}
    </section>
    ${studyChart(show)}
    <section class="panel flush">
    ${cardTitle("同口径对照", "C 为选股基准，R6 为仓位基准。第三组为 " + S.rule + " · " + esc(H.names[S.rule]))}
    <div class="scroll"><table class="results"><thead><tr>
    <th>策略</th><th>年化收益</th><th>最大回撤</th><th>夏普</th><th>年化单边换手</th><th>平均现金</th><th>费用及滑点</th><th>期末资产</th><th>成交受阻</th></tr></thead>
    <tbody>${show.map((p) => `<tr><td><strong>${esc(p.rule)}</strong></td><td>${ratio(p.annualized_return)}</td><td>${ratio(p.max_drawdown)}</td><td>${num(p.sharpe, 2)}</td><td>${num(p.annualized_one_way_turnover, 2)} 倍</td><td>${ratio(p.average_cash_weight, 1)}</td><td>${money(p.total_fees + p.total_slip, 0)}</td><td>${money(p.final_nav, 0)}</td><td>${button("blocked", num(p.account.blocked ?? 0) + " 笔 " + icon("right", 13), p.rule, "link")}</td></tr>`).join("")}</tbody></table></div>
    <div class="panelnote">${esc(S.rule)} 相对 R6 的年化收益差为 ${diff(study.annualized_return, r6.annualized_return)}，最大回撤幅度差为 ${diff(-study.max_drawdown, -r6.max_drawdown)}。回撤幅度差为正代表损失更深。
    ${capped ? "同一套 C 名单与信号仅裁剪组合目标，未运行完整的组合风险引擎。" : exists(study.without_feb2020) ? `去掉 2020 年 2 月后，相对 R6 的累计财富差为 ${ratio(study.without_feb2020, 2, true)}。` : ""}</div>
    </section>
    <details class="panel annualdetail"><summary>年度收益与最大回撤区间</summary>
    <div class="scroll"><table><thead><tr><th>年度</th>${show.map((p) => `<th>${esc(p.rule)}</th>`).join("")}</tr></thead><tbody>${Object.keys(
      show[0].yearly_returns
    )
      .map(
        (y) =>
          `<tr><td>${esc(y)}</td>${show.map((p) => `<td>${signed(100 * p.yearly_returns[y])}</td>`).join("")}</tr>`
      )
      .join("")}</tbody></table>
    <table><thead><tr><th>策略</th><th>高点</th><th>谷底</th><th>恢复日</th><th>水下交易日</th></tr></thead><tbody>
    ${show.map((p) => `<tr><td>${esc(p.rule)}</td><td>${day(p.peak_day)}</td><td>${day(p.trough_day)}</td><td>${day(p.recovery_day)}</td><td>${num(p.underwater_sessions)}</td></tr>`).join("")}</tbody></table></div></details>

    ${tip("复盘使用独立的历史 Top 800 研究样本，未认证完全时点可用，未使用 2024 年 4 月起的预留期。历史表现不能直接外推至月报观察池。", "warn")}`
  );
}
function blockedDialog(rule) {
  const path = studies().find((p) => p.rule === rule);
  const labels = {
    block_cash_volume_or_lock: "现金、成交量或锁定限制",
    block_holdings_cap: "持股数量限制",
    block_no_liquidity: "流动性不足",
    block_no_quote: "缺少报价",
    block_price_limit: "涨跌停限制",
    skipped_lot: "另计不足一手",
    partial: "另计部分成交",
  };
  modal(
    esc(rule) + " · 成交核对",
    `<p>${S.histSlots} 只 · ${S.cost} 倍成本　·　共 ${num(path.account.blocked || 0)} 笔受阻</p>
    ${Object.entries(labels)
      .map(([k, l]) => `<div class="kv"><span>${l}</span><b>${num(path.account[k] || 0)}</b></div>`)
      .join("")}
    <p>计数按模拟账户日志记录，部分成交和不足一手单列，不能与受阻笔数直接相加。</p>`
  );
}
function dayReplay() {
  const i = S.dayIndex,
    c = H.context[i];
  const signal = c.signal_day,
    execution = H.days[i];
  const paths = H.runs.filter((p) => p.cost === 1 && p.slots === S.histSlots && RULES.includes(p.rule));
  const regime = {
    WARMUP: "预热",
    PANIC: "恐慌",
    STRESS: "压力",
    NORMAL: "常态",
    RECOVERY: "修复",
    WEAK: "偏弱",
  };
  const panel = (name, items) =>
    `<section class="panel"><h3>${name}</h3>${items.map(([k, v]) => `<div class="kv"><span>${k}</span><b>${v}</b></div>`).join("")}</section>`;
  const show = (k) =>
    c[k] === "True" ? tag("满足", "good") : c[k] === "False" ? tag("未满足", "warn") : tag("观察不足");
  const frac = (k) => (c[k] == null ? "—" : ratio(Number(c[k])));
  const amount = (k) => (c[k] == null ? "—" : num(Number(c[k]), 2));
  return `<section class="panel datebar">
    <div class="actions">${button("stepDay", icon("left"), "-1", "btn", "上一个交易日", i ? "" : "disabled")}
      <label>信号日 <input id="dayPick" type="date" value="${day(signal)}" min="${H.formation}" max="${H.context.at(-1).signal_day}"></label>
      ${button("stepDay", icon("right"), "1", "btn", "下一个交易日", i === H.days.length - 1 ? "disabled" : "")}</div>
    ${seg("histSlots", { 5: "5 只", 8: "8 只" }, S.histSlots, "逐日回放容量")}
    <div class="actions">${button("jumpDay", "下一次减仓", "reduce")}${button("jumpDay", "下一次回补", "restore")}${button("jumpDay", "最后一天", "end")}</div>
    </section>
    <section class="panel flush">${cardTitle("从收盘判断到下一交易日", "原始 V4 · 标准成本 · " + S.histSlots + " 只　·　历史回放", tag("市场" + (regime[c.regime] || c.regime), "blue"))}
    <div class="eventflow">${[
      ["估值基准日", day(c.review)],
      ["信号日", day(signal)],
      ["账户记录日", day(execution)],
    ]
      .map(([k, v]) => stat(k, v))
      .join(icon("go", 17))}</div>
    <div class="scroll"><table><thead><tr><th>策略</th><th>上次目标</th><th>本次目标</th><th>档位变化</th><th>次日收盘实仓</th><th>次日账户净值</th><th>次日收益</th></tr></thead>
    <tbody>${paths
      .map((p) => {
        const old = i ? p.budgets[i - 1] : null,
          now = p.budgets[i];
        return `<tr><td><b>${p.rule}</b></td><td>${pct(old, 0)}</td><td>${pct(now, 0)}</td>
      <td>${old === null ? tag("首次观察") : now === old ? tag("维持") : now > old ? tag("上调", "blue") : tag("下调", "warn")}</td>
      <td>${pct(p.weights[i] / 100)}</td><td>${num(p.nav[i] / H.capital, 4)}</td><td>${signed(M.percent(p.nav[i], i ? p.nav[i - 1] : H.capital))}</td></tr>`;
      })
      .join("")}</tbody></table></div>
    <div class="panelnote">下一交易日的收盘实仓、净值与收益为事后结果，不参与前一日信号。调档按历史目标变化识别，不代表实际订单。</div></section>
    <div class="trio">
    ${panel("技术与情绪", [
      ["短期修复", show("fast")],
      ["上涨占比", frac("up_share")],
      ["涨停 / 跌停", esc(c.limit_up) + " / " + esc(c.limit_down)],
      ["炸板率", frac("break_rate")],
      ["涨跌停情绪", show("sentiment_ok")],
      ["量能相对倍数", amount("relative_amount")],
    ])}
    ${panel("宏观与市场估值", [
      ["利率日期", day(c.rate_day)],
      ["一周 Shibor", frac("shibor_week")],
      ["十年期利率", frac("ten_year")],
      ["市场 PE / PB", amount("pe") + " / " + amount("pb")],
      ["利率条件", show("liquid")],
      ["估值条件", show("cheap")],
    ])}
    ${panel("资金与行业", [
      ["融资日期", day(c.margin_day)],
      ["三日余额变动", c.balance_change_3 == null ? "—" : yi(+c.balance_change_3)],
      ["量能与方向", show("turnover_ok")],
      ["行业扩散", show("diffusion_ok")],
      ["融资扩张", show("margin_ok")],
      ["满足的资金情绪项", esc(c.flow_votes) + " / 4"],
    ])}
    </div>
    ${tip("R6 的历史仓位是对照基准。F2 在减仓窗口内检查短期修复、利率、估值与量能方向，并受既有仓位和重复触发限制。其余资金情绪项仅用于横向观察。未接入新闻文本情绪。")}`;
}
function jumpDay(v) {
  if (v === "end") {
    S.dayIndex = H.context.length - 1;
    return render();
  }
  const paths = H.runs.filter(
    (p) => p.slots === S.histSlots && p.cost === 1 && ["R6", "F2"].includes(p.rule)
  );
  for (let i = S.dayIndex + 1; i < H.context.length; i++) {
    if (
      paths.some((p) =>
        v === "reduce" ? p.budgets[i] < p.budgets[i - 1] : p.budgets[i] > p.budgets[i - 1]
      )
    ) {
      S.dayIndex = i;
      return render();
    }
  }
  showToast("之后没有符合条件的调档记录");
}
