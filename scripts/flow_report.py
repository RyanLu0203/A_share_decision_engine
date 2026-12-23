"""Printable, offline charts and paired execution audit for the V4 development study."""

# Chinese typography in report prose.
# ruff: noqa: RUF001
from __future__ import annotations

from html import escape
from math import ceil
from statistics import fmean, median
from typing import Any

from timing_report import _CSS, _page, _pct, _pp, _table

from ashare_decision_engine.backtest.flow_recovery import CANDIDATES, NAMES

type Row = dict[str, Any]
type Tables = dict[str, list[Row]]
type Runs = dict[tuple[str, int, int], Row]
COLORS = {"F2": "#007563", "F4": "#b3591c", "F6": "#5253a6"}
FOCUS = ("F0", *CANDIDATES)


def pct(x: float | None) -> str:
    return "—" if x is None else _pct(x)


def chart(runs: Runs, n: int) -> str:
    """Compounded wealth ratios on the identical 119 month-end grid."""
    ref = runs["R6", n, 1]
    base = ref["monthly_returns"]
    lines = {}
    for k in COLORS:
        r = runs[k, n, 1]
        if r["months"] != ref["months"]:
            raise ValueError("unmatched month labels")
        series = [1.0]
        for a, b in zip(r["monthly_returns"], base, strict=True):
            series.append(series[-1] * (1 + a) / (1 + b))
        lines[k] = [100 * (v - 1) for v in series]
    cap = max(1, ceil(max(abs(v) for values in lines.values() for v in values)))

    def x(i: int) -> float:
        return 48 + 682 * i / len(base)

    def y(change: float) -> float:
        return 79 - 60 * change / cap

    items = []
    for v in (-cap, 0, cap):
        items.append(
            f'<path d="M48 {y(v)}H730" stroke="{("#8198a0" if v == 0 else "#d6e1e6")}"/><text x="38" y="{y(v) + 4}" text-anchor="end">{v}%</text>'
        )
    for i in (1, 36, 60, 84, len(base)):
        label = escape(ref["months"][i - 1])
        items.append(f'<text x="{x(i)}" y="162" text-anchor="middle">{label}</text>')
    items.append(f'<path d="M{x(60)} 15V143" stroke="#90a2ac" stroke-dasharray="3 4"/>')
    for k in ("F6", "F4", "F2"):
        pts = " ".join(f"{x(i):.2f},{y(v):.2f}" for i, v in enumerate(lines[k]))
        dash = "4 3" if k == "F2" else "none"
        width = 3.6 if k == "F6" else 2
        items.append(
            f'<polyline stroke="{COLORS[k]}" fill="none" stroke-dasharray="{dash}" stroke-width="{width}" points="{pts}"/>'
        )
    legend = "　".join(
        f'<span style="color:{color}">{k}　{lines[k][-1]:+.2f}%</span>'
        for k, color in COLORS.items()
    )
    return f'<figure><figcaption><span>{n} 只上限</span><span>{legend}</span></figcaption><div class="scroll"><svg viewBox="0 0 764 173" class="chart" role="img" aria-label="{n} 只账户相对 R6 的累计财富差" font-size="12" fill="#526b7b">{"".join(items)}</svg></div></figure>'


def overview(d: Row, p: Runs) -> str:
    f = p["F2", 8, 1]
    a = f["diagnostics"]
    passing = "、".join(d["selection"]["eligible"])
    verdict = passing + " 通过首段筛选。" if passing else "六组候选均未通过前 60 个月的筛选。"
    depth = f"回撤{'加深' if f['dd_relief_r6'] < 0 else '减轻'}"
    before = p["F0", 8, 1]["diagnostics"]
    after = p["F4", 8, 1]["diagnostics"]
    return f"""<h1>成交回暖能否帮助减仓后加回？</h1>
    <p class="note">市场情绪与资金行为 V4　·　2014 年 5 月至 2024 年 3 月　·　10 万元起始资金</p>
    <p>保留 C 组月末持股名单、R6 压力降仓和 V3 利率与估值判断。在持续弱势中，比较等候原信号与提前从半仓试加到 75% 的结果。</p>
    <div class="cards"><div>F2 · 8 只年化差<b>{_pp(f["annual_delta_r6"])} 个百分点</b></div>
    <div>相对 R6 {depth}<b>{100 * abs(f["dd_relief_r6"]):.2f} 个百分点</b></div>
    <div>20 日指数上涨<b>{a["positive"]} / {a["observed"]} 次</b></div></div>
    <p><strong>{verdict}</strong>保留 R6 作为研究参照。以下重点拆解 F2 成交方向、F4 融资扩张和 F6 多项确认。全期观察只用于解释，不能据此改选。</p>
    <h3>同样本金下，相对 R6 的累计财富差</h3>
    {chart(p, 5)}{chart(p, 8)}
    <p class="note">月末净值比减一，零线上方表示累计领先。虚线为前 60 个月分界。F2 为绿色虚线，F4 为棕色，F6 为紫色，路径相同处有重叠。图例标明终点。</p>
    <h3>回补速度与收益集中度</h3>
    <p>8 只账户中，F0 发出 {before["events"]} 次试加信号，随后 10 日内有 {before["recuts"]} 次再减仓。加入 F2 成交确认后为 {a["recuts"]}/{a["events"]}。要求融资余额增长的 F4 为 {after["recuts"]}/{after["events"]}，但相对 R6 年化收益差为 {_pp(p["F4", 8, 1]["annual_delta_r6"])} 个百分点。</p>
    <p>8 只账户若从月度复利中剔除 2020 年 2 月，F2 的相对财富差从 {_pct(f["wealth_vs_r6"])} 变为 {_pct(f["without_feb2020"])}。该检验保留原成交路径，单独检查收益对某个月的依赖。</p>
    <p class="note">全程为重复使用的开发样本，2024 年 4 月起的预留期未打开。没有修改默认仓位或授权交易。</p>"""


def performance(d: Row, p: Runs) -> str:
    rows = []
    for k, name in NAMES.items():
        fields = [k + "　" + name]
        for n in (5, 8):
            r = p[k, n, 1]
            fields.extend(
                [_pct(r["annualized_return"]), _pct(r["max_drawdown"]), _pp(r["annual_delta_r6"])]
            )
        rows.append((k in ("R6", "F2"), fields))
    compare = _table("规则|5 只年化|回撤|年化差|8 只年化|回撤|年化差", rows)
    trial = []
    for k in FOCUS:
        q = p[k, 8, 1]["diagnostics"]
        s = p[k, 8, 1]["all_windows"]
        trial.append(
            (
                k == "F2",
                [
                    k,
                    str(q["events"]),
                    f"{q['positive']}/{q['observed']}",
                    str(q["recuts"]),
                    pct(q["mean_excess_r6"]),
                    f"{s['wins']}/{s['count']}",
                    pct(s["mean_vs_r6"]),
                ],
            )
        )
    return f"""<h2>相同选股与成交约束下的净收益</h2>
    <p>每组固定月末名单，在下个交易日开盘模拟成交。年化差为相对同容量 R6 的年化收益差，单位为百分点。回撤列取每日账户净值的最大回撤。</p>
    {compare}
    <h3>8 只账户的反转信号和完整减仓窗口</h3>
    {_table("规则|试加次数|指数上涨|再减仓|20 日超额|窗口胜数|窗口超额", trial)}
    <p>指数上涨和账户平均超额均从执行日收盘算至随后第 20 个交易日收盘。再减仓表示随后 10 个交易日内目标仓位至少下调一次。次数要结合试加总数看。</p>
    <p>另按共同的 60 日均线弱势区间评估，覆盖所有 {p["R6", 8, 1]["all_windows"]["count"]} 次完整减仓窗口，含没有提前试加的窗口。窗口超额为每段账户收益减 R6 收益的等权均值。多次试验和重叠持有期限制统计推断。</p>
    <p class="note">C 为原选股基准，V1 为指数均线半仓，M0 与 M3 采用较慢的技术确认，M7 为 V3 的事后探索。{d["verified_account_days"]:,} 个旧账户日均已核对。</p>"""


def opportunities(d: Row, t: Tables) -> str:
    rows = []
    for k in CANDIDATES:
        r = d["opportunities"][k]
        rows.append(
            (
                k == "F2",
                [
                    k,
                    *[
                        str(r[key])
                        for key in (
                            "accepted",
                            "delayed",
                            "skipped",
                            "accepted_positive",
                            "deferred_positive",
                            "deferred_nonpositive",
                        )
                    ],
                ],
            )
        )
    trials = {(r["rule"], r["cut_day"]): r for r in t["execution"] if r["slots"] == 8}
    audit = []
    for r in t["opportunities"]:
        if r["rule"] != "F2":
            continue
        a = trials.get(("F2", r["window_day"]))
        audit.append(
            (
                r["technical_day"].startswith("2020-02"),
                [
                    r["technical_day"],
                    r["trial_day"] or "跳过",
                    pct(r["index_return_20_at_technical"]),
                    pct(r["index_return_20_at_trial"]),
                    str(a["lead_sessions"]) if a else "—",
                    _pp(a["weight_difference"]) if a else "—",
                    pct(a["including_execution_excess_r6"]) if a else "—",
                ],
            )
        )
    return f"""<h2>等候资金确认，错过了哪些反弹？</h2>
    <p>先固定每轮 F0 首次可执行日，再区分同日接受、延后、整轮跳过。末三列按原日后 20 个交易日的指数涨跌分类。推迟与跳过合称暂缓。</p>
    {_table("规则|接受|延后|跳过|接受且涨|暂缓后涨|暂缓未涨", rows)}
    <h3>逐次对照 · 8 只账户的 F2 放量与成交方向</h3>
    {_table("F0 执行日|F2 执行日|原日后涨跌|试加后涨跌|提前天数|仓位差|账户超额", audit)}
    <p>提前天数为距离原均线恢复满仓的交易日数。仓位差按 F2 与 R6 执行日收盘的实际股票权重相减，单位为百分点。两列指数涨跌均从各自执行日收盘起计算。</p>
    <p class="note">账户超额从试加信号日收盘起，算到执行日之后第 20 个交易日收盘，包含执行当日收益及成本。该列与上页的起点不同。指数上涨不保证账户相对 R6 获利。</p>"""


def split(p: Runs, t: Tables) -> str:
    body = ""
    for n in (5, 8):
        rows = []
        for k in FOCUS:
            r, b = p[k, n, 1], p["R6", n, 1]
            fields = [k]
            for part in ("first", "second"):
                w = r[part + "_windows"]
                fields.extend(
                    [
                        f"{w['early']}/{w['count']}",
                        _pp(r[part]["annualized_return"] - b[part]["annualized_return"]),
                        pct(w["mean_vs_r6"]),
                    ]
                )
            rows.append((k == "F2", fields))
        body += f"<h3>{n} 只上限</h3>" + _table(
            "规则|前段试加|年化差|窗口超额|后段试加|年化差|窗口超额", rows
        )
    execution = []
    for k in COLORS:
        for n in (5, 8):
            a = [r for r in t["execution"] if r["rule"] == k and r["slots"] == n]
            complete = [
                r["including_execution_excess_r6"]
                for r in a
                if r["including_execution_excess_r6"] is not None
            ]
            leads = [r["lead_sessions"] for r in a if r["lead_sessions"] is not None]
            execution.append(
                (
                    k == "F2",
                    [
                        f"{k} · {n} 只",
                        f"{sum(r['buy_cny'] > 0 for r in a)}/{len(a)}",
                        f"{median(leads):g}" if leads else "—",
                        _pp(fmean(r["weight_difference"] for r in a)) if a else "—",
                        f"{sum(v > 0 for v in complete)}/{len(complete)}",
                        pct(fmean(complete) if complete else None),
                    ],
                )
            )
    return f"""<h2>时间切分与成交核验</h2>
    <p>2019 年 5 月之前的 60 个月用于筛选，随后 59 个月描述稳定性。试加栏按完整弱市窗口计数。年化差为相对 R6 的百分点差，窗口超额为每段弱市相对 R6 的平均收益差。</p>
    {body}
    <p class="note">两种容量须在前段各提前回补至少 3 次，年化和窗口平均收益超过 R6，年化落后 C 不超过 2 个百分点，回撤浅于 C 且较 R6 加深不超过 2 个百分点。另查全期回撤不超过 25% 与年化容忍度，后段不参与改选。</p>
    <h3>执行日及其后 20 个交易日 · 共 21 日</h3>
    {_table("规则与上限|当日买入|提前中位天数|平均仓位差|跑赢 R6|平均超额", execution)}
    <p class="note">买入包括当日月度换股。平均仓位差为执行日收盘股票权重相对 R6 的百分点差。账户路径的持仓和现金会延续，超额包含原组合差异，无法单独归因于一笔订单。</p>"""


def stability(d: Row, p: Runs) -> str:
    alt = {(r["mode"], r["rule"], r["slots"]): r for r in d["runs"]}
    checks = d["margin_receipt"]["offline_comparison"]
    stress = []
    months = []
    for n in (5, 8):
        for k in ("F2", "F4", "F5", "F6"):
            a = p[k, n, 1]
            stress.append(
                (
                    k == "F2",
                    [
                        f"{k} · {n} 只",
                        _pp(a["annual_delta_r6"]),
                        _pp(p[k, n, 2]["annual_delta_r6"]),
                        *[
                            _pp(alt[m, k, n]["annual_delta_r6"]) if (m, k, n) in alt else "—"
                            for m in ("rates_lag5", "margin_lag5", "net_proxy")
                        ],
                    ],
                )
            )
            ci = a["paired_r6"]
            months.append(
                (
                    k == "F2",
                    [
                        f"{k} · {n} 只",
                        _pct(a["wealth_vs_r6"]),
                        _pct(a["without_feb2020"]),
                        a["best_month"],
                        _pct(a["without_best"]),
                        f"{ci['ci95_low']:.3%} 至 {ci['ci95_high']:.3%}",
                    ],
                )
            )
    return f"""<h2>换一个披露时钟，结论是否还成立？</h2>
    <p>各列为相对同成本 R6 的年化收益差，单位为百分点。每次只改一个条件。融资相关测试仅覆盖使用融资信号的规则。</p>
    {_table("规则与上限|主实验|双倍成本|利率滞后 5 日|融资滞后 5 日|买入减偿还", stress)}
    <p>末列将融资确认改为融资买入额减偿还额为正，同样要求单日、累计 3 日同时达标。深市 {checks["shenzhen_pairs"]:,} 对连续交易日中，这一差额与余额变化有 {checks["shenzhen_net_differs_from_change"]} 对不同。两者重合时无法独立验证净买入。</p>
    <h3>剔除单月后的累计财富差</h3>
    {_table("规则与上限|全期|去掉 2020-02|最佳月|去掉最佳月|月均差 95% 区间", months)}
    <p>最佳月按策略与 R6 的月度财富比最高值选取。剔除时从累计乘积中拿掉该月，不重跑账户。该指标与上表的年化收益差含义不同。</p>
    <p class="note">月均收益差基于 119 对月回报，采用 Newey–West 标准误和 3 阶滞后。区间没有校正多次试验。数种信号触发日相同，观察次数有限，无法把单次反弹解释为稳定的预测优势。</p>"""


def sources(d: Row, t: Tables) -> str:
    a = d["margin_receipt"]["audit"]
    sh = d["margin_receipt"]["offline_comparison"]["shanghai_disagreements"]
    s = d["sentiment"]
    sector = d["sectors"]
    v = list(d["valuation"]["coverage"].values())
    proxy = sum(x["proxy_book"] for x in v) / sum(x["included"] for x in v)
    links = "".join(f'<a href="{k}.csv">{k}</a>' for k in t)
    hashes = " · ".join(
        f"{k} {escape(d['source_sha256'][k][:14])}"
        for k in ("database", "macro", "rates", "margin")
    )
    return f"""<h2>复算所需的信号、时钟与来源</h2>
    <h3>从月末选股到次日开盘</h3>
    <p>C 组在各入选行业的三项估值前 20% 中，取通过财务质量筛选的估值首位。H00906 中证 800 全收益指数进入 60 日均线弱势区间后，R6 先降至半仓或更低。只有已处于半仓且 R6 仍允许半仓时，才会考虑 F0。每轮最多试加到 75% 一次。指数跌破 5 日均线下方 2% 后回到半仓，压力和恐慌降仓优先。原弱势结束再恢复满仓。</p>
    <p>F0 要求指数收涨且站上或触及 5 日均线，主板上涨家数占比至少 55%。V3 还要求 1 周 Shibor 短均值不高于长均值、1 年国债利率不高于 20 日前、10 年高于 1 年三项中至少两项成立。研究池年度 E/P 与 B/P 各自历史分位的均值至少 50%，只用此前 12 至 36 个月。</p>
    <h3>四个单项条件与两种组合</h3>
    <dl><dt>F1</dt><dd>有效涨跌停覆盖率至少 95%，涨停多于跌停，触及涨停后未封住的比例不超过一半。无触及时不确认。</dd>
    <dt>F2</dt><dd>当日成交额至少达到此前 20 日均值，最近 3 日上涨股累计成交额超过下跌股。成交方向仅反映交易活跃度。</dd>
    <dt>F3</dt><dd>上月末有公告依据的主板非金融成员。每天至少 5 家成交的行业中，上涨股成交额占优的行业比例取 3 日均值，至少 55% 通过。</dd>
    <dt>F4</dt><dd>沪深市场融资余额相对 1 日前和 3 日前均增长。包含合资格基金，范围大于本组合。利率、融资均至少滞后 1 个股票交易日。</dd>
    <dt>F5</dt><dd>融资必须通过，其余三项至少两项通过。F6 接受任意三项。缺失项不计票。</dd></dl>
    <h3>数据覆盖及限制</h3>
    <p>主板实际成交样本 {s["observations"]:,} 条，取自 FIN3083 历史归档。{s["minimum_limit_coverage_date"]} 限价覆盖仅 {s["minimum_limit_coverage"]:.2%}。行业每日覆盖 {sector["minimum_industries"]} 至 {sector["maximum_industries"]} 个。估值有效股票月中 {proxy:.1%} 使用代理权益。利率取中国货币网与财政部中债曲线。</p>
    <p>上海采用上交所日汇总，与东方财富逐日对比 {a["shanghai_checked"]:,} 天，余额、买入、偿还分别有 {sh["balance"]}、{sh["bought"]}、{sh["repaid"]:,} 天不同，保留官方值。深圳采用东方财富深市日汇总，深交所抽核 {len(a["szse_spot_balance_buy_gaps_cny"])} 天余额和买入额。重取历史数据缺少原始版本时间。情绪只含市场行为，未引入新闻评分。</p>
    <p class="note">本地历史库含 CSMAR。次日开盘模拟，佣金单边 3 个基点且最低 5 元，滑点 5 个基点，整手、卖出税与交易限制沿用 C。公司行动与退市记录可能不完整。仅限研究。</p>
    <small>{hashes}</small><nav>{links}<a href="manifest.json">完整收据</a></nav>"""


def render(report: Row, tables: Tables) -> bytes:
    p = {(r["rule"], r["slots"], r["cost"]): r for r in report["runs"] if r["mode"] == "primary"}
    pages = [
        _page(1, "V4 · 研究结论", overview(report, p)),
        _page(2, "收益与回撤", performance(report, p)),
        _page(3, "反转识别", opportunities(report, tables)),
        _page(4, "分段与成交", split(p, tables)),
        _page(5, "稳健性", stability(report, p)),
        _page(6, "数据与规则", sources(report, tables)),
    ]
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>V4 · 市场情绪与资金行为</title>
    <style>{_CSS}small{{overflow-wrap:anywhere}}@media print{{figure{{margin-top:6px}}}}</style>
    </head><body><main>{"".join(pages)}</main></body></html>""".encode()
