/* Periods and clocks stay separate from the fixed monthly selection model. */
const Disclosures = (() => {
  const c = D.center,
    ledger = c.quarterly,
    margin = c.funding;
  const kinds = {
    income: "利润表",
    cash: "现金流量表",
    balance: "资产负债表",
    check_profit: "归母净利核对",
    check_cash: "经营现金流核对",
  };
  const names = { revenue: "营业收入", profit: "归母净利润", cfo: "经营现金流净额" };
  const issues = {
    DATE: "披露或更新日未通过",
    CONFLICT: "两表数值或主体冲突",
    BALANCE: "资产负债不平",
    IDENTITY: "主体信息不同",
    INCOMPARABLE: "跨期不可比",
    NONPOSITIVE_EQUITY: "归母权益不为正",
    NONPOSITIVE_PROFIT: "滚动归母净利润不为正",
    NEGATIVE_CFO: "滚动经营现金流为负",
  };
  const amount = (x, unit = 1e8) => (x == null ? "—" : num(Number(x) / unit, 2));
  const times = (x) => (x == null ? "—" : num(x, 2) + " 倍");
  const metrics = (rows) =>
    `<div class="filingMetrics">${rows.map(([k, v]) => `<div><small>${k}</small><b>${v}</b></div>`).join("")}</div>`;
  function filing(stock) {
    const q = ledger?.rows[stock.id];
    if (!q)
      return `<section class="panel">${cardTitle("季度财报")}${tip("未取得符合披露和更新日期要求的最近财报。缺失项不按零计算。", "warn")}</section>`;
    const [current, prior, fy] = q.points,
      a = current.amounts;
    const bank = ["证券", "银行", "保险"].includes(current.companyType);
    const marks = q.issues.concat(...q.points.map((p) => p.issues)).map((raw) => {
      const [src, code] = raw.split(":");
      return code
        ? `${kinds[src] || names[src] || src} · ${issues[code] || code}`
        : issues[src] || src;
    });
    const rows = Object.entries(names)
      .map(
        ([field, name]) =>
          `<tr><td>${name}</td><td>${amount(a[field])}</td><td>${amount(prior.amounts[field])}</td><td>${pct(q.yoy[field], 2, true)}</td>${fy ? `<td>${amount(fy.amounts[field])}</td>` : ""}<td><b>${amount(q.ttm[field])}</b></td></tr>`,
      )
      .join("");
    const proof = q.points
      .map(
        (
          p,
        ) => `<details><summary>${day(p.period)}　${p.companyType ? esc(p.companyType) + "企业" : "资料不全"}</summary>
    <p>主体代码 ${esc(p.issuer || "未核实")}　·　${D.sample ? "教学示例，所有报表均为虚构。" : "东方财富两张表一致的字段为 " + esc(p.matches.map((k) => names[k]).join("、") || "暂无") + "。不同表共用供应商。"}</p>
    ${Object.entries(p.disclosed)
      .map(
        ([k, v]) =>
          `<div class="proofLine"><span>${kinds[k]}</span><span>披露 ${day(v[0])}</span><span>${v[1] ? "更新 " + day(v[1]) : "仅作核对"}</span></div>`,
      )
      .join("")}</details>`,
      )
      .join("");
    return `<section class="panel filingPanel">
    ${cardTitle("最近一期财报", day(q.period) + " 期末 · 金额单位为亿元 · 采用早于 " + day(ledger.day) + " 披露的记录", tag(q.complete ? "核心指标齐全" : "部分字段缺失", q.complete ? "good" : "warn"))}
    ${metrics([
      ["市盈率 · TTM", times(q.pe)],
      ["市净率 · 期末", times(q.pb)],
      ["市现率 · TTM", times(q.pcf)],
      ["资产负债率", a.debtPct == null ? "—" : pct(Number(a.debtPct))],
    ])}
    <div class="scroll"><table><thead><tr><th>指标</th><th>本年累计</th><th>上年同期</th><th>累计同比</th>${fy ? "<th>上年全年</th>" : ""}<th>近 12 个月</th></tr></thead><tbody>${rows}</tbody></table></div>
    <p class="readingNote">${fy ? "近 12 个月（TTM）采用上年全年加本年累计、减上年同期。" : "年报本身覆盖完整年度。"}同比仅在上年同期为正时计算。倍数以 ${day(ledger.day)} 的总市值计算，分母不为正或不可比时留空。资产负债表只取期末值。</p>
    ${bank ? tip("金融企业需另做行业分析，通用企业报表可能缺失。", "warn") : ""}${marks.length ? tip(esc([...new Set(marks)].join("、")), "warn") : ""}
    <div class="filingRule">本期数据用于独立复核。月度 C 组沿用 ${day(D.period)} 的年报和 ${day(D.date)} 的股票池。</div>
   </section>
   <section class="panel lensDocs filingProof">${cardTitle("报表来源与披露时点", "披露与后续更新都要早于行情日。仅日期的同日记录暂不采用。", button("lensSource", "全部来源", "", "link"))}${proof}
   <p>${D.sample ? "示例财务数据仅用于演示计算过程。" : "供应商资料采集至 " + esc(clock(ledger.observed)) + "。后补资料不可当作历史上当时已获取的证据。"}</p></section>`;
  }
  function finance(id) {
    if (!margin) return "";
    const x = margin.rows[id];
    const header = cardTitle(
      "融资买入与偿还",
      day(margin.days[0]) + " 至 " + day(margin.days.at(-1)) + " · 比收盘行情滞后一个交易日",
      tag("独立观察 · 0 权重", "blue"),
    );
    if (!x)
      return `<section class="panel">${header}${tip("五日明细里没有匹配记录。可能未纳入标的范围或当期记录缺失，不代表融资余额为零。")}</section>`;
    const state = {
      COMPARED: "部分日期已对照交易所",
      VENDOR: "仅有供应商数据",
      PARTIAL: "五日证据不全",
      CONFLICT: "核对冲突，已隔离五日净额",
    }[x.status];
    return `<section class="panel marginPanel">${header}
   ${metrics([
     ["期末余额 · 亿元", amount(x.balance)],
     ["末日买入 · 万元", amount(x.buy, 1e4)],
     ["末日偿还 · 万元", amount(x.repaid, 1e4)],
     ["五日净买入 · 万元", amount(x.net5, 1e4)],
   ])}
   <div class="marginStrip">${x.nets.map((n, k) => `<span><small>${day(margin.days[k]).slice(5)}</small><b>${n > 0 ? "+" : ""}${amount(n, 1e4)}</b></span>`).join("")}</div>
   <p class="readingNote">每天融资净买入为买入额减偿还额，单位为万元。${esc(state)}。${x.matches.length ? "已对照 " + x.matches.length + " 项买入额或余额。" + (id.endsWith(".SZ") ? "深交所公示精度为 0.01 亿元。" : "") : ""}${x.conflicts.length ? "差异项 " + esc(x.conflicts.join("、")) + "。" : ""}融资与按订单大小划分的资金流向口径不同，二者不互相补值。</p></section>`;
  }
  function audit(id) {
    if (D.sample) return "<p>本页财报和事件为虚构样本，未向外部请求证据。</p>";
    const head = (title, packet) =>
      packet
        ? `<details><summary>${title} · ${packet.complete} 只核心数据完整</summary>
   <p>东方财富数据中心 · ${clock(packet.observed)}　采集回执</p><code>${esc(packet.sha)}</code>
   ${packet.sources.map((r) => `<article><b>${esc(r.job || r.day)}</b> ${tag(r.error || num(r.count) + " 条", r.error ? "warn" : "good")}<p>${esc(r.table)}<br>${esc(r.endpoint)}<br>${clock(r.started)} → ${clock(r.observed)}</p>${r.sha ? `<code>${esc(r.sha)}</code>` : ""}</article>`).join("")}</details>`
        : "";
    return (
      head("最新财报", ledger) +
      head("滞后融资明细", margin) +
      (D.diary
        ? `<details><summary>本机归档与更新尝试 · 最近 ${D.diary.length} 次</summary>${D.diary.map((r) => `<article><b>${esc(clock(r.finished))}</b>　${tag(r.error ? "更新未通过" : "已归档", r.error ? "warn" : "good")}<p>请求核对至 ${day(r.through)}，行情 ${day(r.day)}，月末 ${day(r.month)}。已核对 ${r.reviewed} 只。${r.error ? esc(r.phase + " · " + r.error) : ""}</p><code>${esc(r.bundle)}</code></article>`).join("")}</details>`
        : "") +
      (id ? AgentPanel.audit(id) : "")
    );
  }
  function exportData(id) {
    const one = (r) => (r ? { ...r, rows: undefined, stock: r.rows[id] || null } : null);
    return {
      quarterly: one(ledger),
      financing: one(margin),
      opinion: c.opinions?.[id] || null,
      events: AgentPanel.evidence(id) || null,
      documents: AgentPanel.documents(id),
      opinionReceipt: AgentPanel.saved[id] || null,
    };
  }
  return { filing, finance, audit, exportData };
})();
