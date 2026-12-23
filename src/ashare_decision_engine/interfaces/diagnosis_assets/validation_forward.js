const statusText = {
  MISSING: "未分析",
  NO_HEADLINES: "暂无标题",
  OBSERVED: "已核验",
  REPEATED: "重复",
  INELIGIBLE: "不纳入",
  STALE: "分析已过期",
};
const riskName = {
  PAPER: "模拟观察",
  WAIT: "等待条件",
  WATCH: "持续观察",
  VETO: "风险回避",
  UNVERIFIED: "资料不足",
};
const drivers = {
  MONTHLY: "月度调仓",
  MONTHLY_EXIT: "换出",
  BREAKDOWN: "技术破位",
  MARKET_EXIT: "市场退出",
  RISK_RESTORE: "恢复仓位",
  DELAYED_ENTRY: "等待确认",
  RISK_CUT: "减仓",
  COMMON_VETO: "共同风控",
  RECHECK: "暂停后复核",
};
const reasons = {
  ok: "成交",
  partial: "部分成交",
  no_quote: "开盘缺价",
  suspended: "停牌",
  status: "状态受限",
  no_limits: "限价不足",
  price_limit: "触及涨跌停",
  no_liquidity: "流动性不足",
  cash_volume_or_lock: "现金、整手或锁定限制",
  holdings_cap: "持股数限制",
  tiny_sale: "费用限制",
};
const pairState = {
  NO_NEWS: "缺少合格分析",
  NO_EFFECT: "没有延迟买入",
  CARRY: "延续前期影响",
  OBSERVED: "已观察",
};
// Avoid displaying an equality where the unrounded observations fall on different sides.
function distinctNumber(value, references, digits = 2) {
  if (!Number.isFinite(value)) return "—";
  for (let n = digits; n <= 6; n++) {
    const shown = num(value, n);
    if (!references.some((ref) => ref !== value && num(ref, n) === shown)) return shown;
  }
  return String(value);
}

function volumeText(z, cfg) {
  const levels = cfg ? [cfg.volumeFloor, cfg.volumeRisk, cfg.breakoutRatio] : [];
  return distinctNumber(z.volumeRatio, levels) + " 倍";
}

function timingReason(z, cfg) {
  if (!z?.available) return "缺少完整的复权量价证据";
  if (z.below) return "收盘跌破已确认的支撑区";
  if (z.exit) return "趋势转弱且放量回落";
  if (z.enter)
    return z.breakout ? "放量突破已确认" : z.bounce ? "支撑反弹和量价已确认" : "趋势、量价和上方空间已确认";
  const reasons = [];
  if (z.price < z.ma20) reasons.push("收盘低于 20 日线");
  if (z.ma20 < z.ma60) reasons.push("20 日线低于 60 日线");
  if (z.plusDI <= z.minusDI) reasons.push("正向 DI 未占优");
  if (z.volumeRatio < cfg.volumeFloor) reasons.push("量比不足 " + num(cfg.volumeFloor) + " 倍");
  if (z.obvChange <= 0) reasons.push("OBV 未增加");
  if (!reasons.length && z.resistance && !z.bounce) reasons.push("上方空间不足且未确认反弹");
  return reasons.length ? reasons.join("、") : "组合条件尚未满足";
}

function zoneEvidence(name, level) {
  if (!level) return "<div><b>" + name + "区</b><p>缺少达到要求的独立拐点，未设定区间。</p></div>";
  const points = level.tests
    .map(
      (t) =>
        "<li>" +
        esc(t.day) +
        (t.kind === "high" ? " 高点 " : " 低点 ") +
        num(t.value) +
        " 元<span>" +
        esc(t.confirmed) +
        " 确认</span></li>",
    )
    .join("");
  return (
    "<div><b>" +
    name +
    "区　" +
    num(level.low) +
    " 至 " +
    num(level.high) +
    " 元</b><p>共 " +
    num(level.hits, 0) +
    " 个独立拐点</p><ul>" +
    points +
    "</ul></div>"
  );
}

function timingNotes(signal) {
  const cfg = R?.protocol?.technical;
  if (!cfg) return "";
  const notes = signal.roster
    .filter((q) => q.symbol)
    .map((q) => {
      const data = signal.stocks[q.symbol],
        z = data.technical;
      let body = "";
      if (z.available) {
        body =
          '<div class="evidence-numbers">' +
          [
            ["收盘 / 元", num(z.price)],
            [
              "20 日 / 60 日均线",
              distinctNumber(z.ma20, [z.price, z.ma60], 4) + " / " + distinctNumber(z.ma60, [z.ma20], 4),
            ],
            [
              "正向 / 负向 DI",
              distinctNumber(z.plusDI, [z.minusDI]) + " / " + distinctNumber(z.minusDI, [z.plusDI]),
            ],
            ["ADX", distinctNumber(z.adx, [cfg.adxFloor])],
            ["量比", volumeText(z, cfg)],
            [
              num(cfg.obvDays, 0) + " 日 OBV 变化",
              Math.abs(z.obvChange) < 10000
                ? num(z.obvChange, 0) + " 股"
                : num(z.obvChange / 10000) + " 万股",
            ],
          ]
            .map(([key, val]) => "<div><span>" + key + "</span><b>" + val + "</b></div>")
            .join("") +
          "</div>" +
          '<div class="evidence-levels">' +
          zoneEvidence("支撑", z.support) +
          zoneEvidence("压力", z.resistance) +
          "</div>" +
          foot(
            "区间于 " +
              esc(z.frozenAt) +
              " 收盘后冻结，用 " +
              esc(signal.day) +
              " 的收盘价检验。量比按当日成交量除以前 " +
              num(cfg.amountDays, 0) +
              " 个交易日的均量计算。",
          );
      }
      if (!data.eligible) body += foot("风险或资料检查未通过，本轮不新增模拟仓位。");
      return (
        '<details class="timing-evidence"><summary><b>' +
        esc(q.name) +
        "</b><span>" +
        esc(timingReason(z, cfg)) +
        "</span></summary>" +
        body +
        "</details>"
      );
    });
  if (!notes.length) return "";
  return (
    '<div class="timing-list"><h3>严格择时依据</h3><p>展开公司查看均线、量价和拐点确认日期。</p>' +
    notes.join("") +
    '<details class="timing-evidence"><summary><b>计算口径</b><span>研究规则与限制</span></summary>' +
    foot(
      "最多使用 " +
        num(cfg.window, 0) +
        " 根复权日 K。拐点左右各需 " +
        num(cfg.wing, 0) +
        " 根 K 线确认，至少 " +
        num(cfg.minTouches, 0) +
        " 个拐点，间隔至少 " +
        num(cfg.spacing, 0) +
        " 个交易日。区间中心取中位数，半宽为前一日 " +
        num(cfg.radiusAtr, 1) +
        " 倍 ATR。支撑压力区是历史价格范围，无法保证价格在此反转。",
    ) +
    foot(
      "入场有两条路径。收盘超过压力上沿加 " +
        num(cfg.confirmAtr, 1) +
        " 倍 ATR，且量比至少 " +
        num(cfg.breakoutRatio) +
        " 倍，可确认放量突破。另一条要求收盘不低于 20 日线，20 日线不低于 60 日线，正向 DI 占优，量比至少 " +
        num(cfg.volumeFloor, 1) +
        " 倍且 OBV 上升。同时须满足上方无确认压力、距压力下沿超过 " +
        num(cfg.headroomAtr, 1) +
        " 倍 ATR 或已确认支撑反弹之一。两条路径均要求支撑未破。",
    ) +
    foot(
      "退出条件为收盘跌穿支撑下沿减 " +
        num(cfg.confirmAtr, 1) +
        " 倍 ATR，或同时满足收盘低于 20 日线、负向 DI 占优、ADX 不低于 " +
        num(cfg.adxFloor, 0) +
        "、量比至少 " +
        num(cfg.volumeRisk, 1) +
        " 倍且 OBV 下降。能否模拟成交仍取决于风控和下一交易日开盘情况。",
    ) +
    "</details></div>"
  );
}

function rosterTable() {
  const s = R.signal;
  const body = s.roster.map((q) => {
    if (!q.symbol) return [esc(q.industry), "预留现金", "—", "—", "—", "—", "—"];
    const t = s.stocks[q.symbol],
      z = t.technical,
      n = R.currentNews[q.symbol];
    return [
      stock(q.symbol, q.name),
      esc(q.industry) + " · " + q.rank + " / " + q.count,
      num(t.close / 100),
      pill(riskName[t.state], t.eligible ? "tag" : "tag warn"),
      !z.available ? "缺数" : z.exit ? "退出条件" : z.enter ? pill("已触发") : "等待信号",
      z.available ? volumeText(z, R.protocol?.technical) : "—",
      n ? esc(statusText[n.status] || n.status) : "已结算",
    ];
  });
  return panel(
    "当期 C 组样本",
    table(["公司", "行业 · 估值排名", "收盘 / 元", "原诊断", "严格择时", "量比", "新闻分析"], body) +
      foot(
        "月度估值日 " +
          s.formation +
          "，公开主板共 " +
          num(s.universe, 0) +
          " 家。取可排名公司最多的五个行业，行业估值前 20% 内按估值顺序择取通过三项财务门槛的首家公司。空缺留现金。",
      ) +
      foot(
        "研究账户用于比较历史规则。原诊断的等待、观察状态不会改为可建仓。风险否决在各组生效，证据不足时限制新增。",
      ) +
      timingNotes(s) +
      next("news", "查看新闻证据"),
    pill(s.day, "tag"),
  );
}
function previewTable() {
  if (!R.preview.length) return "";
  const list = R.preview.filter((r) => r.cost === state.cost && r.rule.split("_")[0] === state.base);
  return panel(
    "下一交易日 · 收盘试算",
    table(
      ["研究组", "仓位上限", "取整后试算", "拟覆盖家数", "等待择时", "新闻延迟"],
      list.map((r) => [label(r.rule), pct(r.budget, 0), pct(r.illustrative), r.names, r.waiting, r.paused]),
    ) +
      foot(
        "取整试算按信号日收盘价，尚未经过开盘价、限价、现金和费用核验。有交易阻碍时，实际仓位可能偏离模拟目标。",
      ),
    pill(R.signal.nextSession || "等待交易日历", "tag"),
  );
}
function insight(r) {
  if (!r) return "尚未形成同期对照。";
  if (r.excess === null) return pairState[r.status] + "，暂时无法估计新闻增量。";
  let effect = r.both
    ? "收益较高，最大回撤也较小。"
    : r.excess > 0
      ? "收益较高，回撤没有同时收窄。"
      : r.relief > 0
        ? "最大回撤收窄，收益没有同时提高。"
        : "两项指标尚未同时改善。";
  return effect + (r.status === "CARRY" ? "本期延续了此前延迟入场的影响。" : "");
}
function sampleProgress() {
  const s = R.signal,
    v = Object.values(R.currentNews),
    a = Object.values(s.stocks);
  const flag = a.filter((x) => x.technical.enter).length;
  const step = (ok, title, detail) =>
    `<div class="step ${ok ? "" : "off"}"><div><b>${title}</b><small>${detail}</small></div></div>`;
  return panel(
    "观察进度",
    step(true, "月度名单已锁定", s.formation + "　·　" + a.length + " 家") +
      step(
        true,
        "C 组 100%　/　R6 " + pct(s.r6.target, 0),
        "中证 800 全收益 " + num(s.r6.level) + "　·　60 日均线 " + num(s.r6.mean),
      ) +
      step(true, "严格买入条件满足 " + flag + " 家", "前一交易日冻结支撑压力，再检验量价与趋势") +
      step(
        v.some((x) => x.status === "OBSERVED"),
        "合格新闻 " + v.filter((x) => x.status === "OBSERVED").length + " / " + a.length,
        "分析时间及首次出现的事件均需核验",
      ) +
      step(
        !!R.cumulative,
        R.cumulative ? "已结算 " + R.cumulative.days + " 个交易日" : "等待首次结算",
        R.registered ? "下一交易日 " + (s.nextSession || "待确认") + "，按原始开盘价核算" : "等待新一期信号",
      ) +
      '<div class="line">' +
      next("evidence", "查看凭证") +
      next("monthly", "月度复盘") +
      "</div>",
    pill(R.registered ? "已登记" : "待核验", R.registered ? "pill" : "tag warn"),
  );
}
function outcomeTable(data, title) {
  const base = state.base;
  const list = data.accounts.filter((r) => r.cost === state.cost && r.rule.split("_")[0] === base);
  const values = list.map((r) => [
    label(r.rule),
    money(r.nav),
    ink(r.net),
    pct(r.drawdown),
    pct(r.exposure),
    money(r.fees + r.slip),
    r.fills + " / " + r.blocked,
    r.delayed,
    r.waiting,
  ]);
  return panel(
    title,
    table(
      [
        "研究组",
        "期末权益",
        "净收益",
        "最大回撤",
        "平均投入",
        "费用＋滑点",
        "成交 / 受阻",
        "新闻延迟",
        "等待股日",
      ],
      values,
      (i) => list[i].rule === target(),
    ) +
      foot(
        "净收益已扣除模拟费用与滑点。等待股日按每天等待技术条件的股票数累加。新闻缺失时沿用基准行为，余额相同不能证明新闻效果为零。",
      ),
    pill(data.days + " 日", "tag"),
  );
}
function overview() {
  const data = R.cumulative,
    s = R.signal,
    selected = data?.pairs.find((r) => r.cost === state.cost && r.rule === target() && r.vs === state.base);
  let header = "",
    body = "";
  if (data) {
    const f = (rule) => data.accounts.find((a) => a.rule === rule && a.cost === state.cost);
    const base = f(state.base),
      extra = f(target());
    header =
      card(label(state.base) + " · 累计净收益", pct(base.net), "最大回撤 " + pct(base.drawdown), "accent") +
      card(label(target()) + " · 累计净收益", ink(extra.net), "最大回撤 " + pct(extra.drawdown)) +
      card("净收益差 · 百分点", ink(selected.excess, pp), pairState[selected.status]) +
      card("回撤改善 · 百分点", pp(selected.relief), "正值代表回撤收窄");
    body = panel(
      "前瞻对照",
      plot("forward") +
        '<div class="inset"><b>' +
        insight(selected) +
        "</b><p>启动至今 " +
        data.days +
        " 个收盘。" +
        (data.coverage.skipped.length ? "其中 " + data.coverage.skipped.length + " 日缺少事前信号。" : "") +
        "短期结果仅供观察，不作年化推算。</p></div>",
      pill(data.start + " 至 " + data.through, "tag"),
    );
  } else {
    header =
      card("已结算交易日", "0 天", "待下一交易日开盘与收盘", "accent") +
      card("基准仓位 · " + state.base, pct(state.base === "C" ? 1 : s.r6.target, 0), "按收盘信号确定的上限") +
      card(
        "严格买点",
        Object.values(s.stocks).filter((r) => r.technical.enter).length + " / " + s.roster.length,
        "满足条件的样本数",
      ) +
      card(
        "新闻配对",
        R.eventAudit.coverage.pairs + " 对",
        "历史合格判断 " + R.eventAudit.coverage.eligible + " 条",
      );
    if (D && ["TECH", "ENTER"].includes(state.series)) {
      const left = historical(target(), 5),
        base = historical(state.base, 5);
      body = panel(
        "开发期表现 · 供前瞻比较",
        plot("dev5") +
          '<div class="inset"><b>年化 ' +
          pct(base.annualized_return) +
          " → " +
          pct(left.annualized_return) +
          "　·　最大回撤 " +
          pct(base.max_drawdown) +
          " → " +
          pct(left.max_drawdown) +
          "</b><p>历史 Top 800 样本，5 个名额。该曲线与当前公开主板模拟分开记录。</p></div>",
        next("history", "119 个月明细"),
      );
    } else
      body = panel(
        "等待开盘核验",
        '<p class="lead">首个交易日尚未结算。</p><p>公开样本已登记。历史开发期没有同口径的 DeepSeek 分析记录，新闻组从本次登记后独立积累。</p><div class="inset">缺少模型判断时，保留对应基准的模拟行为，新闻贡献显示为空。</div>',
      );
  }
  return (
    '<div class="cards">' +
    header +
    '</div><div class="split">' +
    body +
    sampleProgress() +
    "</div>" +
    (data ? outcomeTable(data, "启动以来 · 已结算结果") : "") +
    previewTable() +
    rosterTable()
  );
}
function monthProgress(m) {
  const whole = R.months.filter((x) => x.complete && x.month <= m.month);
  const rows = m.pairs.filter(
    (x) => x.cost === state.cost && (x.rule.startsWith(state.base + "_") || x.rule === "R6"),
  );
  const totals = rows.map((p) => {
    const cohort = whole.map((x) =>
      x.pairs.find((r) => r.rule === p.rule && r.vs === p.vs && r.cost === p.cost),
    );
    const eligible = cohort.filter((r) => r.excess != null);
    return [
      label(p.rule),
      label(p.vs),
      eligible.length + " / " + whole.length,
      eligible.length ? eligible.filter((r) => r.excess > 1e-12).length : "—",
      eligible.length ? eligible.filter((r) => r.relief > 1e-12).length : "—",
      eligible.length ? eligible.filter((r) => r.both).length : "—",
      p.requiresNews ? eligible.filter((r) => r.status === "CARRY").length : "—",
    ];
  });
  const observations = R.decisions.filter((x) => x.day.startsWith(m.month) && x.signal);
  const marks = observations.flatMap((x) =>
    Object.entries(x.news)
      .filter(([, n]) => n.receipt)
      .map(([k, n]) => [
        x.day,
        esc(k),
        statusText[n.status] || "未核实",
        clock(n.completed),
        n.events.filter((e) => e.status === "OBSERVED").length,
        n.pause ? "暂停新增" : "无新增限制",
        "<code>" + esc(n.receipt) + "</code>",
      ]),
  );
  return (
    panel(
      "截至本月 · 完整月份统计",
      (whole.length
        ? table(
            ["研究组", "对照组", "可比较月 / 完整月", "收益提高月", "回撤收窄月", "同时改善月", "延续影响月"],
            totals,
          )
        : "<p>尚无完整月份。月中启动、尚未封存或缺少事前记录的月份单独列示。</p>") +
        foot(
          "计数反映改善出现的频率。新闻未改变交易且无前期影响时不计入可比较月。启动以来的账户曲线保留全部结算日。",
        ),
      pill(whole.length + " 个完整月", "tag"),
    ) +
    peerMonth(m) +
    panel(
      "新闻参与情况",
      (marks.length
        ? table(["开盘日", "股票", "凭证状态", "完成分析", "新增有效事件", "模拟规则", "研究凭证"], marks)
        : "<p>本期未收到符合录入时限的结构化记录。</p>") +
        foot(
          "已核验 " +
            m.coverage.eligible +
            " 个股票日，正向 " +
            (m.coverage.positive || 0) +
            "，中性或相抵 " +
            (m.coverage.flat || 0) +
            "，负向 " +
            (m.coverage.negative || 0) +
            "。缺分析 " +
            (m.coverage.statuses.MISSING || 0) +
            "，无可用标题 " +
            (m.coverage.statuses.NO_HEADLINES || 0) +
            "。仅符合条件的新增负面事件触发暂停。",
        ),
    )
  );
}
function monthNotes(m, comparisons, accounts) {
  const compare = (suffix, other = "") =>
    comparisons.find((x) => x.rule === state.base + suffix && x.vs === state.base + other);
  const tech = compare("_TECH"),
    news = compare("_NEWS"),
    extra = compare("_TECH_NEWS", "_TECH");
  const names = accounts.filter((x) =>
    [
      state.base,
      state.base + "_TECH",
      state.base + "_NEWS",
      state.base + "_TECH_NEWS",
      state.base + "_ENTER",
    ].includes(x.rule),
  );
  const exposure =
    Math.abs(tech.less_exposure) < 1e-10
      ? "与基准相同"
      : (tech.less_exposure > 0 ? "比基准低 " : "比基准高 ") +
        num(Math.abs(tech.less_exposure) * 100) +
        " 个百分点";
  const detail = (p) =>
    p.excess == null
      ? ""
      : " 净收益差 " + pp(p.excess) + " 个百分点，回撤改善 " + pp(p.relief) + " 个百分点。";
  const review = panel(
    "本月判断",
    '<div class="reading"><p><b>严格择时</b>　' +
      insight(tech) +
      detail(tech) +
      "平均投入" +
      exposure +
      "。</p>" +
      "<p><b>新闻延迟</b>　" +
      insight(news) +
      detail(news) +
      "本月出现 " +
      (m.coverage.adverse || 0) +
      " 个符合暂停条件的股票日。</p>" +
      "<p><b>在择时基础上再加新闻</b>　" +
      insight(extra) +
      detail(extra) +
      "</p>" +
      "<p>" +
      (m.complete ? "本月已覆盖所有登记日，仍需跨月跟踪。" : "该月不进入完整月份统计。") +
      "仅观察交易差异，保留原评分与风险规则。</p></div>",
    pill(state.base + " 组", "tag"),
  );
  const path = panel(
    "最大回撤发生在哪一天",
    table(
      ["研究组", "最大回撤", "峰值日期", "低点日期", "回到峰值", "峰谷损失"],
      names.map((a) => {
        const w = a.worst;
        return [
          label(a.rule),
          pct(a.drawdown),
          w.trough ? w.peak || "期初本金" : "—",
          w.trough || "—",
          w.trough ? w.recovered || "期内未恢复" : "—",
          money(w.loss),
        ];
      }),
    ) + foot("含期初权益。恢复日期为最低点之后首次回到此前峰值的收盘日，仅观察本月。"),
  );
  const daily = comparisons.filter((x) => x.excess != null);
  const attribution = panel(
    "收益差如何形成",
    table(
      ["观察组", "对照组", "扣费前差", "费用影响", "净收益差", "最大正贡献日", "最大负贡献日"],
      daily.map((x) => [
        label(x.rule),
        label(x.vs),
        pp(x.beforeCosts, 3),
        pp(x.costEffect, 3),
        ink(x.excess, (v) => pp(v, 3)),
        x.best.contribution > 1e-12 ? x.best.day + "　" + pp(x.best.contribution, 3) : "—",
        x.worst.contribution < -1e-12 ? x.worst.day + "　" + pp(x.worst.contribution, 3) : "—",
      ]),
    ),
    pill("百分点", "tag"),
  );
  return (
    review +
    path +
    attribution +
    foot(
      "费用影响为基准与观察组的费用和滑点分别除以各自期初权益后的差。扣费前差按实际模拟成交加回费用，不重新配仓。每日贡献相加等于月度净收益差。",
    )
  );
}
function monthly() {
  const m = R.months.find((x) => x.month === state.month);
  if (!m)
    return (
      '<div class="notice"><b>首月尚无收盘结算</b>　首个可结算日为 ' +
      (R.signal.nextSession || "下一交易日") +
      "。本月从 " +
      R.start +
      " 开始，按不完整月份列示。</div>" +
      previewTable() +
      rosterTable()
    );
  const a = m.accounts.filter((r) => r.cost === state.cost),
    f = (name) => a.find((x) => x.rule === name);
  const comparisons = m.pairs.filter(
    (p) => p.cost === state.cost && (p.rule.startsWith(state.base + "_") || p.rule === "R6"),
  );
  const cover = m.coverage;
  const list = R.trades.filter(
    (x) => x.day.startsWith(m.month) && x.cost === state.cost && x.rule.split("_")[0] === state.base,
  );
  const monthInfo = [
    m.closed ? "已封存" : "月内跟踪",
    m.firstPartial ? "月中启动" : "",
    cover.skipped.length ? "漏登记 " + cover.skipped.length + " 日" : "",
    m.complete ? "完整月份" : "",
  ]
    .filter(Boolean)
    .join(" · ");
  const keys = a.filter((r) => r.rule.split("_")[0] === state.base);
  return `<div class="line"><h2>${m.month}　${pill(monthInfo, m.complete ? "pill" : "tag warn")}</h2><span class="meta">${m.start} 至 ${m.through} · ${m.days} 个交易日</span></div>
 <div class="cards">${card(label(state.base) + "净收益", pct(f(state.base).net), "月内回撤 " + pct(f(state.base).drawdown), "accent")}
 ${card("严格择时净收益", ink(f(state.base + "_TECH").net), "月内回撤 " + pct(f(state.base + "_TECH").drawdown))}
 ${card("合格新闻覆盖", cover.eligible + " / " + cover.stockDays, "按股票 × 信号日计数")}
 ${card("当月风险否决", num(cover.veto || 0, 0) + " 次", "证据不足 " + (cover.unverified || 0) + " 次")}</div>
 ${monthNotes(m, comparisons, a)}
 ${outcomeTable(m, "当月账本")}
 ${panel(
   "逐项比较 · 本月",
   table(
     ["观察组", "对照组", "净收益差 / 百分点", "回撤改善 / 百分点", "两项改善", "证据状态"],
     comparisons.map((p) => [
       label(p.rule),
       label(p.vs),
       ink(p.excess, pp),
       pp(p.relief),
       p.both === null ? "—" : p.both ? "是" : "否",
       pairState[p.status],
     ]),
   ) +
     foot(
       "联合组与严格择时组相比，可单独观察新闻的影响。回撤按上月末权益及本月每日收盘计算。新闻没有实际改变交易时，单独的新闻增量留空。",
     ),
 )}
 ${panel(
   m.closed ? "月末现金与持股" : "本月最新现金与持股",
   table(
     ["组别", "期初权益", "期末现金", "应收", "期末股数", "单边换手"],
     keys.map((x) => [
       label(x.rule),
       money(x.initial),
       money(x.end_cash),
       money(x.end_claims),
       Object.entries(x.holdings)
         .map(([k, v]) => esc(k) + " × " + num(v, 0))
         .join("<br>") || "空仓",
       pct(x.turnover),
     ]),
   ),
 )}
 ${panel(
   "模拟成交与阻碍",
   list.length
     ? table(
         ["日期", "研究组", "代码", "触发", "方向", "成交 / 请求股数", "价格", "费用与滑点", "结果"],
         list
           .sort((a, b) => b.day.localeCompare(a.day))
           .map((o) => [
             o.day,
             label(o.rule),
             esc(o.code),
             drivers[o.trigger] || esc(o.trigger),
             o.side === "BUY" ? "买" : "卖",
             o.filled + " / " + o.requested,
             num(o.price, 4),
             num(o.fees + o.slip),
             reasons[o.reason] || esc(o.reason),
           ]),
       )
     : "<p>本月当前组没有模拟成交尝试。</p>",
 )}
 ${monthProgress(m)}
 ${panel("下次复核", "<p>核对风险否决、跳过的交易日和未成交原因。再检查新闻是否改变过买点、择时是否主要依靠空仓降低回撤。一个月的结果不会改变模型权重。</p>" + foot(cover.skipped.length ? "缺少事前信号的交易日　" + cover.skipped.join("、") : "本期没有跳过的信号日。"))}`;
}
