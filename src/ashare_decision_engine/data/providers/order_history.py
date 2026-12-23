"""Eastmoney's dated, unadjusted stock cash-flow table, never an investor identity."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from time import time_ns
from typing import Any

from ashare_decision_engine.data.providers import public_activity as source
from ashare_decision_engine.data.quote_review import check_scope

LABEL = "eastmoney_flow"
ENDPOINT = source.ENDPOINTS[LABEL]
COLUMNS = ",".join(f"f{i}" for i in range(51, 66))
type Window = dict[str, dict[str, str]]


def page(symbol: str) -> str:
    return f"https://data.eastmoney.com/zjlx/{symbol[:6]}.html"


def validate(values: Window, days: list[str]) -> None:
    if len(days) != 5 or sorted(set(days)) != days or sorted(values) != days:
        raise ValueError("five exact sessions required")
    for day in days:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("invalid daily date")
        row = values[day]
        if set(row) != {*source.FLOW_FIELDS, "close_cny"} or any(
            not isinstance(v, str) or source._number(v, signed=True) != v for v in row.values()
        ):
            raise ValueError("invalid flow projection")
        if Decimal(row["close_cny"]) <= 0:
            raise ValueError("invalid raw close")
        main, small, medium, large, xl = (Decimal(row[k]) for k in source.FLOW_FIELDS)
        # Each subtotal is supplied separately in CNY. Permit one yuan of rounding,
        # never adjust an amount to force the row to balance.
        if abs(main - large - xl) > 1 or abs(main + small + medium) > 1:
            raise ValueError("inconsistent net cash amounts")


def fetch(symbol: str, days: list[str]) -> dict[str, Any]:
    if len(days) != 5 or days != sorted(set(days)):
        raise ValueError("five distinct dates required")
    check_scope(symbol, date.fromisoformat(days[-1]), datetime.now(UTC))
    market = int(symbol.endswith(".SH"))
    raw = source._get(
        LABEL,
        {
            "cb": "ashareTable",
            "lmt": "0",
            "klt": "101",
            "fields1": "f1,f2,f3,f7",
            "fields2": COLUMNS,
            "secid": f"{market}.{symbol[:6]}",
            "_": str(time_ns() // 1_000_000),
        },
        referer=page(symbol),
    )
    return evidence(raw, symbol, days)


def from_response(raw: bytes, symbol: str, days: list[str]) -> dict[str, Any]:
    """Re-validate a previously retrieved response at import time, with no historical use."""
    if len(raw) > 524288:
        raise ValueError("flow response too large")
    return evidence(json.loads(raw, object_pairs_hook=source._unique), symbol, days)


def evidence(packet: dict[str, Any], symbol: str, days: list[str]) -> dict[str, Any]:
    project(packet, symbol, days)
    data = packet["data"]
    return {
        "rc": packet["rc"],
        "data": {
            "market": data["market"],
            "code": data["code"],
            "klines": [x for x in data["klines"] if x.split(",", 1)[0] in days],
        },
    }


def project(packet: dict[str, Any], symbol: str, days: list[str]) -> Window:
    market = int(symbol.endswith(".SH"))
    data = packet["data"]
    rows = data["klines"]
    if (
        type(packet["rc"]) is not int
        or packet["rc"] != 0
        or type(data["market"]) is not int
        or data["market"] != market
        or data["code"] != symbol[:6]
        or not isinstance(rows, list)
        or not 5 <= len(rows) <= 250
    ):
        raise ValueError("invalid daily stock flow table")
    result: Window = {}
    seen = set()
    for row in rows:
        if not isinstance(row, str):
            raise ValueError("invalid row")
        parts = row.split(",")
        key = parts[0]
        if len(parts) != 15 or date.fromisoformat(key).isoformat() != key or key in seen:
            raise ValueError("ambiguous cash flow data")
        seen.add(key)
        if key in days:
            result[key] = {
                k: source._number(val, signed=True)
                for k, val in zip(source.FLOW_FIELDS, parts[1:6], strict=True)
            }
            result[key]["close_cny"] = source._number(parts[11])
    validate(result, days)
    return result
