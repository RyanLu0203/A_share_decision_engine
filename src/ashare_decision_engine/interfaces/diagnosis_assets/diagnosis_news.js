/* Only the optional local online module may send a request. */
const Stories = (() => {
  const pending = {},
    errors = {},
    paying = {},
    modelErrors = {};
  const labels = {
    sina_day: "新浪 · 日线",
    tencent_day: "腾讯 · 日线",
    tencent_month: "腾讯 · 月线",
    tencent_year: "腾讯 · 年线",
    sina_news: "新浪 · 个股资讯",
    eastmoney_news: "东方财富 · 个股新闻",
  };
  const get = (id) => D.center.research?.[id];
  const state = (id) => AgentPanel.labels(id) || get(id)?.sentiment;
  const href = (link) =>
    /^https:\/\/(?:[a-z]+\.eastmoney\.com|finance\.sina\.com\.cn|static\.cninfo\.com\.cn)\//.test(
      link,
    )
      ? esc(link)
      : "";
  function entry(item, m) {
    const target = href(item.url);
    const title = target
      ? `<a href="${target}" target="_blank" rel="noopener noreferrer">${esc(item.title)} ↗</a>`
      : esc(item.title);
    const badge = m
      ? tag(
          m.label,
          m.label === "正向"
            ? "good"
            : m.label === "负向"
              ? "bad"
              : m.label === "不确定"
                ? "warn"
                : "",
        )
      : tag(item.kind === "notice" ? "公司公告" : "媒体报道", "blue");
    return `<article class="newsItem">${badge}<div><h3>${title}</h3>
      <p>${esc(item.media)}　·　${esc(item.precision === "time" ? clock(item.time).slice(0, 16) : item.time + "（仅日期）")}${item.also.length ? "　·　另有 " + item.also.length + " 条相近标题" : ""}</p>
      ${m ? `<p class="quote">事件 ${m.event}　·　${esc(m.topic)}　·　依据「${esc(m.quote)}」</p>` : ""}</div></article>`;
  }
  function mini(id) {
    const r = get(id);
    if (!r) return pending[id] ? "核对中" : "未附新闻";
    return state(id)?.result
      ? state(id).result.events + " 件事件"
      : r.news.items.length + " 条标题";
  }
  function show(s) {
    const id = s.id,
      record = get(id),
      news = record?.news,
      reply = state(id),
      result = reply?.result;
    const stopped =
      Center.active[id] || Center.errors[id] || pending[id] || errors[id] || Center.stale();
    const live = D.session && !D.sample;
    const tagValue = paying[id]
      ? "分析中"
      : result
        ? D.sample
          ? "虚构案例 · 本机演示"
          : "DeepSeek · 已核对引文"
        : !news?.items.length
          ? "暂无可用标题"
          : "未做语义分析";
    const first = `<section class="panel newsPanel">${cardTitle("新闻与公告情绪", "近七个自然日 · 截至 " + day(D.center.market.day) + (AgentPanel.labels(id) ? " 15:00 · 事件研究标签" : " 15:00 · 仅分析标题"), tag(tagValue, result ? "good" : ""))}`;
    const note = errors[id]
      ? tip(esc(errors[id]), "warn")
      : pending[id]
        ? tip(esc(pending[id].progress))
        : "";
    if (!news)
      return (
        first +
        note +
        tip(
          D.sample
            ? "虚构案例不会提交至外部模型。"
            : live
              ? "本轮未取得新闻回执，暂缓情绪判断。"
              : "此离线包没有该股的新闻。使用本机联网版核对。",
        ) +
        "</section>"
      );
    const counts = result
      ? `<div class="newsCounts">${["正向", "中性", "负向", "不确定"].map((k) => `<div><small>${k}</small><b>${result.counts[k]}</b></div>`).join("")}</div>`
      : "";
    const trigger =
      D.center.opinions && news.items.length
        ? button(
            "lensJump",
            D.center.agents?.[id] ? "查看事件影响" : "研究事件影响",
            "agent",
            "btn secondary",
          )
        : live && news.items.length && !result
          ? button(
              "lensAnalyze",
              paying[id] ? "分析中…" : "用 DeepSeek 分析",
              "",
              "btn secondary",
              "",
              stopped || paying[id] ? "disabled" : "",
            )
          : "";
    const explanation = result
      ? `${news.items.length} 条标题合并为 ${result.events} 组事件。同一事件出现不同方向，合并为不确定。${esc(reply.model)}，${D.sample ? "仅用于演示" : "核对于 " + clock(reply.completed)}。`
      : !news.items.length
        ? "本次没有符合公司和时间条件的标题。缺失保留为空。"
        : live
          ? "点击后可先查看发送范围，确认后才会调用计费接口。"
          : "按发布时间列出。打开本机联网版可选择 DeepSeek 分析。";
    const warnings = record.attempts
      .filter((x) => x.provider.endsWith("_news") && x.error)
      .map((a) => labels[a.provider]);
    const count = `排除收盘后 ${news.later} 条、同日时间未知公告 ${news.undated} 条，合并相近标题 ${news.duplicates} 条。${news.hasNotices ? "" : "公告索引未附。"}${warnings.length ? esc(warnings.join("、")) + "获取失败。" : ""}`;
    return (
      first +
      note +
      counts +
      `<div class="newsLead"><p>${explanation} 情绪权重为 0。${result ? "只校验引文存在，分类仍需人工复核。" : ""}</p>${trigger}</div>
      ${modelErrors[id] ? tip(esc(modelErrors[id]), "warn") : ""}
      <div>${news.items.map((v, i) => entry(v, result?.items[i])).join("")}</div>
      <footer><p>${news.eligible} 条符合条件，展示 ${news.items.length} 条。${count}</p>${button("lensSource", "查来源 " + icon("right", 13), "", "link")}</footer></section>`
    );
  }
  function consent(id) {
    const record = get(id),
      news = record?.news;
    if (
      !D.session ||
      !news?.items.length ||
      paying[id] ||
      record.sentiment?.result ||
      Center.stale() ||
      pending[id] ||
      errors[id] ||
      Center.active[id] ||
      Center.errors[id]
    )
      return;
    modal(
      "确认一次标题分析",
      `<div class="lensDocs">
      <p>仅将 ${esc(news.name)}（${esc(news.symbol)}）及下列 ${news.items.length} 条公开标题、类别和发布时间发送至 DeepSeek 官方接口。使用 deepseek-flash，输出上限 1,600 tokens，按你的 API 账户计费。</p>
      <p>不发送持仓、自选、财务底表或原文链接。结果只供阅读，不参与评分。</p>
      ${news.items.map((r) => `<p>${r.id}. ${esc(r.title)}<br><small>${esc(r.time)}</small></p>`).join("")}
      <div class="actions">${button("close", "取消", "", "btn")}${button("lensConsent", "确认发送并计费一次", id + "|" + record.sha + "|" + news.fingerprint, "btn primary")}</div></div>`,
    );
  }
  function audit(id) {
    const r = get(id);
    if (!r) return "";
    if (D.sample) return "<p>示例公司的标题、事件、行情和季度数据均为虚构，未调用外部接口。</p>";
    const model = r.sentiment;
    return `<h3>K 线与新闻 · ${esc(r.symbol)}</h3>
      <p>观察至 ${clock(r.observed)}，行情截至 ${day(r.day)}，价格未复权。同时取得的日线按整根比较，月线与年线按可用的更细周期交叉核对，冲突记录隔离。最早返回的来源只用于预览。</p><code>${esc(r.sha)}</code>
      ${["day", "month", "year"]
        .map((key, i) => {
          const p = r.candles[key];
          return `<p>${["日", "月", "年"][i]} K　可核 ${p.available} 根，展示最多 ${p.bars.length} 根。${Object.entries(
            p.counts,
          )
            .map(([k, v]) => k.split("+").map(Candles.source).join(" 与 ") + " " + v)
            .join("，")}。${p.skipped.length ? "隔离 " + esc(p.skipped.join("、")) : ""}</p>`;
        })
        .join("")}
      <details><summary>公开接口与时间 · ${r.attempts.length} 项</summary>${r.attempts
        .map(
          (
            a,
          ) => `<article><b>${esc(labels[a.provider])}　${a.error ? esc(a.error) : a.count + " 条"}</b>
        <p>${esc(a.endpoint)}<br>${clock(a.started)} → ${clock(a.observed)} · ${num(a.ms)} ms${Object.values(r.previews).includes(a.provider) ? " · 首批预览" : ""}</p>
        ${a.sha ? `<code>${esc(a.sha)}</code>` : ""}</article>`,
        )
        .join("")}</details>
      <p>公开新闻通过简称或代码匹配，近似标题合并。公告仅精确到日期时排除当天。最多保留 8 条，其中有公告时至少保留 1 条。检索结果无法代表全量新闻。</p>
      <p>本批标题指纹</p><code>${esc(r.news.fingerprint)}</code>
      ${model ? `<p>${esc(model.requested)} · ${model.error ? "本轮失败" : num(model.usage?.total_tokens) + " tokens"} · ${clock(model.completed)}<br>${esc(model.endpoint)}</p><code>${esc(model.sha)}</code>` : ""}`;
  }
  return { show, consent, audit, pending, errors, paying, modelErrors, labels, get, mini };
})();
