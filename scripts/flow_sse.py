"""SSE market-wide daily financing data for the offline V4 study.

Trade dates are observation dates. The study applies the next-session
disclosure lag separately. Values in this table are whole CNY.
"""

from __future__ import annotations

import json
import re
from datetime import date
from time import monotonic
from urllib.parse import urlencode

from ashare_decision_engine.data.providers.public_activity import DOCUMENTATION, ENDPOINTS, _unique

_START = date(2014, 4, 2)
_END = date(2024, 3, 28)
_MAX_BYTES = 512 * 1024
_TIMEOUT = 8
_REPORTS = {
    "sse_margin": (ENDPOINTS["sse_margin"], DOCUMENTATION["sse_margin"]),
    "szse_margin": (ENDPOINTS["szse_margin"], DOCUMENTATION["szse_margin"]),
    "eastmoney_margin": (
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        "https://data.eastmoney.com/rzrq/",
    ),
}


def _bounds(year: int) -> tuple[date, date]:
    if type(year) is not int or not _START.year <= year <= _END.year:
        raise ValueError("SSE year outside the V4 development sample")
    return max(_START, date(year, 1, 1)), min(_END, date(year, 12, 31))


def url_for(year: int) -> str:
    """Pin the summary tab and expose the complete public request for replay."""
    start, end = _bounds(year)
    query = urlencode(
        {
            "isPagination": "true",
            "tabType": "",
            "stockCode": "",
            "beginDate": start.strftime("%Y%m%d"),
            "endDate": end.strftime("%Y%m%d"),
            "pageHelp.pageSize": "500",
            "pageHelp.pageNo": "1",
            "pageHelp.beginPage": "1",
            "pageHelp.cacheSize": "1",
            "pageHelp.endPage": "1",
        }
    )
    return f"{ENDPOINTS['sse_margin']}?{query}"


def fetch_exchange(provider: str, url: str) -> bytes:
    """Download a pinned exchange report for offline verification."""
    import httpx

    if provider not in _REPORTS or not url.startswith(_REPORTS[provider][0] + "?"):
        raise ValueError("unexpected exchange endpoint")
    headers = {"Referer": _REPORTS[provider][1], "Accept-Encoding": "identity"}
    deadline = monotonic() + _TIMEOUT
    with (
        httpx.Client(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client,
        client.stream("GET", url, headers=headers) as response,
    ):
        response.raise_for_status()
        if (
            response.status_code != 200
            or str(response.url) != url
            or response.headers.get("Content-Encoding", "identity").lower() != "identity"
        ):
            raise ValueError(f"unexpected {provider} response")
        raw = bytearray()
        for chunk in response.iter_raw(chunk_size=16384):
            if monotonic() > deadline or len(raw) + len(chunk) > _MAX_BYTES:
                raise ValueError(f"late or oversized {provider} response")
            raw.extend(chunk)
        return bytes(raw)


def fetch_year(year: int) -> bytes:
    return fetch_exchange("sse_margin", url_for(year))


def _cny(value: object) -> int:
    if type(value) is not int or not 0 <= value < 10**18:
        raise ValueError("invalid SSE whole-CNY amount")
    return value


def parse_year(year: int, raw: bytes) -> dict[date, tuple[int, int, int]]:
    """Return financing balance, bought and repaid. Session coverage is checked upstream."""
    start, end = _bounds(year)
    if not raw or len(raw) > _MAX_BYTES:
        raise ValueError("invalid SSE financing response size")
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("invalid SSE financing JSON") from exc
    if (
        not isinstance(data, dict)
        or data.get("actionErrors") != []
        or data.get("fieldErrors") != {}
        or data.get("tabType") != ""
        or data.get("stockCode") != ""
        or data.get("beginDate") != start.strftime("%Y%m%d")
        or data.get("endDate") != end.strftime("%Y%m%d")
    ):
        raise ValueError("unexpected SSE financing market or dates")
    rows, page = data.get("result"), data.get("pageHelp")
    if (
        not isinstance(rows, list)
        or not 1 <= len(rows) <= (end - start).days + 1
        or not isinstance(page, dict)
        or any(
            type(page.get(key)) is not int or page[key] != expected
            for key, expected in (("pageNo", 1), ("pageCount", 1), ("total", len(rows)))
        )
        or page.get("data") != rows
    ):
        raise ValueError("incomplete SSE financing page")
    result = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or row.get("stockCode", "") is not None
            or not isinstance(row.get("opDate"), str)
            or not re.fullmatch("[0-9]{8}", row["opDate"])
        ):
            raise ValueError("invalid SSE market summary row")
        day = date.fromisoformat(row["opDate"])
        if not start <= day <= end or day in result or day.weekday() >= 5:
            raise ValueError("duplicate or out-of-scope SSE trading date")
        balance = _cny(row.get("rzye"))
        if balance + _cny(row.get("rqylje")) != _cny(row.get("rzrqjyzl")):
            raise ValueError("inconsistent SSE margin balance")
        result[day] = (balance, _cny(row.get("rzmre")), _cny(row.get("rzche")))
    return result
