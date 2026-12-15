/* Online only. Explicit preview and consent bind to the server's exact whitelisted facts. */
const AgentNet = (() => {
  const c = D.center,
    views = {};
  const waiting = (id) =>
    Center.stale() ||
    D.sample ||
    !D.session ||
    Center.active[id] ||
    Center.errors[id] ||
    Stories.pending[id] ||
    Stories.errors[id];
  const errors = {
    CREDENTIAL: "本机钥匙串尚未授权或密钥未配置，未发送请求。",
    VALIDATION: "模型返回未通过核验。保留本地判断，不自动重试。",
    HTTP_401: "DeepSeek 鉴权失败。",
    HTTP_402: "DeepSeek 账户余额不足。",
    HTTP_429: "已达到服务频率限制。",
    PENDING: "本次内容已有提交记录。未重复调用，请核对历史和账单。",
    TRANSPORT: "传输未确认。请先核对账单，不会自动重试。",
  };
  const checks = {
    JSON: "没有收到符合要求的 JSON 对象。",
    FIELDS: "返回结构有额外字段或缺少必要字段。",
    HEADLINES: "标题列表或条数与输入不一致。",
    TITLE_ID: "标题编号重复、缺失或超出本次输入范围。",
    EVENT_ID: "事件没有指向该组第一条标题的编号。",
    LABEL: "主题或方向不在允许的选项中。",
    QUOTE: "引文需要连续摘录原题中的 2 至 36 个字符。",
    SOURCE: "公告与媒体报道被并入了同一事件。",
    GROUPS: "事件清单与标题归组数量不一致。",
    EVENT: "事件编号、字段或影响选项不合规。",
    OPTIONS: "影响、风险或跟踪项不符合可选范围与数量要求。",
    CHANNELS: "影响科目不能同时选择不明确和具体科目。",
    METRICS: "佐证或反证的指标引用不符合本次输入约束。",
  };
  function receiptText(entry) {
    const total = entry.usage?.total_tokens;
    const usage = Number.isSafeInteger(total) && total >= 0
      ? " 此次回执记录 " + total.toLocaleString("en-US") + " tokens。"
      : "";
    if (!entry.error) return "已有通过核验的事件结果，使用原始回执。" + usage;
    const msg = Object.hasOwn(errors, entry.error) ? errors[entry.error] : "未取得合格结果，使用本地独立判断。";
    if (entry.error !== "VALIDATION") return msg + usage;
    const { code, title } = entry.validation || {};
    const index = Number.isInteger(title) && title >= 1 && title <= 8 ? "第 " + title + " 条标题，" : "";
    const reason = Object.hasOwn(checks, code) ? index + checks[code] : "回执没有记录具体失败项。";
    return msg + reason + usage;
  }
  function identity(id) {
    const r = Stories.get(id);
    return {
      "X-Detail": c.details[id]?.sha || "",
      "X-Context": r?.sha || "",
      "X-Titles": r?.news.fingerprint || "",
    };
  }
  const paused = AgentPanel.busy;
  function reset(id) {
    delete AgentPanel.saved[id];
    delete AgentPanel.errors[id];
    delete views[id];
    if (c.opinions) delete c.opinions[id];
    if (c.agents) delete c.agents[id];
  }
  async function call(id, mode) {
    const paid = mode === "paid",
      history = mode === "history";
    if (paused[id] || Center.stale() || (!history && waiting(id))) return;
    if (paid && (!views[id] || S.id !== id)) return;
    const scope = identity(id);
    paused[id] = true;
    delete AgentPanel.errors[id];
    if (paid) $("#detail").close();
    if (!history) Center.patch(id);
    try {
      const response = await fetch("/local/agent/" + encodeURIComponent(id), {
        method: "POST",
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(paid || mode === "documents" ? 180000 : 25000),
        headers: {
          "X-Research-Session": D.session,
          "X-Mode": mode,
          ...scope,
          ...(paid ? { "X-Consent": "paid-public-research-v1", "X-Request": views[id] } : {}),
        },
      });
      if (!response.ok) {
        if (response.status === 409) AgentPanel.errors[id] = "本次证据或日期已更新，请重新核对。";
        if (response.status === 429) AgentPanel.errors[id] = "正在核对另一份证据，请稍后再查看。";
        throw Error();
      }
      const r = await response.json();
      if (r.symbol !== id || JSON.stringify(scope) !== JSON.stringify(identity(id))) throw Error();
      if (history) {
        if (S.page !== "stock" || S.id !== id) return;
        modal(
          "历史研究判断",
          `<div class="lensDocs"><p>同一天可以复核多次。历史记录不会替换当前评分，也不代表当时已知。</p>
       ${
         r.history.length
           ? r.history
               .map(
                 (
                   h,
                 ) => `<details><summary>${day(h.day)} · ${esc(h.result.label)} · ${h.eventReceipt ? "事件研究" : h.localReceipt ? "标题复核" : "量化"}</summary>
         <p>${esc(clock(h.observed))} 留档，股票池 ${day(h.month)}</p>
         ${h.result.answers.map((a) => `<p>${esc(a)}</p>`).join("")}<code>${esc(h.sha)}</code></details>`,
               )
               .join("")
           : "<p>还没有保存过本股判断。</p>"
       }</div>`,
        );
        return;
      }
      if (mode === "preview") {
        if (
          S.id !== id ||
          S.page !== "stock" ||
          r.external !== false ||
          r.public.symbol !== id ||
          !/^[a-f0-9]{64}$/.test(r.request)
        )
          return;
        const headlines = r.public.items
          .map((e) => `<article>${e.id}　${esc(e.title)}<p>${esc(e.media)} · ${esc(e.source)} · ${esc(e.time)}</p></article>`)
          .join("");
        if (r.previous) {
          delete views[id];
          const prev = r.previous;
          if (prev.error) AgentPanel.errors[id] = receiptText(prev);
          const ref = /^[a-f0-9]{64}$/.test(prev.sha) ? "<code>" + esc(prev.sha) + "</code>" : "";
          modal(
            "本次输入已有提交记录",
            `<div class="lensDocs"><h3>${esc(r.public.name)} · ${esc(id)}</h3>
            ${tip(esc(receiptText(prev)), prev.error ? "warn" : "")}
            <p>本次只查看本机记录，未发送请求。相同输入不会重复提交。</p>
            <details><summary>核对这次输入的 ${r.public.items.length} 条标题</summary>${headlines}</details>
            ${ref}<div class="agentActions">${button("lensAgentCancel", "返回研究判断", "", "btn")}</div></div>`,
          );
          return;
        }
        views[id] = r.request;
        const f = r.public.facts;
        modal(
          "确认一次 DeepSeek 事件研究",
          `<div class="lensDocs">
        ${tip("只发送以下公开标题、来源、日期和计算指标。共用一次请求，输出上限 3,600 tokens，按 DeepSeek 账户计费。相同请求有缓存时直接复用。")}
        <h3>${esc(r.public.name)} · ${esc(id)} · ${day(f.closeDay)}</h3>
        <p>财报期末 ${day(f.period)}。${esc([...Object.values(f.positive), ...Object.values(f.adverse)].join("，") || "没有可引用的变化指标")}</p>
        ${headlines}
        <p>模型只解释证据，无法下单或修改分数。Mac 可能弹出钥匙串授权。</p>
        <div class="agentActions">${button("lensAgentPaid", "确认发送并计费一次", id, "btn primary")}${button("lensAgentCancel", "取消", "", "btn")}</div></div>`,
        );
        return;
      }
      const h = r.history;
      if (
        h.symbol !== id ||
        h.day !== c.market.day ||
        h.result.newsWeight !== 0 ||
        h.result.baseline !== c.reports[id].state ||
        [h, h.result].some((o) =>
          [
            "execution_authorized",
            "policy_use_authorized",
            "historical_signal_authorized",
            "actionable",
          ].some((k) => o[k] !== false),
        ) ||
        !/^[a-f0-9]{64}$/.test(h.sha) ||
        (r.documents?.sha || null) !== h.documents ||
        (r.documents &&
          (r.documents.symbol !== id ||
            r.documents.fingerprint !== scope["X-Titles"] ||
            (r.documents.indexDetail && r.documents.indexDetail !== scope["X-Detail"]))) ||
        (r.model &&
          (r.model.fingerprint !== scope["X-Titles"] ||
            r.model.weight !== 0 ||
            r.model.sha !== h.eventReceipt))
      )
        throw Error();
      c.opinions ??= {};
      c.agents ??= {};
      c.opinions[id] = h.result;
      if (c.funding && h.funding === c.funding.sha && h.fundingReview)
        c.funding.rows[id] = h.fundingReview;
      AgentPanel.saved[id] = h.sha;
      if (r.model) c.agents[id] = r.model;
      c.documents ??= {};
      if (r.documents) c.documents[id] = r.documents;
      else delete c.documents[id];
      if (r.failure) AgentPanel.errors[id] = receiptText(r.failure);
    } catch {
      AgentPanel.errors[id] ??= paid
        ? "请求未确认，请核对本地记录与账单，不自动重试。"
        : mode === "documents"
          ? "公告原件未能核对，请查看发布日或稍后重试。未提交模型请求。"
          : "当前本地研究记录不可用，未提交模型请求。";
      if (history) showToast(AgentPanel.errors[id]);
    } finally {
      if (paid) delete views[id];
      delete paused[id];
      Center.patch(id);
    }
  }
  return { call, reset };
})();
