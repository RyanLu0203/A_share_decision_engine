"use strict";
const titles={market:"市场",sector:"板块",candidates:"候选",portfolio:"组合",history:"历史"};
const state={page:"market",items:[],selected:null,offset:0,next:null,sequence:0,error:null};
const $=id=>document.getElementById(id);
function element(tag,text,cls){const node=document.createElement(tag);if(text!==undefined)node.textContent=String(text);if(cls)node.className=cls;return node;}
function percent(value){return value===null||value===undefined?"未提供":`${(Number(value)*100).toFixed(2)}%`;}
function money(value){return Number(value).toLocaleString("zh-CN",{maximumFractionDigits:2});}
function time(value){return new Date(value).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false})+" 上海";}
function panel(title){const node=element("section",undefined,"panel");node.append(element("h2",title));return node;}
function table(headers,rows){const table=element("table"),head=element("thead"),hr=element("tr"),body=element("tbody");headers.forEach(h=>hr.append(element("th",h)));head.append(hr);rows.forEach(row=>{const tr=element("tr");row.forEach(cell=>{const td=element("td");td.append(cell instanceof Node?cell:document.createTextNode(String(cell)));tr.append(td);});body.append(tr);});table.append(head,body);return table;}
function cards(values){const grid=element("div",undefined,"grid");values.forEach(([label,value])=>{const card=element("article",undefined,"card");card.append(element("p",label),element("div",value,"value"));grid.append(card);});return grid;}
function empty(title,text){const node=element("div",undefined,"empty");node.append(element("h2",title),element("p",text));$("content").append(node);}
// runtime-readiness.v1: fixed local messages; never display arbitrary server error text.
const runtimeCodes={
 CONFIGURATION_INVALID:["configuration","FAIL","配置未通过检查","请检查本机 YAML 配置与仓库路径，然后重启服务。"],
 DIRECTORIES_ACCESSIBLE:["runtime_directories","PASS","本机目录可读取",""],
 DIRECTORIES_UNAVAILABLE:["runtime_directories","FAIL","本机目录不可读取","请检查目录是否存在，以及读取和访问权限。"],
 POSTGRES_LOCATOR_VALID:["state_locator","PASS","数据库配置有效",""],
 STATE_NOT_INITIALIZED:["state_locator","FAIL","尚未初始化状态库","新工作区请在仓库目录运行 uv run --no-sync ashare-decision init-local。"],
 STATE_LOCATOR_INVALID:["state_locator","FAIL","数据库配置不可用","请在本机检查或恢复数据库配置文件，再重新检查。"],
 LEGACY_MIGRATION_REQUIRED:["state_locator","FAIL","旧版状态库需要迁移","请按状态库迁移说明停止写入、备份并显式迁移到 PostgreSQL。"],
 POSTGRES_SCHEMA_VERIFIED:["state_backend","PASS","PostgreSQL 连接与结构检查通过",""],
 POSTGRES_UNAVAILABLE:["state_backend","FAIL","无法连接 PostgreSQL","请在仓库目录运行 uv run --no-sync ashare-decision csmar start-db，然后重新检查。"],
 STATE_SCHEMA_INVALID:["state_backend","FAIL","数据库结构与程序不匹配","请核对版本、结构和已验证备份；不要直接重建现有数据库。"],
 STATE_SCHEMA_UNVERIFIED:["state_backend","FAIL","数据库结构未能完成验证","请检查本机数据库服务、权限和版本，再重新检查。"],
 DEPENDENCY_BLOCKED:["state_backend","NOT_CHECKED","数据库连接尚未检查","请先处理上面的数据库配置问题。"]
};
let runtimeSequence=0,runtimeController=null;
function validRuntime(data,httpStatus){
 if(!data||data.contract_version!=="runtime-readiness.v1"||data.scope!=="LOCAL_RUNTIME_METADATA_ONLY"||data.data_readiness!=="NOT_ASSESSED"||data.investment_readiness!=="NOT_ASSESSED"||data.actionable!==false||data.execution_authorized!==false)return false;
 if(typeof data.checked_at!=="string"||!/(Z|\+00:00)$/.test(data.checked_at)||!Number.isFinite(Date.parse(data.checked_at))||!Array.isArray(data.checks)||!data.checks.length)return false;
 const components=new Set();
 for(const check of data.checks){const known=Object.hasOwn(runtimeCodes,check?.code)?runtimeCodes[check.code]:null;if(!known||known[0]!==check.component||known[1]!==check.status||components.has(check.component))return false;components.add(check.component);}
 const ready=data.checks.every(check=>check.status==="PASS");
 if(ready)return httpStatus===200&&data.status==="RUNTIME_READY"&&components.size===3&&["runtime_directories","state_locator","state_backend"].every(component=>components.has(component));
 return httpStatus===503&&data.status==="ACTION_REQUIRED"&&data.checks.some(check=>check.status==="FAIL");
}
async function checkRuntime(){
 const sequence=++runtimeSequence;runtimeController?.abort();const controller=new AbortController();runtimeController=controller;
 const status=$("runtime-status");status.textContent="正在检查运行条件…";status.dataset.state="checking";$("runtime-time").textContent="尚无本次检查结果";$("runtime-checks").replaceChildren();$("runtime-refresh").disabled=true;
 const timeout=setTimeout(()=>controller.abort(),20000);
 try{
  const response=await fetch("/api/ready",{cache:"no-store",signal:controller.signal});
  if(![200,503].includes(response.status))throw new Error("unverified");
  const data=await response.json();if(sequence!==runtimeSequence)return;
  if(!validRuntime(data,response.status))throw new Error("unverified");
  status.dataset.state=data.status==="RUNTIME_READY"?"ready":"blocked";
  status.textContent=data.status==="RUNTIME_READY"?"本机运行条件已就绪":"运行条件需要处理";
  $("runtime-time").textContent=`本次检查时间：${time(data.checked_at)} · 结果仅代表该检查时刻。`;
  const list=element("ul",undefined,"runtime-list");
  for(const check of data.checks){const known=runtimeCodes[check.code],item=element("li");item.append(element("strong",`${check.status==="PASS"?"通过":check.status==="FAIL"?"需处理":"未检查"} · ${known[2]}`));if(known[3])item.append(element("p",known[3]));list.append(item);}
  $("runtime-checks").append(list);
 }catch(error){
  if(sequence!==runtimeSequence)return;
  status.dataset.state="unknown";status.textContent="运行状态未确认";$("runtime-time").textContent="本次检查未完成，先前结果已清除。";$("runtime-checks").replaceChildren(element("p",controller.signal.aborted?"检查已超时。请确认本机服务正常后重新检查。":"无法验证本机服务的响应。请确认服务已启动、版本匹配后重新检查。"));
 }finally{clearTimeout(timeout);if(sequence===runtimeSequence){runtimeController=null;$("runtime-refresh").disabled=false;}}
}
function select(view){state.selected=view;$("snapshot").value=view.report.run_id;render();}
function render(){
 $("content").replaceChildren();$("page-title").textContent=titles[state.page];
 document.querySelectorAll("nav button").forEach(b=>{if(b.dataset.page===state.page)b.setAttribute("aria-current","page");else b.removeAttribute("aria-current");});
 const view=state.selected,report=view?.report;
 $("download").hidden=!report;
 if(report){$("download").href=`/api/runs/${report.run_id}/report`;$("lineage").textContent=`决策时间：${time(report.decision_time)} · ${report.mode} · ${report.decision_readiness}\n清单 SHA-256：${view.manifest.sha256} · 已校验存储字节；网页未重新运行策略。`;}
 else $("lineage").textContent="仅展示已保存结果；不在网页中重新计算决策。";
 if(state.error){empty("快照不可用",state.error);return;}
 if(state.page==="history"){
  if(!state.items.length)empty("暂无运行记录","完成本地 daily-run 后，已保存的快照会出现在这里。网页不会自动生成研究结果。");
  else {const box=panel("运行记录");box.append(table(["决策时间","运行状态","就绪状态","快照"],state.items.map(v=>{const button=element("button","查看");button.onclick=()=>{state.page="market";select(v);};return [time(v.report.decision_time),v.report.operational_health,v.report.decision_readiness,button];})));$("content").append(box);}
  const pager=element("div",undefined,"pager"),previous=element("button","上一页","outline"),next=element("button","下一页","outline");previous.disabled=state.offset===0;next.disabled=state.next===null;previous.onclick=()=>load(Math.max(0,state.offset-20));next.onclick=()=>load(state.next);pager.append(previous,element("span",`第 ${Math.floor(state.offset/20)+1} 页`),next);$("content").append(pager);return;
 }
 if(!report){empty("暂无可展示快照","请选择已保存的决策记录。这里不会用演示数据代替真实结果。");return;}
 if(report.status!=="COMPLETED"){empty("该次运行未产生决策",`运行健康：${report.operational_health} · 失败类别：${report.failure_category}。请检查离线运行日志，不使用残留结果。`);}
 else if(state.page==="market"){
  $("content").append(cards([["市场状态",report.market.regime],["已存置信度",percent(report.market.regime_confidence)],["行情截至",report.market.as_of_date],["运行健康",report.operational_health]]));
  const box=panel("数据与执行链");box.append(table(["阶段","结果","尝试次数"],report.stages.map(s=>[s.stage,s.status,s.attempt_count])));$("content").append(box);
 }else if(state.page==="sector"){
  const box=panel("已保存的板块排序");if(report.market.top_sectors.length)box.append(table(["排名 / 行业代码 / 名称 / 阶段"],report.market.top_sectors.map(s=>[s])));else box.append(element("p","该快照未提供板块排序。"));$("content").append(box);
 }else if(state.page==="candidates"){
  const box=panel("当日候选");const symbols=report.market.daily_candidate_symbols;
  if(symbols.length)box.append(table(["证券","研究动作","已存原因"],symbols.map(symbol=>{const action=report.actions.find(a=>a.symbol===symbol);return [symbol,action?.action??"未提供",action?.reasons.join("；")??"未提供；不推断为买入"]; })));else box.append(element("p","该快照没有候选证券；未补入备用名单。"));$("content").append(box);
 }else if(state.page==="portfolio"){
  const p=report.portfolio;$("content").append(cards([["组合净值 / 元",money(p.nav_cny)],["现金 / 元",money(p.cash_cny)],["当前权益仓位",percent(p.current_equity_weight)],["研究目标仓位",percent(p.target_equity_weight)]]));
  const box=panel("研究动作 · 不生成委托");if(report.actions.length)box.append(table(["证券","意向","可执行性","当前 → 目标","约束"],report.actions.map(a=>[a.symbol,a.action,a.feasibility,`${percent(a.current_weight)} → ${percent(a.target_base_weight)}`,a.blockers.join("；")||"无已存约束项"] )));else box.append(element("p","无已保存研究动作。"));$("content").append(box);
 }
 if(report.warnings.length){const warning=panel("限制与提示"),list=element("ul");report.warnings.forEach(w=>list.append(element("li",w)));warning.append(list);$("content").append(warning);}
}
async function load(offset=0){
 const sequence=++state.sequence;state.error=null;$("status").textContent="正在校验本地快照…";$("refresh").disabled=true;
 try{const response=await fetch(`/api/runs?limit=20&offset=${offset}`,{cache:"no-store"});if(!response.ok)throw new Error(response.status===503?"快照完整性校验失败；请运行离线 replay-run。":"无法读取本地记录，请确认服务仍在运行。");const data=await response.json();if(sequence!==state.sequence)return;
  const selectedId=state.selected?.report.run_id;state.items=data.items;state.offset=offset;state.next=data.next_offset;
  $("snapshot").replaceChildren();for(const view of data.items){const option=element("option",`${time(view.report.decision_time)} · ${view.report.operational_health} · ${view.report.run_id.slice(0,8)}`);option.value=view.report.run_id;$("snapshot").append(option);}
  state.selected=data.items.find(v=>v.report.run_id===selectedId)??data.items[0]??null;
  if(!state.selected)$("snapshot").append(element("option","尚无快照"));else $("snapshot").value=state.selected.report.run_id;
  $("status").textContent=data.items.length?`已读取 ${data.items.length} 条存储记录；时间均为上海时区。`:"无本地运行记录。";render();
 }catch(error){if(sequence!==state.sequence)return;state.items=[];state.selected=null;state.next=null;state.offset=0;state.error=error instanceof TypeError?"无法连接本地服务；请确认服务仍在运行后刷新。":error.message;$("snapshot").replaceChildren(element("option","不可用"));render();$("status").textContent=state.error;}
 finally{if(sequence===state.sequence)$("refresh").disabled=false;}
}
document.querySelectorAll("nav button").forEach(button=>button.onclick=()=>{state.page=button.dataset.page;render();});
$("snapshot").onchange=()=>{const view=state.items.find(v=>v.report.run_id===$("snapshot").value);if(view)select(view);};
$("refresh").onclick=()=>{load(state.offset);checkRuntime();};
$("runtime-refresh").onclick=()=>checkRuntime();load();checkRuntime();
