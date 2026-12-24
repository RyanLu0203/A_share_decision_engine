function methodCards() {
  const rows = [
    [
      "01",
      "数据与存储",
      "从月末主板清单出发，核对交易日、收盘、行业和年度财报。以内容校验值锁定每次观察，保留缺失、冲突及失败记录。",
    ],
    ["02", "估值与质量", HELP.c + " 至少需要 10 家可比公司，沿用原排名取行业前 1/5。" + HELP.quality],
    [
      "03",
      "技术观察",
      "日涨跌来自同日行情记录。区间变化比较月内首、末收盘价，均线以最近连续交易日简单平均。此处不生成进出场信号。",
    ],
    [
      "04",
      "模拟建仓",
      HELP.paper + " 可比公司较多的行业优先，同数量按行业代码排序。行业内取首个可试算的估值名次。",
    ],
    [
      "05",
      "历史复盘",
      "C 为历史低估值加财务门槛，R6 管理市场压力下的仓位。F2 在短期修复、利率与估值条件上叠加成交额和方向。历史信号与月末观察独立。",
    ],
    [
      "06",
      "使用边界",
      "档案不接券商，不联网更新。未接入盘前增量、新闻语义、真实持仓和完整 P8 风险校验。当前版本不生成买卖建议、未来收益预测或下单指令。",
    ],
  ];
  return `<div class="pair methods">${rows.map(([n, k, v]) => `<section class="panel"><span class="seq">${n}</span><h2>${k}</h2><p>${v}</p></section>`).join("")}</div>`;
}
function sources() {
  const status = D.sample ? "虚构样本" : D.status === "PARTIAL" ? "部分证据缺失或被拒绝" : "历史观察";
  const age = Math.floor((Date.now() + 8 * 3600000 - Date.parse(D.date + "T00:00:00Z")) / 86400000);
  const fails = D.sources.filter((r) => r.error).length;
  const details = `<section class="panel">
    ${cardTitle("资料时间线", "均为北京时间，行情日期与实际核对时间分开记录。", tag(status, D.status === "PARTIAL" ? "warn" : "blue"))}
    <div class="timeline">${[
      ["行情日期", D.date],
      ["估值依据", D.period + " 年报"],
      ["月报行情核对", clock(D.marketAsOf)],
      ["估值核对", clock(D.valuationAsOf)],
      ["质量核对", clock(D.asOf)],
      ["简称及走势", clock(D.tapeAsOf)],
    ]
      .map(([k, v]) => stat(k, esc(v)))
      .join("")}</div>
    ${tip(
      D.sample
        ? "所有金额、交易日、名称及代码均为虚构，仅用于交互示范。"
        : `行情为固定快照。${age >= 0 ? "距本机日期 " + age + " 天。" : ""}${age > P.maxAgeDays ? "超过 " + P.maxAgeDays + " 天提示阈值，资料已过期。" : ""}年报为事后观测版本。${D.warnings.includes("MARKET_PARTIAL") ? "行情来源覆盖未达完整标准。" : ""}${D.warnings.includes("REJECTED_EVIDENCE") ? "部分财务证据未通过核验。" : ""}未获独立财报验证或交易授权。`,
      "warn"
    )}
  </section>`;
  let content = methodCards();
  if (S.sourceTab === "audit")
    content = `<section class="panel flush">
    ${cardTitle("公开数据来源", D.sample ? "虚构数据由本地示范程序生成。" : `${D.sources.length} 条来源记录 · ${fails} 条请求失败 · ${num(C.total - C.full)} 只月内收盘序列不完整`, button("export", icon("download") + " 导出来源", "sources", "btn", "", D.sample ? "disabled" : ""))}
    ${
      D.sample
        ? empty("示范模式不请求外部数据", "使用固定虚构样本测试交互，所有来源标为 fictional。")
        : `<div class="scroll"><table class="sourcetable"><thead><tr><th>来源 / 字段组</th><th class="left">接口或证据标识</th><th>日期</th><th>记录数</th><th>观察时间</th><th>请求状态</th></tr></thead><tbody>
    ${D.sources.map((a) => `<tr><td><b>${esc(a.provider)}</b><small>${esc(a.table || "")}</small></td><td class="left"><code>${esc(a.endpoint)}</code></td><td>${day(a.date)}</td><td>${num(a.rows)}</td><td>${clock(a.observed_at)}</td><td>${a.error ? tag(a.error, "warn") : tag("收到", "good")}</td></tr>`).join("")}</tbody></table></div>`
    }
    <div class="panelnote">收到表示请求成功，各字段仍需单独检查。简称优先使用 BaoStock，东方财富补缺并核对，冲突则停止该股试算。月末价格仅取原月报，补充收盘序列不改写估值。</div>
  </section>`;
  if (S.sourceTab === "refs")
    content = `<section class="panel">${cardTitle("本地输入校验值", "SHA-256 · 校验值标识归档版本，不代表交易许可。")}
    ${
      !D.sample
        ? Object.entries({ ...D.refs, ...(H?.ref || {}) })
            .map(([k, v]) => `<div class="kv digest"><span>${esc(k)}</span><code>${esc(v)}</code></div>`)
            .join("")
        : empty("示范模式", "没有外部数据凭据。")
    }
    <h3>版本</h3><p>${[D.version, ...D.policies, P.version].map(esc).join("　·　")}</p>
    ${H ? tip(`复盘只读取已归档的研究结果，数据截止 ${day(H.asOf)}。历史实验使用单独的本地研究库。公开月报与试算无需登录 CSMAR。`) : ""}
  </section>`;
  return (
    heading(
      "数据与方法",
      "追踪每次数据观察、选股口径及当前版本支持的范围。",
      button("guide", icon("book") + " 使用指南")
    ) +
    details +
    `<div class="tabs separated">${[
      ["audit", "数据来源"],
      ["refs", "归档校验"],
      ["methods", "模型与边界"],
    ]
      .map(([v, t]) => button("sourceTab", t, v, S.sourceTab === v ? "on" : ""))
      .join("")}</div>` +
    content
  );
}
function guide() {
  const steps = [
    ["home", "读市场", "查看月末市场宽度和 C 条件筛选过程。"],
    ["sectors", "看行业", "比较行业覆盖、估值、质量与涨跌中位数，进入行业名单。"],
    ["pool", "选股票", "按行业和财务质量筛选，勾选股票并排对比。"],
    ["stock", "诊个股", "搜索简称或代码，核对估值、质量、走势和原始凭据。"],
    ["plan", "试建仓", "设置本金、5 或 8 个名额和档位，检查一手成本及现金余额。"],
    ["review", "查持仓", "检查模拟仓位、集中度和财务风险，也可在本窗口修改股数和现金。"],
    ["history", "看复盘", "比较 C、R6、F2 的净值与回撤，回看回补事件。"],
    ["sources", "查依据", "查看资料时间、接口和归档校验值。"],
  ];
  modal(
    "第一次使用",
    `<p>从一只股票开始，或沿下面的流程浏览。按 ⌘ K 或 Ctrl K 随时搜索。</p>
    <div class="guidesteps">${steps.map(([k, t, s], i) => go(k, `<span class="seq">0${i + 1}</span><div><b>${t}</b><small>${s}</small></div>${icon("right", 16)}`, "guidestep")).join("")}</div>
    ${tip(D.sample ? "当前是完全虚构的界面示范。" : `行情固定在 ${day(D.date)}。公开月报与历史回测不共用样本或时钟。试算只在本机进行，不代表今日交易指令。`, "warn")}`
  );
}
function exportRows(kind) {
  const mode = D.sample ? "虚构示例" : "历史研究";
  let rows = [];
  if (kind === "pool") {
    rows = [
      [
        "行情日期",
        "代码",
        "简称",
        "行业",
        "收盘",
        "当日涨跌%",
        "月内变动%",
        "估值分",
        "质量分",
        "财务门槛",
        "符合C条件",
        "可试算",
        "风险项",
        "质量报告",
      ],
      ...filtered().map((r) => [
        D.date,
        r.id,
        r.name,
        r.sector,
        r.price,
        r.change,
        r.move,
        r.value,
        r.score,
        STATUS[r.status],
        r.c ? "是" : "否",
        r.paper ? "是" : "否",
        r.flags.concat(r.issues).join("、"),
        D.refs["monthly-quality"],
      ]),
    ];
  } else if (D.center && (kind === "month_all" || kind === "month_priority")) {
    rows = FocusLists.csv(kind === "month_priority");
  } else if (kind === "sectors") {
    rows = [
      [
        "日期",
        "行业",
        "样本",
        "可比",
        "符合C",
        "板块PE中位数",
        "质量中位数",
        "当日涨跌中位%",
        "月内变动中位%",
        ...(D.center ? ["热度收盘日", "行业热度", "近五日变化点数", "阶段", "热度有效数", "热度总样本"] : []),
      ],
      ...filteredSectors().map((g) => [
        D.date, g.name, g.total, g.ranked, g.c, g.pe, g.quality, g.daily, g.median,
        ...(D.center ? [D.center.market.day, g.heat, g.heatChange, g.heatPhase, g.heatValid, g.heatTotal] : []),
      ]),
    ];
  } else if (kind === "plan") {
    const p = scenario();
    rows = [
      [
        "日期",
        "口径",
        "本金",
        "容量",
        "档位%",
        "目标上限%",
        "代码",
        "简称",
        "行业",
        "价格",
        "股数",
        "纸面市值",
        "费用",
        "滑点",
        "假设现金余额",
        "整手差额",
        "规则版本",
      ],
      ...p.lines.map((l) => [
        D.date,
        S.mode,
        S.capital,
        S.slots,
        S.tier,
        p.target / 100,
        l.r.id,
        l.r.name,
        l.r.sector,
        l.r.price,
        l.shares,
        l.amount / 100,
        l.fee / 100,
        l.slip / 100,
        p.left / 100,
        Math.max(0, l.min - p.per) / 100,
        P.version,
      ]),
    ];
  } else if (kind === "history" && S.histScreen === "daily") {
    const day = H.context[S.dayIndex],
      i = S.dayIndex;
    const runs = H.runs.filter((p) => p.cost === 1 && p.slots === S.histSlots && RULES.includes(p.rule));
    rows = [
      [
        "V4信号日",
        "账户日",
        "容量",
        "成本倍数",
        "策略",
        "收盘信号目标%",
        "收盘实仓%",
        "期末资产",
        "市场状态",
        "利率日",
        "融资日",
        "估值基准日",
        "档案",
      ],
      ...runs.map((p) => [
        day.signal_day,
        H.days[i],
        p.slots,
        1,
        p.rule,
        p.budgets[i],
        p.weights[i] / 100,
        p.nav[i],
        day.regime,
        day.rate_day,
        day.margin_day,
        day.review,
        D.refs["flow-v4"],
      ]),
    ];
  } else if (kind === "history" && S.histScreen === "events") {
    rows = [
      [
        "口径",
        "容量",
        "减仓起点",
        "信号日",
        "模拟成交日",
        "领先天数",
        "10日再降档",
        "成交日相对收益%",
        "R6收盘仓位%",
        "F2收盘仓位%",
        "档案",
      ],
      ...H.events
        .filter((e) => e.slots === S.histSlots)
        .map((e) => [
          "V4 原始标准成本",
          e.slots,
          e.cut,
          e.signal,
          e.execution,
          e.lead,
          e.recut ? "是" : "否",
          exists(e.excess) ? e.excess * 100 : null,
          100 * e.base,
          100 * e.weight,
          D.refs["flow-v4"],
        ]),
    ];
  } else if (kind === "history") {
    rows = [
      [
        "历史截止",
        "版本",
        "策略",
        "容量",
        "倍数",
        "年化收益%",
        "最大回撤%",
        "夏普",
        "单边换手倍数",
        "期末资产",
        "受阻笔数",
        "收据",
      ],
      ...studies()
        .filter((p) => ["C", "R6", S.rule].includes(p.rule))
        .map((p) => [
          H.asOf,
          S.historyMode,
          p.rule,
          p.slots,
          p.cost,
          100 * p.annualized_return,
          100 * p.max_drawdown,
          p.sharpe,
          p.annualized_one_way_turnover,
          p.final_nav,
          p.account.blocked || 0,
          D.refs[S.historyMode === "capped" ? "diagnosis-caps" : "flow-v4"],
        ]),
    ];
  } else if (kind === "sources") {
    rows = [
      ["来源", "表", "接口", "对应日期", "观察时间", "记录数", "错误"],
      ...D.sources.map((r) => [r.provider, r.table, r.endpoint, r.date, r.observed_at, r.rows, r.error]),
    ];
  }
  if (rows.length < 2) return showToast("没有可导出的内容");
  const src = URL.createObjectURL(
    new Blob([M.csv(rows.map((r, i) => [i ? mode + " · 不可交易" : "研究限定", ...r]))], {
      type: "text/csv;charset=utf-8",
    })
  );
  const a = document.createElement("a");
  a.href = src;
  a.download =
    "Ashare_" +
    kind +
    "_" +
    (kind === "history"
      ? S.histScreen +
        "_" +
        (S.histScreen === "daily" ? H.context[S.dayIndex].signal_day : H.asOf.slice(0, 10))
      : D.center && (kind.startsWith("month_") || kind === "sectors") ? D.center.market.day : D.date) +
    ".csv";
  a.click();
  setTimeout(() => URL.revokeObjectURL(src), 1200);
  showToast("已生成 " + (rows.length - 1) + " 条 CSV 记录");
}
