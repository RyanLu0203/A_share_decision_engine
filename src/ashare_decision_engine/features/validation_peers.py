"""Prospective peer search. No model result, article, return or position is an input."""

from __future__ import annotations

from math import isfinite
from typing import Any

from ashare_decision_engine.features.agent_diagnosis import risk
from ashare_decision_engine.features.entry_conditions import RULES, evaluate
from ashare_decision_engine.features.event_comparison import CALIPER

type Row = dict[str, Any]
VERSION = "public-news-peer-screen.v1"
LIMIT = 2
ALLOWED = {"WAIT", "WATCH", "PAPER"}


def _score(value: float | None) -> bool:
    return value is not None and isfinite(value) and 0 <= value <= 100


def _valid(r: Row) -> bool:
    return r["state"] in ALLOWED and _score(r["value"]) and _score(r["timing"])


def _screen(data: Row, stock: Row) -> Row | None:
    """Rebuild the common 70 points even for stocks already reviewed in the workbench."""
    c = data["center"]
    k = stock["id"]
    if stock["status"] != "PASS":
        return None
    row = evaluate(
        stock, c["rows"][k], c["sectors"][stock["industry"]], c["market"], data["date"], None
    )
    gate = risk(
        row,
        c.get("quarterly", {}).get("rows", {}).get(k),
        c.get("funding", {}).get("rows", {}).get(k),
    )
    if gate["veto"] or set(gate["gaps"]) != {"尚未完成单股多源核对"}:
        return None
    value = row["value"]["score"]
    low, high = row["timing"]["low"], row["timing"]["high"]
    if not all(_score(x) for x in (value, low, high)) or row["timing"]["known"] != 70:
        return None
    return dict(
        symbol=k,
        name=stock["name"],
        industry=stock["industry"],
        value=value,
        low=low,
        high=high,
        watch=not (row["monthlyC"] and row["dailyC"] and value >= RULES["minValue"]),
    )


def shortlist(data: Row, signal: Row) -> list[Row]:
    c = data["center"]
    if (c["panel"], c["market"]["day"], data["date"]) != (
        signal["panel"],
        signal["day"],
        signal["formation"],
    ):
        raise ValueError("different initial peer universe")
    sectors = {t["industry"] for t in signal["roster"] if t["symbol"]}
    rows = {}
    for stock in data["stocks"]:
        if stock["industry"] in sectors and (r := _screen(data, stock)):
            if r["symbol"] in rows:
                raise ValueError("duplicate issuer")
            rows[r["symbol"]] = r
    plans = []
    for target in signal["roster"]:
        name = target["symbol"]
        if not name:
            continue
        t = signal["stocks"][name]
        base = rows.get(name)
        ranked = []
        if base and _valid(t) and base["industry"] == target["industry"]:
            for sym, x in rows.items():
                if sym in signal["stocks"] or x["industry"] != base["industry"]:
                    continue
                gap = abs(t["value"] - x["value"])
                if (
                    x["watch"] != (t["state"] == "WATCH")
                    or gap > CALIPER
                    or x["low"] > t["timing"] + CALIPER
                    or x["high"] < t["timing"] - CALIPER
                ):
                    continue
                ranked.append(dict(**x, distance=gap + abs(base["low"] - x["low"])))
        ranked.sort(key=lambda r: (r["distance"], r["symbol"]))
        plans.append(
            dict(
                anchor=name,
                name=target["name"],
                industry=target["industry"],
                eligible=len(ranked),
                candidates=ranked[:LIMIT],
            )
        )
    return plans


def compare(anchor: Row, other: Row) -> Row:
    """A numerical match is a lead only. Actual pairing needs two dated, distinct directions."""
    if (
        anchor["symbol"] == other["symbol"]
        or anchor["industry"] != other["industry"]
        or anchor["panel"] != other["panel"]
        or anchor["day"] != other["day"]
    ):
        raise ValueError("wrong peer identity or close")
    result: Row = dict(valueGap=None, timingGap=None)
    if not _valid(anchor) or not _valid(other):
        return {**result, "status": "RISK"}
    v = abs(anchor["value"] - other["value"])
    t = abs(anchor["timing"] - other["timing"])
    if (anchor["state"], anchor["baseline"]) != (other["state"], other["baseline"]):
        status = "STATE"
    elif max(v, t) > CALIPER:
        status = "SCORES"
    elif not (anchor["headlines"] and other["headlines"]):
        status = "NO_TITLES"
    else:
        status = "COMPARABLE"
    return dict(valueGap=v, timingGap=t, status=status)
