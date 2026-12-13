"""Public calendar and dated trading-status observations, outside security-master admission."""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Iterable, Mapping
from contextlib import suppress
from datetime import date, datetime
from time import monotonic
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.providers.common import source_table

_MONTH_URL = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList"
ENDPOINTS: dict[str, str] = {
    "baostock_market": "baostock.query_trade_dates + baostock.query_all_stock",
    "szse_calendar": _MONTH_URL,
}
CALENDAR_ENDPOINTS: dict[str, str] = {
    "baostock_calendar": "baostock.query_trade_dates",
    "szse_calendar": _MONTH_URL,
}
_TIMEOUT = 6.0
_MAX_BYTES = 524_288
_A_SHARE = re.compile(r"(?:sh\.(?:60[0-9]{4}|68[89][0-9]{3})|sz\.(?:00|30)[0-9]{4})")


def _month(day: date) -> tuple[str, ...]:
    count = calendar.monthrange(day.year, day.month)[1]
    return tuple(day.replace(day=i).isoformat() for i in range(1, count + 1))


def _calendar(
    rows: Iterable[Mapping[str, object]], days: tuple[str, ...], key: str, flag: str
) -> dict[str, str]:
    result: dict[str, str] = {}
    for row in rows:
        day, status = row.get(key), row.get(flag)
        if not isinstance(day, str) or day not in days or day in result:
            raise ValueError("duplicate or unexpected calendar date")
        if not isinstance(status, str) or status not in ("0", "1"):
            raise ValueError("invalid calendar status")
        result[day] = status
    if len(result) != len(days):
        raise ValueError("incomplete calendar")
    return {day: result[day] for day in days}


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate SZSE response field")
    return row


def _szse(days: tuple[str, ...]) -> dict[str, str]:
    import httpx

    raw = bytearray()
    deadline = monotonic() + _TIMEOUT
    try:
        with (
            httpx.Client(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client,
            client.stream("GET", _MONTH_URL, params={"month": days[0][:7]}) as response,
        ):
            response.raise_for_status()
            for chunk in response.iter_bytes(chunk_size=16_384):
                if monotonic() > deadline or len(raw) + len(chunk) > _MAX_BYTES:
                    raise ValueError("SZSE calendar exceeded budget")
                raw.extend(chunk)
        payload = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
    except (httpx.HTTPError, ValueError, RecursionError):
        raise ValueError("SZSE calendar unavailable") from None
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("invalid SZSE calendar response")
    return _calendar(rows, days, "jyrq", "jybz")


def _stocks(cursor: object, day: str) -> dict[str, str]:
    # The SDK echoes the requested day separately from the rows. A missing echo
    # could turn a default-to-today response into a spurious historical universe.
    if getattr(cursor, "day", None) != day:
        raise ValueError("wrong BaoStock stock-list date")
    table = source_table(cursor)
    if table.columns != ("code", "tradeStatus", "code_name") or getattr(cursor, "day", None) != day:
        raise ValueError("unexpected BaoStock stock-list scope")
    seen: set[str] = set()
    result: dict[str, str] = {}
    for row in table.rows:
        code, status = row["code"], row["tradeStatus"]
        if not isinstance(code, str) or not re.fullmatch(r"(?:sh|sz|bj)\.[0-9]{6}", code):
            raise ValueError("invalid BaoStock security code")
        if code in seen or status not in ("0", "1"):
            raise ValueError("duplicate security or invalid trading status")
        seen.add(code)
        # query_all_stock also contains indices and funds. Retain suspended
        # securities (0) alongside those reported as trading normally (1).
        if _A_SHARE.fullmatch(code):
            result[f"{code[3:]}.{code[:2].upper()}"] = status
    if not result:
        raise ValueError("no Shanghai or Shenzhen A shares on open day")
    return result


def _baostock(days: tuple[str, ...], *, market: bool) -> dict[str, str]:
    """Each invocation runs in its own worker because BaoStock uses a global session."""
    import baostock as bs

    try:
        if bs.login().error_code != "0":
            raise ValueError("BaoStock login failed")
        try:
            cursor = bs.query_trade_dates(start_date=days[0], end_date=days[-1])
            table = source_table(cursor)
            if table.columns != ("calendar_date", "is_trading_day"):
                raise ValueError("unexpected BaoStock calendar fields")
            sessions = _calendar(table.rows, days, "calendar_date", "is_trading_day")
            if not market:
                return sessions
            day = days[0]
            result = {"is_open": sessions[day]}
            if sessions[day] == "1":
                result.update(_stocks(bs.query_all_stock(day=day), day))
            return result
        finally:
            with suppress(Exception):
                bs.logout()
    except Exception:
        raise ValueError("BaoStock calendar or market observation unavailable") from None


def fetch_universe(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Observe one date. Only BaoStock supplies individual security statuses."""
    if type(trade_date) is not date or trade_date > datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise ValueError("expected a non-future observation date")
    if provider == "szse_calendar":
        return {"is_open": _szse(_month(trade_date))[trade_date.isoformat()]}
    if provider == "baostock_market":
        return _baostock((trade_date.isoformat(),), market=True)
    raise ValueError("unsupported market observation provider")


def fetch_calendar(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Return the whole civil month, with no inferred weekdays or omitted holidays."""
    if type(trade_date) is not date:
        raise ValueError("expected a calendar date")
    days = _month(trade_date)
    if provider == "szse_calendar":
        return _szse(days)
    if provider == "baostock_calendar":
        return _baostock(days, market=False)
    raise ValueError("unsupported monthly calendar provider")
