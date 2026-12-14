"""One dated Eastmoney cross-section, with a stable sort and bounded pagination."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ashare_decision_engine.data.providers import public_valuation
from ashare_decision_engine.data.quote_review import check_eod, is_monthly_stock

if TYPE_CHECKING:
    import httpx

ENDPOINTS = {"eastmoney_basic": public_valuation.ENDPOINTS["eastmoney_valuation"]}
_PAGE_SIZE = 5000
_MAX_PAGES = 3
_FIELDS = {"CLOSE_PRICE": "close_cny", **public_valuation.EASTMONEY_FIELDS}
_COLUMNS = ("SECUCODE", "SECURITY_CODE", "TRADE_DATE", *_FIELDS)
_PLAIN = re.compile(r"-?[0-9]{1,18}(?:\.[0-9]{1,12})?")


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    row = dict(items)
    if len(row) != len(items):
        raise ValueError("duplicate valuation key")
    return row


def _validate(fields: dict[str, str]) -> None:
    if (
        not isinstance(fields, dict)
        or "close_cny" not in fields
        or not fields.keys() <= set(_FIELDS.values())
        or not all(isinstance(v, str) and _PLAIN.fullmatch(v) for v in fields.values())
        or Decimal(fields["close_cny"]) <= 0
        or Decimal(fields.get("total_market_cap_cny", "1")) <= 0
    ):
        raise ValueError("invalid valuation record")


def parse_monthly_valuation(values: dict[str, str]) -> dict[str, dict[str, str]]:
    if not isinstance(values, dict) or not 0 < len(values) <= _PAGE_SIZE * _MAX_PAGES:
        raise ValueError("invalid market valuation size")
    result = {}
    for symbol, text in values.items():
        if not is_monthly_stock(symbol) or not isinstance(text, str) or len(text) > 1024:
            raise ValueError("invalid market valuation entry")
        fields = json.loads(text, object_pairs_hook=_unique)
        _validate(fields)
        result[symbol] = fields
    return result


def valuation_page(
    client: httpx.Client, day: str, page: int, *, columns: tuple[str, ...] = _COLUMNS
) -> tuple[int, list[dict[str, Any]]]:
    params = {
        "reportName": "RPT_VALUEANALYSIS_DET",
        "columns": ",".join(columns),
        "filter": f"(TRADE_DATE='{day}')",
        "pageSize": str(_PAGE_SIZE),
        "pageNumber": str(page),
        "sortColumns": "SECUCODE",
        "sortTypes": "1",
        "source": "WEB",
        "client": "WEB",
    }
    raw = bytearray()
    with client.stream("GET", ENDPOINTS["eastmoney_basic"], params=params) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes(chunk_size=65536):
            raw.extend(chunk)
            if len(raw) > 2_097_152:
                raise ValueError("valuation page too large")
    payload = json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique)
    if (
        not isinstance(payload, dict)
        or payload.get("success") is not True
        or type(payload.get("code")) is not int
        or payload["code"] != 0
        or not isinstance(payload.get("result"), dict)
    ):
        raise ValueError("market valuation unavailable")
    result = payload["result"]
    count, pages, rows = result.get("count"), result.get("pages"), result.get("data")
    if (
        type(count) is not int
        or type(pages) is not int
        or not isinstance(rows, list)
        or not 0 < count <= _PAGE_SIZE * _MAX_PAGES
        or not page <= pages == (count + _PAGE_SIZE - 1) // _PAGE_SIZE
        or len(rows) != min(_PAGE_SIZE, count - (page - 1) * _PAGE_SIZE)
    ):
        raise ValueError("incomplete market valuation page")
    return count, rows


def fetch_monthly_valuation(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Check every page before returning any observations. No per-symbol requests."""
    import httpx

    if provider != "eastmoney_basic" or type(trade_date) is not date:
        raise ValueError("invalid market request")
    check_eod(trade_date, datetime.now(UTC))
    day = trade_date.isoformat()
    result = {}
    previous = ""
    total = None
    with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
        for page in range(1, _MAX_PAGES + 1):
            count, rows = valuation_page(client, day, page)
            if total is not None and total != count:
                raise ValueError("market size changed during pagination")
            total = count
            for row in rows:
                if not isinstance(row, dict) or row.keys() != set(_COLUMNS):
                    raise ValueError("invalid market record")
                code = row["SECUCODE"]
                keep = is_monthly_stock(code)
                if (
                    code <= previous
                    or row["SECURITY_CODE"] != code[:6]
                    or row["TRADE_DATE"] != f"{day} 00:00:00"
                ):
                    raise ValueError("duplicate, out-of-order or wrong-date market record")
                previous = code
                if keep:
                    fields = public_valuation.project_valuation(row, _FIELDS)
                    _validate(fields)
                    result[code] = json.dumps(fields, sort_keys=True, separators=(",", ":"))
            if page * _PAGE_SIZE >= count:
                break
    if not result:
        raise ValueError("no market valuations")
    return result
