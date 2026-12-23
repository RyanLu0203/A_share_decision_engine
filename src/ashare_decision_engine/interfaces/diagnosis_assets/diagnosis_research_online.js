/* Online only. A click is bound to one exact, server-validated public input. */
const AgentNet = (() => {
  const c = D.center;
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
  function key(id) {
    const r = Stories.get(id);
    return [id, c.market.day, c.details[id]?.sha || "", r?.sha || "", r?.news.fingerprint || ""].join("|");
  }

  // One deliberate click. Resolve the digest locally before the one possible external request.
  function current(id, intent) {
    const r = Stories.get(id);
    return (
      S.page === "stock" && S.id === id && !waiting(id) && key(id) === intent &&
      r?.news.items.length > 0 && r.news.items.length <= 8 &&
      r.news.symbol === id && r.news.cutoff.slice(0, 10) === c.market.day &&
      // Preloaded archives bind details through the page. Streamed contexts also carry a link.
      (!Object.hasOwn(r, "detail") || (r.detail || "") === (c.details[id]?.sha || "")) &&
      !AgentPanel.labels(id)
    );
  }
  function matches(input, id) {
    const news = Stories.get(id).news;
    return (
      input.external === false && input.symbol === id &&
      /^[a-f0-9]{64}$/.test(input.request) &&
      input.public?.symbol === id && input.public.name === news.name &&
      input.public.facts?.closeDay === c.market.day &&
      Array.isArray(input.public.items) && input.public.items.length === news.items.length &&
      input.public.items.every((item, n) =>
        ["id", "time", "title", "kind", "media", "source"].every((k) => item[k] === news.items[n][k])
      ) &&
      Object.hasOwn(input, "previous")
    );
  }
  const paused = AgentPanel.busy;
  function reset(id) {
    delete AgentPanel.saved[id];
    delete AgentPanel.errors[id];
    if (c.opinions) delete c.opinions[id];
    if (D.workbench) delete D.workbench.reviews[id];
    if (c.agents) delete c.agents[id];
  }
  async function call(id, mode, intent = "") {
    const analyze = mode === "analyze", history = mode === "history";
    if (!["save", "analyze", "history", "documents"].includes(mode)) return;
    if (paused[id] || Center.stale() || !D.session || D.sample || (!history && waiting(id))) return;
    if (analyze && !current(id, intent)) return;
    const scope = identity(id);
    paused[id] = analyze ? "analyze" : true;
    delete AgentPanel.errors[id];
    if (!history) Center.patch(id);
    let paid = false;
    async function request(action, digest) {
      const response = await fetch("/local/agent/" + encodeURIComponent(id), {
        method: "POST",
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(action === "paid" || action === "documents" ? 180000 : 25000),
        headers: {
          "X-Research-Session": D.session,
          "X-Mode": action,
          ...scope,
          ...(action === "paid" ? { "X-Consent": "paid-public-research-v1", "X-Request": digest } : {}),
        },
      });
      if (!response.ok) {
        if (response.status === 409) AgentPanel.errors[id] = "本次证据或日期已更新，请重新核对。";
        if (response.status === 429) AgentPanel.errors[id] = "正在核对另一份证据，请稍后再查看。";
        throw Error();
      }
      const result = await response.json();
      if (result.symbol !== id || JSON.stringify(scope) !== JSON.stringify(identity(id))) throw Error();
      return result;
    }
    try {
      let r;
      if (analyze) {
        const input = await request("preview");
        if (!current(id, intent) || !matches(input, id)) {
          AgentPanel.errors[id] = "股票或公开输入已变化，未发送模型请求。";
          return;
        }
        if (input.previous === null) {
          paid = true;
          r = await request("paid", input.request);
        } else if (input.previous?.error) {
          const ref = /^[a-f0-9]{64}$/.test(input.previous.sha)
            ? " · 回执 " + input.previous.sha.slice(0, 12)
            : "";
          AgentPanel.errors[id] = receiptText(input.previous) + " 已有提交记录，本次未再请求模型。" + ref;
          return;
        } else {
          if (input.previous?.error !== null || !/^[a-f0-9]{64}$/.test(input.previous.sha)) throw Error();
          r = await request("save");
          if (r.model?.sha !== input.previous.sha) throw Error();
        }
        if (r.model && r.model.request !== input.request) throw Error();
      } else {
        r = await request(mode);
      }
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
      const h = r.history;
      if (
        h.symbol !== id ||
        h.day !== c.market.day ||
        (h.context || "") !== scope["X-Context"] ||
        (h.detail || "") !== scope["X-Detail"] ||
        (h.eventReceipt || null) !== (r.model?.sha || null) ||
        h.result.newsWeight !== 0 ||
        h.result.baseline !== (D.workbench ? h.confirmedReport?.state : c.reports[id].state) ||
        (D.workbench && (!h.dossier || h.dossier.newsWeight !== 0 || h.dossier.state !== h.result.state)) ||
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
      if (D.workbench) Desk.bind(id,h);
      c.opinions[id] = h.result;
      if (c.funding && h.funding === c.funding.sha && h.fundingReview)
        c.funding.rows[id] = h.fundingReview;
      AgentPanel.saved[id] = h.sha;
      if (r.model) c.agents[id] = r.model;
      c.documents ??= {};
      if (r.documents) c.documents[id] = r.documents;
      else delete c.documents[id];
      if (r.failure) AgentPanel.errors[id] = receiptText(r.failure);
      else if (analyze && r.model && S.page === "stock" && S.id === id)
        showToast(paid ? "情绪分析已完成，研究判断已更新。" : "已复用本机结果，未重新请求。");
    } catch {
      AgentPanel.errors[id] ??= paid
        ? "请求未确认，请核对本地记录与账单，不自动重试。"
        : mode === "documents"
          ? "公告原件未能核对，请查看发布日或稍后重试。未提交模型请求。"
          : "当前本地研究记录不可用，未提交模型请求。";
      if (history) showToast(AgentPanel.errors[id]);
    } finally {
      delete paused[id];
      Center.patch(id);
    }
  }
  return { call, reset, key };
})();
