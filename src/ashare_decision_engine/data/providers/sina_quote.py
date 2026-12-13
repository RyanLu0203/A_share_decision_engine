"""Sina's rolling daily K-line window, restricted to one exact unadjusted session."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from time import monotonic

from ashare_decision_engine.data.quote_review import check_scope

SINA_URL = "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_k_{symbol}=/CN_MarketDataService.getKLineData"
_WINDOW = 1023
_MAX_BYTES = 524_288
_TIMEOUT = 6.0
_BANNER = b"/*<script>location.href='//sina.com';</script>*/"
_PRICES = ("open", "high", "low", "close")
_COLUMNS = frozenset((*_PRICES, "day", "volume"))


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate Sina response field")
    return row


def _positive(value: object) -> Decimal:
    text = str(value)
    if not re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,12})?", text):
        raise ValueError("invalid Sina numeric field")
    number = Decimal(text)
    if number <= 0:
        raise ValueError("missing or invalid Sina trading activity")
    return number


def _parse_daily(raw: bytes, key: str, trade_date: date) -> dict[str, str]:
    # The JSONP rows do not echo the symbol. Bind the callback to the same
    # validated symbol as the query and parse its JSON argument without executing JS.
    wrapper = f"var _k_{key}=(".encode("ascii")
    body = raw.removeprefix(_BANNER).strip()
    if not body.startswith(wrapper) or not body.endswith(b");"):
        raise ValueError("unexpected Sina quote wrapper")
    try:
        rows = json.loads(
            body[len(wrapper) : -2].decode("utf-8"),
            parse_float=Decimal,
            object_pairs_hook=_unique_fields,
        )
    except (ValueError, RecursionError):
        raise ValueError("invalid Sina quote payload") from None
    if not isinstance(rows, list) or not 0 < len(rows) <= _WINDOW:
        raise ValueError("invalid Sina quote window")
    previous = None
    result = None
    for row in rows:
        if not isinstance(row, dict) or row.keys() != _COLUMNS:
            raise ValueError("unexpected Sina daily quote fields")
        day = row["day"]
        try:
            current = date.fromisoformat(day)
        except (TypeError, ValueError):
            raise ValueError("invalid Sina session date") from None
        if current.isoformat() != day or (previous is not None and current <= previous):
            raise ValueError("unordered or repeated Sina session")
        previous = current
        if current == trade_date:
            # Volume is evidence of activity only. No verified unit or turnover
            # field is available for this endpoint, so publish prices alone.
            _positive(row["volume"])
            prices = {name: _positive(row[name]) for name in _PRICES}
            for name in ("open", "close"):
                if not prices["low"] <= prices[name] <= prices["high"]:
                    raise ValueError("inconsistent Sina price range")
            result = {f"{name}_cny": format(value, "f") for name, value in prices.items()}
    if result is None:
        raise ValueError("requested session missing from Sina rolling window")
    return result


def fetch_sina(symbol: str, trade_date: date) -> dict[str, str]:
    """Request the last 1,023 daily bars and return only the exact requested date."""
    import httpx

    if type(trade_date) is not date or not isinstance(symbol, str):
        raise ValueError("expected a security symbol and a trading date")
    check_scope(symbol, trade_date, datetime.now(UTC))
    code, exchange = symbol.split(".")
    key = exchange.lower() + code
    params = {"symbol": key, "scale": "240", "ma": "no", "datalen": str(_WINDOW)}
    raw = bytearray()
    deadline = monotonic() + _TIMEOUT
    try:
        with (
            httpx.Client(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client,
            client.stream("GET", SINA_URL.format(symbol=key), params=params) as response,
        ):
            response.raise_for_status()
            for chunk in response.iter_bytes(chunk_size=16_384):
                if monotonic() > deadline or len(raw) + len(chunk) > _MAX_BYTES:
                    raise ValueError("Sina quote response exceeded budget")
                raw.extend(chunk)
    except httpx.HTTPError:
        raise ValueError("Sina daily quote unavailable") from None
    return _parse_daily(bytes(raw), key, trade_date)
