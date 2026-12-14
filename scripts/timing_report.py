"""Printable offline report for the C-account timing study."""

# Chinese typography in the report copy.
# ruff: noqa: RUF001
from __future__ import annotations

import math
from html import escape
from typing import Any

type Row = dict[str, Any]
type Runs = dict[tuple[str, int, str, int], Row]
type Table = list[tuple[bool, list[str]]]
_SLOTS = (5, 8)
_BASE = "T0"
_RET = "annualized_return"
_DD = "max_drawdown"
_CSS = """
*{box-sizing:border-box}body{background:#edf1f4;color:#153647;margin:0;font:15px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1050px;margin:24px auto}section{background:white;border-top:5px solid #173c51;margin:18px;padding:32px 40px;box-shadow:0 3px 16px #253a4b09}
header,figcaption,.cards,nav{display:flex;justify-content:space-between;align-items:baseline;gap:14px}header{font-size:13px;color:#425e72;letter-spacing:1px}
h1,h2,h3,figure{margin:0}h1,h2{line-height:1.3;margin:16px 0 8px}h1{font-size:32px}h2{font-size:25px}h3{font-size:17px;margin-top:19px}
p{margin:7px 0}small,.note{color:#526b7b;font-size:13px}strong,b{color:#00695e}.cards{margin:14px 0}.cards div{flex:1;background:#edf7f3;border-left:3px solid #117768;padding:10px 16px}
b{display:block;font-size:23px}.scroll{overflow-x:auto}figure{margin:14px 0 5px}figcaption{font-weight:650}.chart{display:block;min-width:520px;width:100%;height:auto}.key{display:inline-block;width:24px;vertical-align:middle;border-top:3px solid #007563;margin-right:6px}.base{border-color:#a95627;border-top-style:dashed}
table{width:100%;border-collapse:collapse;text-align:right;white-space:nowrap;font-size:14px;line-height:1.4;margin:8px 0}td,th{border-bottom:1px solid #dbe5e9;padding:7px 8px}th{font-weight:600}thead{background:#e5edf2;color:#355267}th:first-child{text-align:left}.chosen{background:#e2f4ee;color:#03594f}
dl{display:grid;grid-template-columns:38px 1fr;gap:5px 8px;margin:9px 0 4px}dd{margin:0}dt{color:#045c54;font-weight:bold}
nav{justify-content:flex-start;flex-wrap:wrap;margin-top:20px;padding-top:11px;border-top:1px solid #ccd7de}a{color:#185294;text-underline-offset:3px}
@media screen and (max-width:680px){main,section{margin:0 0 10px}section{padding:18px 13px}.cards,figcaption{display:block}.cards div{margin:6px 0}h1{font-size:24px}h2{font-size:21px}header{font-size:11px}}
@page{size:A4 portrait;margin:12mm}
@media print{body{background:#fff;font-size:10pt;line-height:1.5;print-color-adjust:exact;-webkit-print-color-adjust:exact}main,section{margin:0;padding:0;box-shadow:none}section{padding-top:8px;break-before:page}section:first-child{break-before:auto}
header,small,.note,nav{font-size:9pt}h1{font-size:20pt}h2{font-size:17pt}h1,h2{margin:12px 0 5px}h3{margin-top:11px;font-size:12pt}
table{font-size:9pt;margin:5px 0}th,td{padding:4px}tr,figure{break-inside:avoid}.scroll{overflow:visible}.cards{margin:9px 0}.cards div{padding:7px 12px}b{font-size:15pt}dl{gap:3px 6px}.chart{min-width:0}nav{display:none}}
"""


def _pct(v: float) -> str:
    return f"{v:.2%}"


def _n(v: float | None) -> str:
    return "—" if v is None else f"{v:.2f}"


def _pp(v: float) -> str:
    return f"{100 * v:+.2f}"


def _table(columns: str, rows: Table) -> str:
    heads = "".join(f"<th>{v}</th>" for v in columns.split("|"))
    body = []
    for chosen, fields in rows:
        cls = ' class="chosen"' if chosen else ""
        cells = "".join(f"<td>{escape(v)}</td>" for v in fields[1:])
        body.append(f'<tr{cls}><th scope="row">{escape(fields[0])}</th>{cells}</tr>')
    return f'<div class="scroll"><table><thead><tr>{heads}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'


def _page(index: int, title: str, body: str) -> str:
    return f"<section><header><span>沪深主板　/　C 组择时研究</span><span>0{index}　{title}</span></header>{body}</section>"


def _plot(k: int, rows: list[Row], selection: tuple[str, ...], runs: Runs, depth: float) -> str:
    lines = []
    stats = []
    days: list[str] = []
    for rule in selection:
        series = sorted(
            (str(r["day"]), float(r["drawdown"]))
            for r in rows
            if int(r["slots"]) == k
            and r["rule"] == rule
            and r.get("mode", "primary") == "primary"
            and int(r.get("cost", 1)) == 1
        )
        dates = [d for d, _ in series]
        if not dates or len(set(dates)) != len(dates) or (days and days != dates):
            raise ValueError("drawdown sessions differ")
        days = dates
        run = runs["primary", k, rule, 1]
        if not math.isclose(min(dd for _, dd in series), run[_DD], abs_tol=1e-8):
            raise ValueError("drawdown chart inconsistent with summary")
        stats.append(f"{rule} 最深 {_pct(run[_DD])}")
        color = "#a95627" if rule == _BASE else "#007563"
        dash = "5 2" if rule == _BASE else "none"
        points = " ".join(
            f"{48 + i * 735 / len(series):.2f},{12 - dd * 158 / depth:.2f}"
            for i, (_, dd) in enumerate(series, 1)
        )
        lines.append(
            f'<polyline points="48,12 {points}" fill="none" stroke="{color}" stroke-width="1.6" stroke-linejoin="round" stroke-dasharray="{dash}"/>'
        )
    grid = []
    for j in range(6):
        y = 12 + j * 158 / 5
        grid.append(
            f'<line x1="48" x2="783" y1="{y:.1f}" y2="{y:.1f}" stroke="#d9e3e9"/><text x="40" y="{y + 4:.1f}" text-anchor="end">{-j * depth / 5 if j else 0:.0%}</text>'
        )
        label = escape(days[round(len(days) * j / 5) - 1][:7]) if j else "期初"
        grid.append(
            f'<text x="{48 + 147 * j}" y="190" text-anchor="{"end" if j == 5 else "middle"}">{label}</text>'
        )
    return f"""<figure><figcaption>{k} 只上限 <small>{"　".join(stats)}</small></figcaption>
    <div class="scroll"><svg class="chart" viewBox="0 0 800 195" role="img" aria-label="{k} 只上限的日末回撤">
    <g font-size="13" fill="#486377">{"".join(grid)}</g>{"".join(lines)}</svg></div></figure>"""


def _overview(runs: Runs, pick: str, daily: list[Row], descriptions: dict[str, str]) -> str:
    selection = (_BASE,) if pick == _BASE else (_BASE, pick)
    depth = max(
        0.05,
        math.ceil(max(-runs["primary", k, r, 1][_DD] for k in _SLOTS for r in selection) * 20) / 20,
    )
    charts = []
    cards = []
    for k in _SLOTS:
        base = runs["primary", k, _BASE, 1]
        chosen = runs["primary", k, pick, 1]
        cards.append(f"""<div>{k} 只上限　·　最大回撤改善
        <b>{_pp(chosen[_DD] - base[_DD])} 个百分点</b>
        <small>年化收益 {_pct(base[_RET])} → {_pct(chosen[_RET])}　差 {_pp(chosen[_RET] - base[_RET])} 个百分点</small></div>""")
        charts.append(_plot(k, daily, selection, runs, depth))
    summary = (
        f"前 60 个月筛出 <strong>{escape(pick)}</strong>，规则为{escape(descriptions[pick]).rstrip('。')}。"
        if pick != _BASE
        else "前 60 个月没有规则同时通过两种持股上限的筛选条件，保留 T0。"
    )
    legend = '<span class="key base"></span>T0 原始 C 组'
    if pick != _BASE:
        legend += f'　　 <span class="key"></span>{escape(pick)} 筛选方案'
    return f"""<h1>固定 C 组选股，择时能降低多少回撤？</h1>
    <p>2014 年 5 月 5 日至 2024 年 3 月 29 日　·　119 个月　·　各账户初始 10 万元</p>
    <p>{summary}以下对照采用全期标准成本，正的回撤改善值代表损失幅度收窄。</p>
    <div class="cards">{"".join(cards)}</div>
    <h3>日末净值距此前最高点的跌幅</h3><p class="note">{legend}</p>
    {"".join(charts)}
    <p class="note">期初本金计入峰值。两图逐日绘制，纵轴相同，回到零即收复此前高点。所有方案使用相同的历史 C 组月末证券名单。分段结果用于开发期复核，仍需独立样本验证。</p>"""


def _performance(runs: Runs, k: int, pick: str, rules: list[str]) -> str:
    rows = []
    for rule in rules:
        r = runs["primary", k, rule, 1]
        rows.append(
            (
                rule == pick,
                [
                    rule,
                    _pct(r[_RET]),
                    _pct(r[_DD]),
                    _pct(r["average_cash_weight"]),
                    _n(r["sharpe"]),
                    _n(r["calmar"]),
                    _n(r["annualized_one_way_turnover"]),
                    r["peak_day"] or "—",
                    r["trough_day"] or "—",
                ],
            )
        )
    return f"<h3>{k} 只上限</h3>" + _table(
        "规则|年化收益|最大回撤|现金比|夏普|Calmar|换手|峰值日|谷底日", rows
    )


def _segments(runs: Runs, pick: str, rules: list[str]) -> str:
    rows = []
    for k in _SLOTS:
        base = runs["primary", k, _BASE, 1]
        for rule in rules:
            r = runs["primary", k, rule, 1]
            v = [f"{k} 只　{rule}"]
            for period in ("first", "second"):
                v.extend(
                    (
                        _pct(r[period][_RET]),
                        _pct(r[period][_DD]),
                        _pp(r[period][_DD] - base[period][_DD]),
                    )
                )
            rows.append((rule == pick, v))
    return _table("上限 / 规则|前段年化|前段回撤|前段改善|后段年化|后段回撤|后段改善", rows)


def _episodes(runs: Runs, pick: str) -> str:
    rows = []
    for k in _SLOTS:
        for rule in dict.fromkeys((_BASE, pick)):
            r = runs["primary", k, rule, 1]
            recovery = r["recovery_day"] or ("期末未恢复" if r["peak_day"] else "—")
            rows.append(
                (
                    rule == pick,
                    [
                        f"{k} 只　{rule}",
                        r["peak_day"] or "—",
                        r["trough_day"] or "—",
                        recovery,
                        str(r["underwater_sessions"]),
                    ],
                )
            )
    return _table("上限 / 规则|峰值日|谷底日|恢复日|间隔交易日", rows)


def _controls(runs: Runs, pick: str, rules: list[str]) -> str:
    rows = []
    for k in _SLOTS:
        for rule in rules:
            r = runs["primary", k, rule, 1]
            double = runs["primary", k, rule, 2]
            ctrl = r["control"]
            rows.append(
                (
                    rule == pick,
                    [
                        f"{k} 只　{rule}",
                        _pct(double[_RET]),
                        _pct(double[_DD]),
                        _n(ctrl["scale"]),
                        _pct(ctrl[_RET]),
                        _pct(ctrl[_DD]),
                        _pp(r[_DD] - ctrl[_DD]),
                    ],
                )
            )
    return _table("上限 / 规则|加费后年化|加费后回撤|缩放倍数|等仓年化|等仓回撤|额外改善", rows)


def _nearby(runs: Runs, pick: str) -> str:
    rows = []
    for mode, rule in sorted(
        {
            (mode, r)
            for mode, _, r, cost in runs
            if cost == 1 and mode.startswith(("index_", "stock_", "vol_"))
        },
        key=lambda pair: (pair[1], pair[0]),
    ):
        name, value = mode.rsplit("_", 1)
        label = {
            "index": f"指数 {value} 日",
            "stock": f"个股 {value} 日",
            "vol": f"波动 {value}%",
        }.get(name, mode)
        fields = [rule, label]
        for k in _SLOTS:
            r = runs[mode, k, rule, 1]
            base = runs["primary", k, rule, 1]
            fields.extend((_pct(r[_RET]), _pct(r[_DD]), _pp(r[_DD] - base[_DD])))
        rows.append((rule == pick, fields))
    return _table("规则|调整项|5 只年化|5 只回撤|改善|8 只年化|8 只回撤|改善", rows)


def _extra(runs: Runs) -> str:
    """Separate retrospective windows and the funded 75% comparison from rule selection."""
    rows: Table = []
    costs: Table = []
    settings = [
        ("primary", "T0", "C 原组合"),
        ("primary", "T4", "T4 主规则 120 日"),
        ("index_60", "T4", "T4 观察 60 日"),
        ("constant_75", "T0", "月末目标 75%"),
    ]
    for k in _SLOTS:
        for mode, rule, label in settings:
            x = runs.get((mode, k, rule, 1))
            if x is None:
                continue
            stress = runs.get((mode, k, rule, 2))
            name = f"{k} 只　{label}"
            proposed = mode == "index_60"
            rows.append(
                (
                    proposed,
                    [
                        name,
                        _pct(x[_RET]),
                        _pct(x[_DD]),
                        _pct(x["first"][_RET]),
                        _pct(x["first"][_DD]),
                        _pct(x["second"][_RET]),
                        _pct(x["second"][_DD]),
                    ],
                )
            )
            if stress:
                costs.append(
                    (
                        proposed,
                        [
                            name,
                            _pct(x["average_cash_weight"]),
                            _n(x["annualized_one_way_turnover"]),
                            _pct(stress[_RET]),
                            _pct(stress[_DD]),
                            _pp(stress[_RET] - x[_RET]),
                        ],
                    )
                )
    return f"""<h2>改变指数窗口和固定减仓的效果</h2>
    <p>T4 主规则用 120 日均线判断市场是否走弱。浅绿色行改用 60 日均线，仍在跌破均线下方 2% 时将目标降至半仓，升至均线上方 2% 以上时恢复。60 日窗口是事后敏感性观察，不参加前段筛选。</p>
    <h3>全期与两个子区间的年化收益和最大回撤</h3>
    {_table("上限 / 设定|全期年化|全期回撤|前段年化|前段回撤|后段年化|后段回撤", rows)}
    <p class="note">前段为 2014 年 5 月至 2019 年 4 月，后段为 2019 年 5 月至 2024 年 3 月。样本内挑出更好的窗口可能高估其效果。</p>
    <h3>现金、换手及双倍佣金与滑点测试</h3>
    {_table("上限 / 设定|现金比|换手|加费后年化|加费后回撤|年化变化", costs)}
    <p class="note">现金比和年化单边换手倍数来自标准费率账户。年化变化为加费后年化收益减标准费率年化收益，单位为百分点。</p>
    <h3>固定减仓与等仓归因有什么区别？</h3>
    <p>固定减仓在每月末将原 C 组每只股票的目标金额乘以 75%，按相同开盘、整手和费用规则模拟，实际仓位会随价格和成交变化。第 4 页等仓对照按全期平均仓位缩放日收益，只用于事后归因。</p>"""


def _examples(runs: Runs, transitions: list[Row]) -> str:
    """Ex post extremes for the secondary 60-day observation, never used in selection."""
    modes = {"index_60": "60 日", "primary": "120 日"}
    base = runs["primary", 8, "T0", 1]
    candidate = runs["index_60", 8, "T4", 1]
    gaps = [
        a - b for a, b in zip(candidate["monthly_returns"], base["monthly_returns"], strict=True)
    ]
    body = []
    for title, gap in (("相对收益最高", max(gaps)), ("相对收益最低", min(gaps))):
        i = gaps.index(gap)
        month = base["months"][i]
        examples: Table = []
        for mode, label in modes.items():
            events = [
                t
                for t in transitions
                if t["rule"] == "T4" and t["mode"] == mode and t["slots"] == 8 and t["cost"] == 1
            ]
            before = [t for t in events if t["day"][:7] < month][-1:]
            during = [t for t in events if t["day"][:7] == month]
            after = [t for t in events if t["day"][:7] > month][:1]
            for t in before + during + after:
                examples.append(
                    (
                        t in during,
                        [
                            label,
                            t["signal_day"],
                            t["day"],
                            _pct(t["level"] / t["index_mean"] - 1),
                            _pct(t["budget"]),
                            f"{t['sell_cny']:,.0f}",
                            f"{t['buy_cny']:,.0f}",
                            _pct(t["equity_weight_close"]),
                        ],
                    )
                )
        body.append(f"""<h3>{month}　{title}，相差 {_pp(gap)} 个百分点</h3>
        <p>当月净收益　原始 C 组 {_pct(base["monthly_returns"][i])}　·　60 日 {_pct(candidate["monthly_returns"][i])}　·　120 日 {_pct(runs["primary", 8, "T4", 1]["monthly_returns"][i])}</p>
        {_table("窗口|收盘信号|次日执行|偏离均线|目标|卖出额|买入额|实仓", examples)}""")
    return f"""<h2>减仓后，哪些月份受益或付出了代价？</h2>
    <p>以 8 只上限、标准费用账户为例。按 60 日半仓方案与原始 C 组的月收益之差，在全期事后找出最高和最低的月份。极端个例用来解释交易过程，不能代表平均效果。</p>
    {"".join(body)}
    <p class="note">绿色为当月执行的仓位切换，另列出前后各一次切换。偏离均线取信号日指数收盘点位除以均线再减 1。执行为下一个交易日的开盘尝试。买卖额为当日全部模拟成交金额（元），含同日月度换股。实仓按收盘股票市值占净值计算，不含应收股利。</p>
    <p class="note">两条规则都可能在下跌后减仓，恢复信号需等到指数超过均线 2%。月收益差还受持仓价格、整手限制、现金结余和交易费用影响。</p>"""


def render(report: dict[str, Any], daily: list[Row], transitions: list[Row]) -> bytes:
    """Render only observed ledgers. No strategy selection or asset fetching here."""
    runs = {(r["mode"], int(r["slots"]), r["rule"], int(r["cost"])): r for r in report["runs"]}
    pick = report["pick"]
    descriptions = report["descriptions"]
    rules = sorted({r for mode, _, r, _ in runs if mode == "primary"})
    glossary = "".join(
        f"<dt>{escape(rule)}</dt><dd>{escape(descriptions[rule])}</dd>" for rule in rules
    )
    later = (
        "　".join(
            f"{k} 只的后段年化收益差为 {_pp(runs['primary', k, pick, 1]['second'][_RET] - runs['primary', k, _BASE, 1]['second'][_RET])} 个百分点，回撤改善 {_pp(runs['primary', k, pick, 1]['second'][_DD] - runs['primary', k, _BASE, 1]['second'][_DD])} 个百分点。"
            for k in _SLOTS
        )
        if pick != _BASE
        else "未筛出满足约束的新规则，逐项对照仅作观察。"
    )
    tables = "".join(_performance(runs, k, pick, rules) for k in _SLOTS)
    links = {
        "summary.csv": "汇总",
        "daily.csv": "日末账户",
        "orders.csv": "模拟成交",
        "transitions.csv": "仓位切换",
        "monthly.csv": "月收益",
        "manifest.json": "运行清单",
    }
    nav = "".join(f'<a href="{f}">{label}</a>' for f, label in links.items())
    pages = [
        _page(1, "回撤轨迹", _overview(runs, pick, daily, descriptions)),
        _page(
            2,
            "全期比较",
            f"""<h2>标准成本下的收益与代价</h2>
        {tables}
        <p class="note">浅绿色标出前段筛选结果。年化收益按 252 个交易日复合，现金比为日均现金占比。夏普按零无风险利率计算，Calmar 为年化收益除以最大回撤的绝对值。换手为年化单边倍数。</p>
        <h3>各规则如何改变交易</h3><dl>{glossary}</dl>
        <p class="note">指数采用中证 800 全收益。收盘点位低于 120 日均线的 98% 时判为走弱，高于均线的 102% 时解除。最近 20 个交易日的年化波动率达到 30% 时触发高波动，回落至 20% 或以下时解除。分档规则每触发一项减少 50 个百分点的目标仓位。</p>""",
        ),
        _page(
            3,
            "分段对照",
            f"""<h2>前段选出的规则在后段表现如何？</h2>
        <p>前 60 个月截至 2019 年 4 月，后 59 个月从 2019 年 5 月开始。以各段开始前的账户净值为基准重新计算回撤，保留跨段持仓。改善列为同段相对 T0 的回撤改善，单位为百分点。</p>
        <p><strong>{escape(pick)} 相对 T0</strong>　{later}</p>
        {_segments(runs, pick, rules)}
        <p class="note">前段要求 5 只和 8 只组合的最大回撤均收窄，且各自年化收益相对 T0 的损失不超过 2 个百分点。在达标规则中，按两种上限下较深的回撤挑选损失最小者。后段不参与这个选择。开发期反复检验会高估策略的可靠性。</p>
        <h3>全期最深回撤何时恢复</h3>{_episodes(runs, pick)}
        <p class="note">计算从峰值日到首次回到该峰值或以上的交易日间隔。期末尚未恢复的账户计至样本截止日。</p>""",
        ),
        _page(
            4,
            "费用与仓位",
            f"""<h2>降低回撤有多少来自减少持仓？</h2>
        <p>左侧两列把佣金、最低佣金与滑点同时加倍。右侧用原始 C 组每日净收益乘以固定倍数，使平均投入比例与各规则接近。额外改善为标准成本下该规则相对等仓对照的回撤改善，单位为百分点。</p>
        {_controls(runs, pick, rules)}
        <h3>如何读等仓对照</h3>
        <p>缩放倍数为择时组合与原始组合的平均投入比例之比，投入比例按 1 减去日末现金占比估算。剩余现金利率为零。如果额外改善为负，同等平均投入下的简单缩放回撤更浅。</p>
        <p class="note">这一比例使用全期数据，只作事后归因。它无法在期初预知，也没有计入每天调整仓位的额外交易成本或融资成本。缩放倍数大于 1 时只作数学比较。</p>
        <h3>成交成本假设</h3><p>标准情景每侧佣金 3 个基点，最低 5 元，滑点 5 个基点。卖出印花税按 10 个基点模拟，2023 年 8 月 28 日起改为 5 个基点。费用压力测试保留原印花税率。</p>""",
        ),
        _page(
            5,
            "参数敏感性",
            f"""<h2>调整单个参数后，结果是否稳定？</h2>
        <p>保持其他条件不变，只改变表内一项，采用标准成本。改善列是相对同一规则原参数的回撤变化，单位为百分点。正数表示回撤变浅。这些情景不参与方案筛选。</p>
        {_nearby(runs, pick)}
        <p class="note">个股窗口调整为 10 或 40 个有效收盘价，指数均线调整为 60 或 200 日。波动一栏显示年化波动率触发阈值，恢复阈值低 10 个百分点。</p>
        <h3>回放边界</h3>
        <p>采用本地历史研究归档，含 CSMAR 数据及部分代理值。每日收盘确认信号，下一交易日开盘尝试成交。停牌、涨跌停、流动性和整手限制会令实际仓位偏离目标。历史版本、公司行动、开盘排队和退市结算资料可能不完整。</p>
        <p class="note">本次沿用 C 组开发样本。已观察过的历史区间不能替代独立样本外验证。本报告仅供研究，未授权交易。</p>
        """,
        ),
    ]
    pages.append(_page(6, "补充观察", _extra(runs)))
    pages.append(_page(7, "调仓复盘", _examples(runs, transitions) + f"<nav>{nav}</nav>"))
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>C 组择时研究 · 收益与回撤</title><style>{_CSS}</style></head>
    <body><main>{"".join(pages)}</main></body></html>""".encode()
