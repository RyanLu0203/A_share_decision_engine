const STATUS = { PASS: "通过", FAIL: "未通过", UNKNOWN: "待核实", EXCLUDED: "另评" };
const CHECKS = { cfo: "经营现金流", accruals: "应计比率", leverage: "资产负债率" };
const TYPES = { PASS: "good", FAIL: "bad", UNKNOWN: "warn", EXCLUDED: "" };
const poolLabels = {
  all: "全部主板",
  ranked: "可比估值",
  value: "估值前档",
  c: "C 条件",
  ready: "可试算",
  pass: "财务通过",
  fail: "财务未过",
  unknown: "待核实",
  excluded: "金融另评",
};
function qualityTag(r) {
  return tag(STATUS[r.status], TYPES[r.status]);
}
function stateTag(r) {
  return r.paper
    ? tag("可试算", "good")
    : r.c
      ? tag("仅观察", "warn")
      : r.status === "EXCLUDED"
        ? tag("金融另评")
        : r.status === "UNKNOWN"
          ? tag("待核实", "warn")
          : r.status === "FAIL"
            ? tag("财务未过", "bad")
            : r.rank
              ? tag("估值未入档")
              : tag("无可比排名");
}
function select(id, label, options, current) {
  return `<label class="sel"><span>${label}</span><select id="${id}" aria-label="${label}">${options.map(([k, v]) => `<option value="${esc(k)}" ${String(current) === String(k) ? "selected" : ""}>${esc(v)}</option>`).join("")}</select></label>`;
}
function filtered() {
  return M.screen(U.stocks, { ...S.filters, pool: S.page === "watch" ? "watch" : S.filters.pool }, S.watch);
}
function pool() {
  const f = S.filters,
    watch = S.page === "watch",
    rows = filtered(),
    size = 15;
  f.page = Math.min(f.page, Math.max(1, Math.ceil(rows.length / size)));
  const start = (f.page - 1) * size,
    items = rows.slice(start, start + size);
  const tabs = [
    ["all", C.total],
    ["value", C.selected],
    ["c", C.c],
    ["ready", C.paper],
    ["fail", C.fail],
    ["unknown", C.unknown],
  ];
  const cols = [
    ["price", "收盘价"],
    ["change", "日涨跌"],
    ["move", "月内变动"],
    ["value", "估值分"],
    ["score", "质量分"],
  ];
  return (
    heading(
      watch ? "我的自选" : "股票筛选",
      watch
        ? `已关注 ${S.watch.length} 只　·　${memoryOnly ? "当前窗口临时保存" : "自选保存在当前浏览器"}`
        : `${day(D.date)}　·　${f.sector ? esc(U.sectors.find((g) => g.id === f.sector)?.name) : "沪深主板"}　·　勾选 2 至 3 只可横向对比`,
      button(
        "compare",
        icon("compare") + ` 对比 (${S.compare.length})`,
        "",
        "btn",
        "",
        S.compare.length < 2 ? "disabled" : ""
      ) +
        button(
          "export",
          icon("download") + " 导出名单",
          "pool",
          "btn",
          "",
          !rows.length ? "disabled" : ""
        ) +
        go("plan", "模拟建仓 " + icon("go"), "btn primary")
    ) +
    `<section class="panel flush">
    ${!watch ? `<div class="tabs">${tabs.map(([k, n]) => button("tabPool", poolLabels[k] + ` <span>${num(n)}</span>`, k, f.pool === k ? "on" : "")).join("")}</div>` : ""}
    <div class="tools filters">
      ${fieldSearch("poolQuery", "股票代码、名称、行业", f.term)}
      ${!watch ? select("poolSelect", "范围", Object.entries(poolLabels), f.pool) : ""}
      ${select("sectorSelect", "行业", [["", "所有行业"], ...U.sectors.map((g) => [g.id, g.name])], f.sector)}
      ${select("trendSelect", "趋势", [["", "所有趋势"], ...["双线上方", "均线之间", "双线下方", "缺数"].map((k) => [k, k])], f.trend)}
      ${select(
        "scoreSelect",
        "质量",
        [
          [0, "不限"],
          [50, "≥ 50 分"],
          [60, "≥ 60 分"],
          [70, "≥ 70 分"],
          [80, "≥ 80 分"],
        ],
        f.min
      )}
      <span class="mobilesort">${select(
        "mobileSort",
        "排序",
        cols.map(([k, label]) => [k, label]),
        f.sort
      )}${button("sort", f.sign === 1 ? "升序 ↑" : "降序 ↓", f.sort, "link")}</span>
      <label class="tick"><input id="hideRisk" type="checkbox" ${f.noRisk ? "checked" : ""}>排除风险标识及缺项</label>
      ${button("resetPool", icon("reset", 14) + " 重置", "", "link muted")}
    </div>
    ${S.compare.length ? `<div class="comparebar">已选 ${S.compare.map((id) => button("pick", esc(U.byId.get(id).name || id) + icon("close", 13), id, "chip")).join("")}${button("clearCompare", "清空", "", "link muted")}${button("compare", "查看对比 " + icon("go", 13), "", "link", "", S.compare.length < 2 ? "disabled" : "")}</div>` : ""}
    <div class="scroll"><table class="pooltable"><thead><tr><th>对比</th><th class="left">股票</th><th class="left">行业</th>
    ${cols.map(([k, label]) => sortHead("sort", k, label, f.sort, f.sign)).join("")}
    <th>均线位置</th><th>观察结果</th><th>自选</th></tr></thead>
    <tbody>${items
      .map(
        (r) => `<tr data-stock="${esc(r.id)}">
     <td><input type="checkbox" data-pick="${esc(r.id)}" ${S.compare.includes(r.id) ? "checked" : ""} aria-label="对比 ${esc(r.name || r.id)}"></td>
     <td class="left">${stockLink(r)}</td>
     <td class="left"><span class="truncate" title="${esc(r.sector)}">${esc(r.sector)}</span><small>${r.rank ? `估值 ${r.rank} / ${r.count}` : "无估值排名"}</small></td>
     <td>${num(r.price, 2)}</td><td>${signed(r.change)}</td><td>${signed(r.move)}</td>
     <td>${scoreCell(r.value)}</td><td>${scoreCell(r.score, "blue")}</td>
     <td class="muted">${r.trend}</td><td>${stateTag(r)}</td><td>${star(r)}</td></tr>`
      )
      .join("")}</tbody>
    </table></div>
    ${!items.length ? (watch && !S.watch.length ? empty("自选列表为空", "从股票池或个股页点亮星标，即可在这里查看。", go("pool", "浏览股票池", "btn primary")) : empty("没有匹配股票", "可更改范围或清除筛选条件。", button("resetPool", "重置筛选"))) : ""}
    ${paging(rows.length, f.page, size, "poolPage")}</section>
    ${tip(`估值分是三个行业分位的等权均值乘 100。质量分用于解释，C 条件用三项财务门槛判断。双线指 5 日和 20 日均线。${button("method", "查看口径", "c", "link")}`)}`
  );
}
function scoreCell(v, cls = "") {
  return exists(v) ? `<div class="scorecell">${num(v, 1)}${bar(v, 100, cls)}</div>` : "—";
}
function compareStocks() {
  const rows = S.compare.map((id) => U.byId.get(id));
  if (rows.length < 2) return;
  const pairs = [
    ["行业", (r) => esc(r.sector)],
    ["观察结果", stateTag],
    ["月末收盘价", (r) => money(r.price)],
    ["月内变动", (r) => signed(r.move)],
    ["均线位置", (r) => r.trend],
    ["行业估值名次", (r) => (r.rank ? `${r.rank} / ${r.count}` : "—")],
    ["估值分", (r) => num(r.value, 1)],
    ["质量分", (r) => num(r.score, 1)],
    ["财务门槛", qualityTag],
    ["PE · TTM", (r) => num(r.pe, 2)],
    ["PB · MRQ", (r) => num(r.pb, 2)],
    ["经营现金流", (r) => yi(r.metrics.cfo)],
    ["ROE", (r) => ratio(r.metrics.roe)],
    ["应计比率", (r) => ratio(r.metrics.accruals)],
    ["资产负债率", (r) => ratio(r.metrics.leverage)],
    ["需留意", (r) => esc([...r.flags, ...r.issues].join("、") || "未发现已列示问题")],
  ];
  modal(
    "个股对比",
    `<div class="scroll"><table class="comparetable"><thead><tr><th>${day(D.date)}</th>${rows.map((r) => `<th>${stockLink(r)}</th>`).join("")}</tr></thead><tbody>${pairs.map(([k, fn]) => `<tr><td>${k}</td>${rows.map((r) => `<td>${fn(r)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>${tip("分数以各自行业为基准，不同行业的数值不代表相同的绝对估值。")}`,
    "wide"
  );
}
function verdict(r) {
  const fails = Object.keys(CHECKS)
    .filter((k) => r.checks[k] === false)
    .map((k) => CHECKS[k]);
  if (r.status === "EXCLUDED")
    return ["金融行业需单独评估", "通用工业企业的现金流与杠杆门槛不适用，保留可核对的行情与行业信息。"];
  if (r.status === "UNKNOWN")
    return ["财务证据仍待核实", "缺少可比同行或有效年报指标，无法完成三项门槛判断，暂不纳入 C 条件。"];
  if (r.status === "FAIL")
    return [
      "财务门槛未通过",
      `${fails.join("、")}未达门槛。${r.selected ? "虽进入估值前档，仍被财务条件排除。" : "当前不满足 C 条件。"}`,
    ];
  if (!r.rank) return ["暂缺可比估值", "财务门槛已通过，估值所需因子或可比样本不完整。"];
  if (!r.selected)
    return [
      "财务通过，估值未入前档",
      `行业内估值排名第 ${r.rank}，共 ${r.count} 家。财务质量分不会替代估值筛选。`,
    ];
  if (r.flags.length)
    return ["符合 C 条件，暂缓试算", esc(r.flags.join("、")) + "。请先核实交易状态和当期记录。"];
  return [
    "符合 C 条件，可做预算试算",
    `估值在 ${r.count} 家可比公司中排名第 ${r.rank}，经营现金流为正，应计比率和资产负债率均未超过行业门槛。`,
  ];
}
function stockPlot(r) {
  const price = S.stockChart === "price";
  const lines = price
    ? [
        { values: r.series, name: "收盘" },
        { values: r.ma5, name: "MA5", weight: 1.7 },
        { values: r.ma20, name: "MA20", weight: 1.7 },
      ]
    : [
        { name: "营业收入", values: r.annual.map((y) => y.revenue) },
        { name: "净利润", values: r.annual.map((y) => y.net_profit) },
        { name: "经营现金流", values: r.annual.map((y) => y.cfo) },
      ];
  return `<section class="panel">${cardTitle(price ? "月内走势" : "近三年财务", "", seg("stockChart", { price: "收盘走势", annual: "财务趋势" }, S.stockChart))}
    ${legend(lines)}
    ${price ? chart(D.days, lines, { area: true, height: 222, left: r.price >= 1000 ? 66 : 51, axis: (v) => num(v, 2), format: (v) => money(v) }) : annualBars(r, lines)}
    <div class="plotnote">${icon("info", 14)} ${price ? "未复权收盘价 · 均线需连续 5 / 20 个交易日 · 缺口不填补" : "年报合并口径 · 单位为亿元 · 竖线为零，缺项留空"}</div>
    </section>`;
}
function annualBars(r, lines) {
  const amounts = lines.flatMap((l) => l.values).filter(exists);
  const low = Math.min(0, ...amounts),
    high = Math.max(0, ...amounts),
    range = high - low || 1;
  const zero = (-100 * low) / range;
  if (!amounts.length) return empty("缺少年报序列", "当前公司无可展示的通用财务数据。");
  return `<div class="annualbars">${r.annual
    .map(
      (y, i) =>
        `<div><b>${y.year}</b><div>${lines
          .map((l, k) => {
            const v = l.values[i];
            return `<div class="annualbar"><em style="left:${zero}%"></em><i style="left:${zero + (100 * Math.min(0, v || 0)) / range}%;width:${exists(v) ? (Math.abs(v) * 100) / range : 0}%;background:${COLORS[k]}"></i><span>${exists(v) ? num(v / 1e8, 2) : "—"}</span></div>`;
          })
          .join("")}</div></div>`
    )
    .join("")}</div>`;
}
function gates(r) {
  return `<section class="panel gates">${cardTitle("财务门槛", "", qualityTag(r))}
    <div class="gatelist">${Object.entries(CHECKS)
      .map(([k, label]) => {
        const flag = r.checks[k],
          value = r.metrics[k];
        const condition =
          k === "cfo" ? "大于 0" : exists(r.p80[k]) ? "≤ 行业 P80 " + ratio(r.p80[k]) : "无行业门槛";
        return `<div class="gate"><span class="checkmark ${flag === null ? "" : flag ? "yes" : "no"}">${icon(flag === null ? "info" : flag ? "ok" : "close", 15)}</span><div><b>${label}</b><small>${condition}</small></div><strong>${k === "cfo" ? yi(value) : ratio(value)}</strong></div>`;
      })
      .join("")}</div>
    <p class="note">${r.status === "EXCLUDED" ? "金融业不参与此项筛选。" : `年度口径　·　${D.period.slice(0, 4)} 财年　·　P80 为同行第 80 百分位`}</p>
    ${button("proof", "查看个股证据 " + icon("go", 15), r.id, "link")}</section>`;
}
function breakdown(r) {
  const valueRows = [
    ["bp", "净资产 / 市值"],
    ["ep", "归母利润 / 市值"],
    ["cfo_p", "经营现金流 / 市值"],
  ];
  const qualityRows = [
    ["roe", "平均权益 ROE"],
    ["accruals", "应计比率"],
    ["leverage", "资产负债率"],
    ["margin_volatility", "净利率波动"],
  ];
  function block(title, score, rows, quality) {
    return `<section class="panel factors">${cardTitle(title, quality ? `完整同行 ${r.peers.score} 家 · 四项等权` : r.rank ? `同行排名 ${r.rank} / ${r.count} · 三项等权` : "同行排名不可用", `<strong class="bigscore">${num(score, 1)}<small> / 100</small></strong>`)}
      <div class="factorrow labels"><span>指标</span><span>原始值</span><span>行业相对分</span><span></span></div>
      ${rows
        .map(([k, name]) => {
          const raw = quality ? r.metrics[k] : r.factors[k],
            p = quality
              ? r.components[k]
              : exists(r[k + "_percentile"])
                ? 100 * r[k + "_percentile"]
                : null;
          return `<div class="factorrow"><span>${name}</span><b>${ratio(raw)}</b>${bar(p, 100, quality ? "blue" : "")}<b>${num(p, 1)}</b></div>`;
        })
        .join("")}
      <p class="note">${quality ? "分数已统一为越高越好。低应计、低杠杆与较低波动得分更高。" : "估值取最近完整年度与月末市值，不直接使用 TTM 市盈率。分数高表示在同行中相对便宜。"}</p></section>`;
  }
  return `<div class="pair">${block("估值拆解", r.value, valueRows, false)}${block("财务质量", r.score, qualityRows, true)}</div>`;
}
function peerTable(r) {
  const group = U.sectors.find((g) => g.id === r.industry);
  const items = M.order(
    group.items.filter((x) => x.id !== r.id && x.rank),
    "rank",
    1
  ).slice(0, 5);
  return `<section class="panel flush">${cardTitle("同行对照", esc(r.sector) + " · 按行业内估值排名", button("sector", "查看行业 " + icon("right", 14), r.industry, "link"))}
  ${items.length ? `<div class="scroll"><table><thead><tr><th>股票</th><th>估值名次</th><th>估值分</th><th>质量分</th><th>PE · TTM</th><th>ROE</th><th>资产负债率</th><th>观察结果</th><th></th></tr></thead><tbody>${[r, ...items].map((a) => `<tr class="${a.id === r.id ? "highlight" : ""}"><td>${stockLink(a)}</td><td>${a.rank || "—"}</td><td>${num(a.value, 1)}</td><td>${num(a.score, 1)}</td><td>${num(a.pe, 2)}</td><td>${ratio(a.metrics.roe)}</td><td>${ratio(a.metrics.leverage)}</td><td>${stateTag(a)}</td><td>${r.id === a.id ? "当前股票" : button("comparePeer", "对比", a.id, "link")}</td></tr>`).join("")}</tbody></table></div>` : empty("无同行排名", "当前行业未形成可比的估值分组。")}</section>`;
}
function stat(name, value, sub = "") {
  return `<div class="stat"><span>${name}</span><b>${value}</b>${sub ? `<small>${sub}</small>` : ""}</div>`;
}
function stock() {
  const r = U.byId.get(S.id),
    [title, why] = verdict(r),
    watch = S.watch.includes(r.id);
  const alerts = [...new Set([...r.flags, ...r.issues])];
  const manual = S.custom.includes(r.id);
  return `<div class="stockhead"><div>
     ${button("backPool", icon("back", 15) + " 返回列表", "", "link muted")}
     <div class="stocktitle"><h1>${esc(r.name || r.id)}</h1><span>${esc(r.id)}</span>${stateTag(r)}</div>
     <div class="muted">${button("sector", esc(r.sector), r.industry, "link muted")}　·　${day(D.date)} 收盘　·　${D.period.slice(0, 4)} 年报</div>
     </div><div class="actions">
     ${button("star", icon("star", 16, watch) + (watch ? " 已自选" : " 加自选"), r.id, "btn secondary")}
     ${button("print", icon("print") + " 打印报告")}
     ${button(manual ? "openCustom" : "addCustom", manual ? "查看试算 " + icon("go") : icon("add") + " 加入试算", r.id, "btn primary", r.paper ? "" : "当前未满足试算门槛", r.paper ? "" : "disabled")}
     </div></div>
     <section class="panel stocksummary">
       <div class="stats">
         ${stat("月末收盘价", money(r.price), "当日 " + signed(r.change))}
         ${stat("估值分", num(r.value, 1), r.rank ? `同行 ${r.rank} / ${r.count}` : "未排名")}
         ${stat("财务质量分", num(r.score, 1), `门槛${STATUS[r.status]}`)}
         ${stat("市盈率 · TTM", num(r.pe, 2), "市净率 " + num(r.pb, 2))}
         ${stat("总市值", yi(r.cap), "人民币")}
         ${stat("技术位置", r.trend, "月内 " + signed(r.move))}
       </div>
       <div class="verdict ${r.paper ? "good" : r.status === "FAIL" ? "bad" : "wait"}">${icon(r.paper ? "shield" : "info", 22)}<div><h3>${title}</h3><p>${why}</p></div></div>
       ${alerts.length ? `<div class="alerts"><span>核对项</span>${alerts.map((t) => tag(t, "warn")).join("")}</div>` : ""}
     </section>
     <div class="homegrid">${stockPlot(r)}${gates(r)}</div>
     ${breakdown(r)}
     <section class="panel"><div class="stats">
       ${stat("MA5", money(r.ma5.at(-1)), "5 个交易日")}
       ${stat("MA20", money(r.ma20.at(-1)), "20 个交易日")}
       ${stat("ROIC", ratio(r.metrics.roic), "供应商口径")}
       ${stat("毛利率", ratio(r.metrics.gross_margin), "合并年报")}
       ${stat("现金转化率", ratio(r.metrics.cash_conversion), "本年")}
       ${stat("三年转化率", ratio(r.metrics.cash_conversion_3y), "累计口径")}
     </div></section>
     ${peerTable(r)}
     ${tip(`按公开月末样本观察，未以当时可得的完整历史版本认证。技术位置仅作描述，未合入财务门槛。 ${button("proof", "查看数据凭据", r.id, "link")}`)}`;
}
function evidence(id) {
  const r = U.byId.get(id),
    proof = r.proof;
  const labels = {
    equity: "归母权益",
    profit: "归母利润",
    cfo: "经营现金流",
    quality_cash: "现金流量表",
    quality_balance: "资产负债表",
    quality_income: "利润表",
    quality_indicators: "财务指标",
    close_cny: "收盘",
    pe_ttm: "市盈率",
    pb_mrq: "市净率",
    total_market_cap_cny: "总市值",
    ps_ttm: "市销率",
  };
  const kv = (k, val) => `<div class="kv"><span>${esc(k)}</span><b>${esc(val || "—")}</b></div>`;
  const conflicts = [...r.flags, ...r.issues];
  modal(
    "个股证据 · " + esc(r.name || id),
    `<p>${esc(id)}　·　${day(D.date)}　·　${stageLabel()}</p>
    ${conflicts.length ? tip(esc(conflicts.join("、")), "warn") : ""}
    <h3>身份与行情</h3>${kv("简称来源", r.labelBy.join(" + "))}${r.altName ? kv("异名", r.altName) : ""}
    ${kv("行业", r.sector + " · " + (proof.industry?.provider || "—") + " · " + (proof.industry?.update_date || "—"))}
    ${kv("交易状态", D.sample ? "虚构样本" : "baostock_market · " + (r.trading === "1" ? "正常" : r.trading === "0" ? "暂停" : "未知"))}
    ${Object.entries(r.marketBy)
      .map(([k, v]) => kv(labels[k] || k, v))
      .join("")}
    ${kv("走势覆盖", r.series.filter(exists).length + " / " + D.days.length + " 日 · " + (D.sample ? "虚构样本" : D.tapeAsOf ? "eastmoney_close" : "无补充回执"))}
    <h3>年度估值依据</h3>
    ${Object.entries(proof.anchors)
      .map(([k, a]) => kv(labels[k] || k, [a[0], a[1], proof.crosschecks[k]].filter(Boolean).join(" · ")))
      .join("")}
    <h3>报表时间</h3>
    ${proof.reports.length ? `<div class="scroll"><table><thead><tr><th>报表</th><th>披露</th><th>更新</th></tr></thead><tbody>${proof.reports.map(([k, d, u]) => `<tr><td>${esc(labels[k.split("@")[0]])} ${esc(k.split("@")[1])}</td><td>${day(d)}</td><td>${day(u)}</td></tr>`).join("")}</tbody></table></div>` : "未纳入通用报表核验"}
    ${tip("此处列出收到的报表时间，存在冲突、日期不合格或资产负债不平的记录会被拒绝。相同供应商的交叉核对不等于独立来源验证。")}
    ${go("sources", "查看完整来源与校验值 " + icon("go", 14), "btn")}`
  );
}
