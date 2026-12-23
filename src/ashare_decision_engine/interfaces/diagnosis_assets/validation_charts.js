function plot(mode) {
  return `<div class="line"><div class="legend"><span><i></i>${label(state.base)}</span><span><i></i>${label(target())}</span></div>${seg("line", { nav: "净值", dd: "回撤" })}</div>
 <div class="plot" data-mode="${mode}" tabindex="0" aria-label="${mode.startsWith("dev") ? "历史月末" : "前瞻收盘"}对照曲线，可用左右方向键查看数值"></div>`;
}
function chartSeries(rule, mode) {
  const arr = mode.startsWith("dev")
    ? historicMonths(rule, mode === "dev5" ? 5 : state.slots)
    : R.daily.filter((x) => x.cost === state.cost && x.rule === rule);
  if (!arr.length) return [];
  let peak = 100000;
  return [
    { time: mode.startsWith("dev") ? D.start : R.start, val: state.line === "nav" ? 1 : 0 },
    ...arr.map((row) => {
      peak = Math.max(peak, row.nav);
      return {
        time: mode.startsWith("dev") ? row.month : row.day,
        val:
          state.line === "nav"
            ? row.nav / 100000
            : mode.startsWith("dev")
              ? row.below_peak
              : row.nav / peak - 1,
      };
    }),
  ];
}
function draw(el) {
  const a = chartSeries(state.base, el.dataset.mode),
    b = chartSeries(target(), el.dataset.mode);
  if (!a.length || a.length !== b.length) {
    el.textContent = "尚无已结算的同期数据";
    return;
  }
  const w = Math.max(el.clientWidth, 200),
    h = el.clientHeight,
    L = 52,
    T = 13,
    W = w - L - 11,
    H = h - T - 29,
    n = a.length - 1;
  const vals = a.concat(b).map((p) => p.val),
    nav = state.line === "nav";
  const high = Math.max(...vals),
    low = Math.min(...vals);
  const padding = Math.max((high - low) * 0.09, 0.0008);
  const lo = low - padding,
    hi = nav ? high + padding : 0;
  const X = (i) => L + (W * i) / n,
    Y = (v) => T + (H * (hi - v)) / (hi - lo);
  const fmt = (v) => (nav ? num(v, hi - lo < 0.05 ? 4 : 2) : pct(v, hi - lo < 0.05 ? 2 : 1));
  const line = (pts, c) =>
    `<path d="${pts.map((p, i) => (i ? "L" : "M") + X(i).toFixed(2) + " " + Y(p.val).toFixed(2)).join(" ")}" fill="none" stroke="${c}" stroke-width="2.2" stroke-linejoin="round"/><circle cx="${X(n)}" cy="${Y(pts[n].val)}" r="3.4" fill="${c}"/>`;
  const count = Math.min(n, Math.max(1, Math.floor(W / 105)));
  let guides = "";
  for (let i = 0; i <= 4; i++) {
    const y = T + (H * i) / 4;
    guides += `<path d="M${L} ${y}H${w - 7}" stroke="#dfe8ec" stroke-dasharray="4 4"/><text x="${L - 7}" y="${y + 4}" text-anchor="end">${fmt(hi - ((hi - lo) * i) / 4)}</text>`;
  }
  for (let i = 0; i <= count; i++) {
    const k = Math.round((n * i) / count);
    guides += `<text x="${X(k)}" y="${h - 4}" text-anchor="${i === 0 ? "start" : i === count ? "end" : "middle"}">${esc(a[k].time)}</text>`;
  }
  el.innerHTML = `<svg viewBox="0 0 ${w} ${h}" aria-hidden="true" font-size="11" fill="#52667b">${guides}${line(a, "#345985")}${line(b, "#00786f")}</svg><div hidden class="cursor"></div><div class="tip" role="status" hidden></div>`;
  const tip = el.querySelector(".tip"),
    cursor = el.querySelector(".cursor");
  let selected = n;
  function inspect(i) {
    selected = Math.max(0, Math.min(n, i));
    const x = X(selected);
    cursor.hidden = tip.hidden = false;
    cursor.style.left = x + "px";
    tip.innerHTML = `<b>${esc(a[selected].time)}</b><br>${label(state.base)}　${fmt(a[selected].val)}<br>${label(target())}　${fmt(b[selected].val)}`;
    tip.style.left =
      Math.max(0, Math.min(w - tip.offsetWidth, x > w * 0.52 ? x - tip.offsetWidth - 9 : x + 9)) + "px";
  }
  el.onpointermove = (e) =>
    inspect(Math.round((n * (e.clientX - el.getBoundingClientRect().left - L)) / W));
  el.onpointerleave = el.onblur = () => {
    cursor.hidden = tip.hidden = true;
  };
  el.onfocus = () => inspect(n);
  el.onkeydown = (e) => {
    if (["ArrowLeft", "ArrowRight"].includes(e.key)) {
      e.preventDefault();
      inspect(selected + (e.key === "ArrowLeft" ? -1 : 1));
    }
  };
}
