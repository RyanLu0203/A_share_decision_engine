"""Dated public market observations for the single-stock research view.

These are new observations, independent of the V1 display tape. Never an adjustment
factor, a P2 price or a tradable snapshot. Every source runs in an isolated worker.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from ashare_decision_engine.data.providers import (
    diagnosis_display,
    monthly_valuation,
    public_rates,
    public_universe,
)
from ashare_decision_engine.data.quote_review import check_eod, is_monthly_stock

BAR = "eastmoney_daily"
LATEST = "eastmoney_cross_section"
STATUS = "baostock_names"
_BASE = ("SECUCODE", "TRADE_DATE", "CLOSE_PRICE", "CHANGE_RATE")
_LAST = ("SECURITY_NAME_ABBR", "PE_TTM", "PB_MRQ", "TOTAL_MARKET_CAP")
ENDPOINTS = {
    **public_universe.CALENDAR_ENDPOINTS,
    **public_rates.ENDPOINTS,
    STATUS: diagnosis_display.ENDPOINTS[STATUS],
    BAR: monthly_valuation.ENDPOINTS["eastmoney_basic"],
    LATEST: monthly_valuation.ENDPOINTS["eastmoney_basic"],
}


def _fields(row: dict[str, Any], latest: bool) -> str:
    numbers: list[str | None] = []
    for key in ("CLOSE_PRICE", "CHANGE_RATE", *(_LAST[1:] if latest else ())):
        value = row[key]
        if value is None:
            numbers.append(None)
            continue
        v = Decimal(str(value))
        if (
            not v.is_finite()
            or abs(v) > 10**18
            or (key in {"CLOSE_PRICE", "TOTAL_MARKET_CAP"} and v <= 0)
        ):
            raise ValueError("invalid market observation")
        if key == "CHANGE_RATE" and not -100 < v < 10000:
            raise ValueError("implausible change")
        numbers.append(str(v))
    if latest:
        name = row["SECURITY_NAME_ABBR"]
        if not isinstance(name, str) or not name.isprintable() or not 1 <= len(name.strip()) <= 32:
            raise ValueError("invalid issuer name")
        numbers.append(name.strip())
    return json.dumps(numbers, ensure_ascii=False, separators=(",", ":"))


def _prices(day: str, latest: bool) -> dict[str, str]:
    import httpx

    columns = _BASE + _LAST if latest else _BASE
    result: dict[str, str] = {}
    previous = ""
    seen = 0
    expected = None
    with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
        for page in range(1, 4):
            count, rows = monthly_valuation.valuation_page(client, day, page, columns=columns)
            if expected is not None and count != expected:
                raise ValueError("market scope changed")
            expected = count
            for row in rows:
                code = row["SECUCODE"]
                if (
                    row.keys() != set(columns)
                    or row["TRADE_DATE"] != f"{day} 00:00:00"
                    or code <= previous
                ):
                    raise ValueError("mixed or duplicate market observations")
                seen += 1
                previous = code
                if is_monthly_stock(code):
                    result[code] = _fields(row, latest)
            if seen == expected:
                break
    if seen != expected or not result:
        raise ValueError("incomplete market response")
    return result


def fetch(provider: str, symbol: str, day: date) -> dict[str, str]:
    if provider in public_universe.CALENDAR_ENDPOINTS:
        return public_universe.fetch_calendar(provider, symbol, day)
    check_eod(day, datetime.now(UTC))
    if provider in public_rates.ENDPOINTS:
        return public_rates.fetch_rates(provider, symbol, day)
    if provider == STATUS:
        rows = diagnosis_display.observe(STATUS, day.isoformat())
        return {
            k: json.dumps([v["name"], v["trading"]], ensure_ascii=False) for k, v in rows.items()
        }
    if provider in {BAR, LATEST}:
        return _prices(day.isoformat(), provider == LATEST)
    raise ValueError("unexpected source")
