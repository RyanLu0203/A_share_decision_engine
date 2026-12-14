"""Observed Eastmoney F10 quality inputs. Amounts are CNY and ROIC is in percent."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime

from ashare_decision_engine.data.providers import annual_statements as annual
from ashare_decision_engine.data.quote_review import check_eod

REPORTS = {
    "quality_balance": annual.REPORTS["eastmoney_fy_equity"],
    "quality_income": annual.REPORTS["eastmoney_fy_profit"],
    "quality_cash": annual.REPORTS["eastmoney_fy_cfo"],
    "quality_indicators": "RPT_F10_FINANCE_MAINFINADATA",
}
ENDPOINTS = {key: annual.ENDPOINTS["eastmoney_fy_equity"] for key in REPORTS}
_COLUMNS = {
    "quality_balance": {
        "assets": "TOTAL_ASSETS",
        "liabilities": "TOTAL_LIABILITIES",
        "equity": "TOTAL_PARENT_EQUITY",
        "total_equity": "TOTAL_EQUITY",
    },
    "quality_income": {
        "net_profit": "NETPROFIT",
        "profit": "PARENT_NETPROFIT",
        "revenue": "OPERATE_INCOME",
        "cost": "OPERATE_COST",
    },
    "quality_cash": {"cfo": "NETCASH_OPERATE"},
    "quality_indicators": {"roic_pct": "ROIC"},
}
_METADATA = {"period_end", "issuer", "company_type", "disclosed", "updated"}


def _scope(provider: str, day: date) -> None:
    if provider not in REPORTS or type(day) is not date or (day.month, day.day) != (12, 31):
        raise ValueError("quality request requires a supported report and December 31")


def parse_quality(
    provider: str, trade_date: date, values: dict[str, str]
) -> dict[str, dict[str, str | None]]:
    """Verify canonical observations offline. Vendor dates do not establish PIT availability."""
    _scope(provider, trade_date)
    if not isinstance(values, dict) or not 0 < len(values) <= annual._MAX_PAGES * annual._PAGE_SIZE:
        raise ValueError("invalid quality cross-section")
    columns = _COLUMNS[provider]
    keys = _METADATA | columns.keys()
    result = {}
    for code, raw in values.items():
        if not annual._main(code) or not isinstance(raw, str) or len(raw) > 512:
            raise ValueError("invalid quality observation")
        item = json.loads(raw, object_pairs_hook=annual._unique)
        if (
            type(item) is not dict
            or item.keys() != keys
            or not all(x is None or type(x) is str for x in item.values())
            or item["period_end"] != trade_date.isoformat()
            or not re.fullmatch(r"[0-9]{1,24}", item["issuer"] or "")
            or item["company_type"] not in (None, "通用", "银行", "证券", "保险")
            or any(item[k] is not None and not annual._AMOUNT.fullmatch(item[k]) for k in columns)
            or annual._dump(item) != raw
        ):
            raise ValueError("invalid quality fields")
        for field in ("disclosed", "updated"):
            stamp = item[field]
            if stamp is not None:
                day = date.fromisoformat(stamp)
                if day.isoformat() != stamp or day <= trade_date:
                    raise ValueError("invalid quality publication date")
        if item["disclosed"] and item["updated"] and item["updated"] < item["disclosed"]:
            raise ValueError("quality update precedes disclosure")
        result[code] = item
    return result


def fetch_quality(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Collect one ordered main-board cross-section, ignoring the single-symbol argument."""
    import httpx

    _scope(provider, trade_date)
    check_eod(trade_date, datetime.now(UTC))
    columns = _COLUMNS[provider]
    fields = annual._COMMON + annual._DETAIL + tuple(columns.values())
    # Main indicators are capped at 50 rows by the service. Keep the same overall bound.
    size = min(annual._PAGE_SIZE, 50) if provider == "quality_indicators" else annual._PAGE_SIZE
    max_pages = (annual._MAX_PAGES * annual._PAGE_SIZE + size - 1) // size
    result = {}
    previous = ""
    total = None
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        for page in range(1, max_pages + 1):
            n, rows = annual._page(
                client,
                "eastmoney_fy_equity",
                fields,
                trade_date,
                page,
                report=REPORTS[provider],
                page_size=size,
            )
            if total is not None and n != total:
                raise ValueError("quality size changed during pagination")
            total = n
            for row in rows:
                if type(row) is not dict or row.keys() != set(fields):
                    raise ValueError("invalid quality record")
                code = row["SECUCODE"]
                # Non-listed issuer IDs are counted by F10 but cannot be traded.
                placeholder = isinstance(code, str) and re.fullmatch(r"A[0-9]{5}\.(SH|SZ|BJ)", code)
                keep = not placeholder and annual._main(code)
                if (
                    code <= previous
                    or row["SECURITY_CODE"] != code[:6]
                    or row["SECURITY_TYPE_CODE"] not in ("058001001", "058001008")
                    or annual._day(row["REPORT_DATE"]) != trade_date.isoformat()
                ):
                    raise ValueError("duplicate, out-of-order or wrong-period quality observation")
                previous = code
                if not keep:
                    continue
                if row["CURRENCY"] != "CNY" or row["REPORT_TYPE"] != "年报":
                    raise ValueError("expected CNY annual statement")
                result[code] = annual._dump(
                    {
                        "period_end": trade_date.isoformat(),
                        "issuer": row["ORG_CODE"],
                        "company_type": row["ORG_TYPE"],
                        "disclosed": annual._day(row["NOTICE_DATE"]),
                        "updated": annual._day(row["UPDATE_DATE"]),
                        **{key: annual._amount(row[col]) for key, col in columns.items()},
                    }
                )
            if page * size >= n:
                break
    parse_quality(provider, trade_date, result)
    return result
