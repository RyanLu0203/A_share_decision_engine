/* Only the foreground browser asks the local server about the close. No model call. */
const DeskOnline=(()=>{
  let progress=null,active=false,stopped=false,timer=null,notice="";
  const headers={"X-Research-Session":D.session};
  async function paper(body){
    const r=await fetch("/local/paper",{method:"POST",headers:{...headers,"Content-Type":"application/json"},body:JSON.stringify(body)});
    const row=await r.json();
    if (!r.ok) throw Error(r.status===403?"会话已更新，请重新载入页面":row.detail||"账本暂不可用");
    return row;
  }
  function paint(){
    const boundary=progress?.nextCheck||D.workbench.nextCheck;
    const pause=progress?.sourcePause;
    const retry=Date.parse(pause?.retryAfter);
    const waiting=Number.isFinite(retry)?"BaoStock 访问受限，最早 "+clock(new Date(Math.ceil(retry/60000)*60000).toISOString()).slice(5,16)+" 再核验。":"BaoStock 访问状态异常，暂缓更新。";
    const state=stopped?"新归档可用，当前查看的是上一版":progress?.busy?"正在核对最新公开数据，保留上次有效快照":
      pause?waiting:progress?.failure?"本轮未通过核验，已保留上次数据":notice|| (boundary?"下次核验 "+clock(boundary).slice(5,16)+" · 页面打开时检查":"前台按收盘检查更新");
    const extra=progress?.busy?[progress.activity?.provider,progress.activity?.symbol].filter(Boolean).join("　"):"";
    $$(".deskExpiry").forEach(el=>{
      const note=D.diary?.[0]?.error?"上次更新未通过核验，详见数据来源。":"等待核对最新收盘。";
      el.textContent="收盘数据已归档。"+(stopped||pause||progress?.busy||progress?.failure?state:note);
    });
    $$(".deskLive").forEach(el=>{
      el.innerHTML=esc(state)+"　"+esc(extra)+(stopped?button("deskReload","载入新版","","link"):"");
    });
    $$('[data-action="deskRefresh"]').forEach(el=>{el.disabled=stopped||active||!!progress?.busy||!!pause;});
    if(stopped&&!$("#deskReloadBanner")) $("#content").insertAdjacentHTML("afterbegin",`<div class="deskStatus" id="deskReloadBanner">有更新可用，当前数据已归档。 ${button("deskReload","载入最新数据","","link")}</div>`);
  }
  async function check(manual=false){
    if (active||document.hidden||stopped) return;
    active=true;clearTimeout(timer);paint();
    try {
      // Probe the public revision first. A completed refresh rotates the private page token.
      const probe=await fetch("/",{method:"HEAD",cache:"no-store"});
      if(!probe.ok) throw Error();
      const current=probe.headers.get("X-Research-Workspace");
      if(current && current!==D.workbench.sha){stopped=true;return;}
      if(document.hidden)return;
      const r=await fetch("/local/refresh",{method:"POST",headers:{...headers,"X-Repair":manual?"1":"0"}});
      if (r.status===403) stopped=true;
      if(!r.ok) throw Error();
      progress=await r.json();
      notice=progress.cooldown?"刚完成一次核对，请稍后再试":"";
      if(progress.workspace!==D.workbench.sha) stopped=true;
    }catch{
      notice="暂未连接本机更新服务";
    }finally{
      active=false;
      if (stopped && ["find","health"].includes(S.page) && !$("#detail").open && !$("#global")?.value && !Object.keys(AgentPanel.busy).length) {
        location.reload();return;
      }
      paint();
      if(!stopped&&!document.hidden) timer=setTimeout(()=>check(),progress?.busy?4000:60000);
    }
  }
  document.addEventListener("visibilitychange",()=>{if(!document.hidden)void check();else clearTimeout(timer);});
  window.addEventListener("pageshow",()=>void check());
  return {check,paint,paper};
})();
