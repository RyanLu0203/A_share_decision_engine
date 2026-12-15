"""Annual non-financial quality diagnostics. Value ranks never determine the peer set."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Any

from ashare_decision_engine.features.quality_inputs import (
    BALANCE_TOLERANCE_CNY,
    Amounts,
    Parsed,
    reconcile,
)
from ashare_decision_engine.features.valuation import POLICY as VALUE_POLICY
from ashare_decision_engine.features.valuation import _twice_midrank

_MIN = VALUE_POLICY.minimum_peers_including_self
_DIRECTIONS = {"roe": 1, "accruals": -1, "leverage": -1, "margin_volatility": -1}
_LIMITS = ("accruals", "leverage")
POLICY = {
    "version": "industry-quality.fy.v1",
    "minimum_peers_including_self": _MIN,
    "maximum_year_end_age_days": VALUE_POLICY.maximum_year_end_age_days,
    "balance_tolerance_cny": BALANCE_TOLERANCE_CNY,
    "screen": ["cfo > 0", "accruals <= P80", "leverage <= P80"],
    "percentile": "linear inclusive",
    "score": "equal-weight midrank, 0-100",
    "directions": _DIRECTIONS,
    "history_years": 3,
}


def _positive_mean(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    return (a + b) / 2 if a is not None and b is not None and min(a, b) > 0 else None


def _metrics(years: list[Amounts], issues: list[str]) -> dict[str, Decimal | None]:
    now, prior, _ = years
    cfo, profit = now.get("cfo"), now.get("net_profit")
    equity = _positive_mean(now.get("equity"), prior.get("equity"))
    assets = _positive_mean(now.get("assets"), prior.get("assets"))
    margins = [
        y["net_profit"] / y["revenue"]
        for y in years
        if "net_profit" in y and y.get("revenue", 0) > 0
    ]
    volatility = None
    if len(margins) == 3:
        mean = sum(margins, Decimal(0)) / 3
        volatility = (sum(((m - mean) * (m - mean) for m in margins), Decimal(0)) / 3).sqrt()
    if profit is not None and profit <= 0:
        issues.append("NONPOSITIVE_CONSOLIDATED_PROFIT")
    if "profit" in now and now["profit"] <= 0:
        issues.append("NONPOSITIVE_PARENT_PROFIT")
    if any("equity" in y and y["equity"] <= 0 for y in (now, prior)):
        issues.append("NONPOSITIVE_PARENT_EQUITY")
    if "liabilities" in now and now["liabilities"] < 0:
        issues.append("NEGATIVE_LIABILITIES")
    if all("cfo" in y and "net_profit" in y for y in (now, prior)) and (
        now["net_profit"] > prior["net_profit"] and now["cfo"] < prior["cfo"]
    ):
        issues.append("PROFIT_UP_CASH_DOWN")
    total_profit = sum((y["net_profit"] for y in years if "net_profit" in y), Decimal(0))
    return {
        "cfo": cfo,
        "net_profit": profit,
        "parent_profit": now.get("profit"),
        "roe": now["profit"] / equity if equity and "profit" in now else None,
        "roic": now["roic_pct"] / 100 if "roic_pct" in now else None,
        "leverage": now["liabilities"] / now["assets"]
        if now.get("assets", 0) > 0 and now.get("liabilities", -1) >= 0
        else None,
        "accruals": (profit - cfo) / assets
        if profit is not None and cfo is not None and assets
        else None,
        "margin_volatility": volatility,
        "gross_margin": (now["revenue"] - now["cost"]) / now["revenue"]
        if now.get("revenue", 0) > 0 and "cost" in now
        else None,
        "cash_conversion": cfo / profit
        if cfo is not None and profit is not None and profit > 0
        else None,
        "cash_conversion_3y": sum((y["cfo"] for y in years), Decimal(0)) / total_profit
        if total_profit > 0 and all("cfo" in y and "net_profit" in y for y in years)
        else None,
    }


def _p80(values: list[Decimal]) -> Decimal | None:
    if len(values) < _MIN:
        return None
    values.sort()
    i, remainder = divmod(4 * (len(values) - 1), 5)
    return values[i] + (values[i + 1] - values[i]) * remainder / 5


def _screen_group(group: list[dict[str, Any]]) -> None:
    samples = {k: [r["metrics"][k] for r in group if r["metrics"][k] is not None] for k in _LIMITS}
    cutoffs = {k: _p80(v) for k, v in samples.items()}
    common = [r for r in group if all(r["metrics"][k] is not None for k in _DIRECTIONS)]
    n = len(common)
    for row in group:
        row["peers"] = {**{k: len(v) for k, v in samples.items()}, "score": n}
        row["p80"] = {k: str(v) if v is not None else None for k, v in cutoffs.items()}
        checks = row["checks"]
        for k, threshold in cutoffs.items():
            value = row["metrics"][k]
            if value is not None and threshold is not None:
                checks[k] = value <= threshold
            if threshold is None:
                row["issues"].append("INSUFFICIENT_PEERS." + k)
        if None not in checks.values():
            row["screen"] = "PASS" if all(checks.values()) else "FAIL"
        if n < _MIN:
            row["issues"].append("INSUFFICIENT_PEERS.score")
    if n < _MIN:
        return
    totals = [0] * n
    for key, direction in _DIRECTIONS.items():
        ranks = _twice_midrank([r["metrics"][key] * direction for r in common])
        for i, twice_rank in enumerate(ranks):
            totals[i] += twice_rank - 2
            common[i]["components"][key] = str(Decimal(50) * (twice_rank - 2) / (n - 1))
    for i, r in enumerate(common):
        r["score"] = str(Decimal(50) * totals[i] / ((n - 1) * len(_DIRECTIONS)))


def score_quality(
    rows: list[dict[str, Any]], parsed: dict[str, Parsed], trade_date: date, *, early: bool = False
) -> list[dict[str, Any]]:
    """Compare full industry groups first. Preserve missing, rejected and unranked rows."""
    if len({r["observation"]["symbol"] for r in rows}) != len(rows):
        raise ValueError("duplicate quality symbol")
    output: list[dict[str, Any]] = []
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    with localcontext(Context(prec=38)):
        for source in sorted(rows, key=lambda item: item["observation"]["symbol"]):
            obs = source["observation"]
            industry = obs["industry"]
            data = reconcile(source, parsed, trade_date, early=early)
            metrics = _metrics(data.years, data.issues)
            cfo = metrics["cfo"]
            ranking = source["ranking"]
            row: dict[str, Any] = {
                "symbol": obs["symbol"],
                "industry": industry,
                "industry_name": (source["evidence"].get("industry") or {}).get("name"),
                "valuation": ranking,
                "metrics": metrics,
                "evidence": data.evidence,
                "issues": data.issues,
                "checks": {
                    "cfo": None if cfo is None else cfo > 0,
                    "accruals": None,
                    "leverage": None,
                },
                "p80": dict.fromkeys(_LIMITS),
                "peers": {"accruals": 0, "leverage": 0, "score": 0},
                "screen": "EXCLUDED" if data.excluded else "UNKNOWN",
                "components": {},
                "score": None,
            }
            if not data.excluded:
                data.issues.extend(
                    "UNAVAILABLE." + k for k in (*_DIRECTIONS, "cfo", "roic") if metrics[k] is None
                )
                if not industry:
                    data.issues.append("MISSING_INDUSTRY")
                else:
                    groups[industry].append(row)
            output.append(row)
        for group in groups.values():
            _screen_group(group)
        for row in output:
            profits = [row["metrics"][k] for k in ("net_profit", "parent_profit")]
            row["profitable"] = None if None in profits else min(profits) > 0
            row["metrics"] = {
                k: str(v) if v is not None else None for k, v in row["metrics"].items()
            }
    return output
