/* This module is never included in a file-only or fictional build. */
const CenterNet = (() => {
  const L = D.center;
  function preview(event) {
    const v = event.values,
      k = event.group;
    const labels = {
      quotes: "收盘 " + money(Number(v.close_cny)),
      valuation: "估值",
      cn_rates: "中债",
      us_rates: "美债",
      order_flow: "资金",
      margin: "两融",
      disclosures: "公告",
    };
    return (labels[k] || k) + " · " + Center.provider(event.provider);
  }
  async function review(id, force) {
    if (Center.active[id]) return;
    const job = { labels: [], cached: false };
    Center.active[id] = job;
    delete Center.errors[id];
    let done = false,
      err = "";
    if (force) Center.patch(id);
    try {
      const response = await fetch("/local/review/" + encodeURIComponent(id), {
        method: "POST",
        redirect: "error",
        cache: "no-store",
        credentials: "omit",
        signal: AbortSignal.timeout(40000),
        headers: { "X-Research-Session": D.session, "X-Refresh": force ? "1" : "0" },
      });
      if (!response.ok) {
        err =
          response.status === 409
            ? "市场日期已变化，请重启联网版更新。"
            : response.status === 429
              ? "已有两项核对正在运行，稍后可重新核对。"
              : "";
        throw Error();
      }
      const reader = response.body.getReader(),
        decoder = new TextDecoder("utf-8", { fatal: true });
      let buffer = "";
      while (true) {
        const chunk = await reader.read();
        buffer += decoder.decode(chunk.value, { stream: !chunk.done });
        if (buffer.length > 1048576) throw Error();
        const lines = buffer.split("\n");
        buffer = lines.pop();
        for (const line of lines) {
          const entry = JSON.parse(line);
          if (entry.symbol !== id || done) throw Error();
          if (entry.stage === "CACHE") job.cached = true;
          else if (entry.stage === "PREVIEW") {
            job.labels.push("预览 " + preview(entry));
            const target = $("#netProgress");
            if (target && S.id === id) target.innerHTML = Center.progressText(job);
          } else if (entry.stage === "FINAL") {
            const d = entry.detail,
              r = entry.report;
            if (
              d.trade_date !== L.market.day ||
              d.symbol !== id ||
              r.version !== L.policy.version ||
              r.actionable !== false ||
              r.execution_authorized !== false ||
              r.policy_use_authorized !== false ||
              r.historical_signal_authorized !== false ||
              !/^[a-f0-9]{64}$/.test(entry.receipt)
            )
              throw Error();
            job.final = entry;
            done = true;
          } else if (entry.stage !== "STARTED") throw Error();
        }
        if (chunk.done) break;
      }
      if (!done || buffer.trim()) throw Error();
      const { report, detail, receipt } = job.final;
      if (L.opinions) AgentNet.reset(id);
      L.reports[id] = report;
      L.details[id] = detail;
      Center.links[id] = { cached: job.cached, receipt };
    } catch {
      Center.errors[id] = err || "逐股查询失败或超时。请检查本机服务后重试。";
    } finally {
      delete Center.active[id];
      Center.patch(id);
    }
  }
  async function loadContext(id, force, rebind = false) {
    if (Stories.pending[id]) return;
    const pending = { progress: "K 线与标题核对中…" };
    Stories.pending[id] = pending;
    delete Stories.errors[id];
    try {
      const response = await fetch("/local/context/" + encodeURIComponent(id), {
        method: "POST",
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(30000),
        headers: {
          "X-Research-Session": D.session,
          "X-Refresh": force ? "1" : "0",
          "X-Rebind": rebind ? "1" : "0",
        },
      });
      if (!response.ok) throw Error();
      const reader = response.body.getReader(),
        decoder = new TextDecoder("utf-8", { fatal: true });
      let buffer = "",
        record = null;
      while (true) {
        const part = await reader.read();
        buffer += decoder.decode(part.value, { stream: !part.done });
        if (buffer.length > 1048576) throw Error();
        const lines = buffer.split("\n");
        buffer = lines.pop();
        for (const line of lines) {
          const item = JSON.parse(line);
          if (item.symbol !== id || record) throw Error();
          if (item.stage === "PREVIEW") {
            const v = item.last;
            pending.progress =
              "预览 · " +
              Stories.labels[item.provider] +
              " " +
              num(item.count) +
              " 条" +
              (v ? " · 收 " + num(v[4], 2) : "") +
              "，核对中…";
            if (S.id === id && $("#contextProgress"))
              $("#contextProgress").textContent = pending.progress;
          } else if (item.stage === "FINAL") {
            const r = item.research;
            if (
              r?.symbol !== id ||
              r.day !== L.market.day ||
              r.actionable !== false ||
              r.policy_use_authorized !== false ||
              r.execution_authorized !== false ||
              r.historical_signal_authorized !== false ||
              r.news?.symbol !== id ||
              !/^[a-f0-9]{64}$/.test(r.sha) ||
              !/^[a-f0-9]{64}$/.test(r.news.fingerprint)
            )
              throw Error();
            record = r;
          } else if (item.stage !== "CACHE") throw Error();
        }
        if (part.done) break;
      }
      if (buffer.trim() || !record) throw Error();
      L.research ??= {};
      L.research[id] = record;
      delete Stories.modelErrors[id];
    } catch {
      Stories.errors[id] = "本轮 K 线与标题未核对完成。若有存档，仅供回顾。";
    } finally {
      delete Stories.pending[id];
      Center.patch(id);
    }
  }
  async function analyzeTitles(value) {
    if (D.sample || !D.session || L.opinions || S.page !== "stock") return;
    const [id, sha, fingerprint] = value.split("|"),
      item = Stories.get(id);
    if (
      id !== S.id ||
      Center.stale() ||
      !item ||
      item.sha !== sha ||
      item.news.fingerprint !== fingerprint ||
      Stories.paying[id] ||
      Center.active[id] ||
      Center.errors[id] ||
      Stories.pending[id] ||
      Stories.errors[id] ||
      item.sentiment?.result
    )
      return;
    Stories.paying[id] = true;
    delete Stories.modelErrors[id];
    Center.patch(id);
    const messages = {
      CREDENTIAL: "密钥未配置或钥匙串未授权，本次没有发出模型请求。",
      HTTP_401: "密钥验证失败。请核对 DeepSeek 账户。",
      HTTP_402: "API 账户余额不足。",
      HTTP_429: "模型服务达到频率限制。",
      TRANSPORT: "服务连接失败或超时。请先检查账单，不自动重试。",
      VALIDATION: "返回内容未通过结构与引文核对，保留标题，不生成情绪标签。",
    };
    try {
      const reply = await fetch("/local/sentiment/" + encodeURIComponent(id), {
        method: "POST",
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
        signal: AbortSignal.timeout(175000),
        headers: {
          "X-Research-Session": D.session,
          "X-Consent": "paid-public-titles-v1",
          "X-Titles": fingerprint,
          "X-Context": sha,
        },
      });
      if (!reply.ok) {
        if (reply.status === 409)
          Stories.modelErrors[id] = "核对内容已变化，请刷新后重新查看发送范围。";
        if (reply.status === 429) Stories.modelErrors[id] = "已有分析进行中，请稍后再试。";
        throw Error();
      }
      const result = await reply.json();
      if (
        result.symbol !== id ||
        result.fingerprint !== fingerprint ||
        result.actionable !== false ||
        result.execution_authorized !== false ||
        result.historical_signal_authorized !== false ||
        result.policy_use_authorized !== false ||
        Stories.get(id)?.news.fingerprint !== fingerprint
      )
        throw Error();
      if (result.error)
        Stories.modelErrors[id] = messages[result.error] || "调用未完成，保留标题。";
      else if (
        result.result?.weight !== 0 ||
        result.result?.items?.length !== item.news.items.length
      )
        throw Error();
      Stories.get(id).sentiment = result;
    } catch {
      Stories.modelErrors[id] ??= "未能确认分析结果，未自动重试，请先核对回执。";
    } finally {
      delete Stories.paying[id];
      Center.patch(id);
    }
  }
  async function load(id, force) {
    if (Center.active[id] || Stories.pending[id] || Stories.paying[id] || AgentPanel.busy[id])
      return;
    const charts = loadContext(id, force);
    await review(id, force);
    await charts;
    if (
      !Stories.errors[id] &&
      !Center.errors[id] &&
      Stories.get(id)?.detail !== (L.details[id]?.sha || null)
    )
      await loadContext(id, false, true);
    if (L.opinions && !Stories.errors[id] && !Center.errors[id]) await AgentNet.call(id, "save");
  }
  return { load, analyzeTitles };
})();
