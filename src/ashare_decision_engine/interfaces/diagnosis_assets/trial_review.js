/* All metrics originate in the verified comparison. Monthly lines are display-only. */
const TrialReview = (() => {
  const t=D.workbench.study;
  let selected=t?.accounts.find(x=>x.rule==="FULL_CONFIRM")?.rule||"R6", slots=5, cost=1, vs="MATCH", axis="index";
  const names={
    A:"B/P 行业首位 + R6", B:"三项估值首位 + R6", C:"估值和质量基准", D:"C + 正利润 + R6", E:"连续质量分 + R6",
    V1:"初版择时", R6:"动态仓位", M3:"利率与估值", F0:"反转回补", F6:"资金行为回补",
    VOLUME:"量价筛选", TREND:"趋势筛选", ZONES:"支撑与压力", TECH:"技术联合门槛", EXIT:"仅改变退出", F6_TECH:"资金和技术门槛",
    F0_CONFIRM:"反转 + 个股确认", F6_CONFIRM:"资金 + 个股确认", MATCH:"同池原估值", EV:"同池 EV/EBITDA",
    HYBRID:"同池混合估值", ISSUER_MATCH:"报表子池原估值", ISSUER_EV:"报表子池 EV",
    HYBRID_FLOW:"混合估值 + 资金", FULL_CONFIRM:"综合模型 · 回补确认", FULL_HARD:"综合模型 · 严格过滤"
  };
  const label=k=>k+" · "+(names[k]||"研究组");
  const select=(id,title,items,current)=>`<label><span>${title}</span><select id="${id}">${items.map(k=>`<option value="${esc(k)}" ${k===current?"selected":""}>${esc(label(k))}</option>`).join("")}</select></label>`;
  function data() {return t.accounts.filter(r=>r.slots===slots && r.cost===cost);}
  function makeLine(r,color) {
    let value=1;
    return {name:r.rule,color,values:[axis==="index"?1:0,...r.series.map(v=>{value*=1+v;return axis==="index"?value:100*v;})]};
  }
  const points=v=>exists(v)?(v>0?"+":"")+num(100*v,2)+" 个百分点":"—";
  function compare(a,b,d) {
    const lines=[makeLine(a,"#037e73"),makeLine(b,"#7087b0")];
    const dates=[t.start.slice(0,7),...t.months];
    const crosses=d && d.ci95_low<=0 && d.ci95_high>=0;
    return `<div class="deskLine"><h2>${axis==="index"?"月末累计净值":"单月收益率"}</h2>
      ${seg("deskAxis",{index:"累计净值",monthly:"月度收益"},axis,"图表类型")}</div>
      ${legend(lines)}${chart(dates,lines,{long:true,height:260,left:50,ref:axis==="index"?1:0,axis:x=>axis==="index"?num(x,1):pct(x,0)})}
      <div class="deskStatNote"><b>年化差 ${points(a.metrics.annualized_return-b.metrics.annualized_return)}</b><b>回撤改善 ${points(a.metrics.max_drawdown-b.metrics.max_drawdown)}</b>
      <small>均为左侧试验相对对照。最大回撤按逐日净值计算。</small></div>
      ${d?`<div class="deskSub">${d.months} 个月配对收益差的 95% 区间为 ${ratio(d.ci95_low,3,true)} 至 ${ratio(d.ci95_high,3,true)}。${crosses?"区间跨零，无法判定有稳定增益。":"区间未跨零，仍需独立样本复验。"}按 Newey–West 校正，滞后 ${d.nw_lags} 期，未作多重比较校正。</div>`:"<small>这一方向没有预先归档的配对区间。</small>"}`;
  }
  function bands() {
    const x=t?.bands;
    if(!x) return "";
    const methods={swing:"确认区间",pivot:"经典枢轴",atr:"一倍 ATR"};
    const section=(name,side)=>{
      const rows=Object.entries(methods).map(([k,label])=>{
        const r=side.common[k], c=r.counts;
        return [label,num(r.touched),ratio(r.reach),num(c.rejected),ratio(r.rejectIfTouched),num(c.passed),num(c.undecided),ratio(r.rejectPerTest)];
      });
      const diff=Object.entries(side.difference).map(([k,d])=>{
        const band=d.ci95PP?.map(v=>num(v,2)).join(" 至 ")||"样本不足";
        return [esc(methods[k]),num(d.months),num(d.meanPP,2),band];
      });
      return `<h3>${name}　·　${num(side.pairedCount)} 个同股同日观测</h3>
        ${Desk.table(["方法","触及数","触及率","收回数","触及后收回","穿越数","待定数","每次观察收回率"],rows)}
        <details><summary>按月配对的收回频率差</summary>
        <p>确认区间相对下列对照，每个合格股日都计入分母，未触及记为未收回。先对各月求均值，再给每个月相同权重，单位为百分点。</p>
        ${Desk.table(["对照","月数","月均差","95% 区间"],diff)}</details>`;
    };
    return `<section class="panel deskPanel"><div class="deskLine"><h2>支撑和压力经得起次日检验吗</h2>${tag("独立检验 · 不计分","blue")}</div>
      <p>固定前一日能看见的区间，次日触及后，收盘能否回到原先一侧。${num(x.scheduled)} 个观测中有 ${num(x.observations)} 个能核对次日，另有 ${num(x.missing)} 个缺数。</p>
      ${section("支撑",x.support)}${section("压力",x.resistance)}
      <p class="deskSub">三组都采用前一日 ATR 的 0.4 倍作为半宽，距离不同，触及次数也不同。条件比例只能解释触及时的收盘表现，不能当成未来收益或买卖胜率。</p>
      <details><summary>样本选择与分类规则</summary>
      <p>取 C 和混合组前一日可计算的个股。三种方法均有区间且前收和当日开盘均位于接近方向的外侧，才进入同日比较。支撑收回指触及后收在上沿之上，压力收回指收在下沿之下。反向超出另一侧 0.1 倍 ATR 算穿越，其余触及列待定。</p>
      <p>经典枢轴取前一日高、低、收盘价均值的两倍，分别减最高和最低价。一倍 ATR 组以前收加减前一日 ATR。配对区间采用 ${x.blockMonths} 个月循环分块，重采样 ${num(x.draws)} 次。没有为多重比较校正。</p>
      <code>${esc(x.sha)}</code></details></section>`;
  }
  function page() {
    if (!t) return `<section class="panel deskPanel"><h2>模型对照</h2><p>没有附带经过校验的对照结果。不会用样本图代替历史收益。</p></section>`;
    const all=data(), a=all.find(r=>r.rule===selected)||all[0];
    const controls=Object.keys(a.vs);
    if (!controls.includes(vs)) vs=controls.includes("MATCH")?"MATCH":controls.includes("R6")?"R6":controls[0]||"R6";
    const b=all.find(r=>r.rule===vs)||all.find(r=>r.rule!==a.rule), d=a.vs[b.rule];
    const f=a.metrics;
    const metrics=[["年化收益",ratio(f.annualized_return)],["最大回撤",ratio(f.max_drawdown)],["夏普比率",num(f.sharpe,2)],["平均现金比例",ratio(f.average_cash_weight,1)]];
    const rows=all.map(r=>{
      const x=r.metrics;
      return [button("deskRule",esc(label(r.rule)),r.rule,r.rule===a.rule?"deskSelected":"link"),ratio(x.annualized_return),ratio(x.max_drawdown),num(x.sharpe,2),ratio(x.first_annual),ratio(x.second_annual),num(x.annualized_one_way_turnover,2)+"×",money(x.total_fees+x.total_slip,0),num(x.blocked)];
    });
    return `<div class="deskHeading"><div><small>历史研究　/　开发样本</small><h1>模型对照</h1>
      <p>${day(t.start)} — ${day(t.end)}　·　${t.sessions} 个交易日　·　初始资金 ${money(t.capital,0)}</p></div>
      ${go("history","查看逐日回放 →","btn")}</div>
      <section class="panel deskPanel"><div class="trialControls">${select("deskTrial","试验",all.map(r=>r.rule),a.rule)}
        ${select("deskControl","对照",controls.length?controls:[b.rule],b.rule)}
        <div><small>持股上限</small>${seg("deskSlots",{5:"5 股",8:"8 股"},slots,"持股上限")}</div>
        <div><small>交易成本</small>${seg("deskCost",{1:"标准",2:"双倍"},cost,"交易成本")}</div></div>
        ${Desk.metrics(metrics)}${compare(a,b,d)}
      </section>
      <div class="deskTwin">
        <section class="panel deskPanel"><h2>回撤与执行</h2>
        ${Desk.table(["记录",a.rule,b.rule],[["峰值日",day(f.peak_day||a.peak),day(b.peak)],["低点日",day(a.trough),day(b.trough)],["恢复日",day(a.recovery),day(b.recovery)],
          ["水下交易日",num(f.underwater_sessions),num(b.metrics.underwater_sessions)],["平均持股数",num(f.average_names,1),num(b.metrics.average_names,1)],
          ["交易受阻次数",num(f.blocked),num(b.metrics.blocked)],["实际提前买入窗口",num(f.recovery_early_buy_count),num(b.metrics.recovery_early_buy_count)],
          ["回补后十日再减仓",num(f.recovery_recut_10_count),num(b.metrics.recovery_recut_10_count)]])}</section>
        <section class="panel deskPanel"><h2>逐年净收益</h2>${Desk.table(["年份",a.rule,b.rule],a.years.map((y,i)=>[esc(y.year),ratio(y.total_return),ratio(b.years[i]?.total_return)]))}<small>首尾为非完整自然年，空值表示无对应观察。</small></section>
      </div>
      <section class="panel deskPanel"><div class="deskLine"><h2>全部 ${all.length} 套方案</h2>${tag(t.accounts.length+" 个账户 · "+t.paired+" 组配对","blue")}</div>
        <p class="deskSub">点选方案切换上方曲线。两段均为开发样本，分界日为 ${day(t.split)}。金额单位为元。</p>
        ${Desk.table(["方案","年化","最大回撤","夏普","前段年化","后段年化","年换手","费用及滑点","受阻"],rows)}
        <details open><summary>哪些比较可以回答哪个问题</summary>
        <p>C 组从行业三项估值前 20% 中选择通过现金流、应计与杠杆门槛的股票。R6 在同一选股上调整仓位。量价、趋势、区间与技术联合分别以 R6 为对照。F6 在反转与宏观条件基础上，要求资金、涨停和行业等四项证据至少三项符合。</p>
        <p>MATCH、EV、HYBRID 固定行业名额和可用估值池，均叠加 R6。混合估值采用 75% 原估值排名和 25% 营业盈利倍数排名。直接报表子池单独配对。历史利润定义与当前年报核对口径不同。</p>
        <p>综合模型用混合估值、质量、市场、宏观和资金条件。回补确认只在半仓试加到 75% 时增加个股确认。严格过滤组另加技术进出门槛。无合格历史新闻组，文本权重保持为零。</p></details>
        <details><summary>输入边界和异常项目</summary>
        <p>开发样本未获全量时点认证。已核对 ${num(t.verifiedAccountDays)} 个原策略账户日。${num(t.actionWarnings)} 项公司行动差异中，${t.precision.count} 个账户实际持有涉及精度差的标的，敏感性复算期末净值最大变化 ${num(t.precision.maxDelta,5)} 元。</p>
        <p>技术信号可计算 ${num(t.counts.computed)} / ${num(t.counts.requested)} 项。历史企业估值有效 ${num(t.enterprise.eligible)} / ${num(t.enterprise.observations)} 项。缺失样本不按中性填补。</p>
        <code>${esc(t.sha)}</code></details>
      </section>${bands()}`;
  }
  function act(a,v) {
    if (a==="deskRule") {selected=v;vs="";}
    if (a==="deskSlots") slots=Number(v);
    if (a==="deskCost") cost=Number(v);
    if (a==="deskAxis") axis=v;
    render(a==="deskRule");
  }
  document.addEventListener("change",e=>{
    if(e.target.id==="deskTrial") {selected=e.target.value;vs="";render(false,e.target.id);}
    if(e.target.id==="deskControl") {vs=e.target.value;render(false,e.target.id);}
  });
  return {page,act,names};
})();
