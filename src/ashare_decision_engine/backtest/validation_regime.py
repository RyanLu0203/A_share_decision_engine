"""Identify the public R6 budget only when every admissible state leads to the same result.

The public cross-section supplies percentage moves but not historical trading status for
unchanged constituents or aggregate turnover. Never substitute the index fund's volume.
"""

from __future__ import annotations

from datetime import date
from math import fsum, isfinite
from statistics import median
from typing import Any, NamedTuple

from ashare_decision_engine.backtest.regime import ANCHOR, DEFAULT
from ashare_decision_engine.backtest.timing import market_states
from ashare_decision_engine.features.diagnosis_signals import MIN_COVERAGE

type Row = dict[str, Any]
type State = tuple[bool, float]
VERSION = "main-board-r6-bounds.v1"
# R6 cannot exceed 50% while the anchor remains weak.
INITIAL = {(False, 1.0), (True, 0.5), (True, 0.25), (True, 0.0)}


class Conditions(NamedTuple):
    level: float
    mean: float
    volatility: float
    gap: float
    fast: float
    advancing: bool


def step(s: Conditions, prior: State, rising: float, active: bool) -> tuple[State, str]:
    """Boolean reduction of regime.decide('R6'), with the unknown activity predicate explicit."""
    cfg = DEFAULT
    was_weak, old = prior
    weak = was_weak
    if s.level < s.mean * (1 - ANCHOR.band):
        weak = True
    elif s.level > s.mean * (1 + ANCHOR.band):
        weak = False
    if not weak:
        return (False, 1.0), "ANCHOR_CLEAR"
    failed = s.level < (1 - cfg.pullback) * s.fast
    if failed and s.gap <= -cfg.stress_drop and s.volatility >= cfg.risk_vol:
        if s.gap <= -cfg.panic_drop and rising <= cfg.panic_breadth:
            return (True, 0.0), "PANIC"
        return (True, min(old, 0.25)), "STRESS"
    if not was_weak:
        return (True, 0.5), "CUT"
    surge = s.advancing and rising >= cfg.surge and active
    if failed and not surge:
        return (True, min(old, 0.5)), "FAILED_RECOVERY"
    if not surge and not (s.advancing and s.level >= s.fast):
        return (True, old), "HOLD"
    if rising < cfg.breadth:
        return (True, old), "WAIT_BREADTH"
    if old >= 0.5:
        return (True, 0.5), "WAIT_ANCHOR"
    return (True, min(old + 0.25, 1.0)), "SURGE" if surge else "STEP"


def breadth(prices: Row) -> Row:
    moves = [
        float(v[1]) for k, v in prices.items() if k.startswith(("60", "00")) and v[1] is not None
    ]
    if not moves or not all(isfinite(v) for v in moves):
        raise ValueError("missing main-board breadth")
    up = sum(v > 0 for v in moves)
    flat = moves.count(0.0)
    if flat == len(moves):
        raise ValueError("empty traded universe")
    return dict(
        count=len(moves), up=up, flat=flat, low=up / len(moves), high=up / (len(moves) - flat)
    )


def resolve(
    levels: dict[str, str], days: list[str], prices: Row, *, prior: Row | None = None
) -> Row:
    calendar = sorted(levels)
    if (
        len(days) < 2
        or days != calendar[-len(days) :]
        or len(calendar) < ANCHOR.index_window + (0 if prior is not None else len(days) - 1)
    ):
        raise ValueError("incomplete index warm-up")
    tape = market_states({date.fromisoformat(d): float(v) for d, v in levels.items()}, ANCHOR)
    states = INITIAL.copy()
    if prior is not None:
        state = (prior["weak"], prior["target"])
        if (
            prior["day"] != days[-2]
            or state not in INITIAL
            or prior["tail"] != [[d, levels[d]] for d in calendar[-ANCHOR.index_window : -1]]
        ):
            raise ValueError("prior R6 close revised or nonadjacent")
        states = {state}
    crosses = {d: breadth(prices[d]) for d in days}
    coverage = median(c["count"] for c in crosses.values())
    ambiguous = 0
    details: Row = {}
    for day in days if prior is None else days[-1:]:
        x = tape[date.fromisoformat(day)]
        if x.mean is None or x.volatility is None:
            raise ValueError("R6 warm-up incomplete")
        cross = crosses[day]
        if cross["count"] < MIN_COVERAGE * coverage:
            raise ValueError("low main-board coverage")
        end = calendar.index(day) + 1
        history = [float(levels[d]) for d in calendar[end - DEFAULT.slow : end]]
        peak = max(history)
        now = Conditions(
            x.level,
            x.mean,
            x.volatility,
            (x.level - peak) / peak,
            fsum(history[-DEFAULT.fast :]) / DEFAULT.fast,
            x.level > history[-2],
        )
        # Directional thresholds are monotone. Include the distinct reachable threshold
        # intervals, not a selected midpoint. Both volume cases stay possible.
        possible = {cross["low"], cross["high"]}
        for gate in (DEFAULT.panic_breadth, DEFAULT.breadth, DEFAULT.surge):
            if cross["low"] < gate < cross["high"]:
                possible.add(gate)
        paths = {
            step(now, s, rising, active)
            for s in states
            for rising in possible
            for active in (False, True)
        }
        states = {v for v, _ in paths}
        ambiguous += int(len(states) > 1)
        details = dict(
            day=day, **now._asdict(), breadth=cross, reasons=sorted({k for _, k in paths})
        )
    if len(states) != 1:
        raise ValueError("public evidence leaves multiple possible R6 budgets")
    weak, target = states.pop()
    return dict(
        **details,
        weak=weak,
        target=target,
        version=VERSION,
        ambiguousWarmup=ambiguous,
        relativeAmount=None,
        tail=[[d, levels[d]] for d in calendar[1 - ANCHOR.index_window :]],
    )
