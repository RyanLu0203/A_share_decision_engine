"""Two independent evidence scores and explicit vetoes, strictly outside P8."""

# ruff: noqa: RUF001
from __future__ import annotations

import math
import re
from datetime import date
from statistics import median
from typing import Any

from ashare_decision_engine.data.research_review import MULTIPLE_TOLERANCE
from ashare_decision_engine.features.diagnosis_signals import MARKET_GAP, MIN_COVERAGE, MIN_PEERS

type Row = dict[str, Any]

VALUE = {"valuation": 35, "quality": 30, "growth": 20, "climate": 15}
# News has no admitted weight. The other 90 points retain their proposed ratios.
TIMING = {"trend": 30, "market": 25, "participation": 8, "margin": 6, "orders": 6, "sector": 15}
RULES: Row = {
    "version": "stock-review.research.v1.2",
    "value": VALUE,
    "timing": TIMING,
    "newsWeight": 0,
    "minValue": 70,
    "minTiming": 65,
    "minTech": 60,
    "minMarket": 40,
    "minMedianAmount": 30_000_000,
    "minCloseSources": 2,
    "multipleTolerance": float(MULTIPLE_TOLERANCE),
    "capToleranceCny": 0.01,
    "maxMonthAge": 31,
    "maxStretch": 10,
    "maxRsi": 80,
    "maxDailyMove": 9.8,
    "minimumTimingWeight": 84,
    "minPeers": MIN_PEERS,
    "minCoverage": MIN_COVERAGE,
    "minMarketYieldSpread": MARKET_GAP,
    "marginRange": 5,
    "orderRange": 10,
}
_EVENT = re.compile(
    r"被立案|立案调查|退市|违约|审计意见|风险警示|行政处罚|重大诉讼|立案告知|非标意见|债务逾期|暂停上市|财务造假|重大违法"
)
PERMISSIONS = {
    "actionable": False,
    "execution_authorized": False,
    "policy_use_authorized": False,
    "historical_signal_authorized": False,
}


def weighted(parts: Row, weights: dict[str, int]) -> Row:
    if set(parts) != set(weights) or any(w <= 0 for w in weights.values()):
        raise ValueError("inconsistent weights")
    total = sum(weights.values())
    contributed = 0.0
    known = 0
    for name, w in weights.items():
        v = parts[name]
        if v is None:
            continue
        if type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 100:
            raise ValueError("score outside range")
        known += w
        contributed += w * v
    return dict(
        parts=parts,
        known=known,
        total=total,
        score=contributed / total if known == total else None,
        low=contributed / total if known else None,
        high=(contributed + 100 * (total - known)) / total if known else None,
    )


def _scale(change: float, limit: float) -> float:
    return min(100.0, max(0.0, 50 + 50 * change / limit))


def activity(row: Row, detail: Row | None) -> Row:
    data = detail or {}
    bars = data.get("bars", {})
    days = data.get("days", [])
    flow = data.get("flow", {})
    margin = data.get("margin", {})
    participation = margin_score = orders = None
    median_amount = share = short_change = main = net_ratio = ratio = None
    differences = []
    for when, expected in zip(days, row["last20"] if days else [], strict=True):
        if when in bars and expected is not None and float(bars[when]["close_cny"]) != expected:
            differences.append(when)
    if len(days) == 20 and all(bars.get(d, {}).get("amount_cny") for d in days):
        amounts = [float(bars[d]["amount_cny"]) for d in days]
        median_amount = median(amounts)
        ratio = amounts[-1] / median_amount
        recent = amounts[-5:]
        changes = row["recentChanges"]
        if None not in changes and not differences:
            share = (
                100
                * sum(
                    a * (1 if c > 0 else 0.5 if c == 0 else 0)
                    for a, c in zip(recent, changes, strict=True)
                )
                / sum(recent)
            )
            # Multiplying a sum by 100 before division can round a true 100% up one ULP.
            if share == math.nextafter(100.0, math.inf):
                share = 100.0
            participation = share
        if set(flow) == set(days[-5:]):
            main = sum(float(flow[d]["main_net_cny"]) for d in days[-5:])
            net_ratio = 100 * main / sum(recent)
            if abs(net_ratio) <= 100:
                orders = _scale(net_ratio, RULES["orderRange"])
    if margin:
        a, b = (margin[d]["values"].get("financing_balance_cny") for d in (days[-5], days[-2]))
        if a is not None and b is not None and float(a) > 0:
            short_change = 100 * (float(b) / float(a) - 1)
            margin_score = _scale(short_change, RULES["marginRange"])
    return dict(
        participation=participation,
        margin=margin_score,
        orders=orders,
        medianAmount=median_amount,
        amountRatio=ratio,
        share=share,
        marginChange=short_change,
        net5=main,
        netShare=net_ratio,
        closeDifferences=differences,
        volumeSessions=len(bars),
        flowSessions=len(flow),
    )


def _check_detail(row: Row, market: Row, detail: Row) -> list[str]:
    if (
        detail["symbol"] != row["symbol"]
        or detail["trade_date"] != market["day"]
        or detail["days"] != market["days"][-20:]
    ):
        raise ValueError("incompatible stock or sessions")
    fields = detail["fields"]
    blocked = []
    close = fields.get("close_cny", {})
    if len(set(close.get("support", []))) < RULES["minCloseSources"]:
        blocked.append("收盘价独立来源不足两家")
    if detail["status"] == "UNAVAILABLE":
        blocked.append("本轮逐股数据不可用")
    if detail["conflicts"] or detail["status"] == "CONFLICT":
        blocked.append("单股核对有冲突，争议字段已隔离")
    for column, name, label, eps in (
        ("close_cny", "close", "收盘价", 0.0),
        ("total_market_cap_cny", "cap", "市值", RULES["capToleranceCny"]),
        ("pe_ttm", "pe", "市盈率", RULES["multipleTolerance"]),
        ("pb_mrq", "pb", "市净率", RULES["multipleTolerance"]),
        ("cn_10y_pct", "cn", "国债收益率", 1e-6),
    ):
        ref = market["cn"] if name == "cn" else row[name]
        if column in fields and ref is not None and abs(float(fields[column]["value"]) - ref) > eps:
            blocked.append(f"逐股{label}与市场样本不符")
    if detail["disclosures"] is None:
        blocked.append("七日公告索引未核对")
    elif any(_EVENT.search(event["title"]) for event in detail["disclosures"]):
        blocked.append("公告标题触发风险词，需人工核对原文")
    return blocked


def evaluate(base: Row, row: Row, sector: Row, market: Row, month: str, detail: Row | None) -> Row:
    """Evaluate a fixed dated observation. Unavailable terms contribute a range, never zero."""
    if row["symbol"] != base["id"]:
        raise ValueError("mixed symbols")
    age = (date.fromisoformat(market["day"]) - date.fromisoformat(month)).days
    if age < 0:
        raise ValueError("future month in research detail")
    tech = row["tech"]
    checks = _check_detail(row, market, detail) if detail else ["尚未完成单股多源核对"]
    flows = activity(row, detail)
    value = weighted(
        dict(
            valuation=row["valuation"],
            quality=base["score"],
            growth=row["growth"],
            climate=sector["climate"],
        ),
        VALUE,
    )
    timing = weighted(
        dict(
            trend=tech["score"] if tech else None,
            market=market["score"],
            participation=flows["participation"],
            margin=flows["margin"],
            orders=flows["orders"],
            sector=sector["momentum"],
        ),
        TIMING,
    )
    veto = []
    gaps = list(row["issues"])
    if row["suspended"] or row["riskLabel"]:
        veto.append("交易状态或风险标识未过关")
    if base["status"] == "FAIL":
        veto.extend(
            msg
            for k, msg in (
                ("cfo", "经营现金流不为正"),
                ("accruals", "应计比率高于同行 P80"),
                ("leverage", "资产负债率高于同行 P80"),
            )
            if base["checks"][k] is False
        )
        if not veto:
            veto.append("未通过财务门槛")
    if base["status"] not in {"PASS", "FAIL", "EXCLUDED"} or (
        base["status"] == "PASS"
        and any(base["checks"].get(k) is not True for k in ("cfo", "accruals", "leverage"))
    ):
        gaps.append("财务门槛证据不全")
    if base["flags"]:
        gaps.extend(base["flags"])
    if age > RULES["maxMonthAge"]:
        gaps.append("月度股票池超过 31 日，须更新")
    if flows["netShare"] is not None and abs(flows["netShare"]) > 100:
        gaps.append("五日资金净额超过同期成交额，需核对口径")
    if flows["closeDifferences"]:
        gaps.append("二十日收盘价存在跨源差异")
    if flows["medianAmount"] is not None:
        if flows["medianAmount"] < RULES["minMedianAmount"]:
            veto.append("二十日成交额中位数低于 3,000 万元")
    elif detail:
        gaps.append("成交额历史不足二十日")
    if not tech:
        gaps.append("缺少连续六十日涨跌幅")
    if market["score"] is None:
        gaps.extend(market["issues"] or ["市场环境证据不全"])
    if sector["momentum"] is None:
        gaps.append("行业动量的可比样本不足")
    if value["score"] is None:
        gaps.append("估值、质量、成长或行业数据不全")
    if detail and timing["known"] < RULES["minimumTimingWeight"]:
        gaps.append(
            f"择时证据可核 {timing['known']} / {timing['total']} 份，至少需要 {RULES['minimumTimingWeight']} 份"
        )
    gaps = list(dict.fromkeys(gaps + checks))
    waiting = []
    if not base["selected"]:
        waiting.append("月末未入 C 组估值前档")
    if not row["selected"]:
        waiting.append("按当日市值重算未入行业前档")
    if value["score"] is not None and value["score"] < RULES["minValue"]:
        waiting.append("投资价值未达到 70 分")
    if tech:
        if not tech["checks"][0] or not tech["checks"][1]:
            waiting.append("等待收盘和五日均线均回到二十日均线以上")
        if tech["score"] < RULES["minTech"]:
            waiting.append("等待至少三项趋势条件成立")
        if tech["stretch"] > RULES["maxStretch"] or (
            tech["rsi"] is not None and tech["rsi"] >= RULES["maxRsi"]
        ):
            waiting.append("短线过热，等待偏离与 RSI 回落")
    if row["daily"] is not None and abs(row["daily"]) >= RULES["maxDailyMove"]:
        waiting.append("当日波动过大，需另核成交可行性")
    if market["score"] is not None and market["score"] < RULES["minMarket"]:
        waiting.append("市场环境低于 40 分")
    if timing["low"] is not None and timing["low"] < RULES["minTiming"]:
        waiting.append("择时分下界未达到 65 分")
    if veto:
        state = "VETO"
    elif base["status"] == "EXCLUDED":
        state = "SPECIAL"
    elif gaps:
        state = "UNVERIFIED"
    elif waiting:
        state = (
            "WAIT"
            if base["selected"] and row["selected"] and value["score"] >= RULES["minValue"]
            else "WATCH"
        )
    else:
        state = "PAPER"
    return dict(
        state=state,
        version=RULES["version"],
        value=value,
        timing=timing,
        activity=flows,
        veto=veto,
        gaps=gaps,
        waiting=waiting,
        monthlyC=bool(base["selected"] and base["status"] == "PASS"),
        dailyC=bool(row["selected"] and base["status"] == "PASS"),
        **PERMISSIONS,
    )
