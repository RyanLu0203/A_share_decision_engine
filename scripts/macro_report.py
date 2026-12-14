"""Portable V3 evidence report. Presentation reads realized ledgers, never emits signals."""

# Chinese typography in the report copy.
# ruff: noqa: RUF001
from __future__ import annotations

from html import escape
from math import ceil, isclose
from typing import Any

from timing_report import _CSS, _page, _pct, _pp, _table

type Row = dict[str, Any]
type Runs = dict[tuple[str, int, int], Row]
type Tables = dict[str, list[Row]]
RET = "annualized_return"
DD = "max_drawdown"
STYLE = """
aside{background:#fff5e5;color:#71431f;border-left:3px solid #b65a27;padding:9px 14px;margin:12px 0}
.sw{display:inline-block;width:15px;height:3px;margin:0 4px 3px 10px}
section:first-child{border-color:#09655d}
@media print{table{font-size:8.9pt}th,td{padding:4px 3px}h3{margin-top:12px}p{margin:6px 0}aside{margin:8px 0}}
"""
COLORS = {"M0": "#b55b22", "M3": "#3166a2", "M7": "#007362"}


def pct(x: float | None) -> str:
    return _pct(x) if x is not None else "—"


def _chart(runs: Runs, n: int) -> str:
    """Plot cumulative relative wealth; all labels use that same denominator."""
    ref = runs["R6", n, 1]
    paths = {}
    for k in COLORS:
        r = runs[k, n, 1]
        if r["months"] != ref["months"]:
            raise ValueError("V3 chart months differ")
        values = [1.0]
        for x, b in zip(r["monthly_returns"], ref["monthly_returns"], strict=True):
            values.append(values[-1] * (1 + x) / (1 + b))
        if not isclose(values[-1] - 1, r["wealth_vs_r6"], abs_tol=1e-10):
            raise ValueError("V3 relative wealth does not reconcile")
        paths[k] = values
    span = max(0.02, ceil(max(abs(v - 1) for line in paths.values() for v in line) * 100) / 100)
    ticks = []
    points = []
    count = len(ref["months"])
    for i in range(5):
        y = 12 + 32 * i
        color = "#718995" if i == 2 else "#e0e6e9"
        ticks.append(
            f'<path d="M52 {y}H779" stroke="{color}"/><text x="45" y="{y + 4}" text-anchor="end">{(2 - i) * span / 2:.1%}</text>'
        )
    for j in range(6):
        ix = round(j * count / 5)
        label = ref["months"][ix - 1] if ix else "期初"
        align = "end" if j == 5 else "start" if j == 0 else "middle"
        ticks.append(
            f'<text x="{52 + 727 * ix / count:.1f}" y="160" text-anchor="{align}">{label}</text>'
        )
    marker = 52 + 727 * (ref["months"].index("2020-02") + 1) / count
    ticks.append(
        f'<path d="M{marker:.1f} 12v128" stroke="#836838" stroke-dasharray="3 3"/><text x="{marker + 5:.1f}" y="15">2020-02</text>'
    )
    for k, line in paths.items():
        coords = " ".join(
            f"{52 + 727 * i / count:.1f},{76 - (v - 1) * 64 / span:.1f}" for i, v in enumerate(line)
        )
        points.append(
            f'<polyline points="{coords}" fill="none" stroke="{COLORS[k]}" stroke-width="2.2" stroke-linejoin="round"/>'
        )
    label = "　".join(f"{k} {_pct(runs[k, n, 1]['wealth_vs_r6'])}" for k in COLORS)
    return f"""<figure><figcaption>{n} 只上限 <small>期末相对财富　{label}</small></figcaption>
    <div class="scroll"><svg class="chart" viewBox="0 0 800 167" role="img" aria-label="{n}只账户相对 R6 的累计财富变化">
    <g font-size="12" fill="#486377">{"".join(ticks)}</g>{"".join(points)}</svg></div></figure>"""


def overview(d: Row, runs: Runs) -> str:
    names = {"M0": "技术确认", "M3": "技术、利率与估值", "M7": "快速反转探索"}
    legend = "".join(
        f'<span class="sw" style="background:{color}"></span>{name} {names[name]}'
        for name, color in COLORS.items()
    )
    pick = d["selection"]["pick"]
    pick_text = (
        f"前段筛出 {escape(pick)}。" if pick else "六个主方案均未通过两种持股上限的联合筛选。"
    )
    cards = "".join(
        f"<div>8 只 · {k} {label}<b>{_pct(runs[k, 8, 1][RET])} 年化</b><small>最大回撤 {_pct(runs[k, 8, 1][DD])}</small></div>"
        for k, label in [("R6", "基准"), ("M3", "联合"), ("M7", "探索")]
    )
    trial = runs["M7", 8, 1]
    return f"""<h1>利率和估值能帮助判断回补时机吗？</h1>
    <p>2014 年 5 月至 2024 年 3 月 · 119 个月 · 每个账户 10 万元 · C 组月度名单固定</p>
    <p>{pick_text}R6 负责压力降仓，V3 只检验何时能在弱市提前把目标提高到半仓以上。</p>
    <div class="cards">{cards}</div>
    <h3>与 R6 相比，每月末多积累了多少财富？</h3>
    <p class="note">{legend}　水平零线为 R6</p>
    {_chart(runs, 5)}{_chart(runs, 8)}
    <aside>8 只账户的 M7 全期相对财富为 {_pct(trial["wealth_vs_r6"])}，同时剔除双方 2020 年 2 月的净收益后为 {_pct(trial["without_feb2020"])}。仅有 {trial["diagnostics"]["first_observed"]} 个完整的首次试加样本。</aside>
    <p class="note">相对财富为两组净值增长倍数之比减 1。剔除月份只改变事后复合计算，持仓路径保持原样。M7 是查看首轮结果后追加的试验。所有结果限开发样本，不用于交易。</p>"""


def performance(d: Row, runs: Runs) -> str:
    parts = []
    for n in (5, 8):
        rows = []
        for rule in d["names"]:
            r = runs[rule, n, 1]
            stress = runs[rule, n, 2]
            rows.append(
                (
                    rule in ("R6", "M3", "M7"),
                    [
                        rule,
                        _pct(r[RET]),
                        _pct(r[DD]),
                        _pp(r["annual_delta_r6"]),
                        _pp(r["dd_relief_r6"]),
                        _pct(r["average_cash_weight"]),
                        f"{r['annualized_one_way_turnover']:.2f}",
                        _pct(stress[RET]),
                        _pct(stress[DD]),
                    ],
                )
            )
        parts.append(
            f"<h3>{n} 只上限</h3>"
            + _table("方案|年化|最大回撤|年化差|回撤改善|现金比|换手|加费年化|加费回撤", rows)
        )
    return f"""<h2>收益和回撤能否同时改善？</h2>
    <p>绿色行分别是 R6、利率与估值联合方案 M3、事后探索 M7。年化差及回撤改善均相对 R6，单位为百分点，正值有利。加费情景将佣金、最低佣金和滑点加倍。</p>
    {"".join(parts)}
    <p class="note">C 是原始月度选股，V1 用 60 日均线半仓，R5 是快速回补对照。M0 至 M5 为主实验，M6、M7 为压力后快速反转探索。现金比为日末现金占比的均值，换手为年化单边倍数。</p>
    <p class="note">收益按 252 日复合年化。最大回撤按日末净值计算，包含期初本金。全期目标为回撤幅度不超过 25%，年化收益相对 C 组降幅不超过 2 个百分点。</p>"""


def discrimination(d: Row, runs: Runs) -> str:
    rows = []
    for k in ("R5", "M0", "M1", "M2", "M3", "M4", "M5", "M6", "M7"):
        x = runs[k, 8, 1]["diagnostics"]
        mean = x["first_mean_excess_r6"]
        rows.append(
            (
                k in ("M3", "M7"),
                [
                    k,
                    str(x["events"]),
                    str(x["first_observed"]),
                    str(x["first_positive"]),
                    pct(x["first_hit_rate"]),
                    str(x["first_recuts"]),
                    _pp(mean) if mean is not None else "—",
                ],
            )
        )
    audit = []
    for k, r in d["opportunities"].items():
        audit.append(
            (
                k == "M3",
                [
                    k,
                    *[
                        str(v)
                        for v in (
                            r["accepted"],
                            r["delayed"],
                            r["skipped"],
                            r["accepted_positive"],
                            r["accepted_nonpositive"],
                            r["deferred_positive"],
                            r["deferred_nonpositive"],
                        )
                    ],
                ],
            )
        )
    return f"""<h2>信号更少，判断是否更准？</h2>
    <p>把指数从模拟执行日收盘至随后第 20 个交易日收盘的收益为正，作为短期反转的检验指标。这只是一项事后检查，不能证实长期趋势已经转向。</p>
    <h3>各规则在自己的加仓日判断</h3>
    {_table("方案|上调次数|首次样本|指数上涨|上涨比例|十日再减|账户差值", rows)}
    <p class="note">上调次数包含同一段内多次调高至半仓以上。其余列只看每段首次上调且后面有 20 个交易日的样本。十日再减为其后十日内至少降仓一次的样本数。账户差值为 8 只账户同期平均净收益减 R6，单位为百分点。</p>
    <h3>固定 M0 的首次信号日，观察当时哪些机会被过滤</h3>
    {_table("方案|同日|推迟|跳过|同日后涨|同日未涨|延后或跳过后涨|延后或跳过未涨", audit)}
    <p>按同一个技术信号日衡量，推迟或跳过后上涨代表放弃了当时的上涨机会。上表按各方案实际试加日衡量，推迟后的信号可以有不同结果。</p>
    <aside>R6 采用压力降档，弱市内只提前回补到半仓。表内上调都是目标变化，实际买入受限价、停牌、可用现金、成交额和整手约束。</aside>
    <p class="note">账户差值从执行日收盘开始，排除该日开盘到收盘的变动，可能跨越原 R6 恢复日。详细数据见 events.csv 和 opportunities.csv。</p>"""


def cases(runs: Runs, tables: Tables) -> str:
    events = {
        (e["rule"], e["window_day"]): e
        for e in tables["events"]
        if e["mode"] in ("primary", "exploratory")
        and e["first"]
        and e["cost"] == 1
        and e["slots"] == 8
    }
    rows = []
    for (k, window), e in events.items():
        if k != "M0":
            continue
        val = events.get(("M2", window))
        both = events.get(("M3", window))
        rows.append(
            (
                bool(both and e["day"] != both["day"]),
                [
                    window,
                    e["day"],
                    pct(e["index_return_20"]),
                    val["day"] if val else "—",
                    both["day"] if both else "—",
                    pct(both["index_return_20"]) if both else "—",
                    _pp(both["excess_r6_20"]) if both and both["complete"] else "—",
                ],
            )
        )
    extra = []
    for (name, _), e in events.items():
        if name != "M7":
            continue
        extra.append(
            (
                e["day"].startswith("2020-02"),
                [
                    e["signal_day"],
                    e["day"],
                    f"{e['buy_cny']:,.0f}",
                    pct(e["index_return_20"]),
                    pct(e["index_low_20"]),
                    pct(e["strategy_return_20"]),
                    pct(e["r6_return_20"]),
                    _pp(e["excess_r6_20"]) if e["complete"] else "—",
                ],
            )
        )
    month = runs["R6", 8, 1]["months"].index("2020-02")
    outcomes = "　".join(
        f"{k} {_pct(runs[k, 8, 1]['monthly_returns'][month])}" for k in ("C", "R6", "M3", "M7")
    )
    return f"""<h2>在哪些弱市中，利率和估值改变了回补日期？</h2>
    <p>以 8 只账户为例。第一列为 V1 减仓执行日。列出 M0 有试加信号的窗口，横线表示没有提前加仓。着色行是 M3 延后执行的窗口。</p>
    {_table("减仓日|M0 执行|指数 20 日|M2 执行|M3 执行|指数 20 日|M3 差值", rows)}
    <p class="note">两列指数收益分别从 M0、M3 的执行日收盘开始。M2 仅增加估值过滤，M3 再增加利率。差值均为策略同期 20 日账户收益减 R6，单位为百分点。</p>
    <h3>事后探索 M7 的全部试加记录</h3>
    {_table("信号日|执行日|买入额|指数 20 日|期间最低|M7|R6|差值", extra)}
    <p class="note">买入额为当日全部模拟买入金额（元），含月度换股。期间最低取未来 20 个交易日收盘相对执行日收盘的最低指数收益。</p>
    <aside>2020 年 2 月整月账户净收益　{outcomes}</aside>"""


def split(d: Row, runs: Runs) -> str:
    tables = []
    for n in (5, 8):
        rows = []
        for name in d["names"]:
            r = runs[name, n, 1]
            cells = [name]
            for period in ("first", "second"):
                w = r[period + "_windows"]
                cells.extend(
                    [
                        _pct(r[period][RET]),
                        _pct(r[period][DD]),
                        str(w["early"]),
                        _pp(w["mean_vs_r6"]),
                    ]
                )
            rows.append((name in ("R6", "M3", "M7"), cells))
        tables.append(
            f"<h3>{n} 只上限</h3>"
            + _table("规则|前段年化|回撤|试加段|平均差|后段年化|回撤|试加段|平均差", rows)
        )
    return f"""<h2>前 60 个月和后 59 个月的结果是否一致？</h2>
    <p>2019 年 5 月为分界，持仓延续，各段峰值重新计算。试加段数只计在原 V1 弱市内提前上调到半仓以上的窗口。平均差是所在区间全部完整弱市窗口内相对 R6 的等权平均收益差，单位为百分点。</p>
    {"".join(tables)}
    <p class="note">筛选只用前段。两种上限各至少 3 段提前加仓，年化和窗口平均收益优于 R6，最大回撤较 C 收窄、较 R6 恶化不超过 2 个百分点，年化较 C 下降不超过 2 个百分点。后段仅供复核，整个开发期已有反复观察。</p>"""


def stability(d: Row, runs: Runs) -> str:
    rows = []
    by_mode = {(r["mode"], r["rule"], r["slots"]): r for r in d["runs"] if r["cost"] == 1}
    for n in (5, 8):
        for k in ("M3", "M4", "M5", "M7"):
            for mode, label in (
                ("default", "标准"),
                ("lag5", "利率滞后 5 日"),
                ("history24", "历史 24 月"),
                ("history60", "历史 60 月"),
            ):
                r = runs[k, n, 1] if mode == "default" else by_mode[mode, k, n]
                rows.append(
                    (
                        mode == "default",
                        [
                            f"{n} 只 · {k}",
                            label,
                            str(r["diagnostics"]["first_observed"]),
                            _pct(r[RET]),
                            _pct(r[DD]),
                            _pct(r["wealth_vs_r6"]),
                            _pct(r["without_feb2020"]),
                        ],
                    )
                )
    return f"""<h2>改变利率滞后和估值历史长度</h2>
    <p>标准使用前一股票交易日利率和此前最多 36 个月末的估值。每次只改变一个参数。相对列是期末财富除以同账户 R6 期末财富再减 1。末列在复合收益中同时剔除双方 2020 年 2 月的净收益。</p>
    {_table("方案|设定|样本|年化|回撤|相对 R6|剔除 2020-02", rows)}
    <p class="note">样本只计每个弱市窗口首次提前上调，且有 20 个后续交易日。M7 为观察到 2020 年 2 月错过反弹后追加的探索。单月剔除和参数敏感性不参与模型选择。</p>"""


def evidence(d: Row) -> str:
    pool = d["valuation"]["coverage"].values()
    names = [r["included"] for r in pool]
    proxy = sum(r["proxy_book"] for r in pool) / sum(names)
    definitions = "".join(
        f"<dt>{k}</dt><dd>{escape(label)}</dd>" for k, label in d["names"].items()
    )
    links = {
        "summary.csv": "汇总",
        "context.csv": "每日指标",
        "events.csv": "回补事件",
        "opportunities.csv": "过滤记录",
        "windows.csv": "窗口",
        "daily.csv": "日账",
        "orders.csv": "模拟委托",
        "transitions.csv": "调仓",
        "monthly.csv": "月收益",
        "manifest.json": "来源",
    }
    nav = "".join(f'<a href="{file}">{label}</a>' for file, label in links.items())
    return f"""<h2>从收盘判断到下一交易日开盘</h2>
    <dl>{definitions}</dl>
    <h3>技术触发与风险控制</h3>
    <p>弱市内保留 R6 的压力与恐慌降仓。已持半仓目标后，M0 至 M5 等待指数上涨、收盘不低于 5 日及 20 日均线、5 日均线高于 20 日均线、主板上涨占比至少 55%。符合各自过滤条件可试加至 75%，每段只有一次机会。跌破 20 日线下方 2% 退回半仓。M5 再次通过确认且收盘不低于 60 日线，可提前加满。</p>
    <p>M6、M7 单独测试压力后连续两天修复、至少一天放量普涨且第二天短线确认的情形。M7 还要求利率、估值和股债差同时通过。失守 5 日线下方 2% 退回半仓。R6 的更低风险上限优先，弱市结束后按 R6 恢复。</p>
    <h3>利率与估值的可见日期</h3>
    <p>利率三项中至少满足两项。1 周 Shibor 的 5 日均值不高于 20 日均值，1 年国债收益率不高于 20 个交易日前，10 年收益率高于 1 年。采用中国货币网与财政部历史曲线，均至少滞后一个股票交易日。历史导出缺少逐日首发与修订时间。</p>
    <p>年度 E/P 和 B/P 对各自历史的分位均值至少 50%，股债差为 E/P 减 10 年国债收益率，分位也要求至少 50%。分位只用此前 12 至 36 个月末。每月 {min(names)} 至 {max(names)} 家非金融主板研究池公司，{proxy:.1%} 的有效股票月使用代理权益。盈利含亏损，估值固定到下次月末。</p>
    <h3>使用边界</h3>
    <p class="note">FIN3083 历史研究归档含 CSMAR 及估值代理值。收盘确认，次日开盘模拟，佣金每侧 3 个基点且最低 5 元，滑点 5 个基点，卖出税沿用 C 组。历史修订、开盘排队、退市和公司行动资料可能不完整。2024 年 4 月以后的预留样本未参与，结果未授权交易。</p><nav>{nav}</nav>"""


def render(report: Row, tables: Tables) -> bytes:
    runs = {
        (r["rule"], r["slots"], r["cost"]): r
        for r in report["runs"]
        if r["mode"] in ("primary", "exploratory")
    }
    pages = [
        _page(1, "V3 · 相对表现", overview(report, runs)),
        _page(2, "收益与风险", performance(report, runs)),
        _page(3, "反转识别", discrimination(report, runs)),
        _page(4, "信号复盘", cases(runs, tables)),
        _page(5, "分段验证", split(report, runs)),
        _page(6, "稳健性", stability(report, runs)),
        _page(7, "数据与规则", evidence(report)),
    ]
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>V3 · 宏观环境、市场估值与减仓后回补</title>
    <style>{_CSS}{STYLE}</style></head><body><main>{"".join(pages)}</main></body></html>""".encode()
