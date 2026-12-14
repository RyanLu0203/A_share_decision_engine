"""Self-contained, printable Chinese report for the offline monthly study."""

# Chinese punctuation is intentional in the report copy.
# ruff: noqa: RUF001
from __future__ import annotations

import math
from html import escape
from typing import Any

type Row = dict[str, Any]
type Runs = dict[tuple[str, int, str, int], Row]

_MODELS = {
    "A": "账面市值比",
    "B": "三项估值",
    "C": "三项质检",
    "D": "再验盈利",
    "E": "估值与质量等权",
}
_INK = {
    "A": "#996115",
    "B": "#255fbd",
    "C": "#007764",
    "D": "#922874",
    "E": "#cf4826",
    "H00906": "#5c6573",
}
_DASH = {"A": "8 3", "D": "3 5", "H00906": "2 3"}
_CAPITAL = 100_000
_STYLE = """
*{box-sizing:border-box}body{margin:0;background:#eff3f6;color:#173348;font:15px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1100px;margin:28px auto}section{background:white;margin:18px;padding:32px 42px;border-top:4px solid #153852;box-shadow:0 2px 12px #3557790a}
header{display:flex;justify-content:space-between;gap:1em;font-size:12px;font-weight:650;color:#42627a;letter-spacing:1px}
h1,h2,h3,p,figure{margin:0}h1,h2{line-height:1.25;letter-spacing:-.02em;margin:18px 0 8px}h1{font-size:32px}h2{font-size:26px}h3{font-size:17px;margin-top:23px}
p{margin:7px 0}small,.note{color:#536779;font-size:13px}strong{color:#006c5e}.summary{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:16px 0}
.summary div{background:#f0f7f5;border-left:3px solid #007764;padding:10px 18px}.summary b{display:block;line-height:1.45;font-size:23px;color:#006c5e}
.chart{display:block;width:100%;height:auto;min-width:525px}.legend{display:flex;gap:8px 17px;flex-wrap:wrap;font-size:13px;margin:12px 0}.legend span{white-space:nowrap}
.legend svg{vertical-align:middle;margin-right:4px}.scroll{overflow-x:auto}figure{margin:12px 0 5px;break-inside:avoid}
figcaption{font-size:14px;font-weight:650;display:flex;justify-content:space-between;align-items:center;gap:8px}
table{width:100%;border-collapse:collapse;text-align:right;white-space:nowrap;font-size:14px;margin:9px 0 4px;line-height:1.4}
td,th{padding:8px 9px;border-bottom:1px solid #e2e9ee}thead{background:#eaf0f4;color:#375169;font-size:13px}tbody th,thead th:first-child{text-align:left}tbody th{font-weight:550}
.c{background:#edf8f5}.break{border-top:2px solid #b0c1cd}dl{margin:9px 0}dt{font-weight:650;margin-top:11px}dd{margin:2px 0;color:#40596b}
nav{display:flex;gap:14px;flex-wrap:wrap;border-top:1px solid #bdccd6;margin-top:20px;padding-top:11px}a{color:#155993;text-underline-offset:3px}
@media(max-width:680px){main{margin:0}section{padding:17px 13px;margin:0 0 12px}h1{font-size:25px}h2{font-size:22px}.summary{grid-template-columns:1fr}.summary b{font-size:21px}figcaption{align-items:flex-start;flex-direction:column;gap:1px}header{font-size:11px}td,th{padding:7px 6px}}
@page{size:A4 portrait;margin:13mm 12mm}
@media print{body{font-size:10pt;background:white;print-color-adjust:exact;-webkit-print-color-adjust:exact}main,section{margin:0;padding:0;box-shadow:none}section{padding-top:9px;break-before:page}section:first-child{break-before:auto}h1{font-size:22pt}h2{font-size:17pt}h3{font-size:12pt;margin-top:14px}header,.note,small,.legend{font-size:9pt}
table,thead{font-size:9pt}td,th{padding:5px 4px}.scroll{overflow:visible}.chart{min-width:0}.summary{margin:10px 0}.summary div{padding:6px 12px}.summary b{font-size:14pt}tr,dl,table{break-inside:avoid}a{text-decoration:none}nav{font-size:9pt;gap:10px}}
"""


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v:.2%}"


def _pp(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:+.2f}"


def _line(key: str, points: str) -> str:
    return (
        f'<polyline points="{points}" fill="none" stroke="{_INK[key]}" '
        f'stroke-width="{2.6 if key == "C" else 1.9}" stroke-linejoin="round" '
        f'stroke-dasharray="{_DASH.get(key, "none")}"/>'
    )


def _legend() -> str:
    children = "".join(
        f'<span><svg width="24" height="10" aria-hidden="true">{_line(k, "0,5 24,5")}</svg>{k} {v}</span>'
        for k, v in {**_MODELS, "H00906": "中证 800 全收益"}.items()
    )
    return '<div class="legend">' + children + "</div>"


def _curves(daily: list[Row], benchmark: Row) -> dict[int, dict[str, list[float]]]:
    months = benchmark["months"]
    index = [1.0]
    for ret in benchmark["monthly_returns"]:
        index.append(index[-1] * (1 + ret))
    if len(index) != len(months) + 1 or not months:
        raise ValueError("invalid benchmark month range")
    monthly: dict[tuple[int, str, str], tuple[str, float]] = {}
    for row in daily:
        if row["mode"] == "primary" and int(row["cost"]) == 1:
            day = str(row["day"])
            key = (int(row["slots"]), row["model"], day[:7])
            if key not in monthly or day > monthly[key][0]:
                monthly[key] = day, float(row["nav"]) / _CAPITAL
    return {
        k: {m: [1.0] + [monthly[k, m, month][1] for month in months] for m in _MODELS}
        | {"H00906": index}
        for k in (5, 8)
    }


def _figure(k: int, months: list[str], curves: dict[str, list[float]], top: float) -> str:
    x0, width, bottom, height = 42, 736, 198, 188

    def x(i: int) -> float:
        return x0 + i * width / len(months)

    def y(level: float) -> float:
        return bottom - height * level / top

    grid = []
    step = 1 if top <= 7 else math.ceil(top / 6)
    for level in range(0, int(top) + 1, step):
        h = y(level)
        color = "#9fb0bb" if level == 1 else "#e0e8ed"
        grid.append(
            f'<line x1="{x0}" x2="778" y1="{h:.2f}" y2="{h:.2f}" stroke="{color}"/>'
            f'<text x="33" y="{h + 4:.2f}" text-anchor="end">{level}</text>'
        )
    for i in sorted({round(j * len(months) / 5) for j in range(6)}):
        label = escape(months[i - 1]) if i else "期初"
        anchor = "end" if i == len(months) else "middle"
        grid.append(f'<text x="{x(i):.1f}" y="219" text-anchor="{anchor}">{label}</text>')
    lines = "".join(
        _line(m, " ".join(f"{x(i):.2f},{y(value):.2f}" for i, value in enumerate(curves[m])))
        for m in ("H00906", "A", "E", "B", "C", "D")
    )
    stats = " · ".join(f"{m} {curves[m][-1]:.2f}" for m in curves)
    return f"""<figure><figcaption>{k} 只上限<small>期末净值　{stats}</small></figcaption>
    <div class="scroll"><svg class="chart" viewBox="0 0 800 228" role="img" aria-label="{k}只上限的五组月末净值与中证800全收益指数比较">
    <g font-size="13" fill="#445f74">{"".join(grid)}</g>{lines}</svg></div></figure>"""


def _table(head: str, rows: list[tuple[str, list[str]]]) -> str:
    columns = "".join(f"<th>{h}</th>" for h in head.split("|"))
    body = "".join(
        f'<tr class="{style}"><th scope="row">{values[0]}</th>'
        + "".join(f"<td>{v}</td>" for v in values[1:])
        + "</tr>"
        for style, values in rows
    )
    return f'<div class="scroll"><table><thead><tr>{columns}</tr></thead><tbody>{body}</tbody></table></div>'


def _performance(runs: Runs, benchmark: Row) -> str:
    rows = []
    for k in (5, 8):
        for m in _MODELS:
            r = runs["primary", k, m, 1]
            rows.append(
                (
                    "c" if m == "C" else "break" if m == "A" else "",
                    [
                        f"{k} 只　{m}",
                        f"{r['final_nav'] / 10000:.2f}",
                        _pct(r["total_return"]),
                        _pct(r["annualized_return"]),
                        _pct(r["max_drawdown"]),
                        _pct(r["annualized_volatility"]),
                        "—" if r["sharpe"] is None else f"{r['sharpe']:.2f}",
                        f"{r['annualized_one_way_turnover']:.2f}",
                        f"{r['average_names']:.1f}",
                        _pct(r["average_cash_weight"]),
                    ],
                )
            )
    b = benchmark
    rows.append(
        (
            "break",
            [
                "H00906",
                "—",
                _pct(b["total_return"]),
                _pct(b["annualized_return"]),
                _pct(b["max_drawdown"]),
                _pct(b["annualized_volatility"]),
                "—" if b["sharpe"] is None else f"{b['sharpe']:.2f}",
                "—",
                "—",
                "—",
            ],
        )
    )
    return _table("上限 / 组|终值¹|累计|年化|回撤|波动|夏普|换手²|持股|现金", rows)


def _sensitivity(runs: Runs) -> str:
    rows = []
    for m, name in _MODELS.items():
        values = [f"{m}　{name}"]
        for k in (5, 8):
            for mode, cost in (("primary", 1), ("primary", 2), ("matched", 1)):
                values.append(_pct(runs[mode, k, m, cost]["annualized_return"]))
        rows.append(("c" if m == "C" else "", values))
    return _table("模型|5 只基准|双倍成本|共同样本|8 只基准|双倍成本|共同样本", rows)


def _comparisons(pairs: list[Row]) -> str:
    rows = []
    for p in pairs:
        label = escape(f"{p['slots']} 只　{p['left']} - {p['right']}")
        interval = (
            "—" if p["ci95_low"] is None else f"{_pp(p['ci95_low'])} 至 {_pp(p['ci95_high'])}"
        )
        rows.append(
            (
                "c" if (p["left"], p["right"]) == ("C", "B") else "",
                [
                    label,
                    str(int(p["months"])),
                    _pp(p["mean_difference"]),
                    "全部持平"
                    if p["nw_se"] == 0 and p["mean_difference"] == 0
                    else _pct(p["win_rate"]),
                    interval,
                ],
            )
        )
    return _table("上限 / 配对|月份|月均差 (百分点)|胜率|95% 区间 (百分点)", rows)


def _robustness(report: Row) -> str:
    rows = []
    for p in report["pairs"]:
        if p["left"] == "C" and p["right"] == "B":
            rows.append(
                (
                    "",
                    [
                        str(p["slots"]) + " 只",
                        _pct(p["relative_wealth"]),
                        _pct(p["first_60"]),
                        _pct(p["last_59"]),
                        escape(p["best_month"]),
                        _pct(p["without_top_1"]),
                        _pct(p["without_top_3"]),
                    ],
                )
            )
    return _table("持股上限|全期|前60个月|后59个月|贡献最大月|去掉该月|去掉最佳3月", rows)


def render(report: dict[str, Any], daily: list[Row]) -> bytes:
    """Render the frozen ten-year development sample as a standalone UTF-8 document."""
    runs = {(r["mode"], int(r["slots"]), r["model"], int(r["cost"])): r for r in report["runs"]}
    b = report["benchmark"]
    curves = _curves(daily, b)
    top = math.ceil(max(max(series) for group in curves.values() for series in group.values()))
    highlights = []
    charts = []
    for k, group in curves.items():
        c = runs["primary", k, "C", 1]["annualized_return"]
        base = runs["primary", k, "B", 1]["annualized_return"]
        highlights.append(
            f"<div>{k} 只上限 · C 相较 B 的年化收益差<b>{_pp(c - base)} 个百分点</b>"
            f"<small>B 三项估值 {_pct(base)}　C 加入质检 {_pct(c)}</small></div>"
        )
        charts.append(_figure(k, b["months"], group, top))
    same = all(c["C"] == c["D"] for c in curves.values())
    overlap = (
        "本期两种持股上限下 C、D 的月末净值均重合，不能据此推断盈利条件在其他时期也无影响。"
        if same
        else ""
    )
    links = {
        "summary.csv": "总表",
        "monthly.csv": "月收益",
        "daily.csv": "日净值",
        "orders.csv": "模拟订单",
        "targets.csv": "目标名单",
        "pairs.csv": "配对比较",
        "manifest.json": "数据清单",
        "diagnostics.csv": "股票月度指标",
        "benchmark.csv": "指数序列",
    }
    checks = [p for p in report["pairs"] if p["left"] == "C" and p["right"] == "B"]
    contributions = " ".join(
        f"{p['slots']} 只组合去掉 {p['best_month']} 后，C 相对 B 的累计差异为 {_pct(p['without_top_1'])}。"
        for p in checks
    )
    results = " ".join(
        f"{p['slots']} 只组合的两组目标有 {p['different_targets']} 个月不同。"
        for p in report["pairs"]
        if p["left"] == "D" and p["right"] == "C"
    )
    exposures = sorted({w for row in report["runs"] for w in row["account"]["warnings_held"]})
    nav = "".join(f'<a href="{url}">{label}</a>' for url, label in links.items())
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>估值与财务质量 · A 股五组月度对照</title><style>{_STYLE}</style></head>
    <body><main><section><header><span>A 股主板　/　月度研究</span><span>01　净值走势</span></header>
    <h1>估值选股加入财务质检后，收益如何变化？</h1>
    <p>2014 年 5 月 5 日至 2024 年 3 月 29 日　·　{len(b["months"])} 个月　·　各组初始资金 10 万元</p>
    <div class="summary">{"".join(highlights)}</div>
    <p class="note">两图均按月末净值绘制，起点为 1，纵轴刻度相同。组合净值已计模拟费用和滑点。{overlap}</p>
    {_legend()}{"".join(charts)}
    <p class="note">历史开发样本回放。指数按全收益点位归一化，未扣交易费用。两图显示月末值，日内及月内波动不会完整呈现。</p>
    </section><section><header><span>五组月度对照</span><span>02　收益与风险</span></header>
    <h2>相同资金、行业选择与调仓时点</h2>
    <p>每月末在历史前 800 股票池的沪深主板非金融股中，按具备估值排名的公司数量选择前 5 或 8 个行业。每个行业最多选一只，缺额留作现金，次交易日按开盘条件模拟交易。</p>
    <h3>标准成本下的账户表现</h3>{_performance(runs, b)}
    <p class="note">¹ 终值单位为万元，期末按持仓市值计价。² 换手为年化单边倍数。回撤为日末最大回撤，持股为日均只数，现金为日均占比。年化按 252 个交易日折算，波动为年化日收益样本标准差，夏普按零无风险利率计算。</p>
    <h3>成本与可评分范围改变时的年化收益</h3>{_sensitivity(runs)}
    <p class="note">双倍成本将佣金和滑点翻倍，卖出印花税维持原假设。共同样本使用标准成本，只保留质量分和质检结论都可用的公司。两项测试分别改变一个条件，行业选择和原排名门槛保持不变。</p>
    <h3>五组的选择规则</h3>
    <p>A 取行业内 B/P 最高者。B 取 B/P、E/P 和经营现金流与市值之比等权排名第一者。C 在 B 的行业前 20% 内，选出通过三项质检且估值排名最高的公司。D 在 C 的条件上再要求合并及归母利润均为正。E 将三项估值和财务质量各赋一半权重，在可评分公司中取首位，不要求通过三项质检。</p>
    </section><section><header><span>五组月度对照</span><span>03　差异与证据</span></header>
    <h2>相同月份内比较净收益</h2>
    <p>每个月用左组净收益减去右组净收益。胜率按差值严格大于零的月份计算。月均差和区间以百分点表示，不能直接与年化收益差相加。</p>
    {_comparisons(report["pairs"])}
    <p class="note">区间使用 Newey–West 三阶滞后与正态近似，未调整多重比较。区间跨过零时，样本不足以确认平均差异的方向。完全重合的序列只描述本次样本。</p>
    <h3>理解结果的边界</h3><dl>
    <dt>质检与评分分别衡量什么</dt><dd>质检要求经营现金流为正，应计比率和资产负债率均不超过各自行业的第 80 百分位。质量分对 ROE、应计比率、负债率和三年净利率波动的同行得分等权。估值与质量都用到利润和现金流，两者并不独立。</dd>
    <dt>历史股票池与财报可见性</dt><dd>本次使用本地历史研究档案，有股票池和行业范围限制，部分字段依赖供应商口径或代理值。披露时间筛选无法证明所有历史版本均完整。开发样本已用于设计规则，不构成独立样本外验证。</dd>
    <dt>模拟成交与权益事件</dt><dd>按日行情估算开盘成交，缺少独立集合竞价排队证据。停牌、缺报价、公司行动或退市结算记录不全都可能影响净值。费用和滑点为研究假设，未经 P6 成交验证。结果仅用于模型比较，不生成交易指令。</dd>
    </dl></section><section><header><span>五组月度对照</span><span>04　结果核查</span></header>
    <h2>质检带来的差异集中在哪些月份？</h2>
    <p>将 C 组在同一段时间内的资金增长倍数除以 B 组，再减 1。表中正数代表该段内 C 组领先。各段按实际账户月收益连乘，未重置账户。</p>
    {_robustness(report)}
    <p class="note">前段为 2014 年 5 月至 2019 年 4 月，后段为 2019 年 5 月至 2024 年 3 月。最后两列从两组月度序列中同时去掉 C 相对 B 表现最好的月份，衡量结果对极端月份的依赖。这是事后归因，不代表可以提前规避这些月份。</p>
    <h3>两个容易误读的结果</h3>
    <p>{contributions} 应结合回撤和月均差区间评价，个别月份会明显影响累计比较。</p>
    <p>对全部行业统计，三项估值前 20% 的候选共有 {report["counts"]["blend_shortlist"]:,} 条股票月度记录。质检后剩下 {report["counts"]["passed_shortlist"]:,} 条，再叠加双盈利条件剩 {report["counts"]["profitable_shortlist"]:,} 条。{results}</p>
    <h3>数据和费用</h3>
    <p>本地 FIN3083 历史归档含 CSMAR 来源。按当月已披露的财年及可用日取值，主实验排除依赖后续更正公告反推的现金流和质检输入。主实验可排名 {report["counts"]["ranked"]:,} 条，其中 {report["counts"]["scored"]:,} 条有完整行业质量分。</p>
    <p>按 100 股整手建仓。单边佣金 3 个基点、最低 5 元，单边滑点 5 个基点，卖出印花税按 10 个基点模拟，2023 年 8 月 28 日起改为 5 个基点。现金无息，股息按税前值入账，未另计过户费。压力情景加倍佣金、最低额和滑点。</p>
    <p class="note">按登记日持仓核对公司行动。发现 {len(report["warnings"])} 条事件提示，其中与实际持仓相关的不同记录共 {len(exposures)} 条。涉及派息时沿用分红实施明细。详见数据清单。</p>
    <nav aria-label="本地研究明细">{nav}</nav></section></main></body></html>""".encode()
