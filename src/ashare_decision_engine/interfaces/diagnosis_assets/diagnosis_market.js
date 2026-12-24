function bar(value, max = 100, kind = "") {
  const width = exists(value) && max > 0 ? Math.min(100, Math.max(0, (100 * value) / max)) : 0;
  return `<span class="track ${kind}"><i style="width:${width}%"></i></span>`;
}
function kpi(name, value, sub, k, extra = "", cls = "") {
  return `<section class="tile ${cls}"><div class="tilehead">${name}<span class="glyph">${icon(k, 18)}</span></div>
  <div class="bignum">${value}${extra}</div><div class="tilesub">${sub}</div></section>`;
}
function marketTiles() {
  const above = U.stocks.filter((r) => r.over20 !== null),
    n = above.filter((r) => r.over20).length;
  const positive = U.stocks.filter((r) => r.pe > 0);
  const split = C.quoted
    ? `<div class="split" aria-hidden="true"><i style="width:${(100 * C.up) / C.quoted}%"></i><i style="width:${(100 * C.flat) / C.quoted}%"></i><i style="width:${(100 * C.down) / C.quoted}%"></i></div>`
    : "";
  return `<div class="tiles">
    ${kpi("主板样本", num(C.total) + `<small>只</small>`, `覆盖 ${U.sectors.length} 个行业 · ${num(C.ranked)} 只可比`, "layers")}
    ${kpi("当日上涨占比", C.quoted ? ratio(C.up / C.quoted, 1) : "—", C.quoted ? `<span class="up">涨 ${num(C.up)}</span>　平 ${num(C.flat)}　<span class="down">跌 ${num(C.down)}</span>` : "无日涨跌数据", "trend", split)}
    ${kpi("市盈率中位数", num(M.median(positive.map((r) => r.pe)), 2) + (positive.length ? "<small>倍</small>" : ""), positive.length ? `TTM 为正的 ${num(positive.length)} 只股票` : "未载入正市盈率样本", "sectors")}
    ${kpi("20 日线上方占比", above.length ? ratio(n / above.length, 1) : "—", above.length ? `${num(n)} / ${num(above.length)} 只 · 含等于均线` : "需连续 20 日收盘价", "stock", above.length ? `<span class="ring" style="--portion:${(100 * n) / above.length}%"></span>` : "", "accent")}
  </div>`;
}
function marketPlot() {
  const isLevel = S.chart === "level",
    values = isLevel ? U.level : U.breadth;
  const latest = values.at(-1);
  const series = [{ name: isLevel ? "等权价格" : "收盘不低于 MA5", values }];
  return `<section class="panel marketplot">
    ${cardTitle("主板市场走势", "", seg("chart", { level: "相对价格", breadth: "市场宽度" }, S.chart))}
    <div class="plotval"><b>${isLevel ? num(latest, 2) : pct(latest, 1)}</b>${isLevel ? signed(M.percent(latest, 100)) : ""}<small>${isLevel ? "首日 = 100" : "收盘不低于 5 日均线"}　·　${shortDay(D.days[0])} – ${shortDay(D.date)}</small></div>
    ${chart(D.days, series, { area: true, ref: isLevel ? 100 : 50, height: 206, lo: isLevel ? undefined : 0, hi: isLevel ? undefined : 100, ticks: isLevel ? undefined : 4, axis: (v) => (isLevel ? num(v, 1) : pct(v, 0)), format: (v) => (isLevel ? num(v, 2) : pct(v, 1)) })}
    <div class="plotnote">${icon("info", 14)} ${num(C.full)} 只完整样本 · ${isLevel ? "未复权收盘价等权归一，仅描述该月末样本" : "仅在连续 5 个收盘价齐备后计算"}</div>
  </section>`;
}
function funnel() {
  const stages = [
    ["all", "沪深主板", C.total],
    ["ranked", "可比估值", C.ranked],
    ["value", "行业估值前档", C.selected],
    ["c", "通过财务门槛", C.c],
    ["ready", "可进入试算", C.paper],
  ];
  return `<section class="panel funnel">
    ${cardTitle("C 条件筛选", "", button("method", "筛选口径 " + icon("right", 14), "c", "link muted"))}
    <div class="funnelbody">${stages
      .map(([k, label, n], i) =>
        button(
          "pool",
          `<div><span class="seq">0${i + 1}</span><span>${label}</span><b>${num(n)}</b>${icon("right", 14)}</div>${bar(n, C.total, "step" + i)}`,
          k,
          "funnelrow"
        )
      )
      .join("")}
    </div>
    <div class="funnelend"><span>${num(C.c)} 只符合 C 条件</span>${button("pool", "查看名单 " + icon("go", 15), "c", "link")}</div>
  </section>`;
}
function home() {
  const items = U.auto.slice(0, 5);
  const sectors = M.order(
    U.sectors.filter((g) => g.full >= 10),
    "daily"
  ).slice(0, 5);
  const max = Math.max(0.01, ...sectors.map((g) => Math.abs(g.daily || 0)));
  return (
    heading(
      "研究总览",
      `沪深主板　<span class="dotsep">·</span>　${day(D.date)} 月末观察　${tag(D.sample ? "虚构样本" : "历史快照", "blue")}`,
      button("guide", icon("book") + " 快速上手", "", "btn secondary") +
        button("pool", "浏览股票池 " + icon("go"), "c", "btn primary")
    ) +
    marketTiles() +
    `<div class="homegrid">${marketPlot()}${funnel()}</div>
    <div class="homegrid">
    <section class="panel flush">
      ${cardTitle("跨行业观察样本", "按可比股票数选行业，每个行业展示一只可试算样本", button("pool", "全部 " + icon("right", 14), "ready", "link"))}
      ${
        items.length
          ? `<div class="scroll"><table class="compact"><thead><tr><th>股票</th><th>收盘价</th><th>日涨跌</th><th>月内走势</th><th>估值分</th><th>质量分</th><th></th></tr></thead><tbody>
        ${items.map((r) => `<tr data-stock="${esc(r.id)}"><td>${stockLink(r)}</td><td>${num(r.price, 2)}</td><td>${signed(r.change)}</td><td>${spark(r.series)}</td><td>${num(r.value, 1)}</td><td>${num(r.score, 1)}</td><td>${star(r)}</td></tr>`).join("")}
      </tbody></table></div>`
          : empty("没有可试算样本", "核对简称、交易状态和财务材料。", go("sources", "查看来源"))
      }
    </section>
    <section class="panel heat">
    ${cardTitle("行业表现", "当日涨跌幅中位数 · 至少 10 只完整样本", go("sectors", "全部 " + icon("right", 14)))}
    <div class="heatrows">${
      sectors
        .filter((g) => exists(g.daily))
        .map((g) =>
          button(
            "sector",
            `<div><span>${esc(g.name)}</span>${signed(g.daily)}</div>${bar(Math.abs(g.daily), max, g.daily > 0 ? "hot" : "cool")}`,
            g.id,
            "heatrow"
          )
        )
        .join("") || empty("无涨跌幅", "未载入日行情。")
    }</div>
    </section></div>
    ${tip(`本期行情截至 ${day(D.date)}，财报采用 ${D.period.slice(0, 4)} 年报，资料于 ${clock(D.asOf).slice(0, 10)} 核对。${D.sample ? "这是虚构样本。" : D.status === "PARTIAL" ? "部分原始证据未通过核验。" : ""} ${go("sources", "查看资料边界 " + icon("right", 13))}`)}`
  );
}
function paging(n, page, size, act) {
  const pages = Math.max(1, Math.ceil(n / size)),
    from = (page - 1) * size;
  const nums = Array.from({ length: pages }, (_, i) => i + 1).filter(
    (i) => i === 1 || i === pages || Math.abs(page - i) < 2
  );
  return `<div class="paging"><span>共 ${num(n)} 条　${n ? from + 1 : 0}–${Math.min(from + size, n)}</span><div>
   ${button(act, icon("left", 15), page - 1, "", "上一页", page === 1 ? "disabled" : "")}
   ${nums.map((i, j) => (i - nums[j - 1] > 1 ? "<span>…</span>" : "") + button(act, i, i, i === page ? "on" : "")).join("")}
   ${button(act, icon("right", 15), page + 1, "", "下一页", page === pages ? "disabled" : "")}</div></div>`;
}
function sortHead(act, k, label, cur, dir) {
  return `<th>${button(act, esc(label) + `<span class="sortsign">${cur === k ? (dir < 0 ? "↓" : "↑") : "⇅"}</span>`, k, cur === k ? "sorted" : "")}</th>`;
}
function filteredSectors() {
  const groups = U.sectors.filter((g) => M.norm(g.name + g.id).includes(M.norm(S.sectorQuery)));
  return M.order(D.center ? ResearchBoard.industryRows(groups) : groups, S.sectorSort, S.sectorDir);
}
function sectors() {
  const groups = filteredSectors();
  const size = 14,
    start = (S.sectorPage - 1) * size;
  return (
    heading(
      "行业观察",
      D.center ? `热度和近 5 日变化截至 ${day(D.center.market.day)} 收盘。其余列为 ${day(D.date)} 的月末快照。点击热度查看依据。` : "按月末行业归属比较估值、财务质量与价格表现，点击行业进入该行业全量股票。",
      button("export", icon("download") + " 导出行业", "sectors")
    ) +
    `<section class="panel flush"><div class="tools">${fieldSearch("sectorQuery", "按行业名称或代码搜索", S.sectorQuery)}
    <span class="muted">${groups.length} 个行业　·　${day(D.date)}</span></div>
    <div class="scroll"><table><thead><tr>${[
      ["name", "行业"],
      ...(D.center ? [["heat", "行业热度"], ["heatChange", "5 日变化"]] : []),
      ["total", "样本"],
      ["ranked", "可比"],
      ["c", "C 条件"],
      ["share", "符合占比"],
      ["pe", "PE 中位"],
      ["quality", "质量中位"],
      ["daily", "当日涨跌"],
      ["median", "月内变动"],
    ]
      .map(([k, l]) => sortHead("sectorSort", k, l, S.sectorSort, S.sectorDir))
      .join("")}<th>观察样本</th></tr></thead>
    <tbody>${groups
      .slice(start, start + size)
      .map(
        (g) => `<tr><td>${button("sector", esc(g.name), g.id, "groupname")}<small>${esc(g.id)}</small></td>
    ${D.center ? `<td>${ResearchBoard.groupLink(g.id)}</td><td>${exists(g.heatChange) ? (g.heatChange > 0 ? "+" : "") + num(g.heatChange, 1) + " 点" : "—"}</td>` : ""}
    <td>${g.total}</td><td>${g.ranked}</td><td><b>${g.c}</b></td><td>${pct(g.share, 1)}</td>
    <td>${num(g.pe, 1)}</td><td>${num(g.quality, 1)}</td><td>${signed(g.daily)}</td><td>${signed(g.median)}</td><td>${g.best ? stockLink(g.best, true) : "—"}</td></tr>`
      )
      .join("")}</tbody></table>
    </div>${!groups.length ? empty("没有匹配行业", "可尝试缩短搜索词。", button("clearIndustry", "清空搜索")) : ""}
    ${paging(groups.length, S.sectorPage, size, "sectorPage")}</section>
    ${tip("符合占比以行业内可比股票为分母。PE 仅取正的 TTM 值。当日涨跌取有记录股票的中位数，月内变动取月初首个交易日至月末未复权收盘价变化的中位数，仅含完整样本。")}`
  );
}
function fieldSearch(id, placeholder, value) {
  return `<label class="fieldsearch">${icon("search", 16)}<input type="search" id="${id}" placeholder="${placeholder}" aria-label="${placeholder}" value="${esc(value)}" autocomplete="off"></label>`;
}
