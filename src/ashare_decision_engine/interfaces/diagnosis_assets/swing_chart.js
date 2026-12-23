/* The daily axis is normalized to the observation date. Raw period pivots stay separate. */
const SwingChart = (() => {
  let mode = "adjusted";
  const valid = (rec) => Boolean(rec?.prices?.adjusted?.length && rec.prices.asOf === rec.day &&
    rec.prices.adjusted.at(-1)[0] === rec.day && rec.candles.day.current);
  function price(rec) {
    const base = rec.candles.day;
    if (!valid(rec) || mode === "raw") return base;
    const p = rec.prices;
    return {...base, bars:p.adjusted, available:p.adjusted.length,
      skipped:Object.keys(p.gaps), swing:{z:rec.zones, p, raw:new Map(base.bars.map(b=>[b[0],b[4]]))}};
  }
  function toggle(id) {
    const rec=D.center.research?.[id];
    if (!valid(rec)) return rec ? '<small class="deskSub">复权或多源价格有缺口，保留原始日 K 和经典枢轴。</small>' : "";
    return `<div class="deskSwitch">${seg("deskBasis", {adjusted:"前复权 · 区间",raw:"原价 · 枢轴"},mode,"日 K 价格口径")}
      ${button("deskFactors","复权依据 "+icon("right",13),"","link")}</div>`;
  }
  function levels(swing) {
    const z=swing.z;
    return [["support","支","#087b74"],["resistance","压","#af5d1b"]]
      .filter(([k])=>z?.available && z[k])
      .map(([k,caption,color])=>({...z[k], value:z[k].level, caption, color}));
  }
  function overlay(src,bars,lv,X,Y,step,bottom,left,right) {
    const p=src.swing.p;
    const band=lv.map(x=>`<rect data-zone="${x.caption}" x="${left}" width="${right-left}" y="${Y(x.high)}" height="${Y(x.low)-Y(x.high)}" fill="${x.color}" opacity=".105"/>
      <path d="M${left} ${Y(x.value)}H${right}" stroke="${x.color}" opacity=".52" stroke-dasharray="3 4"/>`+
      x.tests.map(t=>{
        const i=bars.findIndex(b=>b[0]===t.day);
        return i<0?"":`<circle cx="${X(i)}" cy="${Y(t.value)}" r="4.2" stroke="${x.color}" stroke-width="1.8" fill="white"><title>${day(t.day)} · ${num(t.value,2)} · 确认于 ${day(t.confirmed)}</title></circle>`;
      }).join("")).join("");
    const cap=Math.max(1,...bars.map(b=>p.trades[b[0]]?.shares||0));
    const volume=bars.map((b,i)=>{
      const v=p.trades[b[0]]?.shares, w=Math.min(18,Math.max(.75,step*.58));
      if(!v) return "";
      const h=32*v/cap;
      return `<rect data-volume="${i}" x="${X(i)-w/2}" width="${w}" y="${bottom+43-h}" height="${Math.max(1,h)}" fill="${b[4]>b[1]?"#d56568":b[4]<b[1]?"#289c89":"#758499"}" opacity=".70"/>`;
    }).join("");
    const events=p.actions.map(e=>{
      const index=bars.findIndex(b=>b[0]===e.day);
      return index<0?"":`<text x="${X(index)}" y="${bottom+9}" text-anchor="middle" font-size="10" fill="#6453bd">权<title>${day(e.day)} 除权息</title></text>`;
    }).join("");
    return band+`<path d="M${left} ${bottom+4}H${right}" stroke="#dfe7ec"/>${volume}${events}<text x="${right+7}" y="${bottom+27}" font-size="11" fill="#66778d">成交量</text>`;
  }
  function read(src,b) {
    const node=$("#swingRead");
    if(!node) return;
    const t=src.swing.p.trades[b[0]];
    node.textContent=`原收盘 ${money(src.swing.raw.get(b[0]))}　成交 ${t?num(t.shares/10000,1)+" 万股":"待核"}　成交额 ${t?.provisional?"约 ":""}${yi(t?.amount)}`;
  }
  const range = x=>x ? num(x.low,2)+" – "+num(x.high,2):"未形成";
  function proof(rec) {
    const z=rec.zones,p=rec.prices;
    const start='<div class="swingRead" id="swingRead"></div>';
    if(!z?.available) return start+tip("连续可核对行情 "+p.coverage+" 根，至少需要 61 根才标注区间。","warn");
    const state = z.below?"收盘跌破支撑":z.breakout?"放量越过压力":z.retest?"突破后回踩确认":z.bounce?"触及支撑后回升":z.above?"越过压力，量能待确认":
      (z.support&&z.price>=z.support.low&&z.price<=z.support.high?"进入支撑区":z.resistance&&z.price>=z.resistance.low&&z.price<=z.resistance.high?"进入压力区":"未触发突破或跌破");
    const card=(label,v,k)=>`<div class="${k}"><small>${label}　${v?v.hits+" 次确认":"触点不足"}</small><strong>${range(v)}</strong>
       <span>${v?"中心 "+num(v.level,2)+" · 距收盘 "+pct((v.level/z.price-1)*100,2,true):"无有效参考"}</span></div>`;
    return start+`<div class="deskLine"><b>${state}</b>${button("deskZones","触点与算法 "+icon("right",14),"","link")}</div>
      <div class="swingBands">${card("支撑区",z.support,"floor")}${card("压力区",z.resistance,"ceiling")}</div>
      <div class="deskSub">${day(z.frozenAt)} 收盘冻结 · 空心圆为历史触点 · 仅用于本日复核</div>
      <div class="swingSignals">${[["量比 · 前 20 日",exists(z.volumeRatio)?num(z.volumeRatio,2)+"×":"—"],["ADX 14",num(z.adx,1)],["ATR 14",num(z.atr,3)],["20 日成交均价",money(z.vwap20)],
        ["+DI / −DI",num(z.plusDI,1)+" / "+num(z.minusDI,1)],["OBV 10 日变化",exists(z.obvChange)?num(z.obvChange/1e4)+" 万股":"—"],["主板相对强度",exists(z.relative20)?num(z.relative20,2)+" pp":"—"],["量额状态",p.amount20?.provisional?"暂估":p.amount20?.median?"已核对":"缺数"]]
        .map(([x,y])=>`<div><small>${x}</small><b>${y}</b></div>`).join("")}</div>`;
  }
  function explain(rec) {
    const z=rec.zones, c=z.policy;
    const table=(title,x)=>`<h3>${title} · ${range(x)}</h3>`+(x?Desk.table(["极值日","类型","复权价","确认日"],x.tests.map(t=>[day(t.day),t.kind==="low"?"低点":"高点",num(t.value,3),day(t.confirmed)])):"<p>本次没有满足独立触点条件的区间。</p>");
    modal("支撑和压力如何得出",`<div class="deskText"><p>以 ${day(z.frozenAt)} 收盘价 ${money(z.anchorPrice)} 为界，在最近 ${z.count} 根日 K 中剔除本日。局部高低点必须高于或低于左右各 ${c.wing} 根。右侧 K 线收盘后才确认。</p>
      <p>同组极值的最大价差不超过 ${c.radiusAtr} × 前一日 ATR，即 ${num(c.radiusAtr*z.priorAtr,3)} 元。触点间隔至少 ${c.spacing} 个交易日，同组至少 ${c.minTouches} 次。取中位数为中心，以同样宽度向两侧展开。高低点可在突破后交换角色。</p>
      ${table("支撑",z.support)}${table("压力",z.resistance)}
      <h3>判断边界</h3><p>收盘越过外沿还需 ${num(c.confirmAtr*z.priorAtr,3)} 元的缓冲。成交量达到前 20 日均量的 ${c.breakoutRatio} 倍才记放量突破，回踩核对最近 ${c.retestSessions} 日。区间显示为事后参照，图中较早的触点当时尚不能证明整条区间成立。</p>
      <p>ATR 与 ADX 采用 Wilder 14 日平滑，OBV 按收盘方向累加股数。相对强度为本股 20 日收益减主板中位数，单位为百分点。20 日成交均价按总成交额除以总股数，跨除权时留空。</p>
      ${D.workbench.study?.bands ? ["support","resistance"].map((k,i)=>{const b=D.workbench.study.bands[k];return `<p>${i?"压力":"支撑"} · 历史同日对照 ${num(b.pairedCount)} 次。触及后收回的比例，确认区间 ${ratio(b.common.swing.rejectIfTouched)}，同宽经典枢轴 ${ratio(b.common.pivot.rejectIfTouched)}。</p>`;}).join(""):""}
      <p>区间宽度与阈值为项目研究参数，不代表胜率。${go("trials","核对历史回测 →")}</p></div>`);
  }
  function factors(rec) {
    const p=rec.prices;
    modal("复权链与行情核验",`<div class="deskText">
      <p>前复权价 = 原价 × 当日后复权因子 ÷ ${day(p.asOf)} 后复权因子。原始价格用于模拟结算。未复权的月 K、年 K 和经典枢轴单独保留。</p>
      <p>腾讯和新浪逐根核对，BaoStock 提供后复权因子、未复权前收和成交额，东方财富涨跌幅用于核对近 61 日。争议处截断，保留连续可核验的尾段。</p>
      ${Desk.metrics([["连续日 K",num(p.coverage)],["基期因子",num(p.anchor,6)],["有效除权记录",p.actions.length],["暂估日期",p.provisional.length]])}
      ${p.actions.length?Desk.table(["除权息日","前收盘","参考前收","相对因子"],p.actions.map(x=>[day(x.day),money(x.rawClose),money(x.reference),num(x.after/x.before,6)])):""}
      <p>交易额暂估日　${p.provisional.map(day).join("、")||"无"}。腾讯成交额存在万元取整，待精确值到达前不参与新增评分。</p>
      ${["gaps","tradeGaps"].map(k=>Object.keys(p[k]).length?`<details><summary>${k==="gaps"?"价格":"量额"}核验缺口 · ${Object.keys(p[k]).length}</summary>${Object.entries(p[k]).map(([d,t])=>`<p>${day(d)}　${esc(t)}</p>`).join("")}</details>`:"").join("")}
      <code>${esc(rec.sha)}</code></div>`);
  }
  function act(a,v) {
    const rec=D.center.research[S.id];
    if (a==="deskBasis") {mode=v;render();}
    if (a==="deskZones") explain(rec);
    if (a==="deskFactors") factors(rec);
  }
  return {price,toggle,proof,levels,overlay,read,act};
})();
