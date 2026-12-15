"""Deterministic quant, risk and disposition. Text can explain but cannot promote a stock."""
# ruff: noqa: RUF001

from __future__ import annotations

from typing import Any

from ashare_decision_engine.features.entry_conditions import PERMISSIONS, RULES

type Row = dict[str, Any]
VERSION = "research-opinion.v1"
STATES = {
    "PAPER": "模拟建仓观察",
    "WAIT": "等待入场条件",
    "WATCH": "持续观察",
    "VETO": "风险回避",
    "UNVERIFIED": "证据不足",
}


def _fmt(x: object, unit: str = "") -> str:
    return "缺数" if x is None else f"{float(str(x)):.2f}{unit}"


def _range(row: Row) -> str:
    if row.get("score") is not None:
        return _fmt(row["score"])
    if row.get("low") is not None and row.get("high") is not None:
        return _fmt(row["low"]) + "–" + _fmt(row["high"])
    return "缺数"


def risk(
    report: Row, q: Row | None, funding: Row | None = None, documents: Row | None = None
) -> Row:
    """Independent shadow gate. This signature deliberately accepts no language-model result."""
    base = report["state"]
    if base not in {*STATES, "SPECIAL"}:
        raise ValueError("unknown quant state")
    veto = list(report["veto"])
    gaps = list(report["gaps"])
    watch = list(report["waiting"])
    if funding and funding["status"] == "CONFLICT":
        gaps.append("融资余额、融资买入额或五日净额核对有冲突")
    for item in (documents or {}).get("sources", []):
        verified = item.get("checks", {}).get("matches", {})
        if any(not m["match"] for m in verified.values()):
            gaps.append("公告原文与供应商累计金额不符，需复核冲突项")
    if base == "SPECIAL":
        gaps.insert(0, "行业需要专用估值与财务口径")
    if not q or not q["complete"]:
        gaps.append("最近财报的滚动指标或净资产不完整")
    if q:
        if "NONPOSITIVE_EQUITY" in q["issues"]:
            veto.append("最近一期归母权益不为正")
        if any(p["issues"] for p in q["points"]) or "INCOMPARABLE" in q["issues"]:
            gaps.append("财报身份、公告时间、勾稽或字段核对未通过")
        if "NEGATIVE_CFO" in q["issues"]:
            watch.append("近十二个月经营现金流为负，复核回款")
        if "NONPOSITIVE_PROFIT" in q["issues"]:
            watch.append("近十二个月归母净利润不为正，复核盈利持续性")
    if veto or base == "VETO":
        state = "VETO"
    elif gaps or base in {"UNVERIFIED", "SPECIAL"}:
        state = "UNVERIFIED"
    elif watch and base == "PAPER":
        state = "WAIT"
    else:
        state = base
    return dict(
        state=state,
        label=STATES[state],
        baseline=base,
        veto=veto,
        gaps=gaps,
        waiting=watch,
    )


def _quant(stock: Row, row: Row, market: Row, report: Row, q: Row | None) -> list[str]:
    value = report["value"]
    quality = {
        "PASS": "通过年报质量筛选，可继续研究",
        "FAIL": "年报质量筛选未通过",
        "EXCLUDED": "需使用行业专用模型",
    }.get(stock["status"], "质量证据不足")
    if q:
        y = q["yoy"]
        quality += f"。截至 {q['period']}，年内累计营收同比 {_fmt(y['revenue'], '%')}，归母净利同比 {_fmt(y['profit'], '%')}"
    else:
        quality += "。缺少最新一期的可比财报"
    if value["score"] is None or row.get("valuation") is None:
        pricing = "暂时无法判定相对估值"
    elif report["dailyC"]:
        pricing = "按当日市值进入行业估值前档"
    else:
        pricing = "按当日市值未进入行业估值前档"
    pricing += f"。综合价值 {_range(value)} 分"
    if q:
        pricing += f"，滚动市盈率 {_fmt(q['pe'], ' 倍')}，市净率 {_fmt(q['pb'], ' 倍')}"
    pricing += "。相对排序不能确定内在价值"
    score = market["score"]
    climate = (
        "缺少判断依据"
        if score is None
        else ("通过市场门槛" if score >= RULES["minMarket"] else "未通过市场门槛")
    )
    climate += (
        f"。市场 {_fmt(score)} / 100，门槛 {RULES['minMarket']}。"
        f"站上 20 日均线 {_fmt(market['breadth20'], '%')}，10 年中债 {_fmt(market['cn'], '%')}"
    )
    timing = report["timing"]
    a = report["activity"]
    flow = _fmt(a["netShare"], "%") if a["netShare"] is not None else "暂缺"
    entry = (
        f"量化状态为{STATES.get(report['state'], '行业专用')}。择时 {_range(timing)} 分，"
        f"下界门槛 {RULES['minTiming']}。五日大单净额占比{flow}，"
        f"滞后融资余额变化 {_fmt(a['marginChange'], '%')}"
    )
    return [quality, pricing, climate, entry]


def opinion(
    stock: Row,
    row: Row,
    market: Row,
    report: Row,
    q: Row | None,
    model: Row | None,
    funding: Row | None = None,
    documents: Row | None = None,
) -> Row:
    gate = risk(report, q, funding, documents)
    answers = _quant(stock, row, market, report, q)
    observations = []
    if funding and funding["net5"] is not None:
        answers[3] += f"。截至前一交易日，五日融资净买入 {funding['net5'] / 10000:,.2f} 万元"
        if funding["net5"] < 0:
            observations.append("此前五个交易日融资偿还额高于买入额。这一口径仅涉及融资交易")
    if (
        q
        and q["yoy"]["revenue"] is not None
        and q["yoy"]["profit"] is not None
        and q["yoy"]["revenue"] > 0
        and q["yoy"]["profit"] < 0
    ):
        observations.append("营收增长与归母净利下降并存，核对毛利率、非经常损益和合并范围")
    if q and q["yoy"]["cfo"] is not None and q["yoy"]["cfo"] < 0:
        observations.append(
            f"年内累计经营现金流同比 {_fmt(q['yoy']['cfo'], '%')}，核对回款与季节性"
        )
    if report["activity"]["marginChange"] is not None and report["activity"]["marginChange"] < 0:
        observations.append("滞后融资余额下降，不能单凭价格反弹推断资金回流")
    if report["activity"]["netShare"] is None:
        observations.append("五日大单净额证据不足，不推断流入或流出")
    if model:
        groups = model["groups"]
        signs = {
            label: sum(e["label"] == label for e in groups)
            for label in ("正向", "中性", "负向", "不确定")
        }
        description = "、".join(f"{n} 个{label}" for label, n in signs.items() if n)
        summary = f"共 {len(groups)} 个事件，{description}"
        # Give the user a concrete verification path without deriving a score from wording.
        leads = [g for g in groups if g.get("caution")]
        if leads:
            lead = next(
                (g for g in leads if g["label"] == "负向"),
                next((g for g in leads if g["label"] == "正向"), leads[0]),
            )
            summary += f"。{lead['caution']}"
            follow = [k for k in lead["follow"] if k != "公告原文"]
            if follow:
                summary += "。继续跟踪" + "、".join(follow[:3])
        answers.append(summary + "。缺少事前预期和兑现证据，无法判断是否已被价格反映")
    else:
        answers.append("尚无匹配本次证据的事件研判。无法判断预期差，未把缺失解读为中性")
    for row_doc in (documents or {}).get("sources", []):
        facts = row_doc.get("checks", {})
        if adjusted := facts.get("adjusted"):
            answers[0] += f"。公告披露同期扣非归母净利润同比 {float(adjusted['yoy']):+.2f}%"
        if facts.get("scopeNote"):
            answers[0] += "。报告提示合并报表范围变化，留意同比口径"
        if sales := facts.get("relatedSales"):
            answers[4] += (
                f"。关联交易公告列有{sales['actualYear']}年前{sales['actualMonths']}个月销售及服务发生额"
                f"与{sales['estimateYear']}年度预计金额，详见原文第{sales['page']}页"
            )
            observations.append(
                "关联交易按交易对方集团披露，已发生金额未经审计。年度预计额不能确认新增订单或子公司利润"
            )
        for exposure in facts.get("exposures", []):
            if not exposure["relatedTitles"]:
                continue
            amount = float(exposure["principalLimitCny"]) / 10000
            note = f"涉及{exposure['alias']}的担保公告中，授信本金上限 {amount:,.2f} 万元"
            answers[4] += f"。{note}，不能据此推断订单金额或已发生代偿"
            observations.append(f"{note}。跟踪实际担保余额及偿付情况")
    return dict(
        version=VERSION,
        **gate,
        answers=answers,
        challenges=observations,
        events=model["sha"] if model else None,
        newsWeight=0,
        **PERMISSIONS,
    )
