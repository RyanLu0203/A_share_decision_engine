/* Secondary financial view and evidence-led event reading. All text is escaped. */
const EquityReview = (() => {
  const reasons={
    FINANCIAL:"金融企业需要专门的资本和收入定义。",MISSING_TABLE:"缺少年报表格。",ISSUER_CONFLICT:"报表主体不一致。",
    DATE_UNAVAILABLE:"披露日期或修订时点不合格。",BASE_CONFLICT:"与月末财务底稿不一致。",
    MISSING_DA:"折旧及摊销分项不足。",MISSING_INTEREST:"利息或利润总额不全。",NO_EBIT_CHECK:"缺少每股 EBIT 的独立计算核对。",
    EBIT_CONFLICT:"EBIT 与每股口径不符。",DEPRECIATION_CONFLICT:"折旧项目存在冲突。",EARNINGS_CONFLICT:"净利润与现金流附表不一致。",
    NO_CASH:"现金及等价物缺失或为负。",DEBT_CONFLICT:"债务明细与有息债务占比不符。",NO_DEBT_CHECK:"有息债务缺少交叉核验。",
    NO_MARKET_CAP:"缺少当日总市值。",MINORITY_CONFLICT:"少数股东权益未通过勾稽。",NO_EQUITY:"缺少总权益或母公司权益。",
    EQUITY_CLAIM_CONFLICT:"其他权益工具数据存在冲突。",NONPOSITIVE_EV:"企业价值非正。",NONPOSITIVE_EBITDA:"EBITDA 非正。",
    NO_MONTHLY_COMPARISON:"没有可供核对的同年财务底稿。",NO_OTHER_CLAIMS_ASSUMED:"未单列其他权益工具，暂按无额外索偿权估算。",
    NEGATIVE_INTEREST:"报表利息费用为负，保留原始符号并核对每股 EBIT。"
  };
  const times=v=>exists(v)?num(v,2)+"×":"—";
  function show(id) {
    const e=D.workbench.enterprise, v=e?.rows[id];
    const ok=v?.state==="OBSERVED_PROXY";
    const a=v?.components||{};
    const notes=[...(v?.issues||[]),...(v?.conditions||[])].map(k=>reasons[k]||k);
    const table=(title,lines)=>`<section class="panel deskPanel"><h3>${title}</h3>${Desk.table(["项目","亿元"],lines.map(([k,x])=>[esc(k),exists(x)?num(x/1e8,3):"—"]))}</section>`;
    if (!v) return tip("本期没有企业估值回执，仍保留原有价值和质量评分。","warn");
    const frac=v.peerMedian>0?v.multiple/v.peerMedian:null;
    return `<section class="panel deskPanel"><div class="deskLine"><h2>企业价值与盈利能力</h2>${tag(ok?"观察口径 · 零权重":"暂停可比估值",ok?"blue":"warn")}</div>
      <p class="deskSub">${day(e.day)} 总市值　/　${day(e.period)} 财年　/　报表最近更新 ${day(v.latest)}　/　非滚动十二个月</p>
      ${Desk.metrics([["EV / EBITDA",times(v.multiple)],["同行中位数",times(v.peerMedian)],["可比同行",exists(v.peers)?num(v.peers)+" 家":"—"],["EV / EBIT",times(v.ebitMultiple)]])}
      ${exists(frac)?`<div class="deskCompare"><span>本股</span><i><b style="width:${100*frac/Math.max(frac,1)}%"></b></i><b>${times(v.multiple)}</b><span>同业</span><i><b style="width:${100/Math.max(frac,1)}%"></b></i><b>${times(v.peerMedian)}</b></div>
      <p>剔除本股后，本股倍数约低于 ${pct(v.cheaperPct,1)} 的可比同行。若仅扣除 80% 的现金及等价物，估算倍数为 ${times(v.sensitivity)}。倍数差异也可能来自资本开支、盈利周期和成长预期。</p>`:`<p>可比同行至少需要 ${e.policy.minOtherPeers} 家。证据不完整时保留空缺。</p>`}
      ${notes.length?tip(esc(notes.join(" ")),ok?"":"warn"):""}
      </section>
      <div class="deskTwin">${table("企业价值如何构成",[["股权市值",v.cap],["＋ 核对后的有息债务",v.debt],["＋ 少数股东权益",v.minority],["＋ 其他权益工具",v.otherClaims],["− 现金及现金等价物",v.cash],["企业价值 EV",v.ev]])}
      ${table("经营盈利如何构成",[["利润总额",a.pretax],["＋ 利息费用",a.interestCost],["− 利息收入",a.interestIncome],["息税前利润 EBIT",v.ebit],["＋ 折旧及摊销",v.da],["EBITDA",v.ebitda]])}</div>
      <section class="panel deskPanel"><div class="deskLine"><h2>盈利与现金流</h2>${button("lensJump","查看最新财报 →","filing","link")}</div>
      ${Desk.metrics([["自由现金流近似值",yi(v.freeCash)],["现金流 / 市值",pct(v.cashYield)],["扣非 / 归母净利润",pct(v.recurringPct,1)],["ROIC · 供应商",pct(v.roic)]])}
      <p>经营现金流净额 ${yi(v.cfo)}，扣除购建长期资产现金支出 ${yi(v.capex)}。该简化值用于观察资本开支压力，未作杠杆或营运资金正常化。</p>
      <details><summary>债务与折旧摊销明细</summary>${Desk.table(["年报项目","亿元"],[["短期借款",a.short],["长期借款",a.long],["应付债券",a.bonds],["应付短期债券",a.shortBonds],["一年内到期非流动负债",a.due],["租赁负债",a.lease],["固定资产折旧等",a.fixed],["无形资产摊销",a.intangible],["长期待摊费用",a.deferred],["使用权资产折旧",a.rightUse]].map(([k,x])=>[esc(k),exists(x)?num(x/1e8,4):"—"]))}</details>
      <p class="deskSub">东方财富 F10 四张表属同一供应商。用有息负债占比、每股 EBIT 和净利润勾稽。未披露不等同于零，财务公司和负分母不进入比较。历史试验使用不同的存档利润口径。</p>
      <div class="deskLine">${go("trials","同池估值对照 →")}${go("health","底稿与更新时间 →")}</div></section>`;
  }
  function evidence(x) {
    const a=x.award;
    const head=/^https:\/\/static\.cninfo\.com\.cn\/finalpage\/[0-9-]+\/[0-9]+\.pdf$/i.test(x.url)?
      `<a href="${esc(x.url)}#page=${Number(a?.amountPage)||1}" target="_blank" rel="noopener noreferrer">${esc(x.title)} ↗</a>`:esc(x.title);
    return `<div class="deskEvidence">${head} <small>${day(x.day)} · ${num(x.pages)} 页</small>
      ${a?.amountCny?`<p><b>${yi(a.amountCny)}元 · ${esc(a.tax)}</b>　公告第 ${num(a.amountPage)} 页 · 项目 ${esc(a.project)}${a.unsigned?.length?" · 合同状态见第 "+a.unsigned.map(n=>num(n)).join("、")+" 页":""}</p>`:""}
      <small>凭证 ${esc(x.sha.slice(0,16))}</small></div>`;
  }
  function dossier(id) {
    const r=D.workbench.reviews[id], d=r?.dossier;
    if(!d) return "";
    const list=d.events.map((ev,i)=>{
      const articles=ev.references.map(k=>d.sourceMap[k]).filter(Boolean);
      const title=ev.evidence[0]?.title||articles[0]?.title||ev.topic;
      return `<details class="deskEvent" ${i===0?"open":""}>
        <summary><span>${tag(ev.label,ev.label==="负向"?"bad":"blue")} ${esc(title)}</span><small>${ev.references.length} 条来源</small></summary>
        <p class="deskSub">${day(ev.asOf)}　·　${esc(ev.source)}　·　${esc(ev.freshness)}　·　${esc(ev.novelty)}</p>
        ${ev.evidence.map(evidence).join("")}
        <div class="deskFact"><b>财务影响</b><span>${ev.scale?`项目金额约为 ${num(ev.scale.year,0).replace(",","")} 年营收的 ${pct(ev.scale.ratio)}，仅作规模对比。`:""}收入、利润和回款均待确认。</span>
        <b>预期差</b><span>${esc(ev.expectation)}</span><b>反面证据与限制</b><span>${esc([...ev.limitations,...ev.counterLeads.map(k=>"待检索反面线索 · "+(d.sourceMap[k]?.title||"原文待查"))].join("。"))}</span>
        <b>后续核查</b><span>${esc(ev.follow.join("、"))}</span></div>
        <div class="deskSub">${articles.map(x=>`<div>${day(x.date)}　${esc(x.media)}　${esc(x.title)}</div>`).join("")}</div>
      </details>`;
    }).join("");
    return `<section class="panel deskPanel"><div class="deskLine"><h2>事件证据与反证</h2>${tag("新闻权重 0","blue")}</div>
      <p class="deskSub">${esc(d.source)}　·　${d.titleCount} 条标题归为 ${d.eventCount} 个事件　·　${d.unverifiedDocuments.length} 份原文待核</p>
      ${list||"<p>没有可核实的事件，本次不作新闻判断。</p>"}
      ${d.checks.length?`<h3>需要继续确认</h3><ul>${d.checks.map(x=>`<li>${esc(x)}</li>`).join("")}</ul>`:""}</section>`;
  }
  return {show,dossier,times};
})();
