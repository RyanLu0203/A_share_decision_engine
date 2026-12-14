"""Cohort C close-only timing overlays. Every decision executes no earlier than the next open."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from datetime import date
from math import fsum, isfinite, sqrt
from statistics import stdev
from typing import Literal, NamedTuple

VERSION = "c-timing.study.v1"


@dataclass(frozen=True)
class Rule:
    name: str
    enter: bool = False
    exit_low: bool = False
    market: Literal["none", "half", "flat", "vol", "steps", "constant"] = "none"
    stock_window: int = 20
    index_window: int = 120
    vol_high: float = 0.30
    vol_low: float = 0.20
    band: float = 0.02
    vol_window: int = 20


RULES = (
    Rule("T0"),
    Rule("T1", enter=True),
    Rule("T2", exit_low=True),
    Rule("T3", enter=True, exit_low=True),
    Rule("T4", market="half"),
    Rule("T5", market="flat"),
    Rule("T6", market="vol"),
    Rule("T7", market="steps"),
    Rule("T8", enter=True, exit_low=True, market="steps"),
)


def scenarios() -> list[tuple[str, Rule]]:
    """Fixed one-at-a-time perturbations, reported separately from the main comparison."""
    out = [("primary", r) for r in RULES]
    for r in RULES:
        if r.enter or r.exit_low:
            out.extend((f"stock_{w}", replace(r, stock_window=w)) for w in (10, 40))
        if r.market in ("half", "flat", "steps"):
            out.extend((f"index_{w}", replace(r, index_window=w)) for w in (60, 200))
        if r.market in ("vol", "steps"):
            out.extend(
                (f"vol_{v}", replace(r, vol_high=v / 100, vol_low=(v - 10) / 100)) for v in (25, 35)
            )
    out.append(("constant_75", replace(RULES[0], market="constant")))
    return out


class MarketState(NamedTuple):
    level: float
    mean: float | None
    volatility: float | None
    weak: bool
    turbulent: bool

    def budget(self, rule: Rule) -> float:
        if rule.market == "constant":
            return 0.75
        if rule.market == "steps":
            return 1 - 0.5 * (int(self.weak) + int(self.turbulent))
        if rule.market == "vol":
            return 0.5 if self.turbulent else 1.0
        if self.weak and rule.market in ("half", "flat"):
            return 0.5 if rule.market == "half" else 0.0
        return 1.0


class StockState(NamedTuple):
    close: float
    mean: float | None
    previous_low: float | None

    @property
    def enter(self) -> bool:
        return self.mean is not None and self.close >= self.mean

    @property
    def exit(self) -> bool:
        return self.previous_low is not None and self.close < self.previous_low


type StockTape = dict[tuple[date, str], StockState]


def stock_states(adjusted: dict[tuple[date, str], float], window: int) -> StockTape:
    """The entry SMA includes today's close. The breakdown level strictly excludes it."""
    if window < 2:
        raise ValueError("invalid lookback")
    tape: StockTape = {}
    buffers: dict[str, deque[float]] = {}
    for (day, code), close in sorted(adjusted.items()):
        if not isfinite(close) or close <= 0:
            raise ValueError("invalid adjusted close")
        if code not in buffers:
            buffers[code] = deque(maxlen=window)
        prices = buffers[code]
        low = min(prices) if len(prices) == window else None
        prices.append(close)
        mean = fsum(prices) / window if len(prices) == window else None
        tape[day, code] = StockState(close, mean, low)
    return tape


def market_states(levels: dict[date, float], rule: Rule) -> dict[date, MarketState]:
    """Use complete index closes only. No market intervention before a window is full."""
    if (
        not isfinite(rule.vol_high)
        or rule.market not in ("none", "half", "flat", "vol", "steps", "constant")
        or rule.index_window < 2
        or rule.vol_window < 2
        or not 0 <= rule.band < 1
        or not 0 <= rule.vol_low < rule.vol_high
    ):
        raise ValueError("invalid market timing parameters")
    history: deque[float] = deque(maxlen=rule.index_window)
    returns: deque[float] = deque(maxlen=rule.vol_window)
    tape = {}
    weak = turbulent = False
    for day, level in sorted(levels.items()):
        if not isfinite(level) or level <= 0:
            raise ValueError("invalid index close")
        if history:
            returns.append(level / history[-1] - 1)
        history.append(level)
        mean = vol = None
        if len(history) == rule.index_window:
            mean = fsum(history) / len(history)
            if level < mean * (1 - rule.band):
                weak = True
            elif level > mean * (1 + rule.band):
                weak = False
        if len(returns) == rule.vol_window:
            vol = stdev(returns) * sqrt(252)
            if vol >= rule.vol_high:
                turbulent = True
            elif vol <= rule.vol_low:
                turbulent = False
        tape[day] = MarketState(level, mean, vol, weak, turbulent)
    return tape
