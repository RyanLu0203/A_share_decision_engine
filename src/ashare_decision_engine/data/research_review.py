"""Versioned selection rules for supplemental observations, never a P2 projection."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Context, Decimal, localcontext
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.providers.public_activity import FLOW_FIELDS, MARGIN_FIELDS
from ashare_decision_engine.data.providers.public_disclosures import validate_disclosures
from ashare_decision_engine.data.quote_review import FIELDS, PRIORITY, review_quotes, validate_quote

POLICY = "public-stock.v1"
# The vendor projections name the same periods. Do not reconcile across period conventions.
MULTIPLE_TOLERANCE = Decimal("0.000001")
_MULTIPLES = ("pe_ttm", "pb_mrq", "ps_ttm")
_OBSERVATIONS = {
    "baostock_valuation": (*_MULTIPLES, "turnover_pct"),
    "eastmoney_valuation": (*_MULTIPLES, "total_market_cap_cny"),
    "chinabond": ("cn_1y_pct", "cn_10y_pct"),
    "us_treasury": ("us_2y_pct", "us_10y_pct"),
    "sse_margin": (*MARGIN_FIELDS, "financing_repaid_cny"),
    "szse_margin": MARGIN_FIELDS,
    "eastmoney_flow": FLOW_FIELDS,
}


def source_groups(symbol: str) -> dict[str, str]:
    return {
        **dict.fromkeys(PRIORITY, "quotes"),
        "baostock_valuation": "valuation",
        "eastmoney_valuation": "valuation",
        "chinabond": "cn_rates",
        "us_treasury": "us_rates",
        ("sse_margin" if symbol.endswith(".SH") else "szse_margin"): "margin",
        "eastmoney_flow": "order_flow",
        "cninfo": "disclosures",
    }


def validate_projection(provider: str, values: dict[str, str], day: date, began: datetime) -> None:
    if (
        not isinstance(values, dict)
        or not values
        or not all(isinstance(v, str) for v in values.values())
    ):
        raise ValueError("invalid observation")
    if provider in PRIORITY:
        validate_quote(provider, values)
        return
    if provider == "cninfo":
        records = validate_disclosures(values, day)
        cutoff = began.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
        if any(r["day"] >= cutoff for r in records):
            raise ValueError("incomplete publication date")
        return
    expected = set(_OBSERVATIONS[provider])
    if not values.keys() <= expected or (
        not provider.endswith("_valuation") and values.keys() != expected
    ):
        raise ValueError("invalid observation fields")
    for key, text in values.items():
        if not re.fullmatch(r"-?[0-9]{1,18}(?:\.[0-9]{1,12})?", text):
            raise ValueError("invalid decimal observation")
        value = Decimal(text)
        if key in ("total_market_cap_cny", "turnover_pct") and value <= 0:
            raise ValueError("invalid turnover or capitalization")
        if provider.endswith("_margin") and value < 0:
            raise ValueError("negative margin observation")
        if key == "short_sale_shares" and value != value.to_integral_value():
            raise ValueError("fractional short volume")
        if provider in ("chinabond", "us_treasury") and abs(value) >= 1000:
            raise ValueError("invalid rate precision")


def reconcile_stock(
    symbol: str, day: date, observations: dict[str, dict[str, str]]
) -> dict[str, Any]:
    """Use request order for tie breaks and arrival order only for the provisional view."""
    groups = source_groups(symbol)
    previews: dict[str, str] = {}
    for source in observations:
        previews.setdefault(groups[source], source)
    preview = {key: p for p in previews.values() if p != "cninfo" for key in observations[p]}
    quote = review_quotes({p: v for p, v in observations.items() if p in PRIORITY})
    selected, conflicts = quote["fields"], quote["conflicts"]
    wanted = {key for p in groups for key in _OBSERVATIONS.get(p, ())}
    for field in sorted(wanted):
        # BaoStock has explicit trading and adjustment flags. Arrival time is irrelevant.
        support = {p: observations[p][field] for p in groups if field in observations.get(p, {})}
        if not support:
            continue
        numbers = [Decimal(x) for x in support.values()]
        with localcontext(Context(prec=48)):
            if max(numbers) - min(numbers) > MULTIPLE_TOLERANCE:
                conflicts[field] = support
                continue
        provider = next(iter(support))
        selected[field] = {
            "value": support[provider],
            "provider": provider,
            "support": list(support),
        }
    missing = sorted((wanted | set(FIELDS)) - selected.keys() - conflicts.keys())
    disclosures = None
    if "cninfo" in observations:
        disclosures = validate_disclosures(observations["cninfo"], day)
    else:
        missing.append("disclosures")
    if not observations:
        status = "UNAVAILABLE"
    elif conflicts:
        status = "CONFLICT"
    elif missing or observations.keys() != groups.keys() or quote["status"] != "RECONCILED":
        status = "PARTIAL"
    else:
        status = "COMPLETE"
    return {
        "status": status,
        "quote_status": quote["status"],
        "previews": previews,
        "fields": selected,
        "missing": missing,
        "conflicts": conflicts,
        "disclosures": disclosures,
        "filled": sorted(selected.keys() - preview.keys()),
        "replaced": sorted(
            k for k, p in preview.items() if k in selected and selected[k]["provider"] != p
        ),
        "withheld": sorted(preview.keys() - selected.keys()),
    }
