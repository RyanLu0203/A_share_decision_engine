/* Route-level V2 presentation only. Scores, gates and price zones are computed in Python. */
const Desk=(()=>{
  const w=D.workbench, c=D.center;
  const sourceName={baostock_names:"BaoStock 交易状态",chinabond:"中债国债收益率",us_treasury:"美国财政部收益率",
    confirmation:"精确量额",amount:"成交额",notices:"公告索引",margin:"融资",adjustment:"复权",close:"收盘价",orders:"大单净额"};
  const issue=t=>t.includes("/")?t.split("/").map(x=>sourceName[x]||x).join(" · "):t.split("@").map(x=>sourceName[x]||x).join(" · ");
  const table=(titles,rows)=>`<div class="scroll deskScroll"><table><thead><tr>${titles.map(k=>`<th>${esc(k)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(row=>`<tr>${row.map(cell=>`<td>${cell}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  const metrics=xs=>`<div class="deskMetrics">${xs.map(([name,value])=>`<div><small>${esc(name)}</small><strong>${value}</strong></div>`).join("")}</div>`;
  function bind(id,row) {
    if (!row.confirmedReport || !row.dossier || row.dossier.newsWeight!==0 || row.dossier.state!==row.result.state ||
        row.result.baseline!==row.confirmedReport.state || row.context!==(c.research?.[id]?.sha??null) || (row.detail??null)!==(c.details[id]?.sha??null) || row.result.newsWeight!==0 || row.result.actionable!==false)
      throw Error("研究记录与本次行情不符");
    w.reviews[id]={context:row.context,detail:row.detail,dossier:row.dossier,result:row.result,confirmation:row.confirmation,confirmedReport:row.confirmedReport};
    c.reports[id]=row.confirmedReport;
    c.opinions??={};
    c.opinions[id]=row.result;
  }
  for(const [id,row] of Object.entries(w.reviews)) bind(id,row);
  const reviewed=()=>Object.values(w.reviews).filter(r=>r.dossier);
  function status(){
    const cont=w.continuity, n=cont?.sessions.length, filled=cont?.sessions.filter(x=>x.bundle).length;
    return `<section class="deskStatus"><div class="deskLine"><div><b>数据核对</b><span>${num(c.market.quoted)} 只有行情</span>
      <span>${n?filled+" / "+n+" 日有归档":"连续性待核"}</span><span>年报倍数 ${num(w.enterprise?.counts?.OBSERVED_PROXY)}</span>
      <span>${num(reviewed().length)} 只已深查</span></div>${go("health","查看来源和缺口 "+icon("right",13))}</div><div class="deskLive" role="status"></div></section>`;
  }
  function stock(id,paused){
    const row=w.reviews[id], e=w.enterprise?.rows[id];
    const evidence=row?.dossier;
    const live=D.session&&!paused&&!Center.stale();
    const eligible=live&&w.fresh&&!w.curve?.conflicts.length&&row?.result?.state==="PAPER"&&AgentPanel.saved[id]&&!AgentPanel.busy[id];
    return `<div class="deskStock">
      ${button("lensJump","EV / EBITDA　<b>"+(exists(e?.multiple)?EquityReview.times(e.multiple):"待核")+"</b>","enterprise","link")}
      ${button("lensJump",evidence?"事件核对　<b>"+evidence.eventCount+" 组</b>":"研究判断","agent","link")}
      ${row?.confirmation?.status==="CONFIRMED"?'<small>20 日成交额已补核</small>':row?.confirmation?.status==="PROVISIONAL"?'<small>量额暂估，未计分</small>':""}
      ${row?.confirmation?.orders?.status==="CONFIRMED"?'<small>5 日大单已补核</small>':""}
      <div class="actions">${live?button("deskPaper","记入跟踪","WATCH|"+id,"btn secondary"):""}
      ${eligible?button("deskPaper","模拟买入","BUY|"+id,"btn primary"):
        live&&w.fresh&&!w.curve?.conflicts.length&&row?.result.state==="PAPER"?button("lensAgentSave","保存判断以登记模拟","","btn secondary"):go("paper","模拟账户 →")}</div></div>`;
  }
  function flowDetail(id){
    const item=w.reviews[id]?.confirmation?.orders;
    if(!item) return (w.reviews[id]?.confirmedReport?.activity?.flowSessions===5?"5 日原始":"待核");
    const label={MISSING:"待核",INCOMPLETE:"量价待核",DISPUTED:"数据冲突",MATCH:"5 日相符",CONFIRMED:"5 日补核"};
    const title=label[item.status]||"待核";
    const rows=item.values?item.days.map(d=>[day(d),esc(item.values[d].close_cny),num(Number(item.values[d].main_net_cny))]):[];
    return '<details><summary>'+esc(title)+'</summary><p>东方财富 · '+esc(clock(item.observed))+
      (item.origin==="RECHECKED_RESPONSE"?" · 已存响应复核":" · 联网核对")+'</p>'+
      (rows.length?table(["交易日","收盘价","大单与超大单净额（元）"],rows):"")+
      '<p>'+esc(item.page)+'</p><code>'+esc(item.endpoint)+'</code><code>'+esc(item.sha)+'</code></details>';
  }
  function yieldTable(){
    const curve=w.curve;
    if(!curve) return "";
    const labels={VENDOR_ONLY:"仅辅助观测",MATCH:"相符",OFFICIAL:"仅中债",MISSING:"待发布或缺数",CONFLICT:"冲突"};
    const rows=Object.entries(curve.rows).reverse().map(([d,r])=>[day(d),r.official===null?"—":esc(r.official)+"%",r.secondary===null?"—":esc(r.secondary)+"%",tag(labels[r.status],r.status==="MATCH"?"good":r.status==="CONFLICT"?"bad":"")]);
    const missing=w.continuity?.rateChecks?.outstanding?.filter(k=>k.startsWith("chinabond@"))||[];
    const covered=missing.filter(k=>curve.rows[k.split("@")[1]]?.status==="VENDOR_ONLY");
    return '<details><summary>近 20 日十年期国债利率 · 日期与口径核对</summary>'+
      '<p>中债历史未补项中，另有 '+covered.length+' 日可查东方财富十年期辅助值。先核对东方财富两年期、十年期与利差，重叠日期容差为 0.005 个百分点。辅助值不替代缺失的官方记录，不参与评分。</p>'+
      table(["日期","中债 · 已核凭证","东方财富","核对结果"],rows)+
      '<p>东方财富 '+esc(curve.vendor.table)+' · '+esc(clock(curve.vendor.observed))+' · '+esc(curve.vendor.error||"已采集")+'</p><code>'+esc(curve.vendor.endpoint)+'</code>'+
      '<p>中债窗口 · '+esc(clock(curve.officialNote.observed))+' · '+esc(curve.officialNote.error||"已采集")+'</p><code>'+esc(curve.officialNote.endpoint)+'</code></details>';
  }
  function health(){
    const f=w.continuity, n=f?.sessions||[], rated=f?.rateChecks, e=w.enterprise, b=w.newsAudit, cov=b.coverage;
    const state=n.filter(x=>x.bundle).length, doc=Object.values(c.documents||{}).flatMap(x=>x.sources);
    const missing=(rated?.outstanding||[]).map(x=>esc(issue(x))).join("、");
    const rows=n.slice().reverse().map(x=>[day(x.day),!x.bundle?tag("缺失","warn"):x.reconstructed?tag("事后补录","blue"):tag("当日归档","good"),
      esc(clock(x.observed)),esc(x.failures?.map(k=>issue(k)).join("，")||"—"),x.bundle?`<details><summary>${esc(x.bundle.slice(0,10))}</summary><code>${esc(x.bundle)}</code></details>`:"—"]);
    const records=Object.keys(c.research||{}).map(k=>{
      const v=c.research[k], r=w.reviews[k], p=v.prices, docs=c.documents?.[k]?.sources||[];
      return [button("stock",esc(U.byId.get(k)?.name||k),k,"link"),num(p?.coverage),p?.amount20?.provisional?"暂估":p?.amount20?.median?"已核对":"待核",
          flowDetail(k),num(v.news?.items.length),num(r?.dossier?.eventCount),docs.filter(x=>!x.error).length+" / "+docs.length,button("stock","打开诊断",k,"link")];
    });
    return `<div class="deskHeading"><div><small>本机资料　/　北京时间</small><h1>更新记录</h1>
      <p>最近收盘 ${day(c.market.day)}　·　工作台生成 ${esc(clock(w.asOf))}</p></div>
      <div class="actions">${button("lensSource","逐项查来源","","btn secondary")}
      ${D.session?button("deskRefresh",icon("reset",15)+" 核对缺口","","btn primary"):""}</div></div>
      <section class="panel deskPanel"><div class="deskLine"><h2>交易日连续性</h2>${tag(n.length?state+" / "+n.length+" 日有归档":"未附连续性记录",state&&state===n.length?"good":"warn")}</div>
      <div class="deskLive" role="status"></div>
      <div class="deskTimeline">${n.map(x=>`<div class="${!x.bundle?"missing":x.reconstructed?"late":"on"}" title="${day(x.day)}"><i></i><small>${shortDay(x.day)}</small></div>`).join("")}</div>
      <p class="deskSub">绿色为当日归档，蓝色为事后补录，橙色为缺失。覆盖最近 61 个交易日内的本项目日期。事后补录不能作为原日建仓依据。</p>
      ${w.gaps.length?`<p><b>本次待核</b>　${w.gaps.map(k=>esc(issue(k))).join("、")}</p>`:""}
      ${rated?`<p>另行补录利率 ${Object.keys(rated.observations).length} 项，未解决 ${rated.outstanding.length} 项。历史快照保持原样。</p>`:""}
      ${missing?`<details><summary>未解决的利率日期</summary><p>${missing}</p></details>`:""}
      ${yieldTable()}
      ${rows.length?table(["收盘日","归档","数据核对时间","原始缺项","快照编号"],rows):""}
      </section>
      <section class="panel deskPanel"><h2>个股数据与年报</h2>
      ${metrics([["有效行情",num(c.market.quoted)],["完整趋势",num(c.market.complete)],["季报可用",num(c.quarterly?.complete)],["融资资料",num(c.funding?.complete)]])}
      ${records.length?table(["个股","复权日 K","20 日量额","五日大单","标题","事件","公告核对",""],records):""}
      <p class="deskSub">五日大单按供应商划分的成交规模统计，不能识别买卖方身份。点开补核记录可看逐日净额与来源。</p>
      <p>已核对公告 ${doc.filter(x=>!x.error).length} / ${doc.length} 份。同行倍数有效 ${num(e?.peerCoverage)} 只。年报缺项和金融行业单独标记，不以零替代。</p>
      ${e?`<details><summary>东方财富 F10 · 年报表名与采集记录</summary>${table(["数据表","行数","时间","状态"],e.sources.map(x=>[esc(x.table),num(x.rows),esc(clock(x.observed)),esc(x.error||"已采集")]))}
      <p>${esc(e.sources[0]?.endpoint)}</p><code>${esc(e.sha)}</code></details>`:""}
      <p class="deskSub">先展示首份有效结果。在并发时限内继续比对完整响应，保留争议和缺失。不同数据源各有出数时间。</p></section>
      <section class="panel deskPanel"><h2>新闻是否带来额外预测价值</h2>
        ${metrics([["历史判断",num(cov.total)],["有模型且去重",num(cov.eligible)],["同日匹配",num(cov.pairs)],["计分权重","0"]])}
        <p>仅对已保存的模型判断做同日配对。${cov.pairs?"结果仍需独立复验。":"目前没有完整配对，不报告胜率。"}无模型判断不充当中性新闻。</p>
        ${table(["观察期","配对数","到期","待观察","平均差"],b.horizons.map(r=>[r.sessions+" 个交易日",num(r.matched),num(r.observed),num(r.pending),exists(r.meanDailyDifferenceBps)?num(r.meanDailyDifferenceBps,2)+" 基点":"—"]))}
        <details><summary>归档校验编号</summary><p>工作台</p><code>${esc(w.sha)}</code><p>收盘</p><code>${esc(w.bundle)}</code><p>新闻效果</p><code>${esc(b.sha)}</code></details>
      </section>`;
  }
  function mount(){
    document.body.classList.add("deskV2");
    PaperReview.mount();
    if(D.session) DeskOnline.paint();
  }
  function act(a,v){
    if(["deskBasis","deskZones","deskFactors"].includes(a)) return SwingChart.act(a,v);
    if(["deskRule","deskSlots","deskCost","deskAxis"].includes(a)) return TrialReview.act(a,v);
    if (a==="deskRefresh"&&D.session) return DeskOnline.check(true);
    if (a==="deskReload") return location.reload();
    if (["deskPaper","deskPost","deskCreate"].includes(a)) return PaperReview.act(a,v);
  }
  return {table,metrics,health,bind,mount,act,stock,status};
})();
