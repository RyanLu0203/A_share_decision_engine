/* A-share convention: red above the open, green below. No backfilling OHLC from returns. */
const Candles = (() => {
  const labels = { day: "日 K", month: "月 K", year: "年 K" };
  const choices = { ...labels, trend: "均线", relative: "对比" };
  const ranges = { day: 60, month: 36, year: 50 };
  let observer = null;
  function part(s, id = "day") {
    if (D.sample) return D.focus.examples?.[s.id]?.[id];
    const rec = D.center.research?.[s.id];
    if (rec) return D.workbench && id === "day" ? SwingChart.price(rec) : rec.candles[id];
    // A verified 20-session detail can supply daily OHLC even without the optional archive.
    if (id !== "day") return null;
    const detail = D.center.details[s.id];
    if (!detail) return null;
    const bars = Object.entries(detail.bars)
      .sort()
      .map(([d, r]) => [d, ...["open", "high", "low", "close"].map((k) => Number(r[k + "_cny"]))])
      .filter(
        (b) =>
          b.slice(1).every((v) => exists(v) && v > 0) &&
          b[3] <= Math.min(b[1], b[4]) &&
          b[2] >= Math.max(b[1], b[4]),
      );
    if (
      !bars.length ||
      bars.at(-1)[0] !== D.center.market.day ||
      bars.at(-1)[4] !== D.center.rows[s.id].close
    )
      return null;
    return {
      bars,
      attribution: bars.map(() => "baostock"),
      available: bars.length,
      levels: null,
      current: true,
      skipped: [],
    };
  }
  let aheadFor = "";
  const calendar = () => D.center.market.days;
  function basis(src, period) {
    const ahead = period === "day" && aheadFor === S.id;
    return (ahead && PriceLevels.reference(src, period, calendar(), true)) ||
      PriceLevels.reference(src, period, calendar());
  }
  function levelInfo(src, period) {
    const ref = basis(src, period);
    if (!ref) return [];
    const close = ref.current[4];
    return [
      ["s", "支撑", "#087b74"],
      ["r", "压力", "#b16119"],
    ].map(([kind, title, color]) => {
      const caption = kind.toUpperCase() + "1", value = ref.prices[kind + "1"];
      return {
        kind, title, color, caption,
        value: value > 0 ? value : null,
        delta: value > 0 ? (value / close - 1) * 100 : null,
      };
    });
  }

  function outcome(ref, x, period) {
    if (!x.value) return "非正价，暂停标注";
    if (ref.next) return "距本日收盘 " + pct(x.delta, 2, true);
    const upward = x.kind === "r";
    const [, op, h, low, cl] = ref.current;
    const start = PriceLevels.relation(op, x.value);
    const compare = PriceLevels.relation(cl, x.value);
    const edge = PriceLevels.relation(upward ? h : low, x.value);
    const status = PriceLevels.interaction(ref.current, x.kind, x.value);
    const last = period === "day" ? "收盘" : "最新";
    const end = compare === 0 ? "落在线上" : compare > 0 ? "在线上方" : "在线下方";
    if (status === "opened") {
      const begin = start === 0 ? "开在线上" : upward ? "开在上方" : "开在下方";
      return begin + " · " + last + end;
    }
    if (status === "missed")
      return (upward ? "最高 " + num(h, 2) : "最低 " + num(low, 2)) + " · 未触及";
    const begin = edge === 0 ? "触线" : upward ? "盘中上穿" : "盘中下穿";
    return begin + " · " + last + end;
  }

  function counts(src) {
    const stats = PriceLevels.statistics(src, calendar());
    if (!stats.n) return "<p>缺少连续的双源日线，暂不统计。</p>";
    function rate(row) {
      const hits = row.equal + row.through + row.returned;
      return hits ? row.returned + " / " + hits : row.missed ? "未触及" : "无样本";
    }
    const descriptions = {
      pivot: "经典枢轴 S1 / R1", half_range: "前收 ± 前日半振幅",
      prior_extreme: "前日低点 / 高点", channel20: "前 20 日低点 / 高点",
    };
    return `<h3>这只股票过去触线后发生了什么？</h3>
      <p>${day(stats.start)} 至 ${day(stats.end)}，共 ${stats.n} 个可核对交易日。每行显示「回到原侧次数 / 触及次数」。</p>
      <div class="levelStudy"><b>预先计算的线</b><b>支撑侧</b><b>压力侧</b>
       ${Object.entries(descriptions).map(([k, title]) =>
         `<span>${title}</span><span>${rate(stats.results[k].s)}</span><span>${rate(stats.results[k].r)}</span>`).join("")}</div>
      <p>支撑侧要求开在上方、最低触及，收盘严格高于线才算回到原侧。压力侧相反。开盘恰好在线上或已越过，单独排除。收在线上计入触及。仅比较有连续 21 日双源价格、前日和当日存在高低价差的窗口。</p>
      <p>各方法的触及日不同。样本为当前档案的回看，未扣成本，不能据此推断下一次反转概率。</p>`;
  }
  function priceBand(src, ref) {
    const channel = PriceLevels.channel(src, calendar(), ref.next);
    if (!channel) return '<p>连续 20 个交易日的双源日线不足，暂不显示价格通道。</p>';
    const definition = ref.next ? "截至本日" : "截至前一交易日";
    return `<p class="levelBand">${definition}的 20 日区间
      <span>低点 <b>${num(channel.low, 2)}</b>（${day(channel.lowDay)}）</span>
      <span>高点 <b>${num(channel.high, 2)}</b>（${day(channel.highDay)}）</span></p>`;
  }
  function levelRow(src, period) {
    const ref = basis(src, period);
    if (!ref) return '<p class="kFoot">相邻周期、有效振幅或价格依据不足，暂停标注支撑和压力。</p>';
    const [stamp, , high, low, cl] = ref.anchor;
    const showBoth = period === "day" && PriceLevels.reference(src, period, calendar(), true);
    const toggle = showBoth
      ? seg("lensPeriod", { current: "本日复核", next: "下一交易日参考" }, ref.next ? "next" : "current", "枢轴计算日期")
      : "";
    const actual = period === "day" ? day(ref.current[0]) + " 复核" : "当期观察 · 尚可能变化";
    return `<div class="levelProof">
      <div class="levelHeader"><b>经典枢轴 · ${ref.next ? "下一交易日参考" : actual}</b>${toggle}</div>
      <div class="kLevels">${levelInfo(src, period).map((x) =>
        `<div style="--accent:${x.color}"><span>${x.caption} ${x.title}参考</span>
          <strong>${x.value ? num(x.value, 2) : "—"}</strong><small>${outcome(ref, x, period)}</small></div>`,
      ).join("")}</div>
      <p>取 ${day(stamp)} ${period === "day" ? "" : "结束的上期"}高 ${num(high, 2)}、低 ${num(low, 2)}、收 ${num(cl, 2)}，P = ${num(ref.prices.pivot, 3)} 元。</p>
      ${period === "day" ? priceBand(src, ref) : ""}
      <div class="levelHeader"><small>按未舍入的价格判断，显示到分。仅作参照，不计分。</small>
        ${button("lensLevels", "计算依据" + (period === "day" ? "与触线记录 " : " ") + icon("right", 13), "", "link")}</div>
    </div>`;
  }
  function method(s, k) {
    const src = part(s, k);
    const ref = basis(src, k);
    if (!ref) return;
    const level = ref.prices;
    const price = (x) => (x > 0 ? num(x, 4) : "—");
    const [, , h, low, cl] = ref.anchor;
    const attribution = (ref.source || "").split("+").map(source).join(" / ");
    modal(
      "支撑与压力的计算依据",
      `<div class="lensDocs"><h3>${ref.next ? "下一交易日参考" : labels[k] + "当期复核"} · 经典枢轴点</h3>
      <p>基准期截至 ${day(level.anchor)}，来源为 ${esc(attribution || "未标注")}。图右端始终标记第一档。即使收盘已越过，也不改选另一条线。历史悬停只更新开高低收。</p>
      <p>P =（高 + 低 + 收）÷ 3<br>（${price(h)} + ${price(low)} + ${price(cl)}）÷ 3 = ${price(level.pivot)} 元。</p>
      <p>S1 = 2P − 高 = ${price(level.s1)}　　R1 = 2P − 低 = ${price(level.r1)}<br>
       S2 = P −（高 − 低）= ${price(level.s2)}<br>R2 = P +（高 − 低）= ${price(level.r2)}</p>
      <p>日线本日复核只用前一交易日数据。下一交易日参考使用本日已核对的高低收，尚无下一交易日结果。月线、年线按前一个完整月或年计算，最右一根可仍在形成。未复权价格可能受分红和除权影响。</p>
      ${k === "day" && !D.sample ? counts(src) : ""}
      <h3>方法出处与局限</h3>
      <p>枢轴点来自公开公式。20 日价格通道反映历史高低点。前收上下半个前日振幅是本项目的简单对照。以上均不代表真实委托量，也没有进入价值分、择时分或风控裁决。</p>
      <p><a href="https://www.fidelity.com/learning-center/trading-investing/technical-analysis/technical-indicator-guide/pivot-points-resistance-support" target="_blank" rel="noopener noreferrer">Fidelity · 枢轴公式 ↗</a>　
      <a href="https://www.tradingview.com/support/solutions/43000521824-pivot-points-standard/" target="_blank" rel="noopener noreferrer">TradingView · Classic ↗</a>　
      <a href="https://chartschool.stockcharts.com/table-of-contents/technical-indicators-and-overlays/technical-overlays/price-channels" target="_blank" rel="noopener noreferrer">StockCharts · 价格通道 ↗</a></p></div>`,
    );
  }
  function periodMode(v) {
    aheadFor = v === "next" ? S.id : "";
  }
  function source(id) {
    return (
      {
        sina_day: "新浪日线",
        tencent_day: "腾讯日线",
        tencent_month: "腾讯月线",
        tencent_year: "腾讯年线",
        derived_days: "日线汇总",
        derived_months: "月线汇总",
        baostock: "BaoStock 日线",
        sample: "虚构示范",
      }[id] || id
    );
  }
  function header(mode) {
    return `<div class="kToolbar"><h2>价格走势</h2>${seg("lensChart", choices, mode, "价格周期及走势")}</div>`;
  }
  function panel(s, mode, lines) {
    const head = header(mode) + (D.workbench && mode === "day" ? SwingChart.toggle(s.id) : "");
    if (!labels[mode])
      return (
        head +
        `<p class="kFoot">归一走势 · 首日为 100</p>${legend(lines)}${chart(D.center.market.days, lines, { height: 250 })}`
      );
    const price = part(s, mode),
      d = D.center.details[s.id],
      rec = D.center.research?.[s.id];
    const job = Stories.pending[s.id],
      err = Stories.errors[s.id];
    const notice = job
      ? `<p class="kBusy" id="contextProgress" role="status">${esc(job.progress)}</p>`
      : err
        ? tip(esc(err), "warn")
        : "";
    const conflict =
      d?.conflicts?.close_cny ||
      D.center.reports[s.id].gaps.some((x) => x.includes("收盘价与市场样本不符"));
    if (!price?.bars.length || conflict) {
      const text = conflict
        ? "收盘价存在分歧，暂停 K 线标注。"
        : job
          ? "正在并发核对开盘、最高、最低和收盘价。"
          : !D.session && !D.sample
            ? "此离线包未附该周期的完整开高低收。打开本机联网版搜索这只股票即可查询。"
            : "这次没有可用的开高低收数据，仍可查看相对走势。";
      return (
        head +
        notice +
        empty(
          conflict ? "价格待核" : job ? "正在取得 " + labels[mode] : "暂缺 " + labels[mode],
          text,
          button("lensChart", "看相对走势", "trend", "btn secondary"),
        )
      );
    }
    const n = price.bars.length,
      count = Math.min(n, ranges[mode]);
    const options =
      mode === "day" ? [30, 60, 120, 250] : mode === "month" ? [12, 36, 60, 180] : [10, 50];
    const sizes = [...new Set(options.map((x) => Math.min(x, n)))];
    const status = !price.current
      ? "末期价格待核 · 已停用标注"
      : mode === "day"
        ? price.swing ? "前复权 · 基准日收盘等于原价" : "未复权 · 元"
        : "末根截至 " + day(price.bars.at(-1)[0]) + " · 当期可能未结束";
    const last = price.attribution.at(-1)?.split("+").map(source).join(" / ");
    return (
      head +
      notice +
      `<div class="kLineMeta"><span>${D.sample ? "虚构行情" : status}</span>
      ${sizes.length > 1 ? seg("lensZoom", Object.fromEntries(sizes.map((x) => [x, x === n ? "全部" : x + (mode === "month" ? "月" : mode === "day" ? "日" : "年")])), count, "可见 K 线数量") : ""}</div>
      <div class="kRead" id="ohlcRead" aria-live="off"></div>
      <div id="ohlcChart" data-period="${mode}" tabindex="0" role="group" aria-label="${labels[mode]}图，左右方向键逐根查看"></div>
      ${price.swing ? SwingChart.proof(rec) : levelRow(price, mode)}
      <div class="kFoot">${button("lensSource", esc(last || "行情来源") + " ↗", "", "link")}<span>${num(count)} 根${labels[mode]} · ${price.swing ? "前复权" : "未复权"}${price.skipped.length ? " · 隔离 " + price.skipped.length + " 期" : ""}</span></div>
      ${!rec && !D.sample ? "<small>仅展示逐股核对中的真实日线。</small>" : ""}`
    );
  }
  function draw(node) {
    if (!node?.isConnected) return;
    const k = node.dataset.period,
      stock = U.byId.get(S.id),
      src = part(stock, k);
    if (!src?.bars.length) return;
    const total = src.bars.length,
      n = Math.min(total, ranges[k]),
      data = src.bars.slice(-n),
      offset = total - n;
    const averages = [5, 20].map((period) =>
      M.moving(
        src.bars.map((b) => b[4]),
        period,
      ).slice(-n),
    );
    const lv = src.swing ? SwingChart.levels(src.swing) : levelInfo(src, k).filter((x) => exists(x.value));
    const w = Math.floor(node.clientWidth),
      h = Math.floor(node.clientHeight);
    if (w < 100 || h < 80) return;
    const compact = w < 410;
    const priceWidth = Math.max(
      5,
      ...lv.map((x) => num(x.value, 2).length),
      ...data.map((b) => num(b[2], 2).length),
    );
    const gutter = (compact ? 22 : 35) + priceWidth * 7.3;
    const top = 14,
      bottom = h - 27 - (src.swing ? 45 : 0),
      right = w - gutter,
      left = 6,
      step = (right - left) / n;
    const min = Math.min(
      ...data.map((b) => b[3]),
      ...lv.map((x) => x.low ?? x.value),
      ...averages.flat().filter(exists),
    );
    const max = Math.max(
      ...data.map((b) => b[2]),
      ...lv.map((x) => x.high ?? x.value),
      ...averages.flat().filter(exists),
    );
    const pad = Math.max(0.012, (max - min) * 0.045);
    const low = min - pad,
      high = max + pad;
    const X = (i) => left + (i + 0.5) * step,
      Y = (v) => top + ((bottom - top) * (high - v)) / (high - low);
    const stamp = (v) =>
      k === "day"
        ? n > 120
          ? v.slice(2, 7)
          : v.slice(5)
        : k === "month"
          ? v.slice(0, 7)
          : v.slice(0, 4);
    const colors = ["#dd931a", "#6371c5"];
    const line = (x, y, x2, y2, c, extra = "") =>
      `<line x1="${x}" y1="${y}" x2="${x2}" y2="${y2}" stroke="${c}" ${extra}/>`;
    const box = (x, y, width, height, c, r = 0) =>
      `<rect x="${x}" y="${y}" width="${width}" height="${height}" rx="${r}" fill="${c}"/>`;
    const text = (x, y, t, color = "#65788e", anchor = "middle") =>
      `<text x="${x}" y="${y}" fill="${color}" text-anchor="${anchor}" font-size="11">${esc(t)}</text>`;
    const yTags = lv.map((l) => Y(l.value));
    if (yTags.length === 2 && yTags[0] - yTags[1] < 21) {
      const mid = (yTags[0] + yTags[1]) / 2;
      yTags[0] = mid + 10.5;
      yTags[1] = mid - 10.5;
    }
    const grid = Array.from({ length: 6 }, (_, i) => {
      const val = high - ((high - low) * i) / 5,
        y = Y(val);
      return (
        line(left, y, right, y, "#e8eef3") +
        (yTags.some((p) => Math.abs(y - p) < 17)
          ? ""
          : text(w - 4, y + 4, num(val, 2), "#61768b", "end"))
      );
    }).join("");
    const nt = Math.min(n, w < 365 ? 3 : w < 550 ? 4 : 6);
    const dates = Array.from({ length: nt }, (_, j) => {
      const i = Math.round((j * (n - 1)) / Math.max(nt - 1, 1));
      return text(
        j === 0 ? left : j === nt - 1 ? right : X(i),
        h - 6,
        stamp(data[i][0]),
        "#718398",
        j === 0 ? "start" : j === nt - 1 ? "end" : "middle",
      );
    }).join("");
    const candles = data
      .map((b, i) => {
        const c = b[4] > b[1] ? "#d54850" : b[4] < b[1] ? "#07866e" : "#566d80";
        const x = X(i),
          bw = Math.max(0.75, Math.min(22, step * 0.64)),
          a = Y(b[1]),
          z = Y(b[4]);
        return `<g data-bar="${i}">${line(x, Y(b[2]), x, Y(b[3]), c)}${box(x - bw / 2, Math.min(a, z), bw, Math.max(1.2, Math.abs(a - z)), c)}</g>`;
      })
      .join("");
    const mas = averages
      .map((vs, j) => {
        const path = vs
          .map((v, i) => (exists(v) ? (exists(vs[i - 1]) ? "L" : "M") + X(i) + " " + Y(v) : ""))
          .join(" ");
        return path.trim()
          ? `<path d="${path}" fill="none" stroke="${colors[j]}" stroke-width="1.4" stroke-linejoin="round"/>`
          : "";
      })
      .join("");
    const levels = lv
      .map((x, i) => {
        const y = Y(x.value),
          ty = yTags[i];
        return (
          line(Math.max(left, right - Math.max(step, 0.16 * (right - left))), y, right, y, x.color, 'stroke-width="1.15" stroke-dasharray="4 4"') +
          line(right, y, right + 5, ty, x.color) +
          box(right + 4, ty - 9, w - right - 4, 18, x.color, 3) +
          text(
            (right + w + 4) / 2,
            ty + 4,
            x.caption + " " + num(x.value, 2),
            "white",
          )
        );
      })
      .join("");
    node.innerHTML = `<svg role="img" aria-label="${esc(stock.name || stock.id)} ${labels[k]}，${n} 根，红涨绿跌" viewBox="0 0 ${w} ${h}" width="100%" height="100%">${grid}${dates}${src.swing ? SwingChart.overlay(src, data, lv, X, Y, step, bottom, left, right) : ""}${candles}${mas}${levels}
      <g id="kCursor" visibility="hidden">${line(0, top, 0, bottom, "#7d91a7", 'stroke-dasharray="3 3"')}<circle r="3.5" fill="#234664" stroke="white"/></g></svg>`;
    const mark = $("#kCursor", node);
    let pos = n - 1;
    function show(i, on = true) {
      pos = Math.min(n - 1, Math.max(0, i));
      const b = data[pos];
      if (src.swing) SwingChart.read(src, b);
      const cls = b[4] > b[1] ? "up" : b[4] < b[1] ? "down" : "";
      const m = (v, j) =>
        exists(v[pos])
          ? `<span style="color:${colors[j]}">MA${j ? 20 : 5} <b>${num(v[pos], 2)}</b></span>`
          : "";
      const previous = src.bars[offset + pos - 1]?.[4];
      const change = previous ? signed((b[4] / previous - 1) * 100) : "";
      $("#ohlcRead").innerHTML =
        `<div><strong>${day(b[0])}</strong>${["开", "高", "低", "收"].map((label, j) => `<span>${label} <b class="${cls}">${num(b[j + 1], 2)}</b></span>`).join("")}</div>
       <div>${averages.map(m).join("")}${change ? `<span>较前收 ${change}</span>` : ""}</div>`;
      mark.setAttribute("visibility", on ? "visible" : "hidden");
      mark.setAttribute("transform", "translate(" + X(pos) + " 0)");
      $("circle", mark).setAttribute("cy", Y(b[4]));
    }
    show(n - 1, false);
    const follow = (e) =>
      show(Math.floor((e.clientX - node.getBoundingClientRect().left - left) / step));
    node.onpointermove = follow;
    node.onpointerdown = follow;
    node.onpointerleave = (e) => {
      if (e.pointerType !== "touch") show(n - 1, false);
    };
    node.onkeydown = (e) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
      e.preventDefault();
      show(e.key === "Home" ? 0 : e.key === "End" ? n - 1 : pos + (e.key === "ArrowLeft" ? -1 : 1));
    };
    node.onblur = () => show(n - 1, false);
  }
  function mount() {
    observer?.disconnect();
    const node = $("#ohlcChart");
    if (!node) return;
    draw(node);
    if (window.ResizeObserver) {
      observer = new ResizeObserver(() => draw(node));
      observer.observe(node);
    }
  }
  function zoom(k, v) {
    if (labels[k] && Number(v) > 0) ranges[k] = Number(v);
  }
  return { panel, mount, zoom, part, method, source, periodMode };
})();
