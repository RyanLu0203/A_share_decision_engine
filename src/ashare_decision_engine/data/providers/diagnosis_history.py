"""Bounded, dated, unadjusted OHLCVA and split/dividend factor observations.

The SDK has process-global state. Only call fetch in an isolated quote-race worker.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from ashare_decision_engine.data.quote_review import check_scope

SOURCE = "baostock_adjustments"
ENDPOINT = "baostock.query_adjust_factor + query_history_k_data_plus(adjustflag=3)"
FIELDS = "date,code,open,high,low,close,preclose,volume,amount,adjustflag,tradestatus"
LOOKBACK_DAYS = 520
type Feed = list[list[Any]]


def _rows(reader: Any, limit: int) -> Iterable[list[str]]:
    if reader.error_code != "0":
        raise ValueError("unavailable SDK query")
    n = 0
    while reader.next():
        n += 1
        if n > limit:
            raise ValueError("excessive history")
        yield reader.get_row_data()
    if reader.error_code != "0":
        raise ValueError("interrupted SDK query")


def _date(stamp: str, day: date, previous: str) -> None:
    d = date.fromisoformat(stamp)
    if d.isoformat() != stamp or stamp <= previous or d > day or d.year < 1990:
        raise ValueError("invalid observation date")


def _positive(value: object) -> bool:
    return (
        type(value) in (float, int)
        and isinstance(value, (float, int))
        and 0 < value < 10**18
        and math.isfinite(value)
    )


def validate(factors: Feed, bars: Feed, day: date) -> None:
    """Use only backward factors, normalized to the latest session during feature building."""
    if not factors or len(factors) > 1024 or factors[0][1] != 1 or len(bars) > LOOKBACK_DAYS + 1:
        raise ValueError("factor origin or length mismatch")
    previous = ""
    for stamp, factor in factors:
        _date(stamp, day, previous)
        if not _positive(factor):
            raise ValueError("invalid factor")
        previous = stamp
    previous = ""
    for stamp, opened, high, low, close, prior, volume, amount in bars:
        _date(stamp, day, previous)
        if (
            date.fromisoformat(stamp) < day - timedelta(days=LOOKBACK_DAYS)
            or date.fromisoformat(stamp).weekday() > 4
            or not all(_positive(v) for v in (opened, high, low, close, volume, amount))
            or type(volume) is not int
            or (prior is not None and not _positive(prior))
            or not low <= min(opened, close) <= max(opened, close) <= high
            or not low - 0.01 <= amount / volume <= high + 0.01
        ):
            raise ValueError("invalid unadjusted OHLCVA")
        previous = stamp


def project(
    code: str, day: date, events: Iterable[list[str]], quotes: Iterable[list[str]]
) -> tuple[Feed, Feed]:
    factors: Feed = []
    bars: Feed = []
    for security, stamp, _forward, backward, _relative in events:
        if security != code:
            raise ValueError("factor for another security")
        factors.append([stamp, float(backward)])
    previous = ""
    for stamp, security, opened, high, low, close, prior, volume, amount, flag, trading in quotes:
        _date(stamp, day, previous)
        previous = stamp
        if security != code or flag != "3" or trading not in ("0", "1"):
            raise ValueError("expected exact code and unadjusted history")
        if trading == "1" and (int(volume) > 0 or float(amount) > 0):
            bars.append(
                [
                    stamp,
                    float(opened),
                    float(high),
                    float(low),
                    float(close),
                    float(prior) if prior and float(prior) != 0 else None,
                    int(volume),
                    float(amount),
                ]
            )
    validate(factors, bars, day)
    return factors, bars


def fetch(symbol: str, day: date) -> dict[str, str]:
    import baostock as bs

    check_scope(symbol, day, datetime.now(UTC))
    code = symbol[-2:].lower() + "." + symbol[:6]
    if bs.login().error_code != "0":
        raise ValueError("BaoStock unavailable")
    try:
        events = list(_rows(bs.query_adjust_factor(code, "1990-01-01", day.isoformat()), 1024))
        history = bs.query_history_k_data_plus(
            code,
            FIELDS,
            start_date=(day - timedelta(days=LOOKBACK_DAYS)).isoformat(),
            end_date=day.isoformat(),
            frequency="d",
            adjustflag="3",
        )
        factors, bars = project(code, day, events, _rows(history, LOOKBACK_DAYS + 1))
    finally:
        bs.logout()
    return {
        "observations": json.dumps(factors, allow_nan=False),
        "extra": json.dumps(bars, allow_nan=False),
    }
