/* Read-only views of a single closing panel. Never change a score, order or shortlist. */
const ResearchBoard = (() => {
  const L = D.center;
  const source = D.marketHeat;
  const H =
    source?.status === "OBSERVED" &&
    source.version === "industry-participation.v1" &&
    source.through === L.market.day &&
    source.through === L.through &&
    source.observed === L.observed &&
    source.days?.at(-1) === L.market.day &&
    source.formation === D.date &&
    source.panel === L.panel
      ? source
      : null;
  const label = { WARMING: "升温", COOLING: "降温", HIGH: "高位", LOW: "低位", STEADY: "平稳" };
  const tone = (point) =>
    ["WARMING", "HIGH"].includes(point?.phase)
      ? "warm"
      : ["COOLING", "LOW"].includes(point?.phase)
        ? "cool"
        : "calm";
  const rated = (point) => Boolean(point?.series?.length);
  const level = (point) => (rated(point) ? num(point.series.at(-1), 1) : "—");
  const change = (v) => (v > 0 ? "+" : "") + num(v, 1);
  const trend = (point) => (rated(point) ? label[point.phase] : "样本不足");
  const age = (point) => (point.atLeast ? "至少 " : "") + point.consecutive + " 日";
  const range = (p) =>
    exists(p.score)
      ? num(p.score, 1)
      : exists(p.low) && exists(p.high)
        ? num(p.low, 1) + "–" + num(p.high, 1)
        : "—";
  const stamp = () => (D.sample ? "示例 " : Center.stale() ? "归档 " : "");
  const dateText = () => stamp() + day(L.market.day);
  let by = "change";

  function line(point, wide = false) {
    if (!rated(point)) return "";
    const xs = point.series;
    const w = wide ? 420 : 100,
      h = wide ? 86 : 31,
      margin = 4;
    const y = (v) => (h - margin - (h - 2 * margin) * (v / 100)).toFixed(2);
    const x = (i) => (margin + ((w - 2 * margin) * i) / Math.max(1, xs.length - 1)).toFixed(2);
    const dots = wide
      ? xs
          .map(
            (v, i) =>
              `<rect x="${((w * i) / xs.length).toFixed(2)}" y="0" width="${(w / xs.length).toFixed(2)}" height="${h}" fill="transparent"><title>${day(H.days[i])} · ${num(v, 1)}</title></rect>`,
          )
          .join("")
      : "";
    const ref = xs.length - 1 - H.policy.fast;
    const prior = wide
      ? `<circle cx="${x(ref)}" cy="${y(xs[ref])}" r="3.2" stroke="currentColor" stroke-width="1.7" fill="white"/>`
      : "";
    const path = xs.map((v, i) => (i ? "L" : "M") + x(i) + "," + y(v)).join(" ");
    return `<svg class="heatPath ${tone(point)}" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="近 ${xs.length} 个交易日，从 ${num(xs[0], 1)} 到 ${level(point)}">
      <path d="M4 ${y(50)}H${w - margin}" fill="none" stroke="currentColor" opacity=".24" stroke-dasharray="3 3"/>
      <path d="${path} L${w - margin},${h - 1} L4,${h - 1} Z" fill="currentColor" opacity=".07"/>
      <path d="${path}" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>
      <circle cx="${w - margin}" cy="${y(xs.at(-1))}" r="2.6" fill="currentColor"/>${prior}${dots}</svg>`;
  }
  function sector(row) {
    return H?.sectors[row.industry];
  }
  function industryRows(groups) {
    return groups.map((g) => {
      const p = H?.sectors[g.id];
      return {
        ...g,
        heat: p?.series?.at(-1) ?? null,
        heatChange: p?.change ?? null,
        heatPhase: !H ? "数据不足" : trend(p),
        heatValid: p?.valid ?? null,
        heatTotal: p?.total ?? null,
      };
    });
  }
  function groupLink(code) {
    const p = H?.sectors[code];
    if (!p) return "—";
    return button(
      "lensHeat",
      `<span class="heatTag ${tone(p)}">${stamp()}${rated(p) ? trend(p) + " " + level(p) : "覆盖不足"}</span>`,
      code,
      "heatLink",
      "查看" + p.name + "的行业热度依据",
    );
  }
  function why(p, peer = false) {
    if (!H) return "行情窗口、行业分类或数据版本无法核对，暂停展示。";
    if (!p) return "没有可核对的行业归属。";
    const minimum = H.policy.minPeers;
    if (p.valid < minimum) return "有效样本 " + p.valid + " 只，至少需要 " + minimum + " 只。";
    if (p.valid / p.total < H.policy.minCoverage)
      return (
        "有效覆盖 " +
        pct((100 * p.valid) / p.total, 1) +
        "，未达 " +
        pct(H.policy.minCoverage * 100, 0) +
        "。"
      );
    if (peer && p.valid <= minimum) return "排除本股后，可比同行少于 " + minimum + " 只。";
    return "个股行情、交易状态或名称核对不完整。";
  }
  const how = () =>
    !H
      ? ""
      : `<details class="heatMethod"><summary>阶段划分与数据来源</summary>
    <p>行业热度取近 ${H.policy.fast} 日上涨占比和站上 ${H.policy.slow} 日均线占比的平均，平盘或正好位于均线计半。个股强度取 ${H.policy.fast} 日和 ${H.policy.slow} 日涨幅相对其他同行的平均百分位，并列计半。两项范围都为 0 至 100，含义不同。</p>
    <p>与 ${H.policy.fast} 个交易日前相比，升降至少 ${H.policy.move} 点分别标为升温、降温。其余达到 ${H.policy.high} 为高位，不超过 ${H.policy.low} 为低位，中间为平稳。连续天数只统计图内可计算的日期。</p>
    <p>行业按 ${day(H.formation)} 主板股票池分类。有效样本至少 ${H.policy.minPeers} 只且覆盖至少 ${pct(H.policy.minCoverage * 100, 0)}，个股比较另须至少 ${H.policy.minPeers} 只其他同行。行情缺失、停牌或身份异常的股票不参与计算。图表固定本次有效样本回看，不能作为历史买卖信号。</p>
    <p>${D.sample ? "教学样本中的模拟涨跌幅" : "东方财富的日涨跌幅与 BaoStock 的名称及交易状态"}，${dateText()} 收盘。用日涨跌幅连成指数，再计算涨跌幅和均线。价格行为用于观察参与度，无法直接测量投资者心理。新闻按独立事件另列。热度与新闻均不计入选股评分。</p>
    <code>${esc(H.version)} · ${esc(H.panel || "样例")}</code></details>`;
  function figure(title, p, detail, missing) {
    if (!rated(p)) return `<article><h3>${esc(title)}</h3><p>${esc(missing)}</p></article>`;
    return `<article><div class="heatTitle"><h3>${esc(title)}</h3><span class="heatTag ${tone(p)}">${trend(p)} · ${age(p)}</span></div>
      <div class="heatBig"><b>${level(p)}</b> / 100　<span>近 5 日 ${change(p.change)} 点</span></div>
      ${line(p, true)}<div class="heatDate"><span>${shortDay(H.days[0])}</span><span>○ 5 日前 ${num(p.series.at(-1 - H.policy.fast), 1)}</span><span>${shortDay(H.through)}</span></div>
      <p>${esc(detail)}</p></article>`;
  }
  function industryDetail(p) {
    return rated(p)
      ? `有效 ${p.valid} / ${p.total} 只。近 5 日上涨占比 ${pct((100 * p.rising) / p.valid, 1)}，站上 20 日线占比 ${pct((100 * p.above) / p.valid, 1)}。`
      : "";
  }
  function backdrop(p) {
    const all = H?.market;
    if (!rated(all) || !rated(p)) return "";
    const diff = Number((p.series.at(-1) - all.series.at(-1)).toFixed(1));
    const relative =
      diff === 0 ? "与主板持平" : "比主板" + (diff > 0 ? "高 " : "低 ") + num(Math.abs(diff), 1) + " 点";
    return `<p class="heatCompare">主板样本热度 ${level(all)}，${trend(all)}。该行业${relative}。</p>`;
  }
  function open(code) {
    const p = H?.sectors[code];
    if (!p) return modal("行业热度", tip(why(p), "warn"));
    const rows = Object.entries(H.stocks)
      .filter(([, x]) => x.industry === code)
      .sort((a, b) => b[1].series.at(-1) - a[1].series.at(-1) || a[0].localeCompare(b[0]));
    const list = rows
      .slice(0, 5)
      .map(([id, x]) => {
        const stock = U.byId.get(id);
        return `<div>${stockLink(stock)}<span>${trend(x)}</span><b>${level(x)}</b></div>`;
      })
      .join("");
    return modal(
      "行业热度 · " + esc(p.name),
      `<div class="heatSheet">
      <p>${dateText()} 收盘 · 主板行业 ${esc(code)} · 仅供观察</p>
      ${figure("本行业近 21 个交易日", p, industryDetail(p), why(p))}${backdrop(p)}
      ${list ? `<h3>相对强度靠前</h3><p>按行业内近 5 日和 20 日的相对涨幅排序，未筛选财务和风险。</p><div class="heatPeers">${list}</div>` : ""}
      ${button("sector", "查看该行业股票 " + icon("right", 14), code, "link")}${how()}</div>`,
    );
  }
  function ranking() {
    const valid = Object.entries(H?.sectors || {}).filter(([, p]) => rated(p));
    const score = (p) => (by === "level" ? p.series.at(-1) : by === "down" ? -p.change : p.change);
    valid.sort((a, b) => score(b[1]) - score(a[1]) || a[0].localeCompare(b[0]));
    const best = valid.filter(([, p]) => by === "level" || score(p) > 0).slice(0, 5);
    const rows = best
      .map(([code, p]) =>
        button(
          "lensHeat",
          `<span><b>${esc(p.name)}</b><small>${trend(p)} · ${age(p)}</small></span>
      ${line(p)}<span class="heatFigure"><b>${level(p)}</b><small class="${p.change > 0 ? "warm" : p.change < 0 ? "cool" : "calm"}">${change(p.change)}</small></span>`,
          code,
          "heatRow",
          p.name + "，热度 " + level(p) + "，近 5 日变化 " + change(p.change) + " 点，查看详情",
        ),
      )
      .join("");
    return `<header><h2>${stamp()}行业情绪</h2>${seg("lensHeatSort", { change: "升幅", down: "降幅", level: "热度" }, by, "行业热度排序")}</header>
      <div class="heatCols"><span>主板行业</span><span>21 日走势</span><span>热度 / 5 日差</span></div>
      <div class="heatRows">${rows || `<p class="heatNo">${H ? "此排序下暂无合格行业。" : why(null)}</p>`}</div>
      <footer><span>${valid.length} 个行业可比 · 价格热度</span>${go("sectors", "查看行业 " + icon("right", 12))}</footer>`;
  }
  function sort(key) {
    if (!["change", "level", "down"].includes(key)) return;
    by = key;
    const el = $("#heatRank");
    if (el) {
      el.innerHTML = ranking();
      el.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
    }
  }
  function newsText(id) {
    if (AgentPanel.busy[id] === "analyze" || Stories.paying[id]) return "分析中";
    if (Stories.errors[id] || Stories.pending[id] || Stories.modelErrors?.[id] || AgentPanel.errors?.[id])
      return "待核对";
    const archive = Stories.get(id);
    if (archive && (archive.symbol !== id || archive.day !== L.market.day)) return "待核对";
    const model = AgentPanel.labels(id);
    const saved = archive?.sentiment;
    if (
      !model &&
      saved &&
      (saved.error || !archive.news?.fingerprint || saved.fingerprint !== archive.news.fingerprint)
    )
      return "待核对";
    const result = (model || saved)?.result;
    if (!result?.events) return archive?.news?.items?.length ? "未分析" : "暂无判断";
    const count = result.counts;
    if (
      !count ||
      ["正向", "负向", "中性", "不确定"].some((k) => !Number.isInteger(count[k]) || count[k] < 0) ||
      count["正向"] + count["负向"] + count["中性"] + count["不确定"] !== result.events
    )
      return "待核对";
    return (
      "正 " +
      count["正向"] +
      " · 负 " +
      count["负向"] +
      " · 中性 " +
      count["中性"] +
      (count["不确定"] ? " · 未定 " + count["不确定"] : "")
    );
  }
  function strip(stock, block) {
    const p = sector(stock);
    const candidate = H?.stocks[stock.id];
    const x = !block && candidate?.industry === stock.industry ? candidate : null;
    const group = rated(p);
    const warning =
      x?.phase === "WARMING" && x.return5 < 0
        ? "排名上升，近 5 日仍下跌。"
        : x?.phase === "COOLING" && x.return5 > 0
          ? "排名回落，近 5 日仍上涨。"
          : "";
    const flag = (title, z, note = "") =>
      `<span>${title} <b class="${tone(z)}">${rated(z) ? trend(z) + " " + level(z) : !H ? "数据不足" : title === "个股强度" && block ? "待核对" : "样本不足"}</b>${note}</span>`;
    const compare = x
      ? `相对其余 ${x.peers} 家同行，近 5 日涨跌 ${pct(x.return5, 2, true)}，百分位 ${num(x.rank5, 1)}。近 20 日涨跌 ${pct(x.return20, 2, true)}，百分位 ${num(x.rank20, 1)}。高分只表示相对较强。`
      : "";
    return `<div class="moodBlock"><details>
      <summary class="moodOpen">${flag("行业热度", p)}${flag("个股强度", x, warning ? `<small>5 日 ${pct(x.return5, 2, true)}</small>` : "")}
        <span>新闻情绪 <b>${esc(block ? "待核对" : newsText(stock.id))}</b></span><span>${stamp()}走势与依据 ${icon("right", 14)}</span></summary>
      <div class="moodInner"><div class="moodFigures">
      ${figure(stock.sector + " · 行业热度", p, industryDetail(p), why(p))}
      ${figure((stock.name || stock.id) + " · 个股强度", x, compare, block ? "逐股证据待核对，暂停展示个股强度。" : why(p, true))}</div>
      ${backdrop(p)}
      <p>${group && x ? `行业${trend(p)}，个股相对强度${trend(x)}。${warning}两项都不代表上涨概率。` : "缺少足够的同业证据，不推断联动。"} ${button("lensJump", "查看新闻事件 " + icon("right", 12), "news", "link")}</p>
      ${how()}</div></details></div>`;
  }
  function brief(r, gate, finalState, blocked, held, archived) {
    const p = L.policy;
    const veto = (gate?.veto?.length ? gate.veto : r.veto) || [];
    const gaps = (gate?.gaps?.length ? gate.gaps : r.gaps) || [];
    const waits = (gate?.waiting?.length ? gate.waiting : r.waiting) || [];
    const limited = blocked || finalState === "SPECIAL";
    const stop = finalState === "VETO" || veto.length > 0;
    const complete = finalState !== "UNVERIFIED" && !held && !gaps.length;
    const valueReady = exists(r.value.score);
    const valueOK = valueReady && r.value.score >= p.minValue;
    const timing = r.timing;
    const timeKnown = exists(timing.low) && timing.known >= p.minimumTimingWeight;
    const sufficient = timeKnown && timing.low >= p.minTiming;
    const timingOK = finalState === "PAPER" && sufficient && valueOK && complete && !stop && !waits.length;
    const issue = blocked ? "等本轮核对完成" : finalState === "SPECIAL" ? "该行业需要独立口径" : "";
    const step = limited
      ? "暂缓判断"
      : stop
        ? "暂停入场"
        : !complete || !timeKnown
          ? "待核对"
          : timingOK
            ? "满足模拟条件"
            : "继续等待";
    const quote = limited
      ? issue
      : stop
        ? "先处理风险否决项"
        : !timeKnown
          ? `可核 ${timing.known} / ${timing.total} 份，需 ${p.minimumTimingWeight} 份`
          : !complete
            ? "待补齐独立核对资料"
            : timingOK
              ? "仅供模拟观察"
              : !sufficient
                ? `${exists(timing.score) ? "距门槛" : "按区间下限"}还差 ${num(p.minTiming - timing.low, 1)} 分`
                : waits[0] || "仍需确认其余条件";
    const signal = limited ? "单独评估" : !valueReady ? "资料不足" : valueOK ? "价值达标" : "价值未达标";
    const worth = limited
      ? issue
      : !valueReady
        ? "保留可计算区间"
        : !valueOK
          ? `距门槛还差 ${num(p.minValue - r.value.score, 1)} 分`
          : !r.monthlyC || !r.dailyC
            ? "仍须通过月末和当日筛选"
            : "通过月末和当日估值筛选";
    const risk = blocked
      ? "待核对"
      : stop
        ? "风险否决"
        : finalState === "SPECIAL"
          ? "行业另评"
          : !complete
            ? "证据不足"
            : "未触发否决";
    const riskDetail = blocked
      ? "本次诊断未完成"
      : veto[0] ||
        issue ||
        gaps[0] ||
        (!complete
          ? "独立复核尚未完成"
          : waits.length
            ? waits.length + " 项条件待满足"
            : "仍需关注后续变化");
    const colour = (ok) => (archived || limited ? "quiet" : ok ? "clear" : "hold");
    const stamps = archived ? "当时 · " : "";
    function card(title, status, metric, note, style) {
      return `<div class="briefCard ${style}">
      <div><span>${esc(title)}</span><small>${esc(metric)}</small></div>
      <strong>${esc(stamps + status)}</strong><p>${esc(note)}</p></div>`;
    }
    return `<div class="briefCards">
      ${card("入场时机", step, limited ? "" : `${range(timing)} / 门槛 ${p.minTiming}`, quote, stop ? "stop" : colour(timingOK))}
      ${card("投资价值", blocked ? "待核对" : signal, limited ? "" : `${range(r.value)} / 门槛 ${p.minValue}`, worth, colour(valueOK))}
      ${card("风险检查", risk, limited ? "" : `${veto.length} 项否决 · ${gaps.length} 项缺证`, riskDetail, stop ? "stop" : colour(complete))}
    </div>`;
  }
  function exportHeat(stock) {
    if (!H) return { status: source?.status === "OBSERVED" ? "MISMATCH" : source?.status || "UNAVAILABLE" };
    const { stocks, sectors, ...shared } = H;
    return {
      ...shared,
      industry: stock.industry,
      sector: sectors[stock.industry] || null,
      stock: stocks[stock.id] || null,
    };
  }
  return {
    industryRows,
    groupLink,
    open,
    ranking,
    sort,
    strip,
    why,
    trend,
    line,
    level,
    range,
    brief,
    exportHeat,
  };
})();
