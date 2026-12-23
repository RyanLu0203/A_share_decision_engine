"""Read the CSI 800 total-return index by its actual code. No price-index fallback."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from ashare_decision_engine.data.providers.public_universe import (
    CALENDAR_ENDPOINTS,
    _baostock,
    _month,
    fetch_calendar,
)
from ashare_decision_engine.data.quote_review import check_eod

CODE = "H00906"
SOURCE = "csindex_tri"
ENDPOINTS = {
    SOURCE: "https://www.csindex.com.cn/csindex-home/perf/index-perf",
    **CALENDAR_ENDPOINTS,
}
MONTHS = 7


def months(day: date) -> list[date]:
    first = day.replace(day=1)
    out = [first]
    for _ in range(MONTHS - 1):
        first = (first - timedelta(days=1)).replace(day=1)
        out.append(first)
    return out


def parse(raw: bytes, day: date) -> dict[str, str]:
    data = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
    if (
        data.get("code") != "200"
        or data.get("success") is not True
        or not isinstance(data.get("data"), list)
    ):
        raise ValueError("unverified CSI response")
    start = months(day)[-1]
    values: dict[str, str] = {}
    for row in data["data"]:
        stamp = row["tradeDate"]
        d = datetime.strptime(stamp, "%Y%m%d").date()
        price = row["close"]
        if (
            row["indexCode"] != CODE
            or row["indexNameCnAll"] != "中证800全收益指数"
            or stamp != d.strftime("%Y%m%d")
            or not start <= d <= day
            or d.isoformat() in values
            or not isinstance(price, Decimal)
            or not price.is_finite()
            or not 0 < price < 10**8
        ):
            raise ValueError("unexpected CSI 800 TRI observation")
        values[d.isoformat()] = str(price)
    if not values:
        raise ValueError("missing CSI observations")
    return values


def fetch(provider: str, symbol: str, day: date) -> dict[str, str]:
    import httpx

    check_eod(day, datetime.now(UTC))
    if symbol != CODE or provider not in ENDPOINTS:
        raise ValueError("expected CSI 800 total return")
    if provider == "baostock_calendar":
        dates = tuple(d for m in reversed(months(day)) for d in _month(m))
        return _baostock(dates, market=False)
    if provider in CALENDAR_ENDPOINTS:
        return {
            d: flag
            for month in months(day)
            for d, flag in fetch_calendar(provider, "", month).items()
        }
    params = {
        "indexCode": CODE,
        "startDate": months(day)[-1].strftime("%Y%m%d"),
        "endDate": day.strftime("%Y%m%d"),
    }
    raw = bytearray()
    with httpx.stream(
        "GET",
        ENDPOINTS[provider],
        params=params,
        timeout=10,
        follow_redirects=False,
        trust_env=False,
    ) as response:
        response.raise_for_status()
        for block in response.iter_bytes(65536):
            raw.extend(block)
            if len(raw) > 524288:
                raise ValueError("oversize CSI response")
    return parse(bytes(raw), day)
