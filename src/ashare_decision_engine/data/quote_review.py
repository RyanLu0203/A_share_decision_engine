"""Point-in-time public EOD evidence, separate from the accepted P2 market contracts."""

from __future__ import annotations

import re
from datetime import date, datetime, time
from decimal import Context, Decimal, localcontext
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.market_reconciliation import DailyBarReconciliationPolicy

POLICY = "public-eod-review.v2"
LEGACY_POLICY = "public-eod-review.v1"
# Final tie-break only. BaoStock exposes trade status, adjustment flag and share counts.
LEGACY_PRIORITY = ("baostock", "eastmoney", "tencent")
PRIORITY = (*LEGACY_PRIORITY, "sina")
PRICE_FIELDS = ("open_cny", "high_cny", "low_cny", "close_cny")
FIELDS = (*PRICE_FIELDS, "volume_shares", "amount_cny")
_BASE = DailyBarReconciliationPolicy()
# Require identical unadjusted prices. Limit any unit-rounding allowance on trading totals.
ABSOLUTE_LIMIT = {
    **dict.fromkeys(PRICE_FIELDS, Decimal(0)),
    "volume_shares": _BASE.volume_absolute_tolerance_shares,
    "amount_cny": _BASE.amount_absolute_tolerance_cny,
}
RELATIVE_LIMIT = Decimal("0.001")
TIMEOUT_SECONDS = 15
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def check_scope(symbol: str, day: date, decision_time: datetime) -> None:
    if not re.fullmatch(r"(?:(?:60[0-9]{4}|68[89][0-9]{3})\.SH|(?:00|30)[0-9]{4}\.SZ)", symbol):
        raise ValueError("expected a supported SH or SZ A-share code")
    check_eod(day, decision_time)


def check_eod(day: date, decision_time: datetime) -> None:
    if decision_time.utcoffset() is None:
        raise ValueError("decision_time requires an offset")
    if decision_time < datetime.combine(day, time(15, 30), tzinfo=_SHANGHAI):
        raise ValueError("requested EOD has not reached the observation cutoff")


def is_monthly_stock(code: str) -> bool:
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", code):
        raise ValueError("invalid market indicator code")
    if code.endswith(".BJ"):
        return False
    # Exclude B shares and depositary receipts even when they share an exchange.
    number = code[:6]
    if code.endswith(".SH"):
        return number.startswith(("600", "601", "603", "605", "688"))
    return (
        "000001" <= number <= "000999"
        or "001200" <= number <= "004999"
        or "300000" <= number <= "309799"
    )


def validate_quote(provider: str, values: dict[str, str]) -> None:
    """Require one whole, internally consistent OHLC bar before any preview."""
    if not set(PRICE_FIELDS) <= values.keys() <= set(FIELDS):
        raise ValueError("invalid fields")
    if provider not in PRIORITY or (provider in {"tencent", "sina"} and len(values) != 4):
        raise ValueError("unsupported source projection")
    if any(not re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,12})?", v) for v in values.values()):
        raise ValueError("invalid precision or notation")
    numbers = {key: Decimal(value) for key, value in values.items()}
    if min(numbers.values()) <= 0:
        raise ValueError("nonpositive data")
    opening, high, low, close = (numbers[key] for key in PRICE_FIELDS)
    if not low <= min(opening, close) <= max(opening, close) <= high:
        raise ValueError("inconsistent OHLC")
    volume = numbers.get("volume_shares")
    if volume is not None and volume != volume.to_integral_value():
        raise ValueError("fractional shares")
    if "amount_cny" in numbers:
        if volume is None:
            raise ValueError("amount without volume")
        with localcontext(Context(prec=64)):
            average = numbers["amount_cny"] / volume
            if not low * (1 - RELATIVE_LIMIT) <= average <= high * (1 + RELATIVE_LIMIT):
                raise ValueError("inconsistent volume and value units")


def review_quotes(quotes: dict[str, dict[str, str]]) -> dict[str, Any]:
    """Reconcile by coverage, then by source profile. Arrival time only affects the preview."""
    for provider, values in quotes.items():
        validate_quote(provider, values)
    ranked = sorted(quotes, key=lambda p: (-len(quotes[p]), PRIORITY.index(p)))
    selected: dict[str, dict[str, Any]] = {}
    conflicts: dict[str, dict[str, str]] = {}
    missing = []
    for field in FIELDS:
        evidence = {p: quotes[p][field] for p in ranked if field in quotes[p]}
        if not evidence:
            missing.append(field)
            continue
        numbers = [Decimal(v) for v in evidence.values()]
        with localcontext(Context(prec=64)):
            tolerance = min(ABSOLUTE_LIMIT[field], min(numbers) * RELATIVE_LIMIT)
            disputed = max(numbers) - min(numbers) > tolerance
        if disputed:
            conflicts[field] = evidence
            continue
        source = next(iter(evidence))
        selected[field] = {
            "value": evidence[source],
            "provider": source,
            "support": list(evidence),
        }
    # Treat an OHLC bar as one unit. Never synthesize a bar across conflicting sources.
    if conflicts.keys() & set(PRICE_FIELDS):
        for field in PRICE_FIELDS:
            selected.pop(field, None)
    if not quotes:
        status = "UNAVAILABLE"
    elif conflicts:
        status = "CONFLICT"
    elif missing:
        status = "PARTIAL"
    elif any(len(field["support"]) == 1 for field in selected.values()):
        status = "DEGRADED"
    else:
        status = "RECONCILED"
    return {
        "status": status,
        "ranked_sources": ranked,
        "fields": selected,
        "missing": missing,
        "conflicts": conflicts,
    }
