"""Observed Eastmoney full-year amounts in CNY, without historical availability claims.

F10 gives annual financial-statement amounts. DMSK is a second projection from
the same vendor, not independent issuer verification. A date below identifies
the vendor's disclosure or update, never the time at which we first observed it.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ashare_decision_engine.data.providers.public_valuation import ENDPOINTS as PUBLIC
from ashare_decision_engine.data.quote_review import check_eod, is_monthly_stock

if TYPE_CHECKING:
    import httpx

VERSION = "eastmoney-annual-cny.v1"
REPORTS = {
    "eastmoney_fy_equity": "RPT_F10_FINANCE_GBALANCE",
    "eastmoney_fy_profit": "RPT_F10_FINANCE_GINCOME",
    "eastmoney_fy_cfo": "RPT_F10_FINANCE_GCASHFLOW",
    "eastmoney_check_profit": "RPT_DMSK_FN_INCOME",
    "eastmoney_check_cfo": "RPT_DMSK_FN_CASHFLOW",
}
ENDPOINTS = {k: PUBLIC["eastmoney_valuation"] for k in REPORTS}
_METRIC = {"equity": "TOTAL_PARENT_EQUITY", "profit": "PARENT_NETPROFIT", "cfo": "NETCASH_OPERATE"}
_COMMON = (
    "SECUCODE",
    "SECURITY_CODE",
    "SECURITY_TYPE_CODE",
    "REPORT_DATE",
    "NOTICE_DATE",
    "ORG_CODE",
)
_DETAIL = ("UPDATE_DATE", "ORG_TYPE", "CURRENCY", "REPORT_TYPE")
_SUMMARY = ("DATE_TYPE_CODE", "REPORT_TYPE_CODE")
_FIELDS = {"period_end", "issuer", "disclosed", "updated", "company_type", "amount"}
_PAGE_SIZE = 500
_MAX_PAGES = 24
_AMOUNT = re.compile(r"-?(?:0|[1-9][0-9]{0,19})(?:\.[0-9]{1,12})?")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    row = dict(pairs)
    if len(pairs) != len(row):
        raise ValueError("duplicate annual key")
    return row


def _scope(provider: str, day: date) -> None:
    if provider not in REPORTS or type(day) is not date or (day.month, day.day) != (12, 31):
        raise ValueError("annual request requires a supported report and December 31")


def _main(code: str) -> bool:
    return is_monthly_stock(code) and code.startswith(("00", "60"))


def _dump(item: dict[str, Any]) -> str:
    return json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def parse_annual(
    provider: str, trade_date: date, values: dict[str, str]
) -> dict[str, dict[str, str | None]]:
    """Validate the normalized receipt without network access or a wall clock."""
    _scope(provider, trade_date)
    if not isinstance(values, dict) or not 0 < len(values) <= _MAX_PAGES * _PAGE_SIZE:
        raise ValueError("invalid annual cross-section")
    result = {}
    for code, raw in values.items():
        if not _main(code) or not isinstance(raw, str) or len(raw) > 512:
            raise ValueError("invalid annual observation")
        item = json.loads(raw, object_pairs_hook=_unique)
        if (
            type(item) is not dict
            or item.keys() != _FIELDS
            or not all(x is None or type(x) is str for x in item.values())
            or item["period_end"] != trade_date.isoformat()
            or not re.fullmatch(r"[0-9]{1,24}", item["issuer"] or "")
            or (item["amount"] is not None and not _AMOUNT.fullmatch(item["amount"]))
            or item["company_type"] not in (None, "通用", "银行", "证券", "保险")
            or (
                provider.startswith("eastmoney_check_")
                and (item["company_type"] is not None or item["updated"] is not None)
            )
            or _dump(item) != raw
        ):
            raise ValueError("invalid annual fields")
        for field in ("disclosed", "updated"):
            stamp = item[field]
            if stamp is not None:
                day = date.fromisoformat(stamp)
                if day.isoformat() != stamp or day <= trade_date:
                    raise ValueError("invalid annual publication date")
        result[code] = item
    return result


def _day(stamp: object) -> str | None:
    if stamp is None:
        return None
    if not isinstance(stamp, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2} 00:00:00", stamp
    ):
        raise ValueError("invalid annual date")
    return stamp[:10]


def _amount(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError("invalid annual amount")
    amount = Decimal(value)
    if (
        not amount.is_finite()
        or amount.adjusted() > 19
        or amount.adjusted() - len(amount.as_tuple().digits) + 1 < -12
    ):
        raise ValueError("out of range annual amount")
    return format(amount, "f")


def _page(
    client: httpx.Client,
    provider: str,
    fields: tuple[str, ...],
    day: date,
    page: int,
    *,
    report: str | None = None,
    page_size: int | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    size = _PAGE_SIZE if page_size is None else page_size
    params = {
        "reportName": REPORTS[provider] if report is None else report,
        "columns": ",".join(fields),
        "filter": f"""(REPORT_DATE='{day.isoformat()}')(SECURITY_TYPE_CODE in ("058001001","058001008"))""",
        "pageSize": str(size),
        "pageNumber": str(page),
        "sortColumns": "SECUCODE",
        "sortTypes": "1",
        "source": "WEB",
        "client": "WEB",
    }
    return _page_rows(client, ENDPOINTS[provider], params, page, size)


def _page_rows(
    client: httpx.Client,
    endpoint: str,
    params: dict[str, str],
    page: int,
    size: int,
) -> tuple[int, list[dict[str, Any]]]:
    """Bounded Eastmoney datacenter reader. The caller must validate its projection."""
    raw = bytearray()
    with client.stream("GET", endpoint, params=params) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes(chunk_size=65536):
            raw.extend(chunk)
            if len(raw) > 2_097_152:
                raise ValueError("annual page too large")
    payload = json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique)
    if (
        type(payload) is not dict
        or payload.get("success") is not True
        or type(payload.get("code")) is not int
        or payload["code"] != 0
        or type(payload.get("result")) is not dict
    ):
        raise ValueError("annual report unavailable")
    result = payload["result"]
    n, pages, rows = result.get("count"), result.get("pages"), result.get("data")
    if (
        type(n) is not int
        or type(pages) is not int
        or type(rows) is not list
        or not 0 < n <= _PAGE_SIZE * _MAX_PAGES
        or not page <= pages == (n + size - 1) // size
        or len(rows) != min(size, n - (page - 1) * size)
    ):
        raise ValueError("incomplete annual page")
    return n, rows


def fetch_annual(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Return one complete ordered snapshot. Any ambiguous symbol fails this projection."""
    import httpx

    _scope(provider, trade_date)
    check_eod(trade_date, datetime.now(UTC))
    detailed = provider.startswith("eastmoney_fy_")
    metric = _METRIC[provider.rsplit("_", 1)[1]]
    fields = _COMMON + (_DETAIL if detailed else _SUMMARY) + (metric,)
    result = {}
    previous = ""
    total = None
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        for page in range(1, _MAX_PAGES + 1):
            n, rows = _page(client, provider, fields, trade_date, page)
            if total is not None and n != total:
                raise ValueError("annual size changed during pagination")
            total = n
            for row in rows:
                if type(row) is not dict or row.keys() != set(fields):
                    raise ValueError("invalid annual record")
                code = row["SECUCODE"]
                # F10 appends non-listed A-prefixed issuer IDs. Count them for
                # pagination consistency, but never map them to a listed security.
                placeholder = isinstance(code, str) and re.fullmatch(r"A[0-9]{5}\.(SH|SZ|BJ)", code)
                keep = not placeholder and _main(code)
                if (
                    code <= previous
                    or row["SECURITY_CODE"] != code[:6]
                    or row["SECURITY_TYPE_CODE"] not in ("058001001", "058001008")
                    or _day(row["REPORT_DATE"]) != trade_date.isoformat()
                ):
                    raise ValueError("duplicate, out-of-order or wrong-period annual observation")
                previous = code
                if not keep:
                    continue
                if detailed:
                    if row["CURRENCY"] != "CNY" or row["REPORT_TYPE"] != "年报":
                        raise ValueError("expected CNY annual statement")
                elif row["DATE_TYPE_CODE"] != "001" or row["REPORT_TYPE_CODE"] != "001":
                    raise ValueError("expected annual summary")
                result[code] = _dump(
                    {
                        "period_end": trade_date.isoformat(),
                        "issuer": row["ORG_CODE"],
                        "company_type": row.get("ORG_TYPE"),
                        "disclosed": _day(row["NOTICE_DATE"]),
                        "updated": _day(row.get("UPDATE_DATE")),
                        "amount": _amount(row[metric]),
                    }
                )
            if page * _PAGE_SIZE >= n:
                break
    parse_annual(provider, trade_date, result)
    return result
