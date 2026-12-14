/* A-share convention: red above the open, green below. No backfilling OHLC from returns. */
const Candles = (() => {
  const labels = { day: "日 K", month: "月 K", year: "年 K" };
  const choices = { ...labels, trend: "均线", relative: "对比" };
  const ranges = { day: 60, month: 36, year: 50 };
  let observer = null;
  function part(s, id = "day") {
    if (D.sample) return D.focus.examples?.[s.id]?.[id];
    const rec = D.center.research?.[s.id];
    if (rec) return rec.candles[id];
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
  function levelInfo(prices) {
    const levels = prices.levels;
    if (!levels || !prices.current) return [];
    const close = prices.bars.at(-1)[4];
    return [
      ["s", "支撑", "#087b74"],
      ["r", "压力", "#b16119"],
    ].map(([kind, title, color]) => {
      const choices = [1, 2].filter((n) => levels[kind + n] > 0);
      const index = choices.find((n) =>
        kind === "s" ? levels[kind + n] < close : levels[kind + n] > close,
      );
      const value = index ? levels[kind + index] : null;
      return {
        title,
        color,
        value,
        caption: index ? kind.toUpperCase() + index : "",
        delta: value ? (value / close - 1) * 100 : null,
      };
    });
  }
  function levelRow(src) {
    const items = levelInfo(src);
    if (!items.length) return `<p class="kFoot">可核对的相邻周期不足，暂停标注支撑和压力。</p>`;
    return `<div class="kLevels">${items
      .map(
        (x) => `<div style="--accent:${x.color}"><span>${x.title} ${x.caption}</span>
      <strong>${x.value ? num(x.value, 2) : "—"}</strong><small>${x.value ? pct(x.delta, 2, true) : "无有效位"}</small></div>`,
      )
      .join("")}
      ${button("lensLevels", "怎么算 " + icon("right", 13), "", "link")}</div>`;
  }
  function method(s, k) {
    const level = part(s, k)?.levels;
    const price = (x) => (x > 0 ? num(x, 3) : "—");
    modal(
      "支撑与压力怎么看",
      `<div class="lensDocs"><h3>前一期的经典枢轴点</h3>
      <p>按当前${labels[k]}周期，用右侧最后一根 K 线之前的已结束周期计算。切换日、月、年时会更换参考期。图上画的是最新一期的参考线，历史悬停不会倒推当时的信号。</p>
      ${
        level
          ? `<p>基准期截至 ${day(level.anchor)}　·　枢轴 P 为 ${price(level.pivot)} 元。</p>
      <p>支撑 S1　${price(level.s1)}　　S2　${price(level.s2)}<br>压力 R1　${price(level.r1)}　　R2　${price(level.r2)}</p>`
          : ""
      }
      <p>P =（最高价 + 最低价 + 收盘价）÷ 3<br>S1 = 2P − 最高价　　R1 = 2P − 最低价<br>S2 = P − 振幅价差　　R2 = P + 振幅价差<br>振幅价差 = 最高价 − 最低价</p>
      <p>支撑选当前收盘下方第一档有效正价，压力选上方第一档。跨过第一档后再检查第二档，均已越过时留空。百分比是相对收盘的距离。价格按未复权口径显示，分红、除权或拆股可能造成跳空。</p>
      <p>这些是技术观察位，不构成预测、止损指令或买卖信号。未进入价值分和择时分。</p>
      <a href="https://www.fidelity.com/learning-center/trading-investing/technical-analysis/technical-indicator-guide/pivot-points-resistance-support" target="_blank" rel="noopener noreferrer">经典枢轴公式 · Fidelity ↗</a></div>`,
    );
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
    const head = header(mode);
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
        ? "未复权 · 元"
        : "末根截至 " + day(price.bars.at(-1)[0]) + " · 当期可能未结束";
    const last = price.attribution.at(-1)?.split("+").map(source).join(" / ");
    return (
      head +
      notice +
      `<div class="kLineMeta"><span>${D.sample ? "虚构行情" : status}</span>
      ${sizes.length > 1 ? seg("lensZoom", Object.fromEntries(sizes.map((x) => [x, x === n ? "全部" : x + (mode === "month" ? "月" : mode === "day" ? "日" : "年")])), count, "可见 K 线数量") : ""}</div>
      <div class="kRead" id="ohlcRead" aria-live="off"></div>
      <div id="ohlcChart" data-period="${mode}" tabindex="0" role="group" aria-label="${labels[mode]}图，左右方向键逐根查看"></div>
      ${levelRow(price)}
      <div class="kFoot">${button("lensSource", esc(last || "行情来源") + " ↗", "", "link")}<span>${num(count)} 根${labels[mode]} · 未复权${price.skipped.length ? " · 隔离 " + price.skipped.length + " 期" : ""}</span></div>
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
    const lv = levelInfo(src).filter((x) => exists(x.value));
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
      bottom = h - 27,
      right = w - gutter,
      left = 6,
      step = (right - left) / n;
    const min = Math.min(
      ...data.map((b) => b[3]),
      ...lv.map((x) => x.value),
      ...averages.flat().filter(exists),
    );
    const max = Math.max(
      ...data.map((b) => b[2]),
      ...lv.map((x) => x.value),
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
          line(left, y, right, y, x.color, 'stroke-width="1.15" stroke-dasharray="4 4"') +
          line(right, y, right + 5, ty, x.color) +
          box(right + 4, ty - 9, w - right - 4, 18, x.color, 3) +
          text(
            (right + w + 4) / 2,
            ty + 4,
            (compact ? x.title.slice(0, 1) : x.title) + " " + num(x.value, 2),
            "white",
          )
        );
      })
      .join("");
    node.innerHTML = `<svg role="img" aria-label="${esc(stock.name || stock.id)} ${labels[k]}，${n} 根，红涨绿跌" viewBox="0 0 ${w} ${h}" width="100%" height="100%">${grid}${dates}${candles}${mas}${levels}
      <g id="kCursor" visibility="hidden">${line(0, top, 0, bottom, "#7d91a7", 'stroke-dasharray="3 3"')}<circle r="3.5" fill="#234664" stroke="white"/></g></svg>`;
    const mark = $("#kCursor", node);
    let pos = n - 1;
    function show(i, on = true) {
      pos = Math.min(n - 1, Math.max(0, i));
      const b = data[pos];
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
  return { panel, mount, zoom, part, method, source };
})();
