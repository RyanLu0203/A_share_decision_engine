"""Offline, printable diagnostics for the frozen C regime study."""

# Chinese typography in the report copy.
# ruff: noqa: RUF001
from __future__ import annotations

from html import escape
from math import ceil, isclose
from typing import Any

from timing_report import _CSS, _n, _page, _pct, _pp, _table

type Row = dict[str, Any]
type Runs = dict[tuple[str, int, int], Row]
type Tables = dict[str, list[Row]]
RET = "annualized_return"
DD = "max_drawdown"
RULES = ("C", "V1", "R5", "R6")
COLORS = ("#61798c", "#166c9a", "#c46a28", "#007565")
LABELS = {"C": "原始 C 组", "V1": "原半仓方案", "R5": "快速回补", "R6": "先回半仓"}
STYLE = """
.swatch{display:inline-block;width:18px;height:3px;margin:0 5px 3px 10px}
aside{padding:9px 13px;border-left:3px solid #c86e2d;background:#fff6eb;margin:9px 0}
section:nth-of-type(3) .chosen{background:#fff1e2;color:#8e421a}
@media print{section{padding-top:7px}p{margin:5px 0}table{font-size:8.8pt}th,td{padding:4px 3px}h2{font-size:16pt}}
"""


def _chart(runs: Runs, daily: list[Row], n: int) -> str:
    tracks = {
        rule: [r for r in daily if r["slots"] == n and r["rule"] == rule and r["cost"] == 1]
        for rule in RULES
    }
    days = [r["day"] for r in tracks["C"]]
    if not days or days != sorted(set(days)):
        raise ValueError("invalid regime chart dates")
    depth = max(0.1, ceil(max(-runs[rule, n, 1][DD] for rule in RULES) * 10) / 10)
    lines = []
    for i in range(6):
        y = 12 + 30 * i
        x = 50 + 145 * i
        tick = days[round((len(days) - 1) * i / 5)][:7]
        align = "start" if i == 0 else "end" if i == 5 else "middle"
        lines.append(
            f'<path d="M50 {y}H775" stroke="#dae5eb"/><text x="43" y="{y + 4}" text-anchor="end">{-i * depth / 5 if i else 0:.0%}</text><text x="{x}" y="182" text-anchor="{align}">{tick}</text>'
        )
    for name, color in zip(RULES, COLORS, strict=True):
        series = tracks[name]
        if [r["day"] for r in series] != days or not isclose(
            min(r["drawdown"] for r in series), runs[name, n, 1][DD], abs_tol=1e-9
        ):
            raise ValueError("chart and ledger disagree")
        points = " ".join(
            f"{50 + i * 725 / len(days):.1f},{12 - 150 * r['drawdown'] / depth:.2f}"
            for i, r in enumerate(series, 1)
        )
        width = 1.85 if name == "R6" else 1.35
        dashed = 'stroke-dasharray="5 3"' if name == "C" else ""
        lines.append(
            f'<polyline points="50,12 {points}" fill="none" stroke="{color}" stroke-width="{width}" {dashed}/>'
        )
    caption = "　".join(f"{k} {_pct(runs[k, n, 1][DD])}" for k in RULES)
    return f"""<figure><figcaption>{n} 只上限 <small>最大回撤　{caption}</small></figcaption>
    <div class="scroll"><svg class="chart" viewBox="0 0 800 190" role="img" aria-label="{n} 只组合的日末回撤">
    <g font-size="13" fill="#486377">{"".join(lines)}</g></svg></div></figure>"""


def _overview(report: Row, runs: Runs, tables: Tables) -> str:
    pick = report["selection"]["pick"]
    text = (
        f"前段筛出 {escape(pick)}。" if pick else "提前加仓方案均未同时通过两种持股上限的前段筛选。"
    )
    fast, slow = runs["R5", 8, 1], runs["R6", 8, 1]
    cards = "".join(
        f"""<div>8 只上限 · {k} {LABELS[k]}<b>{_pct(r[RET])} 年化</b>
    <small>最大回撤 {_pct(r[DD])}　后段年化 {_pct(r["second"][RET])}</small></div>"""
        for k, r in (("R5", fast), ("R6", slow))
    )
    legend = "".join(
        f'<span class="swatch" style="background:{col}"></span>{rule} {LABELS[rule]}'
        for rule, col in zip(RULES, COLORS, strict=True)
    )
    return f"""<h1>减仓后，何时值得加回？</h1>
    <p>沪深主板 · 2014 年 5 月至 2024 年 3 月 · 119 个月 · 账户本金 10 万元</p>
    <p>{text}保留原 C 组月末选股。以下对照让 R5 和 R6 使用相同的压力减仓规则，单独观察超过半仓后提早加仓的效果。</p>
    <div class="cards">{cards}</div><p class="note">{legend}</p>
    {_chart(runs, tables["daily"], 5)}{_chart(runs, tables["daily"], 8)}
    <aside>后 59 个月，8 只上限的原 C 组年化 {_pct(runs["C", 8, 1]["second"][RET])}，R6 为 {_pct(slow["second"][RET])}。检验目标是全期回撤不超过 25%，年化收益较 C 组下降不超过 2 个百分点。</aside>
    <p class="note">日末回撤包含初始本金。开发期复盘，未启用实盘策略。归档含 CSMAR 和估值代理值，未通过完整历史版本核验。</p>"""


def _comparison(runs: Runs, names: Row) -> str:
    body = []
    for n in (5, 8):
        rows = []
        for k in names:
            r = runs[k, n, 1]
            rows.append(
                (
                    k in ("R5", "R6"),
                    [
                        k,
                        _pct(r[RET]),
                        _pct(r[DD]),
                        _pp(r["relief_c"]),
                        _pct(r["average_cash_weight"]),
                        _n(r["annualized_one_way_turnover"]),
                        _n(r["sharpe"]),
                        _pct(runs[k, n, 2][RET]),
                        _pct(runs[k, n, 2][DD]),
                    ],
                )
            )
        body.append(
            f"<h3>{n} 只上限</h3>"
            + _table("方案|年化|最大回撤|改善|现金比|换手|夏普|加费年化|加费回撤", rows)
        )
    return f"""<h2>降低回撤付出了多少代价？</h2>
    <p>所有账户固定同一持股上限下的 C 组名单，以收盘信息形成信号，下一交易日开盘尝试成交。绿色行配对比较快速回补与等待原信号。</p>
    {"".join(body)}
    <p class="note">改善为相对原 C 组的最大回撤变化，单位为百分点，正值表示收窄。现金比为日均现金占比，换手为年化单边倍数，夏普以零无风险利率计算。加费情景将佣金、最低佣金及滑点加倍，印花税不变。</p>
    <p class="note">C、固定 75% 和 V1 为基准。R0 至 R5 为提前加仓候选，R6 是压力减仓对照。R7、R8 为查看首轮结果后增加的探索方案。</p>"""


def _windows(runs: Runs, tables: Tables) -> str:
    records = [
        e
        for e in tables["windows"]
        if e["cost"] == 1 and e["slots"] == 8 and e["mode"] == "primary" and e["complete"]
    ]
    lookup = {(e["rule"], e["cut_day"]): e for e in records}
    worst = min((e for e in records if e["rule"] == "R5"), key=lambda e: e["excess_v1"])
    pairs = []
    for e in records:
        if e["rule"] != "R5":
            continue
        other = lookup["R6", e["cut_day"]]
        pairs.append(
            (
                e["excess_v1"] < 0,
                [
                    e["cut_day"],
                    e["restore_day"],
                    str(e["sessions"]),
                    e["first_above_half_day"] or "—",
                    _pct(e["c_return"]),
                    _pct(e["v1_return"]),
                    _pct(e["strategy_return"]),
                    _pct(other["strategy_return"]),
                    _pp(e["excess_v1"]),
                ],
            )
        )
    stats = runs["R5", 8, 1]["events"]
    wins = sum(e["excess_v1"] > 0 for e in records if e["rule"] == "R5")
    return f"""<h2>提前加仓赢了多少次，每次赢多少？</h2>
    <p>8 只上限，标准费用。沿用 V1 的全部 {len(pairs)} 段完整半仓期。每段从降仓前一交易日收盘起，算至 V1 恢复执行日前一交易日收盘，避免混入恢复日的涨跌。</p>
    <div class="cards"><div>R5 跑赢 V1 的窗口<b>{wins} / {len(pairs)}</b></div>
    <div>R5 每段平均相对收益<b>{_pp(stats["mean_excess_v1"])} 个百分点</b></div></div>
    {_table("V1 减仓|V1 恢复|天数|R5 超半仓|C 组|V1|R5|R6|R5 差值", pairs)}
    <p class="note">着色行代表 R5 落后 V1。超半仓是首次提高目标至 50% 以上的执行日，天数按交易日计。差值为 R5 减 V1 的窗口收益差，单位为百分点。每段权重相同，不能直接相加得到全年回报。</p>
    <h3>相对表现最弱的窗口</h3>
    <p>{worst["cut_day"]} 开始的 {worst["sessions"]} 个交易日，R5 首次加到半仓以上的日期为 {worst["first_above_half_day"] or "无"}，首次恢复满仓的日期为 {worst["first_full_day"] or "无"}。该段相对 V1 的收益差为 {_pp(worst["excess_v1"])} 个百分点。月度换股、遗留持仓、整手及费用都会影响差值。</p>"""


def _reentry(runs: Runs, names: Row, tables: Tables) -> str:
    rows = []
    for name in names:
        if not name.startswith("R"):
            continue
        r = runs[name, 8, 1]
        e = r["events"]
        recuts = f"{e['recut_all_10']} / {e['adds_observed']}" if e["adds_observed"] else "—"
        rows.append(
            (
                name in ("R5", "R6"),
                [
                    name,
                    str(e["early_count"]),
                    str(e["early_buy_count"]),
                    _n(e["median_lead"]),
                    recuts,
                    *(str(r["budget_days"][k]) for k in ("0", "25", "50", "75", "100")),
                ],
            )
        )
    actions = []
    for t in tables["transitions"]:
        if (
            t["cost"] != 1
            or t["slots"] != 8
            or t["rule"] not in ("V1", "R5", "R6", "R7")
            or t["day"][:7] != "2020-02"
        ):
            continue
        actions.append(
            (
                t["rule"] == "R5",
                [
                    t["rule"],
                    t["signal_day"],
                    t["day"],
                    f"{t['budget']:.0%}",
                    _pct(t["equity_weight_close"]),
                    f"{t['buy_cny']:,.0f}",
                    f"{t['sell_cny']:,.0f}",
                    _pct(t["rising"]),
                    _n(t["relative_amount"]),
                ],
            )
        )
    month = "2020-02"
    outcomes = "　".join(
        f"{k} {_pct(runs[k, 8, 1]['monthly_returns'][runs[k, 8, 1]['months'].index(month)])}"
        for k in (*RULES, "R7")
    )
    return f"""<h2>提前多少天，又有多少次很快减回？</h2>
    <p>8 只上限，标准费用。前四列观察 V1 弱势期的回补，后五列记录每档目标仓位在全期持续的交易日数。</p>
    {_table("规则|提前段数|有买入|提前天数|十日内再减|0%|25%|50%|75%|100%", rows)}
    <p class="note">提前天数是各段首次上调到半仓以上至 V1 恢复的交易日差中位数，只统计提前的段。有买入表示该次上调日实际发生买入。再减统计所有升至半仓以上且后续可观察满 10 个交易日的上调，包括同一段内的多次加仓。分子为十日内至少减仓一次的上调数。</p>
    <h3>2020 年 2 月反弹期间的实际调仓</h3><p>{outcomes}</p>
    {_table("方案|收盘信号|开盘尝试|目标|实仓|买入额|卖出额|上涨比|量比", actions)}
    <p class="note">此处显示整月净收益。买卖额为同日模拟成交总额（元），含换股。实仓为执行日收盘股票市值占比。上涨比来自信号日有成交的主板股票，量比为总成交额与此前 20 个交易日均额之比。</p>"""


def _segments(runs: Runs, names: Row, report: Row) -> str:
    sections = []
    for n in (5, 8):
        rows = []
        for name in names:
            r = runs[name, n, 1]
            cols = [name]
            for period in ("first", "second"):
                cols.extend(
                    [
                        _pct(r[period][RET]),
                        _pct(r[period][DD]),
                        _pp(r[period + "_events"]["mean_excess_v1"]),
                    ]
                )
            rows.append((name in ("R5", "R6"), cols))
        sections.append(
            f"<h3>{n} 只上限</h3>"
            + _table("规则|前段年化|前段回撤|每段差值|后段年化|后段回撤|每段差值", rows)
        )
    return f"""<h2>前段与后段的结果是否一致？</h2>
    <p>前 60 个月截至 2019 年 4 月，后 59 个月从 2019 年 5 月开始。每段差值为各自区间内完整减仓窗口的平均收益差，相对 V1，以百分点计。分界时保留原持仓，重新计算峰值。</p>
    {"".join(sections)}
    <p class="note">前段筛选仅比较 R0 至 R5。两种上限都须较 C 组收窄回撤、年化收益降幅不超过 2 个百分点，同时在 V1 窗口内平均跑赢 V1。达标方案为 {"、".join(report["selection"]["eligible"]) or "无"}。两段均属于已观察的开发期，未动用 2024 年 4 月以后的预留数据。</p>"""


def _rules(report: Row) -> str:
    all_runs = {(r["mode"], r["rule"], r["slots"]): r for r in report["runs"] if r["cost"] == 1}
    rows = []
    for n in (5, 8):
        for i in range(1, 6):
            name = f"R{i}"
            cols = [f"{n} 只 · {name}"]
            for mode in ("fast_3", "primary", "fast_10"):
                r = all_runs[mode, name, n]
                cols.extend([_pct(r[RET]), _pct(r[DD])])
            rows.append((i == 5, cols))
    p = report["participation"]
    return f"""<h2>规则、敏感性与数据边界</h2>
    <p>固定 60 日中证 800 全收益指数均线。跌至均线的 98% 以下触发弱市，突破 102% 时恢复满仓，中间沿用原状态。V1 在弱市持半仓，F75 每月按固定 75% 目标换股。</p>
    <dl><dt>R0</dt><dd>重回 60 日均线立即加满，失守下轨降回半仓。</dd>
    <dt>R1</dt><dd>指数当日上涨且达到 5 日均线即加满。低于短均线 98% 再减回半仓。</dd>
    <dt>R2</dt><dd>先加至 75%，以后满足同一信号且站上 20 日线再加满。</dd>
    <dt>R3</dt><dd>在 R2 基础上，要求主板上涨家数占比至少 55%。</dd>
    <dt>R4</dt><dd>当指数上涨、上涨比至少 70%、成交额达过去 20 日均额的 1.2 倍时，允许跳过短均线确认。加满仍须站上 20 日线。</dd>
    <dt>R5</dt><dd>沿用 R4 回补。弱市中跌破短均线下方 2%、距 20 日高点回落至少 8% 且年化波动不低于 30% 时，上限 25%。若同时回落至少 15%、上涨比不超过 15%，目标为零。</dd>
    <dt>R6</dt><dd>与 R5 相同的压力减仓和低仓位回补，但提前恢复最多至 50%，余下等 V1。</dd>
    <dt>R7/8</dt><dd>事后探索。分别以 R6、V1 为基础，60 日均线高于 5 日前并有 R3 确认时，允许先回到 75%。趋势消失或短线失守即减回半仓。</dd></dl>
    <h3>把短均线改成 3 日或 10 日，结果怎样？</h3>
    {_table("上限 / 规则|3 日年化|3 日回撤|5 日年化|5 日回撤|10 日年化|10 日回撤", rows)}
    <p class="note">固定其他参数，标准费用。波动率取 20 个指数日收益的样本标准差乘 √252。数据来自本地 FIN3083 归档，沪深主板每日 {p["minimum_names"]:,} 至 {p["maximum_names"]:,} 只，含风险警示股。停牌或归档缺失会影响分母。缺少宏观首发与修订时间证据，未使用宏观资金面信号。</p>
    <p class="note">每侧佣金 3 个基点，最低 5 元，滑点 5 个基点，卖出印花税按原 C 组。收益按 252 日复合年化。开盘排队、历史修订、公司行动与退市结算仍有不确定性。仅供研究。</p>"""


def render(report: Row, tables: Tables) -> bytes:
    runs = {
        (r["rule"], r["slots"], r["cost"]): r
        for r in report["runs"]
        if r["mode"] in ("primary", "exploratory")
    }
    names = report["names"]
    links = {
        "summary.csv": "汇总",
        "windows.csv": "窗口",
        "transitions.csv": "仓位变化",
        "daily.csv": "日账",
        "orders.csv": "模拟委托",
        "monthly.csv": "月收益",
        "manifest.json": "数据来源",
    }
    nav = "".join(f'<a href="{file}">{title}</a>' for file, title in links.items())
    pages = [
        _page(1, "回撤轨迹", _overview(report, runs, tables)),
        _page(2, "全期比较", _comparison(runs, names)),
        _page(3, "减仓窗口", _windows(runs, tables)),
        _page(4, "加仓时机", _reentry(runs, names, tables)),
        _page(5, "分段复核", _segments(runs, names, report)),
        _page(6, "参数与证据", _rules(report) + f"<nav>{nav}</nav>"),
    ]
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>C 组 · 市场状态与动态仓位 V2</title>
    <style>{_CSS}{STYLE}</style></head><body><main>{"".join(pages)}</main></body></html>""".encode()
