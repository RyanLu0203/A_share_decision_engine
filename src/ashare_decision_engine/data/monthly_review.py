"""Reconcile observations against the exact session's trading list without imputation."""

from __future__ import annotations

from collections import Counter
from decimal import Context, Decimal, localcontext
from typing import Any

from ashare_decision_engine.data.providers.monthly_indicators import parse_indicators
from ashare_decision_engine.data.providers.monthly_valuation import parse_monthly_valuation

# Allow only final-digit rounding for shared fields. The unqualified PB is never PB_MRQ.
TOLERANCES = {
    "close_cny": Decimal(0),
    "pe_ttm": Decimal("0.00005"),
    "ps_ttm": Decimal("0.00005"),
    "total_market_cap_cny": Decimal("0.5"),
}


def review_indicators(
    trading: set[str] | None, eastmoney: dict[str, str], tushare: dict[str, str], with_tushare: bool
) -> dict[str, Any]:
    if tushare and not with_tushare:
        raise ValueError("unexpected Tushare observations")
    providers = {"eastmoney_basic": parse_monthly_valuation(eastmoney) if eastmoney else {}}
    expected = {*TOLERANCES, "pb_mrq"}
    if with_tushare:
        providers["tushare_basic"] = parse_indicators(tushare) if tushare else {}
        expected.update(("pb", "turnover_pct"))
    coverage = {
        name: {
            "rows": len(rows),
            "missing": len(trading - rows.keys()) if trading is not None else 0,
            "extra": len(rows.keys() - trading) if trading is not None else 0,
        }
        for name, rows in providers.items()
    }
    symbols = set().union(*(rows.keys() for rows in providers.values()))
    missing = sorted(trading - symbols) if trading is not None else []
    extra = sorted(symbols - trading) if trading is not None else []
    indicators: dict[str, dict[str, str]] = {}
    sources: dict[str, dict[str, str]] = {}
    conflicts: dict[str, dict[str, dict[str, str]]] = {}
    support: dict[str, dict[str, list[str]]] = {}
    absent: Counter[str] = Counter()
    # Keep source-only observations in attempts. Never extend membership by using prices.
    for symbol in sorted(trading or ()):
        values: dict[str, str] = {}
        origin: dict[str, str] = {}
        rows = {p: obs[symbol] for p, obs in providers.items() if symbol in obs}
        for field in sorted(expected):
            matches = {p: r[field] for p, r in rows.items() if field in r}
            if not matches:
                absent[field] += 1
                continue
            if len(matches) > 1:
                x, y = matches.values()
                with localcontext(Context(prec=48)):
                    if abs(Decimal(x) - Decimal(y)) > TOLERANCES[field]:
                        conflicts.setdefault(symbol, {})[field] = matches
                        continue
                support.setdefault(symbol, {})[field] = list(matches)
            # Eastmoney supplies more decimal places. Tushare can fill absent values.
            origin[field] = next(iter(matches))
            values[field] = matches[origin[field]]
        if values:
            indicators[symbol] = values
            sources[symbol] = origin
    if not symbols:
        status = "UNAVAILABLE"
    elif conflicts:
        status = "CONFLICT"
    elif (
        trading is None
        or absent
        or any(c["missing"] or c["extra"] or not c["rows"] for c in coverage.values())
    ):
        status = "PARTIAL"
    else:
        status = "COMPLETE"
    return {
        "indicator_status": status,
        "indicator_tolerances": {k: str(v) for k, v in TOLERANCES.items()},
        "indicator_coverage": coverage,
        "indicator_coverage_checked": trading is not None,
        "indicator_missing_fields": dict(absent),
        "missing_indicators": missing,
        "extra_indicators": extra,
        "indicator_conflicts": conflicts,
        "indicator_sources": sources,
        "indicator_corroboration": support,
        "indicators": indicators,
    }
