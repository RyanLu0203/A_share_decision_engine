/* Evidence only. No credentials, model requests, score changes or trading controls here. */
const AgentPanel = (() => {
  const c = D.center,
    saved = {},
    busy = {},
    errors = {};
  const questions = [
    "公司是否值得继续研究？",
    "当前价格在同行中是否有吸引力？",
    "市场环境是否通过门槛？",
    "入场条件是否齐备？",
    "哪些机会或风险还待核实？",
  ];
  const panels = ["filing", "scores", "scores", "events", "news"];
  const nav = (tab, title) => button("lensJump", title + " " + icon("right", 12), tab, "link");
  const status = (s) =>
    ({ PAPER: "good", WAIT: "blue", WATCH: "", VETO: "bad", UNVERIFIED: "warn" })[s] || "";
  const notes = (lines, empty) =>
    lines.length
      ? `<ul>${lines.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`
      : `<p>${esc(empty)}</p>`;
  function evidence(id) {
    const m = c.agents?.[id] || c.checklists?.[id];
    return m?.fingerprint === Stories.get(id)?.news.fingerprint ? m : null;
  }
  function labels(id) {
    const m = c.agents?.[id];
    if (!m || evidence(id) !== m) return null;
    const counts = Object.fromEntries(
      ["正向", "中性", "负向", "不确定"].map((k) => [
        k,
        m.groups.filter((x) => x.label === k).length,
      ]),
    );
    return {
      model: m.model,
      completed: m.completed,
      result: { items: m.result.items, counts, events: m.groups.length },
    };
  }
  function strip(id) {
    const p = c.opinions?.[id];
    if (!p && !errors[id] && !busy[id]) return "";
    const at = busy[id]
      ? "正在生成独立研究报告"
      : errors[id] && !p
        ? "本次研究判断不可用"
        : p?.label;
    const signal =
      p?.challenges[0] || p?.veto[0] || p?.gaps[0] || p?.waiting[0] || "需要继续核对事件和风险";
    return `<div class="agentStrip"><b>独立复核</b>${tag(at || "待核", status(p?.state))}<span>${busy[id] ? "计分模型与事件判断分开保存" : esc(signal)}</span>${nav("agent", "查看五问")}</div>`;
  }
  function snippet(id, g, m, k) {
    const news = Stories.get(id).news;
    const sources = g.references.map((i) => news.items[i - 1]);
    const root = sources[0];
    const verified = documents(id)?.sources.find(
      (entry) => !entry.error && entry.job !== "report" && g.references.includes(Number(entry.job)),
    );
    const basis = D.sample
      ? "虚构案例 · 不涉及真实披露"
      : verified
        ? "巨潮公告 · 原文身份已核对"
        : g.source + " · " + g.confidence;
    const coverage = g.outlets?.length
      ? g.outlets.length + " 个署名来源 · 不代表独立证实"
      : "未核实原始出处";
    const citations = sources
      .map((x, j) => {
        const mark = m.result.items.find((y) => y.id === x.id);
        const url =
          /^https:\/\/(?:[a-z]+\.eastmoney\.com|finance\.sina\.com\.cn|static\.cninfo\.com\.cn)\//.test(
            x.url,
          )
            ? x.url
            : null;
        const link = url
          ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">查看原文 ↗</a>`
          : "";
        return `<p>${esc(x.media)} · ${x.precision === "date" ? day(x.time) : esc(clock(x.time).slice(0, 16))}　${link}<br>标题 ${g.references[j]}「${esc(mark.quote)}」</p>`;
      })
      .join("");
    const line = (key, value) => `<div><dt>${key}</dt><dd>${esc(value)}</dd></div>`;
    return `<details class="eventCase" ${k === 0 ? "open" : ""}>
      <summary><span>${tag(g.label, g.label === "负向" ? "bad" : g.label === "正向" ? "good" : "")}${esc(g.topic)} · ${g.references.length} 条</span><b>${esc(root.title)}</b></summary>
      <div class="caseBody"><p class="eventCaution">${esc(g.caution)}</p>
      <dl>${line("证据级别", basis)}${line("新颖性", g.novelty)}
      ${line("来源范围", coverage)}${line("兑现情况", "尚无可归因的财务证据")}
      ${line("重要程度", g.importance + "，影响未证实")}${line("持续时间", g.horizon)}
      ${line("可能涉及", g.channels.join("、"))}${line("预期差", g.expectation)}
      ${line("待查风险", g.risks.join("、"))}${line("后续跟踪", g.follow.join("、"))}</dl>
      <div class="caseCitations">${citations}</div></div></details>`;
  }
  function compareHeadlines(id, m) {
    const title = Stories.get(id)?.sentiment;
    if (!title?.result || title.fingerprint !== m.fingerprint) return "";
    const brief = (counts) =>
      ["正向", "中性", "负向", "不确定"]
        .filter((k) => counts[k] > 0)
        .map((k) => counts[k] + " " + k)
        .join(" · ");
    const changed = [];
    let matched = 0;
    for (const g of m.groups) {
      const earlier = title.result.items.filter((x) => g.references.includes(x.id));
      const first = earlier[0]?.event;
      if (
        !first ||
        earlier.length !== g.references.length ||
        earlier.some((x) => x.event !== first) ||
        title.result.items.filter((x) => x.event === first).length !== earlier.length
      )
        continue;
      matched++;
      const previousLabels = new Set(earlier.map((x) => x.label));
      const was = previousLabels.size === 1 ? earlier[0].label : "不确定";
      if (g.label !== was) changed.push(`标题 ${g.references.join("、")}　${was} → ${g.label}`);
    }
    const newLabels = labels(id).result;
    const row = (name, reply, date) =>
      `<div><span>${name} · ${esc(clock(date).slice(0, 16))}</span><b>${reply.events} 组　${esc(brief(reply.counts))}</b></div>`;
    const aligned = matched < m.groups.length ? "仅对比成员完全相同的事件组。" : "";
    return `<aside class="eventComparison"><h3>同一批标题，两次独立分析</h3>
      <div>${row("标题分类", title.result, title.completed)}${row("事件研究", newLabels, m.completed)}</div>
      ${changed.map((x) => `<p>${esc(x)}</p>`).join("")}
      <small>${aligned}事件研究另参考了公开财报和行情指标。两次分析都没有改变分数。</small></aside>`;
  }
  function salesTable(table, link) {
    const wan = (v) =>
      Number(v).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const actual = table.actualYear + " 年 1–" + table.actualMonths + " 月";
    const forecast = table.estimateYear + " 年";
    const lines = table.parties
      .map(
        (x) => `<div><strong>${esc(x.party)}</strong>
      <span>${actual}已发生　${wan(x.actualWan)} 万元</span>
      <span>${forecast}预计　${wan(x.estimateWan)} 万元</span></div>`,
      )
      .join("");
    return `<p>关联销售及服务 · 不含税　${link(table.page)}</p>
      <div class="salesProof">${lines}</div>
      <p>已发生金额未经审计。两列覆盖的期间不同。集团口径的预计额无法确认单笔订单、子公司收入或利润贡献。</p>`;
  }
  function documents(id) {
    const doc = c.documents?.[id];
    return doc &&
      doc.fingerprint === Stories.get(id)?.news.fingerprint &&
      (!doc.indexDetail || doc.indexDetail === c.details[id]?.sha)
      ? doc
      : null;
  }
  function proof(id, paused) {
    const doc = documents(id),
      news = Stories.get(id)?.news;
    const slots = 3 - (news?.items.filter((x) => x.kind === "notice").length || 0);
    const extra =
      slots > 0 &&
      news &&
      c.details[id]?.disclosures?.some(
        (s) =>
          s.day < c.market.day &&
          /风险提示|立案|行政处罚|终止重大合同|业绩预告|业绩快报|日常关联交易预计/.test(s.title) &&
          !news.items.some((x) => x.url === s.url),
      );
    const possible = !!(
      news &&
      (extra ||
        news.items.some((t) => t.kind === "notice") ||
        c.quarterly?.rows?.[id]?.points[0]?.disclosed?.income)
    );
    const retry = doc?.sources.some((s) => s.error);
    const can =
      possible && D.session && !Center.stale() && (!doc || retry || (extra && !doc.indexDetail));
    if (!doc && !can) return "";
    const action = can
      ? button(
          "lensAgentDocuments",
          retry ? "重试原文核对" : "核对公告原件",
          "",
          "btn secondary",
          "",
          paused || busy[id] ? "disabled" : "",
        )
      : "";
    const fields = { revenue: "营业收入", profit: "归母净利润", cfo: "经营现金流净额" };
    const items = (doc?.sources || [])
      .map((s) => {
        const checks = s.checks || {};
        const link = (page = 1) =>
          /^https:\/\/static\.cninfo\.com\.cn\/finalpage\//.test(s.url || "")
            ? `<a href="${esc(s.url)}#page=${Number(page)}" target="_blank" rel="noopener noreferrer">第 ${Number(page)} 页 ↗</a>`
            : "";
        const extra = s.job.startsWith("index-");
        const title = (extra ? tag("补查公告", "blue") + " " : "") + esc(s.title || "定期报告");
        if (s.error)
          return `<article><h3>${title}　${tag("未核实", "warn")}</h3><p>${day(s.day)} · ${esc({ INDEX: "未找到唯一匹配的公告", FETCH: "原件暂不可用", VERIFY: "未能通过原件身份或格式检查" }[s.error])}</p></article>`;
        const marks = Object.entries(checks.matches || {}),
          other = checks.adjusted;
        const parts = [];
        if (extra) parts.push("<p>来自同一周的巨潮索引。未纳入模型标题，原件仅在本机核对。</p>");
        if (checks.relatedSales) parts.push(salesTable(checks.relatedSales, link));
        if (s.job === "report") {
          for (const [k, r] of marks)
            parts.push(
              `<p>${fields[k]}　${Number(r.amount).toLocaleString("zh-CN", { minimumFractionDigits: 2 })} 元　${r.match ? "✓ 一致" : tag("金额不一致", "bad")}　${link(r.page)}</p>`,
            );
          if (marks.length < 3) parts.push("<p>没有识别出的行保留为未核实。</p>");
          if (other)
            parts.push(
              `<p>累计扣非净利润同比 ${Number(other.yoy) > 0 ? "+" : ""}${esc(other.yoy)}%　${link(other.page)}</p>`,
            );
          if (checks.scopeNote)
            parts.push(
              `<p>报告提示合并报表范围变化，留意同比口径。　${link(checks.scopeNote)}</p>`,
            );
        }
        for (const x of checks.exposures || []) {
          parts.push(
            `<p>${esc(x.company)} · 担保涉及的授信本金上限 ${(Number(x.principalLimitCny) / 10000).toLocaleString("zh-CN", { maximumFractionDigits: 6 })} 万元　${x.pages.map((p) => link(p)).join("　")}</p>`,
          );
          if (x.relatedTitles.length)
            parts.push(
              `<p>标题 ${x.relatedTitles.join("、")} 也提到${esc(x.alias)}。同名关联只能作为核对线索，担保上限不能证明订单金额、利润贡献或已发生损失。</p>`,
            );
        }
        if (checks.noOverduePages?.length)
          parts.push(`<p>公告披露时无逾期对外担保。　${link(checks.noOverduePages[0])}</p>`);
        return `<article><h3>${title}</h3><p>${day(s.day)} · 已核对证券代码和标题　${link()}</p>${parts.join("") || "<p>本期没有适用的金额核对规则，请查看原文。</p>"}</article>`;
      })
      .join("");
    return `<section class="panel agentEvents disclosurePDF">${cardTitle("公告原文核对", doc ? "巨潮资讯 · 逐页核对 · 仅在本机解析" : "巨潮资讯 · 查询定期报告及至多三份公告", action)}
  ${doc ? `<div class="proofGrid">${items}</div>` : "<p>只下载公开 PDF，在本机核对证券代码、报告标题和可识别的累计金额。不调用 DeepSeek。</p>"}
  </section>`;
  }
  const feeNote = "点击即用 DeepSeek 分析最多 8 条公开标题、来源、日期与最多 5 项公开指标。新请求按账户计费，原回执自动复用。";
  function analyzeButton(id, paused) {
    if (!D.session || D.sample || Center.stale() || !Stories.get(id)?.news.items.length || labels(id))
      return "";
    return button(
      "lensAgentAnalyze",
      busy[id] === "analyze" ? "分析中…" : "情绪分析",
      AgentNet.key(id),
      "btn primary",
      "情绪分析 · 点击即调用 DeepSeek，新请求按账户计费",
      paused || busy[id] ? "disabled" : "",
    );
  }
  function modelSection(id, paused) {
    const m = evidence(id),
      local = D.sample || m?.mode === "LOCAL_CHECKLIST",
      count = Stories.get(id)?.news.items.length || 0;
    const act = analyzeButton(id, paused);
    const caption = D.sample
      ? "用于演示的虚构标题与人工标签，未调用 DeepSeek。"
      : local
        ? "复用已核验的标题分类，影响与风险由本地规则整理。尚未运行新版模型请求。"
        : m
          ? `一次 ${esc(m.model)} 分析 · ${m.usage?.total_tokens || "未记录"} tokens · 已核对引文`
          : "";
    const pending = D.sample
      ? "搜索 DEMO001 查看虚构的事件核对示例。"
      : !count
        ? "没有本期可用标题，无法判断新增信息。"
        : !D.session
          ? "事件尚未分析。可在本机联网版点击「情绪分析」。"
          : "分析会核查引文、合并同一事实，并列出反面假设。";
    let selected = "";
    if (m && !local) {
      const s = m.result.support.map((k) => m.facts.positive[k]),
        v = m.result.counter.map((k) => m.facts.adverse[k]);
      selected = `<div class="opposing"><div><h3>模型引用的正向变化</h3>${notes(s, "没有选择正向指标")}</div><div><h3>模型引用的反面证据</h3>${notes(v, "没有选择反面指标")}</div></div>`;
    }
    return `<section class="panel agentEvents">
   ${cardTitle("新闻事件与经营影响", m ? `${count} 条标题 · ${m.groups.length} 个事件 · 情绪权重 0` : `最近 7 天 · ${count} 条可用标题`, act)}
   ${errors[id] ? tip(esc(errors[id]), "warn") : ""}
   <p class="readingNote">${act ? feeNote : ""} ${caption} ${!m ? pending : "标题间的一致表述可能来自同一消息源。过往财报和价格变化只作背景，无法证明消息的实际影响。"}</p>
   ${selected}${m && !local ? compareHeadlines(id, m) : ""}${m ? m.groups.map((g, k) => snippet(id, g, m, k)).join("") : ""}
   <footer>${nav("news", "查看逐条标题与公告")}${m ? button("lensSource", "查看证据回执", "", "link") : ""}</footer></section>`;
  }
  function show(id) {
    const p = c.opinions?.[id],
      paused = !!(
        Center.active[id] ||
        Center.errors[id] ||
        Stories.pending[id] ||
        Stories.errors[id]
      );
    const live = D.session && !Center.stale();
    const history = live ? button("lensAgentHistory", "历史判断", "", "btn secondary") : "";
    const save = live
      ? button(
          "lensAgentSave",
          saved[id] ? "已保存本次判断" : "保存本次判断",
          "",
          "btn secondary",
          "",
          busy[id] || paused || saved[id] ? "disabled" : "",
        )
      : "";
    if (!p)
      return `<section class="panel">${cardTitle("独立研究判断", "以本轮逐股证据为准", save)}${tip(esc(errors[id] || "正在核对本次研究输入，请等待刷新完成。"))}</section>`;
    const evidenceNames = ["财报", "估值", "市场", "资金", "新闻"];
    const warnings = [...p.veto, ...p.gaps, ...p.waiting];
    return `${paused ? tip("正在更新或部分核对失败。以下为上次保存的结果。", "warn") : ""}
   <div class="agentTop">
   <section class="panel agentQA">${cardTitle("个股研究五问", "原始量化判断与独立复核分别保存", tag(p.label, status(p.state)))}
   ${p.answers.map((answer, k) => `<article><b>0${k + 1}</b><div><h3>${questions[k]}</h3><p>${esc(answer)}</p></div>${nav(panels[k], evidenceNames[k])}</article>`).join("")}</section>
   <aside class="agentSide"><section class="panel">${cardTitle("反面证据", "需要进一步查证的风险")}${notes(p.challenges, "当前指标未发现额外反例，仍需核对原始披露。")}</section>
   <section class="panel">${cardTitle("风险与等待条件", "规则优先，事件标签不改变分数")}${notes(warnings, "当前通过研究条件，仅作模拟观察。")}
   <div class="agentActions">${save}${history}</div>${saved[id] ? `<small>已存档 · ${esc(saved[id].slice(0, 12))}</small>` : ""}</section></aside>
   </div>${proof(id, paused)}${modelSection(id, paused)}`;
  }
  function audit(id) {
    if (D.sample) return "";
    const m = evidence(id);
    const local = m?.mode === "LOCAL_CHECKLIST";
    const doc = documents(id);
    const detail = doc
      ? `<details><summary>公告原件 · 巨潮资讯</summary><p>${esc(clock(doc.observed))}</p><code>${esc(doc.sha)}</code>${doc.sources.map((s) => `<article><p>${esc(s.title || "定期报告")} · ${esc(s.error || "核对完成")}<br>${esc(s.url || doc.index)}<br>${esc(clock(s.observed))}</p>${s.sha ? `<code>${esc(s.sha)}</code>` : ""}</article>`).join("")}</details>`
      : "";
    return (
      detail +
      `${saved[id] ? `<p>独立研究回执</p><code>${esc(saved[id])}</code>` : ""}${m ? `<h3>${local ? "本地复核 · 引用标题分类" : "DeepSeek 事件研究"}</h3><p>${esc(m.model)}　${esc(clock(m.completed))} · ${m.groups.length} 个事件 · 权重 0</p><code>${esc(m.sha)}</code>${!local ? `<p>${esc(m.endpoint)}　·　请求摘要</p><code>${esc(m.request)}</code>` : ""}` : ""}`
    );
  }
  function asOf(id) {
    const times = [
      c.observed,
      c.details[id]?.decision_time,
      Stories.get(id)?.observed,
      evidence(id)?.completed,
      documents(id)?.observed,
    ].filter((t) => t && Number.isFinite(Date.parse(t)));
    return times.sort((a, b) => Date.parse(b) - Date.parse(a))[0];
  }
  return { show, strip, audit, saved, busy, errors, labels, documents, evidence, asOf, analyzeButton, feeNote };
})();
