"""Review an ended month against two calendars before requesting the exact last session."""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.monthly_review import review_indicators
from ashare_decision_engine.data.providers import (
    monthly_indicators,
    monthly_valuation,
    public_universe,
)
from ashare_decision_engine.data.quote_review import is_monthly_stock
from ashare_decision_engine.orchestration.quote_race import SOURCE_ERRORS, QuoteAttempt, race_quotes

POLICY = "public-month.v1"
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_CALENDARS = tuple(public_universe.CALENDAR_ENDPOINTS)
_MARKET = "baostock_market"
_EASTMONEY = "eastmoney_basic"
_BASIC = "tushare_basic"
_ENDPOINTS = {
    **public_universe.CALENDAR_ENDPOINTS,
    _MARKET: public_universe.ENDPOINTS[_MARKET],
    **monthly_valuation.ENDPOINTS,
    **monthly_indicators.ENDPOINTS,
}
_MARKET_TIMEOUT = 45
ROLLOVER_TIMEOUT = 120


def _scope(
    month: str, with_tushare: bool, started_at: datetime, *, market_timeout: int = _MARKET_TIMEOUT
) -> tuple[dict[str, Any], tuple[str, ...]]:
    if (
        type(market_timeout) is not int
        or market_timeout not in (_MARKET_TIMEOUT, ROLLOVER_TIMEOUT)
        or not isinstance(month, str)
        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month)
        or type(with_tushare) is not bool
        or not isinstance(started_at, datetime)
        or started_at.utcoffset() is None
    ):
        raise ValueError("expected a month, explicit indicator option and aware start time")
    first = date.fromisoformat(f"{month}-01")
    if first >= started_at.astimezone(_SHANGHAI).date().replace(day=1):
        raise ValueError("month has not ended in Shanghai")
    count = calendar.monthrange(first.year, first.month)[1]
    days = tuple(f"{month}-{day:02d}" for day in range(1, count + 1))
    return {
        "kind": "month",
        "policy": POLICY,
        "policy_use_authorized": False,
        "month": month,
        "with_tushare": with_tushare,
        "started_at": started_at.isoformat(),
        "sources": {p: url for p, url in _ENDPOINTS.items() if p != _BASIC or with_tushare},
        "market_timeout_seconds": market_timeout,
    }, days


def _fetch_market(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    if provider == _EASTMONEY:
        return monthly_valuation.fetch_monthly_valuation(provider, symbol, trade_date)
    if provider == _BASIC:
        return monthly_indicators.fetch_indicators(provider, symbol, trade_date)
    if provider == _MARKET:
        return public_universe.fetch_universe(provider, symbol, trade_date)
    raise ValueError("unsupported monthly provider")


def _stocks(values: dict[str, str]) -> dict[str, str]:
    if not values or values == {"is_open": "0"}:
        return {}
    if values.get("is_open") != "1":
        raise ValueError("inconsistent market status")
    stocks = {}
    for code, flag in values.items():
        if code == "is_open":
            continue
        if flag not in ("0", "1"):
            raise ValueError("invalid trading flag")
        if is_monthly_stock(code):
            stocks[code] = flag
        elif not (
            re.fullmatch(r"689[0-9]{3}\.SH", code)
            or ("001001.SZ" <= code <= "001199.SZ" and code.endswith(".SZ"))
            or ("309800.SZ" <= code <= "309999.SZ" and code.endswith(".SZ"))
        ):
            raise ValueError("unexpected security in stock-list projection")
    if not stocks:
        raise ValueError("open market without stock observations")
    return stocks


def _board(code: str) -> str:
    if code.startswith("30"):
        return "chiNext"
    return "star" if code.startswith("688") else "main"


def _coverage(stocks: dict[str, str]) -> dict[str, dict[str, int]]:
    if not stocks:
        return {}
    result = {board: {"trading": 0, "suspended": 0} for board in ("main", "chiNext", "star")}
    for code, flag in stocks.items():
        result[_board(code)]["trading" if flag == "1" else "suspended"] += 1
    return result


def _attempt(attempt: QuoteAttempt, days: tuple[str, ...]) -> QuoteAttempt:
    if attempt.error is not None:
        error = (
            attempt.error
            if isinstance(attempt.error, str) and attempt.error in SOURCE_ERRORS
            else "FETCH_FAILED"
        )
        return replace(attempt, error=error, values={})
    values = attempt.values
    try:
        if (
            type(values) is not dict
            or not values
            or any(type(k) is not str or type(v) is not str for k, v in values.items())
        ):
            raise ValueError("invalid month observation")
        if attempt.provider in _CALENDARS:
            if values.keys() != set(days) or not set(values.values()) <= {"0", "1"}:
                raise ValueError("invalid calendar projection")
        elif attempt.provider == _MARKET:
            _stocks(values)
        elif attempt.provider == _EASTMONEY:
            monthly_valuation.parse_monthly_valuation(values)
        elif attempt.provider == _BASIC:
            monthly_indicators.parse_indicators(values)
        else:
            raise ValueError("unexpected month source")
    except (ValueError, TypeError, ArithmeticError):
        return replace(attempt, error="INVALID_VALUES", values={})
    return attempt


def _calendar_review(
    attempts: list[QuoteAttempt], days: tuple[str, ...]
) -> tuple[list[str], list[str]]:
    if len(attempts) != len(_CALENDARS) or {a.provider for a in attempts} != set(_CALENDARS):
        raise ValueError("missing or duplicate calendar attempt")
    if any(a.error for a in attempts):
        return [], []
    left, right = attempts
    conflicts = [d for d in days if left.values[d] != right.values[d]]
    sessions = [d for d in days if left.values[d] == "1"] if not conflicts else []
    return sessions, conflicts


def _evidence(attempt: QuoteAttempt) -> dict[str, Any]:
    return {
        "provider": attempt.provider,
        "endpoint": _ENDPOINTS[attempt.provider],
        "started_at": attempt.started_at.isoformat(),
        "observed_at": attempt.observed_at.isoformat(),
        "elapsed_ms": attempt.elapsed_ms,
        "values": dict(attempt.values),
        "error": attempt.error,
    }


def build_month(
    month: str,
    with_tushare: bool,
    started_at: datetime,
    decision_time: datetime,
    attempts: list[QuoteAttempt],
    *,
    market_timeout: int = _MARKET_TIMEOUT,
) -> dict[str, Any]:
    """Rebuild the complete review from validated, ordered observations without I/O."""
    scope, days = _scope(month, with_tushare, started_at, market_timeout=market_timeout)
    if (
        not isinstance(decision_time, datetime)
        or decision_time.utcoffset() is None
        or not started_at <= decision_time <= datetime.now(UTC)
        or not isinstance(attempts, list)
    ):
        raise ValueError("invalid monthly review clock or receipt")
    for a in attempts:
        if (
            not isinstance(a, QuoteAttempt)
            or type(a.provider) is not str
            or a.provider not in scope["sources"]
            or not isinstance(a.started_at, datetime)
            or a.started_at.utcoffset() is None
            or not isinstance(a.observed_at, datetime)
            or a.observed_at.utcoffset() is None
            or not started_at <= a.started_at <= a.observed_at <= decision_time
            or type(a.elapsed_ms) is not int
            or a.elapsed_ms < 0
            or type(a.values) is not dict
            or a != _attempt(a, days)
        ):
            raise ValueError("invalid monthly evidence")
    calendars, market = attempts[: len(_CALENDARS)], attempts[len(_CALENDARS) :]
    sessions, conflicts = _calendar_review(calendars, days)
    last = sessions[-1] if sessions else None
    expected = scope["sources"].keys() - set(_CALENDARS) if last else set()
    if (
        len(market) != len(expected)
        or {a.provider for a in market} != expected
        or any(a.started_at < max(c.observed_at for c in calendars) for a in market)
    ):
        raise ValueError("invalid market attempts or breached calendar gate")

    observations = {a.provider: a.values for a in market if a.error is None}
    flags = observations.get(_MARKET, {})
    if last and flags.get("is_open") == "0":
        conflicts.append(last)
    stocks = _stocks(flags)
    trading = {s for s, flag in stocks.items() if flag == "1"}
    review = review_indicators(
        trading if stocks else None,
        observations.get(_EASTMONEY, {}),
        observations.get(_BASIC, {}),
        with_tushare,
    )
    if conflicts or review["indicator_status"] == "CONFLICT":
        status = "CONFLICT"
    elif not observations:
        status = "UNAVAILABLE"
    elif review["indicator_status"] != "COMPLETE" or observations.keys() != expected:
        status = "PARTIAL"
    else:
        status = "COMPLETE"
    return {
        **scope,
        "stage": "FINAL",
        "status": status,
        "decision_time": decision_time.isoformat(),
        "trade_date": last,
        "trading_days": sessions,
        "calendar_conflicts": conflicts,
        "attempts": [_evidence(a) for a in attempts],
        "coverage": _coverage(stocks),
        "main_board": sorted(s for s in trading if _board(s) == "main"),
        "excluded_non_stocks": sorted(flags.keys() - stocks.keys() - {"is_open"}),
        **review,
    }


def monthly_events(
    month: str, *, with_tushare: bool = False, market_timeout: int = _MARKET_TIMEOUT
) -> Iterator[dict[str, Any]]:
    """Announce all planned sources and stream provisional summaries before reconciliation."""
    started_at = datetime.now(UTC)
    scope, days = _scope(month, with_tushare, started_at, market_timeout=market_timeout)
    yield {**scope, "stage": "STARTED"}
    attempts: list[QuoteAttempt] = []
    preview = {**scope, "stage": "PREVIEW", "provisional": True}
    sent_calendar = False
    for raw in race_quotes(
        _CALENDARS, "", date.fromisoformat(days[0]), fetch=public_universe.fetch_calendar
    ):
        result = _attempt(raw, days)
        attempts.append(result)
        if not sent_calendar and result.error is None:
            sent_calendar = True
            sessions = [d for d in days if result.values[d] == "1"]
            yield {
                **preview,
                "phase": "calendar",
                "provider": result.provider,
                "endpoint": _ENDPOINTS[result.provider],
                "observed_at": result.observed_at.isoformat(),
                "trade_date": sessions[-1] if sessions else None,
                "trading_days": sessions,
            }
    sessions, _ = _calendar_review(attempts, days)
    if sessions:
        providers = (_MARKET, _EASTMONEY, _BASIC) if with_tushare else (_MARKET, _EASTMONEY)
        for raw in race_quotes(
            providers,
            "",
            date.fromisoformat(sessions[-1]),
            fetch=_fetch_market,
            timeout_seconds=market_timeout,
        ):
            result = _attempt(raw, days)
            attempts.append(result)
            if result.error is None:
                stocks = _stocks(result.values) if result.provider == _MARKET else {}
                coverage = _coverage(stocks)
                yield {
                    **preview,
                    "phase": "market",
                    "provider": result.provider,
                    "endpoint": _ENDPOINTS[result.provider],
                    "observed_at": result.observed_at.isoformat(),
                    "trade_date": sessions[-1],
                    "coverage": coverage,
                    "main_board_count": coverage.get("main", {}).get("trading"),
                    "indicator_count": len(result.values) if result.provider != _MARKET else None,
                }
    yield build_month(
        month, with_tushare, started_at, datetime.now(UTC), attempts, market_timeout=market_timeout
    )
