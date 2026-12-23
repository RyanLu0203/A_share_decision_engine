"""A bounded, unadjusted Tencent price observation. Volume units are not assumed."""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal

TENCENT_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"


def fetch_tencent(symbol: str, trade_date: date) -> dict[str, str]:
    import httpx

    code, exchange = symbol.split(".")
    key = exchange.lower() + code
    day = trade_date.isoformat()
    with (
        httpx.Client(timeout=6, follow_redirects=False, trust_env=False) as client,
        client.stream(
            "GET", TENCENT_URL, params={"param": f"{key},day,{day},{day},1,"}
        ) as response,
    ):
        response.raise_for_status()
        raw = bytearray()
        for chunk in response.iter_bytes(chunk_size=16384):
            raw.extend(chunk)
            if len(raw) > 524288:
                raise ValueError("quote response beyond budget")
    return _parse_daily(bytes(raw), key, day)


def _parse_daily(raw: bytes, key: str, day: str) -> dict[str, str]:
    payload = json.loads(raw, parse_float=Decimal)
    if type(payload["code"]) is not int or payload["code"] != 0:
        raise ValueError("quote unavailable")
    # Never fall back to a qfqday/hfqday series or an adjacent trading date.
    rows = payload["data"][key]["day"]
    if not isinstance(rows, list) or len(rows) not in (1, 2):
        raise ValueError("expected a single daily quote")
    # The API can include one preceding session along with the requested close.
    # Never select it or relax the date check on the final observation.
    if len(rows) == 2:
        before = rows[0]
        if (
            not isinstance(before, list)
            or len(before) < 6
            or not isinstance(before[0], str)
            or date.fromisoformat(before[0]).isoformat() != before[0]
            or before[0] >= day
        ):
            raise ValueError("ambiguous quote window")
    row = rows[-1]
    if not isinstance(row, list) or len(row) < 6 or row[0] != day:
        raise ValueError("quote scope mismatch")
    if not re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,12})?", str(row[5])):
        raise ValueError("invalid volume evidence")
    volume = Decimal(str(row[5]))
    if not volume.is_finite() or volume <= 0:
        raise ValueError("no evidenced trades")
    fields = ("open_cny", "close_cny", "high_cny", "low_cny")
    return {field: str(row[i]) for i, field in enumerate(fields, 1)}
