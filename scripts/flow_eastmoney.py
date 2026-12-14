"""Market-level financing observations from Eastmoney for offline V4 cross-checks.

The date labels the trading session. The study applies a disclosure lag after
reconciling sources and checking the calendar.
"""

from __future__ import annotations

import json
import re
from datetime import date
from urllib.parse import urlencode

from flow_sse import fetch_exchange

from ashare_decision_engine.data.providers.public_activity import _unique

_ENDPOINT = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_FIELDS = ("DIM_DATE", "SCDM", "RZYE", "RZMRE", "RZCHE", "RZJME")
_START = date(2014, 4, 2)
_END = date(2024, 3, 28)


def _bounds(year: int, market: str) -> tuple[date, date]:
    if type(year) is not int or not _START.year <= year <= _END.year:
        raise ValueError("Eastmoney year outside the V4 sample")
    if market not in ("007", "001"):
        raise ValueError("unexpected Eastmoney market")
    return max(_START, date(year, 1, 1)), min(_END, date(year, 12, 31))


def url_for(year: int, market: str) -> str:
    """Request exactly one market and a bounded calendar year in ascending order."""
    start, end = _bounds(year, market)
    query = urlencode(
        {
            "reportName": "RPTA_WEB_RZRQ_LSSH",
            "columns": ",".join(_FIELDS),
            "pageNumber": 1,
            "pageSize": 500,
            "sortTypes": 1,
            "sortColumns": "DIM_DATE",
            "source": "WEB",
            "client": "WEB",
            "filter": f"(SCDM={market})(DIM_DATE>='{start}')(DIM_DATE<='{end}')",
        }
    )
    return f"{_ENDPOINT}?{query}"


def fetch_year(year: int, market: str) -> bytes:
    return fetch_exchange("eastmoney_margin", url_for(year, market))


def _cny(value: object) -> int:
    if type(value) is not int or not 0 <= value < 10**18:
        raise ValueError("invalid Eastmoney whole-CNY financing amount")
    return value


def parse_year(year: int, market: str, raw: bytes) -> dict[date, tuple[int, int, int]]:
    """Parse balance, purchases and repayments in CNY, checking the signed net."""
    start, end = _bounds(year, market)
    if not isinstance(raw, bytes) or not raw or len(raw) > 64 * 1024:
        raise ValueError("invalid Eastmoney response size")
    try:
        payload = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("invalid Eastmoney JSON") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("success") is not True
        or type(payload.get("code")) is not int
        or payload["code"] != 0
        or payload.get("message") != "ok"
        or not isinstance(payload.get("result"), dict)
    ):
        raise ValueError("unexpected Eastmoney response")
    page = payload["result"]
    rows = page.get("data")
    if (
        not isinstance(rows, list)
        or not 1 <= len(rows) <= (end - start).days + 1
        or type(page.get("pages")) is not int
        or page["pages"] != 1
        or type(page.get("count")) is not int
        or page["count"] != len(rows)
    ):
        raise ValueError("incomplete Eastmoney financing page")
    result: dict[date, tuple[int, int, int]] = {}
    previous: date | None = None
    for row in rows:
        if (
            not isinstance(row, dict)
            or row.keys() != set(_FIELDS)
            or row["SCDM"] != market
            or not isinstance(row["DIM_DATE"], str)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} 00:00:00", row["DIM_DATE"])
        ):
            raise ValueError("invalid Eastmoney financing market or schema")
        day = date.fromisoformat(row["DIM_DATE"][:10])
        if not start <= day <= end or day.weekday() >= 5 or (previous and day <= previous):
            raise ValueError("unordered, duplicate or out-of-scope Eastmoney trading date")
        balance, bought, repaid = (_cny(row[key]) for key in ("RZYE", "RZMRE", "RZCHE"))
        if type(row["RZJME"]) is not int or row["RZJME"] != bought - repaid:
            raise ValueError(f"inconsistent Eastmoney RZJME for {market} on {day}")
        result[day] = (balance, bought, repaid)
        previous = day
    return result
