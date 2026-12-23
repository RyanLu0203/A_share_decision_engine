/* Entries never enter D, the active stock download or the paid model context. */
const PaperReview=(()=>{
  let account=null, busy=false, error="", editor=null, audit=false, pendingReturn="";
  const fmt=v=>exists(v)?money(v/100):"—";
  const signedFen=v=>`<span class="${v>0?"up":v<0?"down":""}">${v>0?"+":""}${fmt(v)}</span>`;
  const memo=v=>v?'<span class="deskMemo">'+esc(v)+'</span>':"—";
  const label={BUY:"模拟买入",SELL:"模拟卖出",CANCEL:"撤销",WATCH:"跟踪",REMOVE:"移除跟踪",NOTE:"复盘笔记",CLOSE:"收盘结算",CREATE:"期初资金"};
  const stock=id=>button("stock",esc(U.byId.get(id)?.name||id),id,"link");
  const buttonFor=(kind,sym,title)=>button("deskPaper",title,kind+"|"+(sym||""),"btn secondary","",busy?"disabled":"");
  const dayKey=()=>D.center.market.day;
  function intro() {
    const live=D.session&&!Center.stale();
    return `<section class="panel deskPanel paperIntro">
      <div><small>本机账本　/　无真实订单</small><h2>${live?"创建模拟账户":"模拟账户只在本机联网版开放"}</h2>
      <p>只从当天开始。可先跟踪任意样本股并记下理由。只有当前诊断通过风控、保存研究凭证后，才可以登记模拟买入。</p>
      ${live?`<div class="paperEntry"><label>期初现金 · 元<input id="paperCapital" type="number" inputmode="numeric" step="1" min="1000" max="100000000" value="100000"></label>
      ${button("deskCreate","创建模拟账户","","btn primary","",busy||!account?"disabled":"")}</div>`:
        `<p>离线包不含个人持仓、指令或笔记。可先用公开研究结果查看历史模拟。</p>`}
      </div><div class="paperProcess"><b>01　记录研究理由</b><small>按股票追踪，新闻权重为零</small>
      <b>02　下一交易日开盘试算</b><small>只使用已核验的原始开盘价</small>
      <b>03　收盘后结算复盘</b><small>逐笔看费用，逐月看每只股票的贡献</small></div></section>
      <section class="panel deskPanel"><div class="deskLine"><h2>先看历史模拟</h2>${go("trials","打开全部对照 →")}</div>
      ${D.workbench.study?Desk.table(["方案 · 5 股标准成本","年化","最大回撤","平均现金占比"],
        D.workbench.study.accounts.filter(x=>x.slots===5&&x.cost===1&&["C","R6","HYBRID","FULL_CONFIRM"].includes(x.rule))
        .map(x=>[esc(TrialReview.names[x.rule]),ratio(x.metrics.annualized_return),ratio(x.metrics.max_drawdown),ratio(x.metrics.average_cash_weight)])):"<p>尚未附加历史对照。</p>"}
        <small>以上为开发样本，和本机模拟账户分开记账。</small></section>`;
  }
  function rules(){
    const r=account?.rules;
    return `<section class="panel deskPanel"><details><summary>模拟假设与限制</summary>
      <p>仅沪深主板。以收盘资料建档，在交易日 09:15 前登记或撤销。下一个开盘只尝试一次，已停牌、触及不利方向涨跌停、异常状态或除权日不试算成交。收盘后收到经核对的原始价格才能记账。</p>
      <p>买入按 100 股整手，T+1，卖出可一次清空零股。初始最多 8 股，单股 20%，同行业 30%，总投入 90%。成交金额最多为前二十日成交额中位数的 0.1%。买入在登记和开盘时分别核对，卖出先行，不足时整笔放弃。</p>
      <p>费用假设为双边佣金万三、每笔最低 5 元、过户费十万分之一、卖出印花税万五、单边滑点万五。分红按税前金额记应收，到账方可动用。零碎送股、延迟上市、配股或权益不明时暂停结算。无法模拟真实排队、个人税务和成交优先级。</p>
      <small>研究假设 · ${esc(r?.version||"paper-open.v2.0")} · 不连接券商，不自动发出任何指令。</small></details></section>`;
  }
  function positions(s){
    const rows=Object.entries(s.positions).map(([id,p])=>{
      const v=p.qty*p.mark, w=v/account.curve.at(-1).nav;
      return [stock(id),num(p.qty),money(p.basis/100/p.qty),fmt(p.mark),fmt(v),signedFen(v-p.basis),ratio(w,1),
        s.pending[id]?"已有待处理指令":buttonFor("SELL",id,"减持 / 退出")];
    });
    const pending=Object.entries(s.pending).map(([id,p])=>[stock(id),label[p.kind],num(p.qty),clock(p.at),memo(p.note),buttonFor("CANCEL",id,"撤销")]);
    const tracked=Object.entries(s.watch).map(([id,w])=>{
      const price=D.center.rows[id]?.close;
      return [stock(id),day(w.day),money(w.close),money(price),w.close&&price?ratio(price/w.close-1,2,true):"—",memo(w.note),buttonFor("REMOVE",id,"移除")];
    });
    return `<section class="panel deskPanel"><div class="deskLine"><h2>持仓 · ${rows.length} / 8</h2>${go("find","搜索并诊断 →")}</div>
      ${rows.length?Desk.table(["持仓","股数","平均成本","原收盘","市值","浮动盈亏","占比","操作"],rows):"<p>当前没有模拟持仓。可在个股诊断中记录观察或符合条件的模拟买入。</p>"}
      ${pending.length?`<h3>等待下次开盘</h3>${Desk.table(["股票","方向","股数","登记时间","依据","操作"],pending)}`:""}
      <h3>跟踪清单 · ${tracked.length}</h3>
      ${tracked.length?Desk.table(["股票","跟踪日","起始价","当前价","原价变动","跟踪理由","操作"],tracked):"<small>在个股诊断页点击“记入跟踪”，记录需要验证的判断。</small>"}</section>`;
  }
  function review(s){
    const last=account.curve.at(-1),late=dayKey()!==s.day;
    const m=account.months.map(r=>[esc(r.month),fmt(r.closing),signedFen(r.pnl),ratio(r.change,2,true),fmt(r.fees),fmt(r.dividends),num(r.fills)+" / "+num(r.expired),
        Object.entries(r.contribution).map(([sym,v])=>`${stock(sym)} ${signedFen(v)}`).join("　")||"—"]);
    const rec=account.records.map(x=>[day(x.day),label[x.kind],x.symbol?stock(x.symbol):"—",x.qty?num(x.qty):"—",memo(x.note),
      `<details><summary>${esc(x.sha.slice(0,10))}</summary><code>${esc(x.sha)}</code><div>归档 <code>${esc(x.bundle)}</code></div>${x.opinion?"判断 <code>"+esc(x.opinion)+"</code>":""}
       ${Object.entries(x.receipts).map(([k,h])=>`<div>${esc(k)} <code>${esc(h)}</code></div>`).join("")}
       ${x.actions.map(a=>`<p>分配 ${esc(a.symbol)} · 应收 ${fmt(a.gross)} · 送转 ${a.bonus} 股</p>`).join("")}
       ${x.paid.map(a=>`<p>到账 ${esc(a.symbol)} · ${fmt(a.amount)}</p>`).join("")}</details>`]);
    const fills=account.activity.map(x=>[day(x.day),stock(x.symbol),label[x.side],num(x.requested),num(x.qty),fmt(x.price),fmt(x.cost?.total),signedFen(x.realized),esc(x.reason||"按开盘价试算")]);
    return `<section class="panel deskPanel">
      <div class="deskLine"><h2>账户净值 · ${day(s.day)}</h2><div class="actions">${buttonFor("VIEW","","刷新")}
      ${buttonFor("SETTLE","","核对收盘") }${buttonFor("AUDIT","",audit?"回放相符":"核验账本")}</div></div>
      ${late?tip("待结算至 "+day(dayKey())+"。补齐行情前保留上次确认净值。","warn"):""}
      ${account.settlement?.error?tip(esc(account.settlement.error),"warn"):""}
      ${Desk.metrics([["总资产",fmt(last.nav)],["累计收益",ratio(last.change,2,true)],["可用现金",fmt(last.cash)],["最大回撤",ratio(-last.maxDD)]])}
      ${account.curve.length>1?chart(account.curve.map(x=>x.day),[{name:"净值 / 期初资金",values:account.curve.map(x=>x.nav/s.initial)}],{long:true,ref:1,height:206}):"<p>尚未跨过下一个交易日，暂不评价回撤。</p>"}
      ${Desk.metrics([["已实现盈亏",signedFen(last.realized)],["浮动盈亏",signedFen(last.unrealized)],["税前分红",fmt(last.income)],["累计费用与滑点",fmt(last.expenses)]])}
      <small>期初资金 ${fmt(s.initial)}　·　持仓市值 ${fmt(last.assets)}　·　应收红利 ${fmt(last.receivable)}　·　费用已计入成本与盈亏</small></section>
      ${positions(s)}
      <section class="panel deskPanel"><div class="deskLine"><h2>月度复盘</h2>${buttonFor("NOTE","","写复盘")}</div>
      ${Desk.table(["月份","月末或最新净值","盈亏","收益","费用","红利","成交 / 失效","逐股盈亏"],m)}
      ${fills.length?`<h3>成交与失效</h3>${Desk.table(["开盘日","股票","方向","申请","成交","价格","费用","已实现","结果"],fills)}`:""}
      <h3>操作与证据 · ${rec.length} 条</h3>${Desk.table(["交易日","操作","股票","股数","笔记","原始凭证"],rec)}
      <small>记录保存在本机，诊股报告不包含账户数据。</small></section>`;
  }
  function page(){
    return `<div class="deskHeading"><div><small>模拟研究　/　人民币</small><h1>模拟账户</h1><p>按收盘逐日核对，保留每次判断、费用和仓位变化。</p></div>
      ${go("plan","预算试算 →","btn")}</div>
      ${error?tip(esc(error),"warn"):""}${busy?'<p class="deskSub" role="status">正在核对本地记录…</p>':""}
      ${account?.state?review(account.state):intro()}${rules()}`;
  }
  function mount(){
    if (S.page==="paper" && D.session && !Center.stale() && !busy && !account && !error)
      void query({kind:"VIEW"});
  }
  async function query(payload){
    if(!D.session||busy) return false;
    busy=true;
    error="";
    const note=$("#paperStatus");
    if(note) note.textContent="正在核对…";
    if(!editor&&S.page==="paper"&&payload.kind!=="VIEW") render();
    try {
      const result=await DeskOnline.paper(payload);
      if (["execution_authorized","actionable","historical_signal_authorized","policy_use_authorized"].some(k=>result[k]!==false)||!/^[a-f0-9]{64}$/.test(result.tip)) throw Error("账本返回校验失败");
      account=result;
      audit=Boolean(result.audited);
      return true;
    } catch(e) {
      error=e.message;
      if(note) note.textContent=error;
      showToast(error);
      return false;
    } finally {
      busy=false;
      if(!editor&&S.page==="paper") render();
    }
  }
  async function act(a,v){
    if(!D.session||busy) return;
    if(a==="deskCreate"){
      const cash=Number($("#paperCapital").value);
      if(!Number.isInteger(cash)||cash<1000||cash>1e8) return showToast("请输入 1,000 至 1 亿元的整数本金");
      if(!account || account.state) return;
      if(await query({kind:"CREATE",tip:account.tip,cash:cash*100})) {
        showToast("本机模拟账户已创建");
        if(pendingReturn&&S.page==="paper"){
          const target=pendingReturn;
          pendingReturn="";
          await act("deskPaper",target);
        }
      }
      return;
    }
    if(a==="deskPost"&&editor) {
      const body={...editor};
      if($("#paperNote")) body.note=$("#paperNote").value.trim();
      if($("#paperQty")) body.qty=Number($("#paperQty").value);
      if(await query(body)){
        editor=null;$("#detail").close();showToast("已记入模拟账本");
        if(S.page!=="paper") navigate("paper");else render();
      }
      return;
    }
    const [kind,sym]=v.split("|");
    if(kind==="VIEW"||kind==="AUDIT") return query({kind});
    if(kind==="SETTLE") return query({kind,tip:account.tip});
    if(!account && !await query({kind:"VIEW"})) return;
    if(!account.state){pendingReturn=kind==="WATCH"||kind==="BUY"?v:"";showToast("请先在本机创建模拟账户");return navigate("paper");}
    if(kind==="BUY"&&(!AgentPanel.saved[sym]||D.center.opinions[sym]?.state!=="PAPER")) return showToast("请先保存已通过风控的研究判断");
    editor={kind,tip:account.tip};
    if(sym) editor.symbol=sym;
    if(kind==="BUY") editor.opinion=AgentPanel.saved[sym];
    const held=account.state.positions[sym]?.qty;
    const prompt=kind==="SELL"?"持有 "+num(held)+" 股，可减持整手或一次退出。":kind==="BUY"?"按下一交易日真实开盘进行模拟，可能因价格、现金或风险限制失效。":kind==="CANCEL"?"撤回这笔尚未到期的本机模拟指令。":kind==="REMOVE"?"从本机跟踪清单移除，历史笔记仍保留。":"仅保存在这台电脑，建议写下下一次要核查的事实。";
    modal(label[kind],`<div class="deskText"><h3>${esc(U.byId.get(sym)?.name||sym)} ${esc(sym)}</h3><p>${prompt}</p>
      <div class="paperEntry">${["BUY","SELL"].includes(kind)?`<label>模拟股数<input id="paperQty" type="number" min="1" value="${held&&kind==="SELL"?held:100}"></label>`:""}
      ${!["CANCEL","REMOVE"].includes(kind)?'<label class="deskWide">研究依据或笔记<input id="paperNote" type="text" maxlength="300" autocomplete="off"></label>':""}
      ${button("deskPost",label[kind],"","btn primary")}</div><p id="paperStatus" role="status"></p></div>`);
  }
  $("#detail").addEventListener("close",()=>{editor=null;});
  return {page,act,mount};
})();
