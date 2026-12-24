/* Research-only view contracts. No browser session or provider calls. */
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");
const source = (name) => readFileSync(
  join(__dirname, "../../src/ashare_decision_engine/interfaces/diagnosis_assets", "validation"+name+".js"),
  "utf8",
);
const script = source("_charts") + "\n" + source("_forward") + "\n" + source("_peers") + "\n" +
  source("").split('document.addEventListener("click"')[0];

function evaluate(report, expression, context={}) {
  const doc = {getElementById:()=>({textContent:JSON.stringify({report, session:null})})};
  return vm.runInNewContext(script+"\n"+expression, {document:doc,location:{hash:""}, ...context});
}

test("news absence, a measured tie and a genuine improvement stay distinct", () => {
  assert.match(evaluate(null,'insight({excess:null,status:"NO_NEWS"})'),/缺少合格分析/);
  assert.match(evaluate(null,'insight({excess:null,status:"NO_EFFECT"})'),/没有延迟买入/);
  assert.match(evaluate(null,'insight({excess:0,relief:0,both:false})'),/尚未同时改善/);
  assert.match(evaluate(null,'insight({excess:.03,relief:.02,both:true})'),/回撤也较小/);
  assert.equal(evaluate(null,'pp(null)'),"—");
  assert.equal(evaluate(null,'pp(.013)'),"+1.30");
});

test("forward curves include day zero, idle cash, and the selected cost scenario",()=>{
  const data = {start:"2025-01-01",months:[],daily:[
    {rule:"R6",cost:1,day:"2025-01-02",nav:110000},
    {rule:"R6",cost:1,day:"2025-01-03",nav:88000},
    {rule:"R6",cost:2,day:"2025-01-02",nav:105000},
    {rule:"R6_TECH",cost:1,day:"2025-01-02",nav:100000},
  ]};
  const list = evaluate(data,'state.line="dd"; chartSeries("R6","forward")');
  assert.equal(list.length,3);
  assert.equal(list[0].time,data.start);
  assert.ok(Math.abs(list[2].val+.2)<1e-12);
  assert.equal(evaluate(data,'state.cost=2;chartSeries("R6","forward").at(-1).val'),1.05);
  assert.equal(evaluate(data,'chartSeries(target(),"forward").at(-1).val'),1);
});

test("empty months never receive a fictional 0% return",()=>{
  const html = evaluate({months:[],preview:[],signal:{nextSession:"2025-01-02"},start:"2025-01-01"},
    'rosterTable=()=>""; monthly()');
  assert.match(html,/首月尚无收盘结算/);
  assert.doesNotMatch(html,/0%/);
});

test("report CSV retains numeric signs and neutralizes spreadsheet expressions",()=>{
  let body;
  class Target {constructor(chunks){body=chunks[0];}}
  evaluate(null,
    'document.getElementById=()=>({querySelectorAll:()=>[{closest:()=>null,rows:[{cells:[{innerText:"=1+2"},{innerText:"-2.5%"},{innerText:"@x"}]}]}]});document.createElement=()=>({click(){}});download()',
    {URL:{createObjectURL:()=>""}, Blob:Target, setTimeout:()=>{}});
  assert.equal(body.slice(0,1),"\uFEFF");
  assert.match(body,/"'=1\+2","-2.5%","'@x"/);
});

test("screening prospects are distinct from qualified matches and from portfolio members",()=>{
  const item={
    day:"2026-01-08",sha:"digest",asOf:"2026-01-08T09:00:00Z",until:"2026-01-09T01:15:00Z",
    plans:[{anchor:"A",name:"<anchor>",industry:"C",eligible:3,candidates:[{symbol:"B",name:"peer"}]}],
    checks:[{status:"COMPARABLE",anchor:{symbol:"A",industry:"C",headlines:4},
      peer:{symbol:"B",headlines:3},valueGap:1,timingGap:2,submitted:2,stamps:{}}],
    candidates:3,reviewed:1,comparable:1,independentCap:1,matched:0,open:true
  };
  const view={months:[],peerReview:{latest:item,days:[]}};
  const text=evaluate(view,"peerPanel()");
  assert.match(text,/&lt;anchor&gt;/);
  assert.match(text,/有效配对 0 对/);
  assert.match(text,/待核对方向与日期/);
  assert.match(text,/class="emph"/);
  assert.doesNotMatch(text,/已配对|<anchor>/);
  assert.match(evaluate({months:[]},"peerPanel()"),/尚无/);
});

test("monthly peer audit differentiates no screen from an observed count of zero",()=>{
  const days=[{day:"2026-01-09",signal:"2026-01-08",matched:null},
    {day:"2026-01-12",signal:"2026-01-09",matched:0},
    {day:"2026-02-02",signal:"2026-01-30",matched:1}];
  const text=evaluate({months:[],peerReview:{days}},'peerMonth({month:"2026-01"})');
  assert.match(text,/2026-01-09/);
  assert.match(text,/<td>—<\/td><\/tr>/);
  assert.match(text,/<td>0<\/td><\/tr>/);
  assert.doesNotMatch(text,/2026-02-02/);
});

test("a verified close becomes visible before peer research and the final supplement refreshes once",()=>{
  assert.equal(evaluate(null,'needsRefresh({receipt:"a"},{receipt:"c",busy:true})'),true);
  assert.equal(evaluate(null,'needsRefresh({receipt:"a",completed:"1"},{receipt:"a",completed:"2",busy:true})'),false);
  assert.equal(evaluate(null,'needsRefresh({receipt:"a",completed:"1"},{receipt:"a",completed:"2",busy:false})'),true);
  assert.equal(evaluate(null,'needsRefresh({receipt:"a",opinions:"1"},{receipt:"a",opinions:"2",busy:false})'),true);
  assert.equal(evaluate(null,'needsRefresh({receipt:"a",opinions:"2"},{receipt:"a",opinions:"2",busy:false})'),false);
  assert.match(evaluate(null,'progressText({phase:"PEERS"})'),/信号已登记/);
  assert.match(evaluate(null,'progressText({phase:"SIGNAL",through:"2025-02-04"})'),/已结算至 2025-02-04/);
  assert.match(evaluate(null,'progressText({phase:"CLOSE"})'),/现金/);
});

test("only known display choices survive a reload and report material is not restored from history",()=>{
  const saved={page:"overview",series:"TECH_NEWS",base:"C",cost:2,slots:8,line:"dd",month:"1995-05",data:"ignored",receipt:"ignored"};
  const actual=evaluate({months:[{month:"2025-02"}]},'restoreView(saved);state',{saved});
  assert.equal(actual.month,"2025-02");
  assert.equal(actual.base,"C");
  assert.equal(actual.cost,2);
  assert.equal(actual.series,"TECH_NEWS");
  assert.equal(actual.line,"dd");
  assert.equal(actual.receipt,undefined);
  assert.equal(actual.data,undefined);
  assert.equal(evaluate(null,'restoreView({page:"overview",base:"<script>"});state.base'),"R6");
});


test("explain each frozen level, missing evidence and reason without creating a new signal",()=>{
  const cfg={window:120,wing:2,minTouches:2,spacing:5,confirmAtr:.1,radiusAtr:.4,headroomAtr:.5,breakoutRatio:1.25,volumeFloor:1,volumeRisk:1.5,adxFloor:18,amountDays:20,obvDays:10};
  const t={available:true,price:11,ma20:11.5,ma60:12,plusDI:13,minusDI:23,adx:18,volumeRatio:0.8,obvChange:-50000,
    resistance:null,support:{low:10.2,high:10.6,hits:2,tests:[{kind:"low",day:"2025-01-02",confirmed:"2025-01-06",value:10.4},{kind:"high",day:"2025-01-15",confirmed:"2025-01-17",value:10.5}]},frozenAt:"2025-01-20"};
  const data={months:[],protocol:{technical:cfg},signal:{day:"2025-01-21",roster:[{symbol:"A",name:"<b>示例</b>"},{symbol:"B",name:"测试"}],stocks:{A:{eligible:true,technical:t},B:{eligible:false,technical:{available:false}}}}};
  const output=evaluate(data,"timingNotes(R.signal)");
  assert.match(output,/收盘低于 20 日线/);
  assert.match(output,/2025-01-06 确认/);
  assert.match(output,/2025-01-20 收盘后冻结/);
  assert.match(output,/缺少完整的复权/);
  assert.doesNotMatch(output,/<b>示例<\/b>|undefined|NaN/);
  assert.match(output,/&lt;b&gt;示例/);
  assert.match(evaluate(data,'timingReason({...R.signal.stocks.A.technical,enter:true,breakout:true},R.protocol.technical)'),/放量突破/);
  assert.match(evaluate(data,'timingReason({...R.signal.stocks.A.technical,below:true},R.protocol.technical)'),/跌破/);
});

test("nearby values never look equal when a decision compares them", () => {
  assert.equal(evaluate(null,"distinctNumber(14.6855,[14.689],4)"),"14.6855");
  assert.equal(evaluate(null,"distinctNumber(14.689,[14.6855],4)"),"14.6890");
  assert.equal(evaluate(null,"distinctNumber(.9997,[1])"),"0.9997");
  assert.equal(evaluate(null,"distinctNumber(18,[18])"),"18.00");
  assert.equal(evaluate(null,"distinctNumber(null,[18])"),"—");
});

test("a paused validation cannot suggest a new settlement",()=>{
  const el = {textContent:JSON.stringify({report:null,session:null})};
  const context={document:{getElementById:()=>el}};
  evaluate(null,'displayStatus(null, false, {provider:"baostock",retryAfter:"2026-06-03T09:30:01+08:00"})',context);
  assert.match(el.innerHTML,/BaoStock.*09:31.*暂不结算/);
  evaluate(null,'displayStatus(null, false, {provider:"baostock",error:"ACCESS_STATE_UNAVAILABLE"})',context);
  assert.match(el.innerHTML,/状态异常/);
  evaluate(null,'displayStatus(null)',context);
  assert.equal(el.innerHTML,"");
});
