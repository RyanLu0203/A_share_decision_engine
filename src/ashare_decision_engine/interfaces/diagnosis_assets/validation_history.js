const matchesSpec = (r, n = state.slots) => r.cost === state.cost && r.slots === n;
const historical = (rule, n) => D.summary.find((x) => matchesSpec(x, n) && x.rule === rule);
const historicMonths = (rule, n) => D.monthly.filter((x) => matchesSpec(x, n) && x.rule === rule);
function matrix(rows, ref) {
  let header =
    "<span>年 / 月</span>" + Array.from({ length: 12 }, (_, i) => "<span>" + (i + 1) + "</span>").join("");
  const dates = new Map(rows.map((r, i) => [r.month, r.net - ref[i].net]));
  for (let y = Number(D.start.slice(0, 4)); y <= Number(D.end.slice(0, 4)); y++) {
    header += "<b>" + y + "</b>";
    for (let n = 1; n <= 12; n++) {
      const k = y + "-" + String(n).padStart(2, "0"),
        v = dates.get(k),
        fill = v > 0 ? "184,57,66" : "0,127,115";
      header +=
        v === undefined
          ? "<span></span>"
          : `<button class="${state.period === k ? "on" : ""}" data-month="${k}" title="${k}　${pp(v)} 个百分点" style="background:rgba(${fill},${Math.min(0.38, 0.045 + Math.abs(v) * 2.7)})">${pp(v, 1)}</button>`;
    }
  }
  return '<div class="scroll"><div class="tiles">' + header + "</div></div>";
}
function development() {
  const base = historical(state.base),
    test = historical(target());
  const group = D.summary.filter((r) => matchesSpec(r) && r.rule.split("_")[0] === state.base);
  const pair = D.pairs.find((x) => matchesSpec(x) && x.rule === target());
  const choice = D.windows.filter((x) => matchesSpec(x) && x.rule === target());
  const draws = D.bootstrap.filter((x) => matchesSpec(x) && x.rule === target());
  const data = historicMonths(target()),
    ref = historicMonths(state.base);
  const chosen = group.map((x) => historicMonths(x.rule).find((m) => m.month === state.period));
  const periods = monthsOf(data.map((x) => x.month));
  return `<div class="notice"><b>历史开发样本</b>　${D.start} 至 ${D.end}　·　${data.length} 个月　·　${num(D.sessions, 0)} 个交易日。使用当期 Top 800 研究池，未纳入新闻或独立预留期。</div>
 <div class="cards">${card(label(state.base) + " · 年化", pct(base.annualized_return), "最大回撤 " + pct(base.max_drawdown), "accent")}
 ${card(label(target()) + " · 年化", pct(test.annualized_return), "最大回撤 " + pct(test.max_drawdown))}
 ${card("年化差 · 百分点", ink(pair.annual_delta, pp), "回撤改善 " + pp(pair.dd_relief) + " 个百分点")}
 ${card("两项均改善的月份", pair.both_months + " / " + pair.months, "净收益较高 " + pair.win_months + " 个月")}</div>
 <div class="split">${panel("开发期月末走势", plot("dev") + foot("按实际模拟账户的月末净值绘图。回撤曲线展示月末相对历史日收盘峰值的距离，表格中的最大回撤按每个交易日计算。"))}
 ${panel("降低仓位能解释多少", '<div class="list">' + row("基准平均投入", pct(1 - base.average_cash_weight)) + row("观察组平均投入", pct(1 - test.average_cash_weight)) + row("相近投入下的年化差", pp(pair.matched_annual_delta) + " 个百分点") + row("相近投入下的回撤改善", pp(pair.matched_dd_relief) + " 个百分点") + '</div><div class="inset"><b>扣除平均仓位差异</b><p>用全期平均投入比例缩放基准日收益，现金收益设为零。仅用于事后解释，不能作为一条可交易策略。</p></div>')}
 </div>
 ${panel(
   "择时各环节",
   table(
     [
       "方案",
       "年化收益",
       "最大回撤",
       "平均投入",
       "后 59 月年化",
       "后 59 月回撤",
       "成交 / 受阻",
       "费用与滑点",
     ],
     group.map((x) => [
       label(x.rule),
       ink(x.annualized_return),
       pct(x.max_drawdown),
       pct(1 - x.average_cash_weight),
       ink(x.second_annualized_return),
       pct(x.second_max_drawdown),
       x.fills + " / " + x.blocked,
       money(x.total_fees + x.total_slip),
     ]),
     (i) => group[i].rule === target(),
   ) +
     foot(
       "分段点为 2019 年 5 月。后段延续持仓，重新计算峰值。双倍成本将佣金和滑点翻倍，卖出税保持原口径。",
     ),
 )}
 ${panel("逐月净收益差 · 百分点", matrix(data, ref) + foot("红色表示优于基准，绿色表示落后。点击月份查看当月各方案净收益和回撤。"), pill(labels[state.series] + " 对 " + state.base, "tag"))}
 <div id="detailsMonth">${panel(
   state.period + " 月度明细",
   table(
     ["方案", "期初权益", "期末权益", "净收益", "月内回撤", "历来最大回撤", "平均投入", "费用与滑点"],
     chosen.map((r) => [
       label(r.rule),
       money(r.initial),
       money(r.nav),
       ink(r.net),
       pct(r.drawdown),
       pct(r.inception_dd),
       pct(r.exposure),
       money(r.fees + r.slip),
     ]),
     (i) => chosen[i].rule === target(),
   ),
   dropdown("period", periods, "选择月份"),
 )}</div>
 ${panel(
   "换个起点，结论是否一致",
   table(
     ["滚动区间", "窗口总数", "年化更高", "回撤更小", "两项均改善", "年化差中位数", "回撤改善中位数"],
     choice.map((x) => [
       x.length / 12 + " 年",
       x.count,
       x.higher,
       x.shallower,
       x.both,
       pp(x.medianAnnual),
       pp(x.medianRelief),
     ]),
   ) + foot("每月向前移动一次，保留期初持仓。差值单位为百分点。相邻窗口高度重叠，不能按独立试验计数。"),
 )}
 ${panel(
   "同一批月份分块重抽",
   table(
     ["每块长度", "重抽次数", "年化差 95% 区间", "回撤改善 95% 区间", "两项同优占比"],
     draws.map((x) => [
       x.block + " 个月",
       num(x.draws, 0),
       pp(x.annualLow) + " 至 " + pp(x.annualHigh),
       pp(x.ddLow) + " 至 " + pp(x.ddHigh),
       pct(x.both / x.draws),
     ]),
   ) +
     '<div class="inset"><b>月净收益平均差 ' +
     pp(pair.mean_difference) +
     " 个百分点</b><p>Newey–West 95% 区间为 " +
     pp(pair.ci95_low) +
     " 至 " +
     pp(pair.ci95_high) +
     " 个百分点。全部 " +
     D.pairs.length +
     " 项月收益差比较经过 Holm 校正，本项校正后 p 值为 " +
     num(pair.holm_p, 3) +
     "。</p></div>" +
     foot(
       "配对抽取相同的连续月份，按循环分块法重排已发生的净值路径，保留各块内的交易日顺序与回撤。区间单位为百分点。重抽占比不代表未来获胜概率，也不代替独立样本。",
     ),
 )}
 `;
}
