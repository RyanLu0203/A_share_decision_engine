"""Allow an independently checked *raw* 20-day turnover series to close a missing field.

Existing close discrepancies or rejected observations are never filled. Rounded volumes,
provisional bars, adjusted prices and derived amounts cannot make a paper decision.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

type Row = dict[str, Any]
VERSION = "raw-turnover.v2"


def complete(
    center: Row, symbol: str, detail: Row | None, context: Row | None
) -> tuple[Row | None, Row]:
    log: Row = dict(version=VERSION, added=[], status="INCOMPLETE", sources=[])
    if not detail or not context:
        return detail, log
    days = center["market"]["days"][-20:]
    if (
        detail["symbol"] != symbol
        or context["symbol"] != symbol
        or detail["days"] != days
        or len(days) != 20
        or context["day"] != days[-1]
        or detail["trade_date"] != days[-1]
    ):
        raise ValueError("incompatible turnover evidence")
    if (
        detail.get("conflicts")
        or detail.get("barConflicts")
        or detail["status"] in ("UNAVAILABLE", "CONFLICT")
    ):
        return detail, {**log, "status": "DISPUTED"}
    bars = dict(detail.get("bars", {}))
    if set(bars) == set(days):
        return detail, {**log, "status": "DIRECT"}
    prices = context.get("prices", {})
    if (
        not (stats := prices.get("amount20"))
        or not stats["median"]
        or prices.get("asOf") != days[-1]
    ):
        return detail, log
    if stats["provisional"]:
        return detail, {**log, "status": "PROVISIONAL"}
    if not context.get("sha") or prices.get("provisional"):
        return detail, log
    native = {b[0]: b[-1] for b in context["candles"]["day"]["bars"]}
    added = []
    for d, close in zip(days, center["rows"][symbol]["last20"], strict=True):
        t = prices["trades"].get(d)
        if (
            not t
            or not close
            or native.get(d) != close
            or t["provisional"]
            or t["source"] != "baostock"
            or not 0 < t["amount"] < 10**18
            or d in prices.get("tradeGaps", {})
        ):
            return detail, {**log, "status": "DISPUTED"}
        if d in bars:
            if float(bars[d]["close_cny"]) != close or abs(
                Decimal(str(bars[d]["amount_cny"])) - Decimal(str(t["amount"]))
            ) > Decimal(".01"):
                return detail, {**log, "status": "DISPUTED"}
        else:
            bars[d] = dict(close_cny=str(close), amount_cny=str(t["amount"]))
            added.append(d)
    log.update(
        status="CONFIRMED",
        added=added,
        context=context["sha"],
        sources=["baostock_adjustments", "tencent_day", "sina_day"],
    )
    return {**detail, "bars": bars}, log
