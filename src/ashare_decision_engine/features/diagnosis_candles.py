"""Unadjusted OHLC for display. Nothing here is an input to the stock evaluator."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date
from typing import Any

type Row = dict[str, Any]
type Bar = list[Any]
PERIODS = ("day", "month", "year")
WINDOW = {"day": 250, "month": 180, "year": 50}
METHOD = "previous-completed-period.classic-pivots.v1"


def pivot_levels(rows: list[Bar]) -> Row | None:
    """Classical S1/R1 and S2/R2, calculated without the rightmost (possibly open) bar."""
    if len(rows) < 2:
        return None
    stamp, _, high, low, close = rows[-2]
    if high <= low:
        return None
    p = (high + low + close) / 3
    return dict(
        anchor=stamp, pivot=p, s1=2 * p - high, r1=2 * p - low, s2=p - high + low, r2=p + high - low
    )


def _series(rows: list[Bar], kind: str, day: str) -> dict[str, Bar]:
    size = {"day": 10, "month": 7, "year": 4}[kind]
    result: dict[str, Bar] = {}
    for row in rows:
        stamp, op, hi, lo, cl = row
        if (
            date.fromisoformat(stamp).isoformat() != stamp
            or stamp > day
            or any(
                type(x) not in (int, float) or not math.isfinite(x) or x <= 0
                for x in (op, hi, lo, cl)
            )
            or not lo <= min(op, cl) <= max(op, cl) <= hi
            or (result and stamp[:size] <= next(reversed(result)))
        ):
            raise ValueError("invalid candle observation")
        result[stamp[:size]] = row
    return result


def _roll(rows: list[Bar], width: int) -> dict[str, Bar]:
    """Only aggregate groups with a left boundary. The first bucket may be truncated."""
    buckets: dict[str, list[Bar]] = defaultdict(list)
    for row in rows:
        buckets[row[0][:width]].append(row)
    return {
        k: [bars[-1][0], bars[0][1], max(b[2] for b in bars), min(b[3] for b in bars), bars[-1][4]]
        for k, bars in list(buckets.items())[1:]
    }


def _merge(
    groups: dict[str, dict[str, Bar]],
    kind: str,
    through: str,
    panel: dict[str, float | None],
    prior_gaps: list[str],
) -> Row:
    result = []
    counts: dict[str, int] = defaultdict(int)
    skipped = []
    size = {"day": 10, "month": 7, "year": 4}[kind]
    incomplete = {k[:size] for k in prior_gaps}
    attribution = []
    keys = {key for g in groups.values() for key in g}
    if keys and kind == "day":
        # A verified panel close within the window proves a trading day is missing even
        # when both OHLC feeds omit it. Do not bridge that gap for pivots or aggregates.
        first = min(keys)
        keys.update(k for k, price in panel.items() if k >= first and price is not None)
    for key in sorted(keys):
        items = [
            (name, g[key])
            for name, g in groups.items()
            if key in g and not (key in incomplete and name.startswith("derived_"))
        ]
        if not items:
            skipped.append(key)
            continue
        _, bar = items[0]
        known = panel.get(bar[0])
        if any(v != bar for _, v in items[1:]) or (known is not None and known != bar[-1]):
            skipped.append(key)
            continue
        result.append(bar)
        attributed = "+".join(n for n, _ in items)
        counts[attributed] += 1
        attribution.append(attributed)
    current = bool(result and result[-1][0] == through)
    latest = result[-1][0][:size] if current else None
    recent_gap = any(k > result[-2][0][:size] for k in skipped) if len(result) > 1 else True
    levels = pivot_levels(result) if current and not recent_gap else None
    return dict(
        bars=result,
        attribution=attribution,
        counts=dict(counts),
        skipped=skipped,
        current=current,
        latest=latest,
        levels=levels,
    )


def candles(receipt: Row, market: Row, row: Row) -> Row:
    """Reconcile all independent observations by complete bar, quarantining disagreements."""
    day = market["day"]
    if receipt["day"] != day or receipt["symbol"] != row["symbol"] or market["days"][-1] != day:
        raise ValueError("wrong candle scope")
    obs = receipt["observations"]
    panel = dict(zip(market["days"][-20:], row["last20"], strict=True))
    panel[day] = row["close"]
    daily = _merge(
        {p: _series(obs.get(p, []), "day", day) for p in ("tencent_day", "sina_day")},
        "day",
        day,
        panel,
        [],
    )
    months = _merge(
        {
            "tencent_month": _series(obs.get("tencent_month", []), "month", day),
            "derived_days": _roll(daily["bars"], 7),
        },
        "month",
        day,
        panel,
        daily["skipped"],
    )
    years = _merge(
        {
            "tencent_year": _series(obs.get("tencent_year", []), "year", day),
            "derived_months": _roll(months["bars"], 4),
        },
        "year",
        day,
        panel,
        months["skipped"],
    )
    periods = {"day": daily, "month": months, "year": years}
    for k, s in periods.items():
        s["available"] = len(s["bars"])
        s["bars"] = s["bars"][-WINDOW[k] :]
        s["attribution"] = s["attribution"][-WINDOW[k] :]
        if row["close"] is None or row["suspended"]:
            s.update(current=False, latest=None, levels=None)
    return dict(method=METHOD, **periods)
