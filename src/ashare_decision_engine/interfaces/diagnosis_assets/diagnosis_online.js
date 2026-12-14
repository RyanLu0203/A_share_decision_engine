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
  async function load(id, force) {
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
  return { load };
})();
