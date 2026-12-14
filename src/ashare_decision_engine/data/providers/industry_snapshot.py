"""BaoStock CSRC observations at a requested date. No inferred interval or historical clock."""

from __future__ import annotations

import json
import re
from contextlib import suppress
from datetime import UTC, date, datetime

from ashare_decision_engine.data.providers.common import source_table
from ashare_decision_engine.data.quote_review import check_eod, is_monthly_stock

ENDPOINTS: dict[str, str] = {"baostock_industry": "baostock.query_stock_industry"}
_FIELDS = ("updateDate", "code", "code_name", "industry", "industryClassification")
_CSRC_CODE = re.compile(r"[A-S][0-9]{2}")


def _main(symbol: str) -> bool:
    return is_monthly_stock(symbol) and symbol.startswith(("00", "60"))


def _encode(record: dict[str, str | None]) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def parse_industry(
    provider: str, trade_date: date, values: dict[str, str]
) -> dict[str, dict[str, str | None]]:
    """Replay normalized observations. An empty classification is explicit missing evidence."""
    if (
        provider not in ENDPOINTS
        or type(trade_date) is not date
        or type(values) is not dict
        or not values
    ):
        raise ValueError("invalid industry snapshot")
    output: dict[str, dict[str, str | None]] = {}
    names: dict[str, str] = {}
    update = None
    for symbol, raw in values.items():
        if not _main(symbol) or type(raw) is not str:
            raise ValueError("invalid industry symbol or value")
        record = json.loads(raw)
        if (
            not isinstance(record, dict)
            or record.keys() != {"update_date", "code", "name"}
            or _encode(record) != raw
        ):
            raise ValueError("noncanonical industry record")
        day = record["update_date"]
        if (
            not isinstance(day, str)
            or date.fromisoformat(day).isoformat() != day
            or day > trade_date.isoformat()
        ):
            raise ValueError("invalid industry update date")
        if update is not None and day != update:
            raise ValueError("mixed industry snapshots")
        update = day
        code, name = record["code"], record["name"]
        if (code is not None or name is not None) and (
            not isinstance(code, str)
            or not _CSRC_CODE.fullmatch(code)
            or not isinstance(name, str)
            or not name
            or not name.isprintable()
            or name != name.strip()
            or names.setdefault(code, name) != name
        ):
            raise ValueError("invalid or conflicting industry label")
        output[symbol] = record
    return output


def _project(cursor: object, trade_date: date) -> dict[str, str]:
    if getattr(cursor, "date", None) != trade_date.isoformat():
        raise ValueError("missing or incorrect as-of echo")
    table = source_table(cursor)
    if table.columns != _FIELDS:
        raise ValueError("unexpected industry columns")
    # The SDK may leave error_code at success after a failed next-page request.
    # A full last page without an acknowledged end cannot establish completeness.
    page = getattr(cursor, "data", None)
    if isinstance(page, list) and page and len(page) == int(getattr(cursor, "per_page_count", 0)):
        raise ValueError("incomplete industry pagination")
    seen = set()
    values = {}
    snapshot_day = None
    for row in table.rows:
        ticker, label = row["code"], row["industry"]
        if snapshot_day is None:
            snapshot_day = row["updateDate"]
        if (
            not isinstance(snapshot_day, str)
            or row["updateDate"] != snapshot_day
            or not isinstance(ticker, str)
            or not re.fullmatch(r"(?:sh|sz|bj)\.[0-9]{6}", ticker)
            or ticker in seen
            or row["industryClassification"] != "证监会行业分类"
            or not isinstance(label, str)
        ):
            raise ValueError("unexpected or duplicate industry observation")
        seen.add(ticker)
        symbol = f"{ticker[3:]}.{ticker[:2].upper()}"
        if _main(symbol):
            # Do not consume code_name, which may be today's name even on an old snapshot.
            values[symbol] = _encode(
                {
                    "update_date": row["updateDate"],
                    "code": label[:3] if label else None,
                    "name": label[3:] if label else None,
                }
            )
    parse_industry("baostock_industry", trade_date, values)
    return values


def fetch_industry(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Read one market-wide weekly snapshot inside the caller's isolated, timed worker."""
    if provider not in ENDPOINTS or type(trade_date) is not date:
        raise ValueError("invalid industry request")
    check_eod(trade_date, datetime.now(UTC))
    import baostock as bs

    try:
        if bs.login().error_code != "0":
            raise ValueError("industry login failed")
        try:
            return _project(bs.query_stock_industry(date=trade_date.isoformat()), trade_date)
        finally:
            with suppress(Exception):
                bs.logout()
    except Exception:
        raise ValueError("BaoStock industry snapshot unavailable") from None
