// Exercise the actual shipped script without network access or a browser dependency.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {join}=require("node:path");
const vm=require("node:vm");
const source=readFileSync(join(__dirname,"../../src/ashare_decision_engine/interfaces/static/app.js"),"utf8");
const ready={contract_version:"runtime-readiness.v1",scope:"LOCAL_RUNTIME_METADATA_ONLY",checked_at:"2026-10-12T05:00:00Z",status:"RUNTIME_READY",data_readiness:"NOT_ASSESSED",investment_readiness:"NOT_ASSESSED",actionable:false,execution_authorized:false,checks:[
 {component:"runtime_directories",status:"PASS",code:"DIRECTORIES_ACCESSIBLE"},
 {component:"state_locator",status:"PASS",code:"POSTGRES_LOCATOR_VALID"},
 {component:"state_backend",status:"PASS",code:"POSTGRES_SCHEMA_VERIFIED"}
]};
function blocked(){const data=structuredClone(ready);data.status="ACTION_REQUIRED";data.checks[2]={component:"state_backend",status:"FAIL",code:"POSTGRES_UNAVAILABLE"};return data;}
class Element{
 constructor(){this.children=[];this.dataset={};this.attributes={};this.disabled=false;this.value="";this._text="";}
 set textContent(text){this._text=String(text);this.children=[];}
 get textContent(){return this._text+this.children.map(child=>child.textContent).join("");}
 append(...children){this.children.push(...children);}
 replaceChildren(...children){this._text="";this.children=[...children];}
 setAttribute(key,value){this.attributes[key]=value;}
 removeAttribute(key){delete this.attributes[key];}
}
function harness(){
 const nodes=new Map(),pending=[],requests=[],timers=new Map();let timerId=0;
 const document={getElementById(id){if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);},querySelectorAll(){return [];},createElement(){return new Element();},createTextNode(text){const node=new Element();node.textContent=text;return node;}};
 const context=vm.createContext({document,Node:Element,AbortController,console,
  setTimeout(callback,ms){assert.equal(ms,20000);timers.set(++timerId,callback);return timerId;},clearTimeout(id){timers.delete(id);},
  fetch(url,options){requests.push({url,options});if(url.startsWith("/api/runs?"))return Promise.resolve({ok:true,json:async()=>({items:[],next_offset:null})});assert.equal(url,"/api/ready");return new Promise((resolve,reject)=>pending.push({resolve,reject,signal:options.signal}));}
 });
 vm.runInContext(source,context);
 return {context,pending,requests,timers,node:id=>document.getElementById(id),respond(index,data,status=200){pending[index].resolve({status,json:async()=>data});},flush:()=>new Promise(resolve=>setImmediate(resolve))};
}
test("ready, then database failure: old ready result clears immediately and recovery is manual",async()=>{
 const h=harness();h.respond(0,ready);await h.flush();
 assert.equal(h.node("runtime-status").dataset.state,"ready");
 assert.match(h.node("runtime-time").textContent,/上海/);
 const next=h.context.checkRuntime();
 assert.equal(h.node("runtime-status").dataset.state,"checking");assert.equal(h.node("runtime-checks").textContent,"");assert.doesNotMatch(h.node("runtime-time").textContent,/2026/);
 h.respond(1,blocked(),503);await next;
 assert.equal(h.node("runtime-status").dataset.state,"blocked");assert.match(h.node("runtime-checks").textContent,/csmar start-db/);
 assert.equal(h.node("runtime-refresh").disabled,false);
 assert.ok(h.requests.every(request=>request.options.cache==="no-store"));
 assert.match(h.node("content").textContent,/暂无可展示快照/);
});
test("malformed, inconsistent or promoted responses never display ready",async()=>{
 const cases=[null,{}, {...ready,actionable:true}, {...ready,investment_readiness:"ACCEPTED"}, {...ready,checked_at:"invalid"}, {...ready,checks:[]}, {...ready,checks:[ready.checks[0],ready.checks[0],ready.checks[2]]}, {...ready,checks:[...ready.checks.slice(0,2),{component:"state_backend",status:"PASS",code:"POSTGRES_UNAVAILABLE"}]}, {...ready,contract_version:"future.v2"}];
 for(const data of cases){const h=harness();h.respond(0,data);await h.flush();assert.equal(h.node("runtime-status").dataset.state,"unknown");assert.equal(h.node("runtime-checks").textContent.includes("已就绪"),false);}
 for(const status of [200,500]){const h=harness();h.respond(0,blocked(),status);await h.flush();assert.equal(h.node("runtime-status").dataset.state,"unknown");}
});
test("unknown codes and server messages are not reflected into the user interface",async()=>{
 const h=harness(),data=blocked();data.checks[2].code="PRIVATE_SERVER_DETAIL";data.message="synthetic-private-message";
 h.respond(0,data,503);await h.flush();
 assert.equal(h.node("runtime-status").dataset.state,"unknown");assert.doesNotMatch(h.node("runtime-checks").textContent,/PRIVATE|synthetic-private/);
});
test("network failure and timeout remove a previous ready result and reenable manual checking",async()=>{
 for(const timeout of [false,true]){const h=harness();h.respond(0,ready);await h.flush();const next=h.context.checkRuntime();
  if(timeout){for(const callback of h.timers.values())callback();assert.equal(h.pending[1].signal.aborted,true);}
  h.pending[1].reject(new Error("synthetic-private-network-error"));await next;
  assert.equal(h.node("runtime-status").dataset.state,"unknown");assert.equal(h.node("runtime-refresh").disabled,false);assert.equal(h.timers.size,0);
  assert.doesNotMatch(h.node("runtime-checks").textContent,/synthetic-private|通过/);
  if(timeout)assert.match(h.node("runtime-checks").textContent,/超时/);
 }
});
test("an older request completing last cannot overwrite a newer failure",async()=>{
 const h=harness(),newer=h.context.checkRuntime();assert.equal(h.pending[0].signal.aborted,true);
 h.respond(1,blocked(),503);await newer;h.respond(0,ready);await h.flush();
 assert.equal(h.node("runtime-status").dataset.state,"blocked");assert.match(h.node("runtime-checks").textContent,/无法连接 PostgreSQL/);
});
