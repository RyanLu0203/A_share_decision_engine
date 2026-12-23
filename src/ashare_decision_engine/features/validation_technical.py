"""Read-only checks of a registered technical screen against its own dated observations.

Use the original configured window, smoothing convention and thresholds. No refitting,
adjustment to a previous close, or inference of a missing level is permitted here.
"""

from __future__ import annotations

from itertools import pairwise
from math import fsum, isclose, isfinite
from statistics import median
from typing import Any

from ashare_decision_engine.features.diagnosis_zones import CONFIG

type Row = dict[str, Any]
type Bars = list[list[Any]]
ERROR = "technical evidence mismatch"


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError(ERROR)


def _same(value: object, target: float) -> None:
    _require(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
        and isclose(value, target, rel_tol=1e-10, abs_tol=1e-9)
    )


def _smoothed(values: list[float]) -> list[float]:
    n = CONFIG["wilder"]
    out = [fsum(values[:n]) / n]
    for v in values[n:]:
        out.append(((n - 1) * out[-1] + v) / n)
    return out


def _direction(bars: Bars, zones: Row) -> None:
    """Batch formula for Wilder averages. ATR includes the first range, DMI starts at change 1."""
    ranges, rises, falls = [], [], []
    for prior, bar in pairwise(bars):
        high, low, last = bar[2], bar[3], prior[4]
        ranges.append(max(high - low, abs(high - last), abs(low - last)))
        up, down = high - prior[2], prior[3] - low
        rises.append(up if up > down and up > 0 else 0.0)
        falls.append(down if down > up and down > 0 else 0.0)
    atr = _smoothed([bars[0][2] - bars[0][3], *ranges])
    _same(zones["priorAtr"], atr[-2])
    _same(zones["atr"], atr[-1])
    true_range, positive, negative = map(_smoothed, (ranges, rises, falls))
    dx = [
        100 * abs(up - dn) / (up + dn) if up + dn else 0.0
        for up, dn in zip(positive, negative, strict=True)
    ]
    _same(zones["adx"], _smoothed(dx)[-1])
    for name, changes in (("plusDI", positive), ("minusDI", negative)):
        _same(zones[name], 100 * changes[-1] / true_range[-1] if true_range[-1] else 0.0)


type Contact = tuple[int, float, str]


def _nearest(prior: Bars, radius: float) -> tuple[list[Contact], list[Contact]]:
    """Independently enumerate *all* confirmed extrema so a closer band cannot be omitted."""
    if radius <= 0:
        return [], []
    wing = CONFIG["wing"]
    contacts: list[Contact] = []
    # A tied maximum or minimum is not a strict swing. Today cannot be a confirming bar.
    for start in range(len(prior) - 2 * wing):
        index = start + wing
        window = prior[start : index + wing + 1]
        for col, kind, extreme in ((2, "high", max), (3, "low", min)):
            observed = [bar[col] for bar in window]
            value = observed[wing]
            if value == extreme(observed) and observed.count(value) == 1:
                contacts.append((index, value, kind))

    groups: list[tuple[float, list[Contact]]] = []
    # Partition by distance to the lowest remaining price, not distance to the last pivot.
    # Sort contacts chronologically within each partition and enforce trading-day spacing.
    while contacts:
        floor = min(c[1] for c in contacts)
        group = sorted(c for c in contacts if c[1] - floor <= radius)
        contacts = [c for c in contacts if c[1] - floor > radius]
        independent: list[Contact] = []
        for c in group:
            if not independent or c[0] - independent[-1][0] >= CONFIG["spacing"]:
                independent.append(c)
        if len(independent) >= CONFIG["minTouches"]:
            groups.append((median(v for _, v, _ in independent), independent))

    previous = prior[-1][4]
    # Complete-link groups occupy strictly increasing, disjoint price ranges.
    support = next((c for mid, c in reversed(groups) if mid < previous), [])
    resistance = next((c for mid, c in groups if mid >= previous), [])
    return support, resistance


def _check_band(prior: Bars, band: Row | None, radius: float, expected: list[Contact]) -> None:
    if band is None:
        _require(not expected)
        return
    tests = band["tests"]
    _require(type(band["hits"]) is int and len(tests) == band["hits"] == len(expected) > 0)
    for test, (index, value, kind) in zip(tests, expected, strict=True):
        _require(test["kind"] == kind and test["day"] == prior[index][0])
        _require(test["confirmed"] == prior[index + CONFIG["wing"]][0])
        _same(test["value"], value)
    _require(band["confirmed"] == tests[-1]["confirmed"])
    mid = median(v for _, v, _ in expected)
    _same(band["level"], mid)
    _same(band["low"], mid - radius)
    _same(band["high"], mid + radius)


def _checks(prices: Row, z: Row, sessions: list[str], close_fen: int) -> None:
    series = prices["adjusted"]
    days = [b[0] for b in series]
    minimum = CONFIG["warmup"]
    _require(len(series) == prices["coverage"] >= minimum and days == sorted(set(days)))
    _require(len(sessions) >= minimum and days[-minimum:] == sessions[-minimum:])
    _require(not prices["provisional"] and prices["asOf"] == z["asOf"] == days[-1])
    _require(z["frozenAt"] == days[-2] and prices["factors"][days[-1]] == 1)
    bars = series[-CONFIG["window"] :]
    _require(
        all(
            len(b) == 5
            and all(isfinite(v) and v > 0 for v in b[1:])
            and b[3] <= min(b[1], b[4]) <= max(b[1], b[4]) <= b[2]
            for b in bars
        )
    )
    last, prev = bars[-1][4], bars[-2][4]
    _require(type(close_fen) is int and close_fen > 0)
    _same(last, close_fen / 100)
    _same(z["price"], last)
    _same(z["anchorPrice"], prev)
    for n in (20, 60):
        _same(z[f"ma{n}"], fsum(b[4] for b in bars[-n:]) / n)
    _direction(bars, z)

    n, m = CONFIG["amountDays"], CONFIG["obvDays"]
    volume = [prices["trades"][d]["shares"] for d in days[-n - 1 :]]
    _require(all(isfinite(q) and q > 0 for q in volume))
    _same(z["volumeRatio"], volume[-1] / (fsum(volume[:-1]) / n))
    _same(
        z["obvChange"],
        fsum(
            volume[i] * ((bars[i][4] > bars[i - 1][4]) - (bars[i][4] < bars[i - 1][4]))
            for i in range(-m, 0)
        ),
    )

    support, resistance = z["support"], z["resistance"]
    _require(z["available"] is True and z["policy"] == CONFIG and z["count"] == len(bars))
    radius = CONFIG["radiusAtr"] * z["priorAtr"]
    prior = bars[:-1]
    nearest = _nearest(prior, radius)
    for band, contacts in zip((support, resistance), nearest, strict=True):
        _check_band(prior, band, radius, contacts)
    margin = CONFIG["confirmAtr"] * z["priorAtr"]
    below = support is not None and last < support["low"] - margin
    bounce = (
        support is not None
        and support["low"] - margin <= bars[-1][3] <= support["high"]
        and last > max(prev, support["high"])
    )
    above = resistance is not None and last > resistance["high"] + margin
    _require(z["above"] is above)
    breakout = above and z["volumeRatio"] >= CONFIG["breakoutRatio"]
    _require(z["below"] is below and z["bounce"] is bounce and z["breakout"] is breakout)
    room = resistance is None or resistance["low"] - last > CONFIG["headroomAtr"] * z["priorAtr"]
    strong = last >= z["ma20"] >= z["ma60"] and z["plusDI"] > z["minusDI"]
    inflow = z["volumeRatio"] >= CONFIG["volumeFloor"] and z["obvChange"] > 0
    enter = not below and (breakout or (strong and inflow and (room or bounce)))
    leave = below or (
        last < z["ma20"]
        and z["minusDI"] > z["plusDI"]
        and z["adx"] >= CONFIG["adxFloor"]
        and z["volumeRatio"] >= CONFIG["volumeRisk"]
        and z["obvChange"] < 0
    )
    flags = z["researchFlags"]["combined"]
    _require(flags["enter"] is enter and flags["exit"] is leave and not (enter and leave))


def verify(prices: Row, zones: Row, sessions: list[str], close_fen: int) -> None:
    """A disagreement invalidates the proposed registration. A missing signal stays missing."""
    try:
        _checks(prices, zones, sessions, close_fen)
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError) as error:
        raise ValueError(ERROR) from error
