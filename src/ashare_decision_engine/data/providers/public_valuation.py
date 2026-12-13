"""Single-day vendor valuation observations, separate from point-in-time fundamentals."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, date, datetime
from decimal import Decimal

from ashare_decision_engine.data.providers.common import source_table
from ashare_decision_engine.data.quote_review import check_scope

ENDPOINTS: dict[str, str] = {
    "baostock_valuation": "baostock.query_history_k_data_plus",
    "eastmoney_valuation": "https://datacenter-web.eastmoney.com/api/data/v1/get",
}
DOCUMENTATION: dict[str, str] = {
    "baostock_valuation": "https://baostock.com/mainContent?file=DailyUpdates.md",
    "eastmoney_valuation": "https://akshare.akfamily.xyz/data/stock/stock_valuation.html",
}

_BAO_FIELDS = {
    "peTTM": "pe_ttm",
    "pbMRQ": "pb_mrq",
    "psTTM": "ps_ttm",
    "turn": "turnover_pct",  # Already in percentage points.
}
EASTMONEY_FIELDS = {
    "PE_TTM": "pe_ttm",
    "PB_MRQ": "pb_mrq",
    "PS_TTM": "ps_ttm",
    "TOTAL_MARKET_CAP": "total_market_cap_cny",  # stock_value_em documents yuan.
}


def _number(value: object) -> Decimal:
    text = str(value)
    if not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]{1,3})?", text):
        raise ValueError("invalid valuation number")
    return Decimal(text)


def project_valuation(row: Mapping[str, object], fields: Mapping[str, str]) -> dict[str, str]:
    values = {}
    for column, key in fields.items():
        raw = row.get(column)
        if raw is None or raw == "":
            continue
        value = _number(raw)
        if key in {"turnover_pct", "total_market_cap_cny"} and value <= 0:
            raise ValueError("invalid turnover or capitalization")
        values[key] = format(value, "f")
    if not values:
        raise ValueError("empty valuation observation")
    return values


def _baostock(symbol: str, day: str) -> dict[str, str]:
    import baostock

    code = f"{symbol[-2:].lower()}.{symbol[:6]}"
    columns = ("date", "code", "adjustflag", "tradestatus", "volume", *_BAO_FIELDS)
    try:
        if str(baostock.login().error_code) != "0":
            raise ValueError("BaoStock login failed")
        cursor = baostock.query_history_k_data_plus(
            code=code,
            fields=",".join(columns),
            start_date=day,
            end_date=day,
            frequency="d",
            adjustflag="3",
        )
        result = source_table(cursor)
    except Exception:
        raise ValueError("BaoStock valuation unavailable") from None
    finally:
        with suppress(Exception):
            baostock.logout()
    if result.columns != columns or len(result.rows) != 1:
        raise ValueError("expected one BaoStock valuation row")
    row = result.rows[0]
    if (
        row["code"] != code
        or row["date"] != day
        or row["adjustflag"] != "3"
        or row["tradestatus"] != "1"
        or not re.fullmatch(r"[1-9][0-9]*", str(row["volume"]))
    ):
        raise ValueError("expected a normally traded unadjusted BaoStock session")
    return project_valuation(row, _BAO_FIELDS)


def _eastmoney(symbol: str, day: str) -> dict[str, str]:
    import httpx

    # Query stock_value_em's underlying report directly. Its SDK wrapper retrieves
    # up to 5,000 days and discards the security codes needed for identity checks.
    params = {
        "reportName": "RPT_VALUEANALYSIS_DET",
        "columns": "ALL",
        "filter": f"""(SECURITY_CODE="{symbol[:6]}")(TRADE_DATE='{day}')""",
        "pageSize": "2",
        "pageNumber": "1",
        "source": "WEB",
        "client": "WEB",
    }
    with (
        httpx.Client(timeout=6, follow_redirects=False, trust_env=False) as client,
        client.stream("GET", ENDPOINTS["eastmoney_valuation"], params=params) as response,
    ):
        response.raise_for_status()
        raw = bytearray()
        for chunk in response.iter_bytes(chunk_size=16384):
            raw.extend(chunk)
            if len(raw) > 524288:
                raise ValueError("valuation response beyond budget")
    payload = json.loads(raw, parse_float=Decimal)
    if (
        not isinstance(payload, dict)
        or payload.get("success") is not True
        or type(payload.get("code")) is not int
        or payload["code"] != 0
    ):
        raise ValueError("Eastmoney valuation unavailable")
    result = payload.get("result")
    if not isinstance(result, dict) or type(result.get("count")) is not int or result["count"] != 1:
        raise ValueError("expected one Eastmoney valuation result")
    rows = result.get("data")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError("expected one Eastmoney valuation row")
    row = rows[0]
    # This report has the day's close but no execution or suspension flag.
    # It provides no proof of a tradable session and no turnover observation.
    if (
        row.get("SECUCODE") != symbol
        or row.get("SECURITY_CODE") != symbol[:6]
        or row.get("TRADE_DATE") != f"{day} 00:00:00"
        or _number(row.get("CLOSE_PRICE")) <= 0
    ):
        raise ValueError("unexpected Eastmoney valuation scope or close")
    return project_valuation(row, EASTMONEY_FIELDS)


def fetch_valuation(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Fetch the exact day's available public ratios, percentage turnover or CNY cap."""
    if type(trade_date) is not date or not isinstance(symbol, str):
        raise ValueError("expected an SSE/SZSE A-share symbol and trading date")
    check_scope(symbol, trade_date, datetime.now(UTC))
    if provider == "baostock_valuation":
        return _baostock(symbol, trade_date.isoformat())
    if provider == "eastmoney_valuation":
        return _eastmoney(symbol, trade_date.isoformat())
    raise ValueError("unknown public valuation provider")
