"""Read-only chart and display-name observations. Never feed these back into a signal."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
from datetime import UTC, date, datetime
from decimal import Decimal

from ashare_decision_engine.data.providers.common import source_table
from ashare_decision_engine.data.providers.monthly_valuation import (
    ENDPOINTS as MARKET_URLS,
)
from ashare_decision_engine.data.providers.monthly_valuation import valuation_page
from ashare_decision_engine.data.quote_review import check_eod, is_monthly_stock

ENDPOINTS = {
    "eastmoney_close": MARKET_URLS["eastmoney_basic"],
    "baostock_names": "baostock.query_all_stock",
}
COLUMNS = ("SECUCODE", "SECURITY_NAME_ABBR", "TRADE_DATE", "CLOSE_PRICE", "CHANGE_RATE")
type DisplayRows = dict[str, dict[str, str]]


def _label(value: object) -> str:
    if not isinstance(value, str) or not value.isprintable() or not 1 <= len(value.strip()) <= 32:
        raise ValueError("bad security name")
    return value.strip()


def _eastmoney(day: str) -> DisplayRows:
    import httpx

    result: DisplayRows = {}
    previous = ""
    expected = None
    seen = 0
    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
        for page in range(1, 4):
            count, rows = valuation_page(client, day, page, columns=COLUMNS)
            if expected is not None and count != expected:
                raise ValueError("changed display scope")
            expected = count
            seen += len(rows)
            for row in rows:
                if row.keys() != set(COLUMNS) or row["TRADE_DATE"] != f"{day} 00:00:00":
                    raise ValueError("wrong date or fields")
                code = row["SECUCODE"]
                if code <= previous:
                    raise ValueError("duplicate or unsorted security")
                previous = code
                if not is_monthly_stock(code):
                    continue
                label = _label(row["SECURITY_NAME_ABBR"])
                item = {"name": label}
                for key, field in (("close", "CLOSE_PRICE"), ("change", "CHANGE_RATE")):
                    if row[field] is not None:
                        number = Decimal(str(row[field]))
                        if not number.is_finite() or (key == "close" and number <= 0):
                            raise ValueError("invalid display price")
                        item[key] = str(number)
                result[code] = item
            if seen == count:
                break
    if seen != expected or not result:
        raise ValueError("incomplete price scope")
    return result


def _baostock(day: str) -> DisplayRows:
    import baostock as bs

    result: DisplayRows = {}
    with contextlib.redirect_stdout(io.StringIO()):
        if bs.login().error_code != "0":
            raise ValueError("name service unavailable")
        try:
            cursor = bs.query_all_stock(day=day)
            table = source_table(cursor)
            if table.columns != ("code", "tradeStatus", "code_name") or cursor.day != day:
                raise ValueError("wrong name scope")
            for row in table.rows:
                code = str(row["code"])
                if not re.fullmatch(r"(?:sh|sz|bj)\.[0-9]{6}", code):
                    raise ValueError("bad name symbol")
                symbol = f"{code[3:]}.{code[:2].upper()}"
                if is_monthly_stock(symbol):
                    if symbol in result or row["tradeStatus"] not in ("0", "1"):
                        raise ValueError("duplicate or invalid name observation")
                    result[symbol] = {
                        "name": _label(row["code_name"]),
                        "trading": str(row["tradeStatus"]),
                    }
        finally:
            with contextlib.suppress(Exception):
                bs.logout()
    if not result:
        raise ValueError("missing names")
    return result


def observe(provider: str, day: str) -> DisplayRows:
    session = date.fromisoformat(day)
    if session.isoformat() != day or provider not in ENDPOINTS:
        raise ValueError("invalid display request")
    check_eod(session, datetime.now(UTC))
    return _baostock(day) if provider == "baostock_names" else _eastmoney(day)


if __name__ == "__main__":
    # Isolate BaoStock's global session and allow the parent to enforce a hard deadline.
    print(json.dumps(observe(*sys.argv[1:]), ensure_ascii=False))
