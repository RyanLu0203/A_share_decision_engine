"""Point-in-time research queues. They confer no execution rights."""

from __future__ import annotations

from math import inf, isfinite
from typing import Any

from ashare_decision_engine.features.entry_conditions import RULES, VALUE

type Row = dict[str, Any]
VERSION = "diagnosis-focus.v1"
BATCH = 5
MAX_MONTHLY = 10


def _known(x: object, bound: float = inf) -> bool:
    return (
        isinstance(x, (int, float)) and not isinstance(x, bool) and isfinite(x) and 0 <= x <= bound
    )


def monthly(stocks: list[Row]) -> list[Row]:
    """Rank qualified C rows at the monthly close. Never consume the daily panel."""
    out = []
    for s in stocks:
        if (
            s["selected"] is not True
            or s["status"] != "PASS"
            or s["flags"]
            or s["trading"] != "1"
            or not s["name"]
            or s["industry"] == "--"
            or type(s["rank"]) is not int
            or s["rank"] < 1
            or not _known(s["price"])
            or s["price"] == 0
            or not all(s["checks"].get(k) is True for k in ("cfo", "accruals", "leverage"))
            or not _known(s["blend3"], 1)
            or not _known(s["score"], 100)
        ):
            continue
        # Keep the original relative weights of the two monthly components.
        points = (100 * s["blend3"] * VALUE["valuation"] + s["score"] * VALUE["quality"]) / (
            VALUE["valuation"] + VALUE["quality"]
        )
        out.append(dict(symbol=s["id"], points=points))
    return sorted(out, key=lambda r: (-r["points"], r["symbol"]))


def priority(data: Row) -> list[str]:
    """Preload the monthly leaders, then high-value names without a detailed receipt."""
    center = data["center"]
    month = monthly(data["stocks"])
    allowed = {r["symbol"] for r in month}
    queue = [r["symbol"] for r in month[:MAX_MONTHLY]]
    reports = center["reports"]
    ready = [
        sym
        for sym, r in reports.items()
        if sym in allowed
        and r["dailyC"]
        and r["monthlyC"]
        and not r["veto"]
        and r["state"] == "UNVERIFIED"
        and len(r["gaps"]) == 1
        and r["gaps"][0] == "尚未完成单股多源核对"
        and r["value"]["score"] is not None
        and r["value"]["score"] >= RULES["minValue"]
        and r["timing"]["low"] is not None
    ]
    ready.sort(
        key=lambda sym: (
            len(reports[sym]["waiting"]),
            -reports[sym]["timing"]["low"],
            -reports[sym]["value"]["score"],
            sym,
        )
    )
    return [sym for sym in dict.fromkeys(queue + ready) if sym not in center["details"]]


def focus(data: Row) -> Row:
    return dict(
        version=VERSION,
        monthly=monthly(data["stocks"]),
        batch=BATCH,
        queue=priority(data),
        valuation=VALUE["valuation"],
        quality=VALUE["quality"],
    )
