"""Descriptive next-session tests for a frozen prior-day support or resistance zone."""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import pairwise
from statistics import fmean
from typing import Any

from ashare_decision_engine.features.diagnosis_zones import CONFIG, Candle, _levels
from ashare_decision_engine.features.level_study import DRAWS, SEED, SIDES, intervals

type Row = dict[str, Any]
type Test = tuple[str, str, dict[str, str]]
VERSION = "frozen-zone-outcomes.v1"
METHODS = ("swing", "pivot", "atr")
BLOCK = 3
PUBLISHED = ("not_reached", "rejected", "passed", "undecided")
OUTCOMES = ("absent", "inside", "open_in_or_past", *PUBLISHED)


def freeze(prior: list[Candle]) -> Row:
    """The final bar in _levels is reserved for evaluation. Supply no actual future bar."""
    prior = prior[-(CONFIG["window"] - 1) :]
    if len(prior) + 1 < CONFIG["warmup"] or any(x.day >= y.day for x, y in pairwise(prior)):
        raise ValueError("insufficient or unordered formation history")
    p = prior[-1]
    z = _levels([*prior, p])
    atr = z["priorAtr"]
    if atr <= 0 or any(
        t["confirmed"] > p.day for side in SIDES if z[side] for t in z[side]["tests"]
    ):
        raise ValueError("invalid prior ATR or a future extremum")
    center = (p.hi + p.lo + p.cl) / 3
    return dict(
        on=p.day,
        close=p.cl,
        atr=atr,
        width=atr * CONFIG["radiusAtr"],
        buffer=atr * CONFIG["confirmAtr"],
        support=dict(
            swing=z["support"]["level"] if z["support"] else None,
            pivot=2 * center - p.hi,
            atr=p.cl - atr,
        ),
        resistance=dict(
            swing=z["resistance"]["level"] if z["resistance"] else None,
            pivot=2 * center - p.lo,
            atr=p.cl + atr,
        ),
    )


def outcome(plan: Row, side: str, method: str, bar: Candle) -> str:
    """Exclude approach from the wrong side. Handle opening gaps separately for all methods."""
    if bar.day <= plan["on"] or side not in SIDES or method not in METHODS:
        raise ValueError("expected a later session and a declared method")
    target = plan[side][method]
    if target is None:
        return "absent"
    direction = 1 if side == "resistance" else -1
    start = direction * target - plan["width"]
    end = direction * target + plan["width"] + plan["buffer"]
    if direction * plan["close"] >= start:
        return "inside"
    if direction * bar.op >= start:
        return "open_in_or_past"
    if max(direction * bar.hi, direction * bar.lo) < start:
        return "not_reached"
    close = direction * bar.cl
    if close < start:
        return "rejected"
    return "passed" if close > end else "undecided"


def _counts(items: list[str]) -> Row:
    counts = Counter(items)
    if set(counts) - set(OUTCOMES):
        raise ValueError("unknown zone classification")
    tested = sum(counts[k] for k in PUBLISHED)
    hit = tested - counts["not_reached"]
    return dict(
        counts={k: counts[k] for k in OUTCOMES},
        tested=tested,
        touched=hit,
        reach=hit / tested if tested else None,
        rejectIfTouched=counts["rejected"] / hit if hit else None,
        passedIfTouched=counts["passed"] / hit if hit else None,
        rejectPerTest=counts["rejected"] / tested if tested else None,
    )


def report(records: list[Test]) -> Row:
    """Equal month weight for paired differences. The touch denominator is method-specific."""
    result = {}
    keys = {(d, s) for d, s, _ in records}
    if len(keys) != len(records) or not records:
        raise ValueError("missing or repeated stock-session evaluation")
    for side in SIDES:
        available = [
            (d, r) for d, _, r in records if all(r[side + "/" + m] in PUBLISHED for m in METHODS)
        ]
        common = {m: _counts([r[side + "/" + m] for _, r in available]) for m in METHODS}
        pairs = {}
        for method in METHODS[1:]:
            groups: dict[str, list[int]] = defaultdict(list)
            for d, r in available:
                swing = r[side + "/swing"] == "rejected"
                base = r[side + "/" + method] == "rejected"
                groups[d[:7]].append(int(swing) - int(base))
            xs = [100 * fmean(groups[m]) for m in sorted(groups)]
            pairs[method] = dict(
                months=len(xs), meanPP=fmean(xs) if xs else None, ci95PP=intervals(xs, BLOCK)
            )
        result[side] = dict(
            individual={m: _counts([r[side + "/" + m] for _, _, r in records]) for m in METHODS},
            pairedCount=len(available),
            common=common,
            difference=pairs,
        )
    return dict(
        version=VERSION,
        observations=len(keys),
        first=min(keys)[0],
        last=max(keys)[0],
        blockMonths=BLOCK,
        draws=DRAWS,
        seed=SEED,
        **result,
    )
