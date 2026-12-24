/* Headless contract checks for V2. No real data, credentials or page requests. */
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");

function component(name, globalName, fixture) {
  const source = readFileSync(
    join(__dirname, "../../src/ashare_decision_engine/interfaces/diagnosis_assets", name + ".js"),
    "utf8",
  );
  return vm.runInNewContext(source + "\n" + globalName, fixture);
}

test("daily adjusted axis, price evidence, and raw fallback stay distinct", () => {
  const day = "2025-01-24";
  const raw = [["2025-01-23", 12, 13, 10.8, 11], [day,10,10,10,10]];
  const adj = [["2025-01-23", 11, 12, 9.8, 10],raw[1]];
  const rec = {
    day, prices: {adjusted: adj, asOf: day, gaps:{}, trades:{[day]:{shares:500}}, actions:[{day}]},
    candles: {day:{current:true, bars:raw}},
    zones:{available:true, support:{level:10,low:9.8,high:10.2,tests:[{day:raw[0][0],confirmed:day,value:10}]}},
  };
  const chart = component("swing_chart","SwingChart",{
    D: {center: {research:{S:rec}}}, S: {id:"S"}, render(){}, day:String, num:String
  });
  const src = chart.price(rec);
  assert.equal(src.bars, adj);
  assert.equal(src.swing.raw.get(raw[0][0]),11);
  const levels = chart.levels(src.swing);
  assert.equal(levels.length,1);
  const over = chart.overlay(src,adj,levels,i=>i*20,y=>200-y*2,20,205,0,300);
  assert.match(over,/data-zone="支"/);
  assert.match(over,/确认于 2025-01-24/);
  assert.match(over,/data-volume="1"/);
  assert.match(over,/除权息/);
  assert.doesNotMatch(over,/undefined|NaN/);
  assert.equal(chart.levels({z:{available:false,support:rec.zones.support}}).length,0);
  chart.act("deskBasis","raw");
  assert.equal(chart.price(rec).bars,raw);
  chart.act("deskBasis","adjusted");
  rec.prices.asOf = "2025-01-23";
  assert.equal(chart.price(rec).bars,raw);
});

test("evidence binds only to the matching symbol context, state and zero weight", () => {
  const center = {market:{quoted:1}, research:{S:{sha:"context"}}, details:{S:{sha:"detail"}}, reports:{}};
  const workbench = {reviews:{},fresh:true};
  const desk = component("workbench","Desk",{
    D:{center,workbench,session:true}, num:String,icon:()=>"",go:()=>"",button:(_,k)=>k,
    Center:{stale:()=>false},AgentPanel:{saved:{S:"receipt"},busy:{}},exists:v=>v!=null,
  });
  const result = {baseline:"PAPER",state:"PAPER",newsWeight:0,actionable:false};
  const review = {context:"context",detail:"detail",result,
    dossier:{state:"PAPER",newsWeight:0,eventCount:0}, confirmedReport:{state:"PAPER"}};
  for (const patch of [{context:"other"}, {detail:"other"}, {result:{...result,actionable:true}},
    {result:{...result,newsWeight:1}}, {dossier:{state:"VETO",newsWeight:0}}, {confirmedReport:{state:"VETO"}}]) {
    assert.throws(()=>desk.bind("S",{...review,...patch}));
    assert.equal(center.reports.S,undefined);
  }
  desk.bind("S",review);
  assert.equal(center.reports.S.state,"PAPER");
  assert.match(desk.status(),/1 只已深查/);
  assert.match(desk.stock("S",false),/模拟买入/);
  assert.doesNotMatch(desk.stock("S",true),/模拟买入/);
  workbench.curve = {conflicts:["2025-01-24"]};
  assert.doesNotMatch(desk.stock("S",false),/模拟买入/);
});

test("foreground pulse cannot trigger analysis or send opinions, positions or notes",async()=>{
  const calls = [], listeners = {};
  const document = {hidden:true,addEventListener:(k,f)=>{listeners[k]=f}};
  const online = component("workbench_online","DeskOnline",{
    D:{session:"fixture",workbench:{sha:"desk"}},document,
    window:{addEventListener:(k,f)=>{listeners[k]=f}},$$:()=>[],esc:String,
    clearTimeout(){}, setTimeout(){},
    fetch:async(path,options)=>{
      if(path==="/"){
        assert.equal(options.method,"HEAD");
        assert.equal(options.headers,undefined);
        assert.equal(options.cache,"no-store");
        return {ok:true,headers:{get:()=>"desk"}};
      }
      calls.push({path,options});
      return {ok:true,json:async()=>({workspace:"desk",busy:false})};
    },
  });
  await online.check();
  assert.equal(calls.length,0);
  document.hidden=false;
  const pulse=online.check();
  await online.check(true);
  await pulse;
  assert.equal(calls.length,1);
  await online.check(true);
  assert.equal(calls.length,2);
  assert.deepEqual(calls.map(x=>x.options.headers["X-Repair"]),["0","1"]);
  assert.ok(calls.every(x=>x.path==="/local/refresh" && x.options.method==="POST" && !x.options.body));
});

test("a rotated workspace is detected without sending the old token or disturbing a draft",async()=>{
  for (const editing of [true,false]) {
    let loads=0, banner="", calls=0;
    const online=component("workbench_online","DeskOnline",{
      D:{session:"private",workbench:{sha:"old"}},document:{hidden:false,addEventListener(){}},
      S:{page:"find"},window:{addEventListener(){}},location:{reload(){loads++;}},
      $$:()=>[], $:s=>s==="#content"?{insertAdjacentHTML:(p,t)=>banner=t}:s==="#detail"?{open:false}:s==="#global"?{value:editing?"半导体":""}:null,
      AgentPanel:{busy:{}},esc:String,button:()=>"更新",
      clearTimeout(){},setTimeout(){throw Error("must stop");},
      fetch:async(path,opts)=>{
        calls++;
        assert.equal(path,"/");
        assert.equal(opts.method,"HEAD");
        assert.equal(opts.headers,undefined);
        return {ok:true,headers:{get:k=>k==="X-Research-Workspace"?"new":null}};
      },
    });
    await online.check();
    await online.check(true);
    assert.equal(calls,1);
    assert.equal(loads,editing?0:1);
    assert.equal(banner.includes("deskReloadBanner"),editing);
  }
});

test("a public access pause explains last close, blocks repair and clears on recovery",async()=>{
  const alert={}, detail={}, repair={};
  let pause={provider:"baostock",retryAfter:"2026-05-06T14:30:00+08:00"};
  const online=component("workbench_online","DeskOnline",{
    D:{session:"s",workbench:{sha:"desk"}},document:{hidden:false,addEventListener(){}},
    S:{page:"find"},window:{addEventListener(){}},
    $$:s=>s===".deskExpiry"?[alert]:s===".deskLive"?[detail]:[repair],
    $:()=>null,clock:v=>new Date(Date.parse(v)+8*3600000).toISOString().replace("T"," ").slice(0,19),esc:String,
    clearTimeout(){},setTimeout(){},
    fetch:async path=>path==="/"?{ok:true,headers:{get:()=>"desk"}}:
      {ok:true,json:async()=>({workspace:"desk",busy:false,sourcePause:pause})}
  });
  await online.check();
  assert.match(alert.textContent,/已归档.*BaoStock.*14:30/);
  assert.match(detail.innerHTML,/BaoStock/);
  assert.equal(repair.disabled,true);
  pause={provider:"baostock",error:"ACCESS_STATE_UNAVAILABLE"};
  await online.check();
  assert.match(detail.innerHTML,/状态异常/);
  pause=null;
  await online.check();
  assert.doesNotMatch(alert.textContent,/BaoStock/);
  assert.equal(repair.disabled,false);
});
