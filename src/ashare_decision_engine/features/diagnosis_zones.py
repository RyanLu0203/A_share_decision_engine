"""Causal swing levels shared by the single-stock view and the historical replay.

All candidate levels and widths are frozen before the session being tested.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise
from math import isfinite
from statistics import fmean, median
from typing import Any

type Row = dict[str, Any]

CONFIG: Row = dict(
    version="confirmed-swings.v2",
    window=120,
    warmup=61,
    wilder=14,
    wing=2,
    spacing=5,
    radiusAtr=0.4,
    confirmAtr=0.1,
    retestSessions=5,
    minTouches=2,
    breakoutRatio=1.25,
    volumeFloor=1.0,
    volumeRisk=1.5,
    adxFloor=18,
    obvDays=10,
    amountDays=20,
    headroomAtr=0.5,
)


@dataclass(frozen=True, slots=True)
class Candle:
    day: str
    op: float
    hi: float
    lo: float
    cl: float
    volume: float | None
    amount: float | None = None
    factor: float = 1.0

    def __post_init__(self) -> None:
        if (
            not self.day
            or not self.lo <= min(self.op, self.cl) <= max(self.op, self.cl) <= self.hi
            or any(
                not isfinite(x) or x <= 0
                for x in (self.op, self.hi, self.lo, self.cl, self.volume, self.amount, self.factor)
                if x is not None
            )
        ):
            raise ValueError("impossible technical observation")


def wilder(bars: list[Candle], n: int = 14) -> tuple[float, float, float, float]:
    """Wilder ATR seeded by TR[1:n], and DMI/ADX seeded from the first n changes."""
    if n < 2 or len(bars) < 2 * n:
        raise ValueError("insufficient Wilder observations")
    atr = bars[0].hi - bars[0].lo
    up = down = tr = plus = minus = adx = 0.0
    for i in range(1, len(bars)):
        prev, cur = bars[i - 1], bars[i]
        true_range = max(cur.hi, prev.cl) - min(cur.lo, prev.cl)
        if i < n:
            atr += true_range
            if i == n - 1:
                atr /= n
        else:
            atr += (true_range - atr) / n
        rise, fall = cur.hi - prev.hi, prev.lo - cur.lo
        if i > n:
            tr -= tr / n
            up -= up / n
            down -= down / n
        tr += true_range
        up += rise if rise > max(fall, 0) else 0
        down += fall if fall > max(rise, 0) else 0
        if i >= n:
            plus = 100 * up / tr if tr else 0.0
            minus = 100 * down / tr if tr else 0.0
            dx = 100 * abs(plus - minus) / (plus + minus) if plus + minus else 0.0
            if i < 2 * n:
                adx += dx / n
            else:
                adx += (dx - adx) / n
    return atr, plus, minus, adx


def _candidates(history: list[Candle], width: float) -> list[Row]:
    wing = CONFIG["wing"]
    pivots: list[tuple[float, int, str]] = []
    for i in range(wing, len(history) - wing):
        current = history[i]
        group = history[i - wing : i] + history[i + 1 : i + wing + 1]
        if all(x.hi < current.hi for x in group):
            pivots.append((current.hi, i, "high"))
        if all(x.lo > current.lo for x in group):
            pivots.append((current.lo, i, "low"))
    groups: list[list[tuple[float, int, str]]] = []
    for pivot in sorted(pivots):
        # Complete-link clustering prevents adjacent ticks from chaining into a wide zone.
        if not groups or pivot[0] - groups[-1][0][0] > width:
            groups.append([])
        groups[-1].append(pivot)
    result = []
    for cluster in groups:
        tests: list[Row] = []
        previous = -CONFIG["spacing"]
        for price, j, kind in sorted(cluster, key=lambda x: x[1]):
            if j - previous < CONFIG["spacing"]:
                continue
            tests.append(
                dict(day=history[j].day, value=price, kind=kind, confirmed=history[j + wing].day)
            )
            previous = j
        if len(tests) < CONFIG["minTouches"]:
            continue
        level = median(t["value"] for t in tests)
        result.append(
            dict(
                level=level,
                low=level - width,
                high=level + width,
                hits=len(tests),
                tests=tests,
                confirmed=tests[-1]["confirmed"],
            )
        )
    return result


def _volume(bars: list[Candle]) -> Row:
    n = CONFIG["amountDays"]
    activity = bars[-n:]
    base = bars[-n - 1 : -1]
    complete = all(b.volume is not None for b in bars[-n - 1 :])
    ratio: float | None = None
    obv: float | None = None
    vwap: float | None = None
    amount_ratio: float | None = None
    if complete:
        ratio = (bars[-1].volume or 0) / fmean(b.volume or 0 for b in base)
        m = CONFIG["obvDays"]
        obv = sum(
            (1 if cur.cl > prev.cl else -1 if cur.cl < prev.cl else 0) * (cur.volume or 0)
            for cur, prev in zip(bars[-m:], bars[-m - 1 : -1], strict=True)
        )
    if all(b.amount is not None for b in activity):
        amount_ratio = (bars[-1].amount or 0) / median(b.amount or 0 for b in activity)
        if complete and len({b.factor for b in activity}) == 1:
            # The 20-session traded average is exact only on one unadjusted price scale.
            # Omit it across corporate actions, never VWAP a synthetic close series.
            vwap = sum(b.amount or 0 for b in activity) / sum(b.volume or 0 for b in activity)
    return dict(volumeRatio=ratio, obvChange=obv, vwap20=vwap, amountRatio=amount_ratio)


def _levels(bars: list[Candle]) -> Row:
    prior = bars[:-1]
    atr = wilder(prior, CONFIG["wilder"])[0]
    previous = prior[-1].cl
    current = bars[-1]
    width = CONFIG["radiusAtr"] * atr
    qualified = _candidates(prior, width) if width > 0 else []
    support = max(
        (z for z in qualified if z["level"] < previous), key=lambda z: z["level"], default=None
    )
    resistance = min(
        (z for z in qualified if z["level"] >= previous), key=lambda z: z["level"], default=None
    )
    buffer = CONFIG["confirmAtr"] * atr
    cross = bool(resistance and current.cl > resistance["high"] + buffer)
    broken = bool(support and current.cl < support["low"] - buffer)
    bounce = bool(
        support
        and support["low"] - buffer <= current.lo <= support["high"]
        and current.cl > support["high"]
        and current.cl > previous
    )
    return dict(
        frozenAt=prior[-1].day,
        anchorPrice=previous,
        priorAtr=atr,
        support=support,
        resistance=resistance,
        above=cross,
        below=broken,
        bounce=bounce,
    )


def _retest(bars: list[Candle]) -> Row | None:
    # Recompute each prior breakout with data then available, never today's fitted band.
    for ago in range(1, CONFIG["retestSessions"] + 1):
        if len(bars) - ago < CONFIG["warmup"]:
            break
        then = bars[:-ago][-CONFIG["window"] :]
        level = _levels(then)
        if not level["above"] or (_volume(then)["volumeRatio"] or 0) < CONFIG["breakoutRatio"]:
            continue
        z = level["resistance"]
        if (
            all(x.cl >= z["low"] for x in bars[-ago:])
            and z["low"] <= bars[-1].lo <= z["high"]
            and bars[-1].cl > z["high"]
        ):
            return dict(breakout=then[-1].day, level=z)
    return None


def diagnose(
    bars: list[Candle], *, market_return: float | None = None, inspect_retests: bool = True
) -> Row:
    window = bars[-CONFIG["window"] :]
    if len(window) < CONFIG["warmup"]:
        return dict(available=False, required=CONFIG["warmup"], count=len(window))
    if any(a.day >= b.day for a, b in pairwise(window)):
        raise ValueError("unordered session history")
    price = window[-1].cl
    atr, plus, minus, adx = wilder(window, CONFIG["wilder"])
    ma20 = fmean(b.cl for b in window[-20:])
    ma60 = fmean(b.cl for b in window[-60:])
    pct20 = 100 * (price / window[-21].cl - 1)
    relative = None if market_return is None else pct20 - market_return
    levels = _levels(window)
    liquidity = _volume(window)
    breakout = levels["above"] and (liquidity["volumeRatio"] or 0) >= CONFIG["breakoutRatio"]
    retest = _retest(bars) if inspect_retests else None
    return dict(
        available=True,
        asOf=window[-1].day,
        price=price,
        count=len(window),
        atr=atr,
        plusDI=plus,
        minusDI=minus,
        adx=adx,
        ma20=ma20,
        ma60=ma60,
        return20=pct20,
        relative20=relative,
        breakout=breakout,
        retest=retest,
        **levels,
        **liquidity,
    )


def screens(z: Row) -> dict[str, tuple[bool, bool]]:
    """Frozen experimental entry / exit flags. Separate from the diagnostic action policy."""
    if not z["available"]:
        return {}
    bullish = z["price"] >= z["ma20"] >= z["ma60"] and z["plusDI"] > z["minusDI"]
    trend = (
        bullish and z["adx"] >= CONFIG["adxFloor"],
        z["price"] < z["ma20"] and z["minusDI"] > z["plusDI"] and z["adx"] >= CONFIG["adxFloor"],
    )
    ratio, obv = z["volumeRatio"], z["obvChange"]
    active = ratio is not None and obv is not None
    volume = (
        active and ratio >= CONFIG["volumeFloor"] and obv > 0,
        active and ratio >= CONFIG["volumeRisk"] and obv < 0 and z["price"] < z["ma20"],
    )
    pressure = z["resistance"]
    room = pressure is None or pressure["low"] - z["price"] > CONFIG["headroomAtr"] * z["priorAtr"]
    level = (
        not z["below"] and (z["breakout"] or z["bounce"] or (z["support"] is not None and room)),
        z["below"],
    )
    combined = (
        active
        and not level[1]
        and (z["breakout"] or (bullish and volume[0] and (room or z["bounce"]))),
        level[1] or (trend[1] and volume[1]),
    )
    return {"trend": trend, "volume": volume, "zones": level, "combined": combined}


def evaluate_prices(prices: Row, market: Row) -> Row:
    bars = []
    for day, op, hi, lo, cl in prices["adjusted"]:
        trade = prices["trades"].get(day, {})
        bars.append(
            Candle(
                day,
                op,
                hi,
                lo,
                cl,
                trade.get("shares"),
                trade.get("amount"),
                prices["factors"][day],
            )
        )
    result = diagnose(bars, market_return=market.get("median20"))
    return dict(
        policy=CONFIG,
        **result,
        researchFlags={k: dict(enter=v[0], exit=v[1]) for k, v in screens(result).items()},
    )
