/* SVGs are drawn locally. Missing observations start a new path. */
const COLORS = ["#078579", "#4678cc", "#dc9131", "#8a66be"];
let charts = [];
function pathLine(vs, x, y) {
  let move = true;
  return vs
    .map((v, i) => {
      if (!exists(v)) {
        move = true;
        return "";
      }
      const cmd = move ? "M" : "L";
      move = false;
      return cmd + x(i).toFixed(2) + " " + y(v).toFixed(2);
    })
    .join(" ");
}
function spark(vs, shade = false) {
  const ys = vs.filter(exists);
  if (ys.length < 2) return '<span class="muted">—</span>';
  const low = Math.min(...ys),
    high = Math.max(...ys),
    first = ys[0],
    last = ys.at(-1);
  const color = shade ? "#00857b" : last > first ? "#cf4951" : last < first ? "#078770" : "#8b96a9";
  const d = pathLine(
    vs,
    (i) => (i * 86) / Math.max(1, vs.length - 1),
    (v) => 23 - (19 * (v - low)) / (high - low || 1)
  );
  return `<svg viewBox="-1 0 88 27" class="spark" role="img" aria-label="区间收盘走势"><path d="${d}" fill="none" stroke="${color}" stroke-width="1.65" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
}
function chart(dates, series, opts = {}) {
  const active = series.filter((row) => row.values.some(exists));
  if (!active.length) return empty("无可用序列", "当前档案未包含这段行情，缺失值不作推测。");
  const id = charts.push({ dates, rows: active, opts }) - 1;
  return `<div class="graph" tabindex="0" role="img" aria-label="${esc(active.map((r) => r.name).join("，"))}，左右方向键查看数值" data-chart="${id}" style="height:${opts.height || 235}px"></div>`;
}
function legend(rows) {
  return `<div class="legend">${rows.map((s, i) => `<span><i style="background:${s.color || COLORS[i]}"></i>${esc(s.name)}</span>`).join("")}</div>`;
}
function drawGraph(el) {
  const id = Number(el.dataset.chart),
    spec = charts[id];
  if (!spec || !el.isConnected) return;
  const { dates, rows, opts } = spec;
  const w = Math.max(240, el.clientWidth),
    h = el.clientHeight,
    L = opts.left || 45,
    R = w - 16,
    T = 15,
    B = h - 29;
  const n = dates.length,
    vals = rows.flatMap((s) => s.values).filter(exists);
  const bottom = Math.min(...vals),
    top = Math.max(...vals);
  const rough = (top - bottom || Math.abs(bottom) * 0.04 || 1) / 4,
    exp = 10 ** Math.floor(Math.log10(rough));
  const step = ([1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 6, 7.5, 8, 10].find((v) => v >= rough / exp) || 10) * exp;
  const lo = opts.lo ?? Math.floor(bottom / step) * step - (top === bottom ? step : 0);
  const hi = opts.hi ?? Math.ceil(top / step) * step + (top === bottom ? step : 0);
  const ticks = opts.ticks || Math.max(2, Math.round((hi - lo) / step));
  const x = (i) => L + ((R - L) * i) / Math.max(n - 1, 1),
    y = (v) => B - ((v - lo) * (B - T)) / (hi - lo || 1);
  const tx = (x, y, t, anchor) =>
    `<text x="${x}" y="${y}" text-anchor="${anchor}" fill="#7d8b9d" font-size="11">${esc(t)}</text>`;
  let out = `<defs><linearGradient id="area${id}" x1="0" x2="0" y1="0" y2="1"><stop offset="0%" stop-color="${rows[0].color || COLORS[0]}" stop-opacity=".22"/><stop offset="100%" stop-color="${rows[0].color || COLORS[0]}" stop-opacity=".015"/></linearGradient></defs>`;
  for (let j = 0; j <= ticks; j++) {
    const v = lo + ((hi - lo) * j) / ticks;
    const value = Math.abs(v) < 1e-7 ? 0 : v;
    out += `<line x1="${L}" y1="${y(v)}" x2="${R}" y2="${y(v)}" stroke="#dce4ed" stroke-dasharray="${j === 0 ? "" : "3 4"}"/>`;
    out += tx(L - 9, y(v) + 4, (opts.axis || ((v) => num(v, 1)))(value), "end");
  }
  const steps = Math.min(n - 1, w < 410 ? 3 : w < 750 ? 5 : 7);
  for (let j = 0; j <= steps; j++) {
    const i = Math.round(((n - 1) * j) / (steps || 1));
    out += tx(
      x(i),
      h - 5,
      opts.long ? dates[i].slice(0, 7).replace("-", ".") : shortDay(dates[i]),
      j === 0 ? "start" : j === steps ? "end" : "middle"
    );
  }
  if (exists(opts.ref) && opts.ref > lo && opts.ref < hi) {
    out += `<path d="M${L} ${y(opts.ref)} H${R}" stroke="#a0acbb" stroke-dasharray="4 5" fill="none"/>`;
  }
  rows.forEach((s, k) => {
    const d = pathLine(s.values, x, y),
      color = s.color || COLORS[k];
    if (k === 0 && opts.area) {
      const first = s.values.findIndex(exists),
        last = s.values.findLastIndex(exists);
      if (s.values.slice(first, last + 1).every(exists))
        out += `<path d="${d} L${x(last)} ${B} H${x(first)} Z" fill="url(#area${id})"/>`;
    }
    out += `<path d="${d}" fill="none" stroke="${color}" stroke-width="${s.weight || 2.35}" stroke-linecap="round" stroke-linejoin="round"/>`;
    if (n < 50 && exists(s.values.at(-1)))
      out += `<circle cx="${x(n - 1)}" cy="${y(s.values.at(-1))}" r="4.25" stroke="white" stroke-width="2" fill="${color}"/>`;
  });
  el.innerHTML = `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">${out}<g class="marker"></g></svg>`;
  let cur = n - 1;
  function hover(i) {
    cur = Math.max(0, Math.min(n - 1, i));
    const pos = x(cur),
      bounds = el.getBoundingClientRect();
    const dots = rows
      .map((s, k) =>
        exists(s.values[cur])
          ? `<circle cx="${pos}" cy="${y(s.values[cur])}" r="4" stroke="white" stroke-width="1.5" fill="${s.color || COLORS[k]}"/>`
          : ""
      )
      .join("");
    $(".marker", el).innerHTML =
      `<path d="M${pos} ${T} V${B}" stroke="#96a7ba" stroke-dasharray="3 3"/>${dots}`;
    const tip = $("#tip");
    tip.innerHTML =
      `<b>${esc(dates[cur])}</b>` +
      rows
        .map(
          (s, k) =>
            `<div><i style="background:${s.color || COLORS[k]}"></i>${esc(s.name)}<strong>${esc((opts.format || ((v) => num(v, 2)))(s.values[cur]))}</strong></div>`
        )
        .join("");
    tip.hidden = false;
    tip.style.left =
      Math.max(
        8,
        Math.min(
          innerWidth - tip.offsetWidth - 8,
          bounds.left + pos + (pos > w * 0.57 ? -tip.offsetWidth - 14 : 14)
        )
      ) + "px";
    tip.style.top = Math.max(6, Math.min(innerHeight - tip.offsetHeight - 8, bounds.top + 14)) + "px";
  }
  el.onpointermove = (e) =>
    hover(Math.round(((e.clientX - el.getBoundingClientRect().left - L) / (R - L)) * (n - 1)));
  el.onpointerdown = el.onpointermove;
  el.onpointerleave = el.onblur = () => {
    $("#tip").hidden = true;
    $(".marker", el).innerHTML = "";
  };
  el.onkeydown = (e) => {
    if (["ArrowRight", "ArrowLeft"].includes(e.key)) {
      e.preventDefault();
      hover(cur + (e.key === "ArrowRight" ? 1 : -1));
    } else if (e.key === "Escape") el.onblur();
  };
}
function drawCharts() {
  $$("[data-chart]").forEach(drawGraph);
}
let resizeTimer;
addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(drawCharts, 80);
});
addEventListener(
  "scroll",
  () => {
    $("#tip").hidden = true;
  },
  { passive: true }
);
