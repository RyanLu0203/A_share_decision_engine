function eventsPage() {
  const a = R.eventAudit,
    u = a.coverage;
  const fmtCounts = (q) =>
    ["正向", "中性", "负向", "不确定"]
      .filter((k) => q[k])
      .map((k) => q[k] + " " + k)
      .join(" · ");
  const proof = R.examples
    .map((x) => {
      const caption = `<div class="list">${x.title ? row("同批标题分析 · " + clock(x.title.completed), fmtCounts(x.title.counts)) : ""}${row("研究判断 · " + clock(x.observed), fmtCounts(x.events))}</div>`;
      const body = table(
        ["观察期", "起算收盘", "到期收盘", "个股变化", "中证 800 全收益", "相差百分点"],
        x.outcomes.map((y) => [
          y.sessions + " 日",
          y.start || "—",
          y.end || "—",
          y.status === "OBSERVED"
            ? ink(y.change)
            : { PENDING: "未到期", INCOMPLETE: "缺资料", OUTSIDE_WINDOW: "超出窗口" }[y.status] || "—",
          pct(y.market?.change),
          pp(y.market?.difference),
        ]),
      );
      return panel(
        esc(x.symbol) + " · 事件跟踪",
        caption +
          body +
          foot(
            "从判断后首个完整交易日的收盘起算，按公开日涨跌幅连乘。同期指数取覆盖同一日期和交易日数的首份 R6 记录，差值仅供了解市场背景。单只股票的走势不能归因于模型。",
          ) +
          "<details><summary>凭证编号</summary><code>" +
          esc(x.receipt) +
          [...new Set(x.outcomes.map((y) => y.market?.index).filter(Boolean))]
            .map((id) => "<br>H00906　" + esc(id))
            .join("") +
          "</code></details>",
        pill(esc(x.model), "tag"),
      );
    })
    .join("");
  const names = R.signal.roster.filter((x) => x.symbol);
  const latest = names.map((x) => {
    let v = R.currentNews[x.symbol],
      s = R.signal.stocks[x.symbol];
    return [
      stock(x.symbol, x.name),
      s.headlineCount,
      v ? statusText[v.status] : "已封存",
      v?.direction == null
        ? "—"
        : v.direction === 0
          ? "正负相抵或中性"
          : v.direction > 0
            ? "偏正向"
            : "偏负向",
      v?.pause ? "延后新增" : "—",
    ];
  });
  return `<div class="cards">${card("历史研究判断", num(u.total, 0), "截至信号登记时的审计快照", "accent")}
 ${card("合格模型判断", num(u.eligible, 0), "去重 " + u.repeated + " 条 · 排除 " + u.excluded + " 条")}
 ${card("无结构化模型凭证", num(u.withoutModel, 0), "缺失不能当成中性")}
 ${card("有效配对", num(u.pairs, 0) + " 对", "尚未匹配 " + u.unmatched + " 条")}</div>
 <div class="notice ${!u.pairs ? "warn" : ""}"><b>${u.pairs ? "事件与组合分别验证" : "新闻增量尚不可判断"}</b>　${u.pairs ? "同日、同行业、基础状态一致，价值及择时分差均不超过 5 分。" : "目前缺少满足条件且方向不同的配对。两次分析使用同一批标题时，不会计为两个独立样本。"} </div>
 ${panel(
   "本期样本 · " + R.signal.day,
   table(["公司", "可见标题", "研究凭证", "新增事件方向", "模拟影响"], latest) +
     foot(
       session
         ? "点击公司进入个股页，再点击「情绪分析」。会优先使用合格缓存，新请求可能计费。返回本页可查看新凭证，系统不会后台批量请求。"
         : "离线报告不会调用模型。联网工作台内可进入个股页，再点击「情绪分析」。新请求可能计费。",
     ) +
     foot(
       "仅取同一行情快照、下一交易日 09:15 前已经完成并保存的第一份合格结构化研究记录。登记后的新凭证在结算时一并核验。",
     ),
 )}
 ${peerPanel()}
 ${panel(
   "事件配对跟踪 · 3 / 5 / 10 / 20 日",
   table(
     ["交易日", "已到期可用", "待到期", "缺失", "超出窗口", "独立信号日", "配对日均差 / 基点"],
     R.matched.horizons.map((h) => [
       h.sessions,
       h.observed,
       h.pending,
       h.incomplete,
       h.outsideWindow,
       h.signalDates,
       num(h.meanDailyDifferenceBps),
     ]),
   ) +
     foot(
       "信号日期过后，首次核对时锁定配对，保留各期限首次到期的数据。配对日均差为方向较高股票相对两股等权组合的表现，先按信号日聚合。最近行情窗口 " +
         a.firstSession +
         " 至 " +
         a.lastSession +
         "，共锁定 " +
         R.matched.pairs.length +
         " 对。核验时间 " +
         clock(a.asOf) +
         "。",
     ),
 )}
 ${proof}<div>${panel("如何检验新闻", '<div class="reading"><p><b>先看时间与来源。</b>同一事件按标题和来源去重，排除旧闻和不确定信息。首次研究判断用于记录情绪，不用后来的结论替换。</p><p><b>只检验一条防守规则。</b>近期事件同时具备负向、可能重大、新增披露，并来自公告索引或指定证券媒体时，新闻组暂停该股新增仓位 3 个交易日。到期再用当日证据复核。</p><p><b>区分两种问题。</b>正向与负向的后续表现通过事件配对观察。组合试验只检验延后新增的影响，正向信息不会提高仓位，也不能推翻风险否决。正式新闻权重始终为零。</p></div>')}</div>`;
}
function evidencePage() {
  const s = R.signal,
    r = s.r6;
  const records = [
    ["初始登记", R.first],
    ["最新记录", R.last],
    ["工作台", R.inputs.workspace],
    ["月度质量", s.quality],
    ["每日截面", s.panel],
    ["指数与日历", R.inputs.index],
    ["新闻审计", s.newsAudit],
    ...R.settlements
      .slice(-1)
      .flatMap((z) => [
        ["最近结算", z.sha],
        ["结算截面", z.panel],
        ...Object.entries(z.sources).map(([k, v]) => ["开收盘 · " + k, v.receipt]),
      ]),
    ...(R.closedReceipts || []).map((x) => [x.month + " 月报", x.sha]),
    ...(D
      ? [
          ["V2 历史账本", D.study],
          ["V2.1 开发期复核", D.sha],
        ]
      : []),
  ];
  const named = {
    csindex_tri: "中证指数 · H00906",
    szse_calendar: "深交所日历",
    baostock_calendar: "BaoStock 日历",
    baostock_paper: "BaoStock · 不复权",
    eastmoney_distributions: "东方财富 · 分配",
    sina_day: "新浪日线",
    tencent_day: "腾讯日线",
  };
  const entry = (sym, x) => [
    esc(sym),
    esc(named[x.provider] || x.provider),
    esc(clock(x.observed)),
    num(x.ms, 0),
    x.error ? esc(x.error) : pill("已接收"),
    esc(x.endpoint),
  ];
  const receipts = [
    ...s.indexSources.map((x) => entry("指数", x)),
    ...Object.entries(s.priceSources).flatMap(([k, v]) => v.attempts.map((x) => entry(k, x))),
  ];
  const marks = R.settlements.at(-1);
  const executions = marks
    ? Object.entries(marks.sources).flatMap(([k, v]) => v.attempts.map((x) => entry(k, x)))
    : [];
  const controls = s.roster
    .filter((x) => x.symbol)
    .map((q) => {
      const z = s.stocks[q.symbol].technical;
      const band = (x) => (x ? num(x.low) + " – " + num(x.high) : "—");
      return [
        stock(q.symbol, q.name),
        esc(z.frozenAt || "—"),
        num(z.ma20),
        num(z.ma60),
        num(z.adx),
        num(z.volumeRatio),
        band(z.support),
        band(z.resistance),
      ];
    });
  return `<div class="grid">${panel("仓位判断依据", '<div class="list">' + row("中证 800 全收益", num(r.level)) + row("60 日均线", num(r.mean)) + row("相对均线", ink(r.level / r.mean - 1)) + row("主板上涨家数", r.breadth.up + " / " + r.breadth.count) + row("R6 仓位上限", pct(r.target, 0)) + "</div>" + foot("指数低于均线 98% 进入弱市，高于 102% 解除。主板总成交额缺少完整历史时，同时检验放量与未放量分支，只有全部分支给出相同仓位才登记。"))}
 ${panel("登记与结算时间", '<div class="list">' + row("最近登记", s.day + "　" + clock(s.asOf)) + row("最近结算", R.cumulative?.through || "尚未结算") + row("下一交易日", (R.registered && s.nextSession) || "待核验") + row("收盘及登记凭证", R.total + " 份") + "</div>" + foot("全部时间为上海时间。先冻结收盘证据，下一开盘才可能模拟成交。交易日跳过时仅记录实际权益变化。等到下月首个真实收盘后，封存上月的复盘。"))}</div>
 ${panel("技术面依据", table(["股票", "区间冻结日", "MA20", "MA60", "ADX", "量比", "支撑区间", "压力区间"], controls) + foot("采用交叉核对后的复权价格。前一日冻结确认过的摆动高低点，以 ATR 定义区间。严格买入要求突破，或趋势、量价与上方空间共同满足条件。破位或趋势量价共振时退出。缺项留空。"))}
 ${marks ? panel("最近一次结算来源", table(["股票", "来源", "观察时间", "耗时 / 毫秒", "状态", "公开端点"], executions) + foot("本次覆盖 " + marks.days.join("、") + "，于 " + clock(marks.asOf) + " 核验完成。每个交易日的收益均采用当天收盘，资料晚到的日期单独保留。"), pill(marks.days.length + " 日", "tag")) : ""}
 ${panel("信号日数据来源", table(["范围", "来源", "观察时间", "耗时 / 毫秒", "状态", "公开端点"], receipts) + foot("各来源并发请求，先展示暂定观察，再核准原始开高低收、权益与日历。全市场主板涨跌来自东方财富每日截面。"))}
 ${panel(
   "数据凭证",
   table(
     ["资料", "SHA-256"],
     records.map(([k, v]) => [k, "<code>" + esc(v) + "</code>"]),
   ) + foot("研究账户与手动模拟账本分离，技术择时和新闻均无实盘权限。每次复核按摘要读取当时输入。"),
 )}
 ${panel("统一模拟口径", '<div class="reading"><p>10 万元本金，5 个名额，未用资金留现金，100 股向下取整。用前一日未复权收盘定数量，下一交易日按未复权开盘价先卖后买。单笔受前 20 日平均成交额 1% 和涨跌停等限制。停牌不成交，权益按核验后的登记、除权和发放日期处理。</p><p>模拟佣金 0.03%，最低 5 元，单向滑点 0.05%。前瞻卖出税假设 0.05%，开发期沿用其历史分段设置。双倍成本仅翻倍佣金与滑点。按日收盘净值计算收益与回撤，不计现金利息。账户简化假设未包含全部真实交易费用。</p><p>历史比较固定于开发期，选择规则存在样本内偏差。月内回撤包含上月末净值，累计回撤从首期本金持续计算。新闻分析只用于独立研究，不会自动升为正式模型。</p></div>')}
 `;
}
