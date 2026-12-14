"""Cohort C: causal, end-of-session regime features and recovery policies."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import date
from functools import cache
from math import fsum, isfinite
from typing import NamedTuple

from ashare_decision_engine.backtest.timing import MarketState, Rule, market_states

VERSION = "c-regime.study.v2"
ANCHOR = Rule("T4", market="half", index_window=60)
BANDS = (0.0, 0.25, 0.5, 0.75, 1.0)


@dataclass(frozen=True, slots=True)
class Participation:
    rising: float
    count: int
    amount: float
    relative_amount: float | None


@dataclass(frozen=True)
class Config:
    fast: int = 5
    slope_lag: int = 5
    slow: int = 20
    breadth: float = 0.55
    surge: float = 0.70
    activity: float = 1.20
    pullback: float = 0.02
    risk_vol: float = 0.30
    stress_drop: float = 0.08
    panic_drop: float = 0.15
    panic_breadth: float = 0.15

    def __post_init__(self) -> None:
        if not (
            1 <= self.slope_lag <= ANCHOR.index_window
            and 2 <= self.fast < self.slow < ANCHOR.index_window
            and 0 <= self.panic_breadth < self.breadth < self.surge <= 1
            and 0 < self.pullback < self.stress_drop < self.panic_drop < 1
            and 0 < self.risk_vol < 1
            and 1 <= self.activity < float("inf")
        ):
            raise ValueError("invalid recovery parameters")


@dataclass(frozen=True)
class Snapshot:
    index: MarketState
    participation: Participation
    fast_mean: float | None
    slow_mean: float | None
    peak_gap: float | None
    advancing: bool
    confirmed: bool
    surge: bool
    failed: bool
    regime: str
    anchor_change: float | None


class Decision(NamedTuple):
    target: float
    reason: str


DEFAULT = Config()


def observations(
    levels: dict[date, float], participation: dict[date, Participation], cfg: Config = DEFAULT
) -> dict[date, Snapshot]:
    """Compute each close with its own historical prefix only."""
    if not levels or levels.keys() != participation.keys():
        raise ValueError("mismatched participation and index sessions")
    history: deque[float] = deque(maxlen=cfg.slow)
    prior_means: deque[float] = deque(maxlen=cfg.slope_lag)
    snapshots = {}
    for day, index in market_states(levels, ANCHOR).items():
        cross = participation[day]
        ratio = cross.relative_amount
        if not (
            0 <= cross.rising <= 1
            and cross.count > 0
            and 0 < cross.amount < float("inf")
            and (ratio is None or (isfinite(ratio) and ratio > 0))
        ):
            raise ValueError(f"invalid main-board observations on {day}")
        price = index.level
        advancing = bool(history) and price > history[-1]
        history.append(price)
        fast = fsum(list(history)[-cfg.fast :]) / cfg.fast if len(history) >= cfg.fast else None
        slow = fsum(history) / cfg.slow if len(history) == cfg.slow else None
        peak = max(history)
        gap = (price - peak) / peak if slow is not None else None
        confirmed = advancing and fast is not None and price >= fast
        surge = (
            advancing and cross.rising >= cfg.surge and ratio is not None and ratio >= cfg.activity
        )
        failed = fast is not None and price < (1 - cfg.pullback) * fast
        if index.mean is None:
            regime = "WARMUP"
        elif not index.weak:
            regime = "NORMAL"
        elif (
            failed
            and gap is not None
            and gap <= -cfg.stress_drop
            and index.volatility is not None
            and index.volatility >= cfg.risk_vol
        ):
            regime = (
                "PANIC"
                if gap <= -cfg.panic_drop and cross.rising <= cfg.panic_breadth
                else "STRESS"
            )
        elif surge or (confirmed and cross.rising >= cfg.breadth):
            regime = "RECOVERY"
        else:
            regime = "WEAK"
        change = None
        if index.mean is not None:
            if len(prior_means) == cfg.slope_lag:
                change = index.mean / prior_means[0] - 1
            prior_means.append(index.mean)
        snapshots[day] = Snapshot(
            index, cross, fast, slow, gap, advancing, confirmed, surge, failed, regime, change
        )
    return snapshots


NAMES = {
    "C": "原始 C 组",
    "F75": "每月固定 75%",
    "V1": "60 日均线半仓",
    "R0": "重返 60 日线即加满",
    "R1": "短均线确认后加满",
    "R2": "短、中均线分步加仓",
    "R3": "分步加仓 + 上涨家数确认",
    "R4": "增加放量普涨快速回补",
    "R5": "五档仓位 + 快速回补",
    "R6": "压力降档后等待 V1 加满",
    "R7": "压力降档 + 趋势向上时回补至 75%",
    "R8": "V1 + 趋势向上时回补至 75%",
}
EXPLORATORY = ("R7", "R8")
CANDIDATES = ("R0", "R1", "R2", "R3", "R4", "R5")


def decide(name: str, s: Snapshot, previous: float, was_weak: bool, cfg: Config) -> Decision:
    """Use the V1 weak spell as a common clock; never change its start retrospectively."""
    if name not in NAMES or previous not in BANDS:
        raise ValueError("unknown policy or invalid prior target")
    if name == "F75":
        return Decision(0.75, "FIXED")
    if name == "C" or not s.index.weak:
        return Decision(1.0, "BASE" if name == "C" else "ANCHOR_CLEAR")
    if name == "V1":
        return Decision(0.5, "ANCHOR_WEAK")
    if name in ("R5", "R6", "R7") and s.regime in ("PANIC", "STRESS"):
        cap = 0.0 if s.regime == "PANIC" else 0.25
        return Decision(min(previous, cap), s.regime)
    if not was_weak:
        return Decision(0.5, "CUT")
    if name == "R0":
        if s.index.mean is not None and s.index.level >= s.index.mean:
            return Decision(1.0, "RECLAIM_60")
        if s.index.mean is not None and s.index.level < (1 - ANCHOR.band) * s.index.mean:
            return Decision(0.5, "LOST_60")
        return Decision(previous, "HOLD")
    if name in EXPLORATORY and previous >= 0.5:
        if s.anchor_change is None or s.anchor_change <= 0 or s.failed:
            return Decision(0.5, "NO_TREND")
        if s.confirmed and s.participation.rising >= cfg.breadth:
            return Decision(0.75, "TREND_STEP")
        return Decision(previous, "HOLD")
    fast_path = name in ("R4", "R5", "R6", "R7") and s.surge
    if s.failed and not fast_path:
        return Decision(min(previous, 0.5), "FAILED_RECOVERY")
    if not fast_path and not s.confirmed:
        return Decision(previous, "HOLD")
    if name == "R1":
        return Decision(1.0, "FAST")
    if name != "R2" and s.participation.rising < cfg.breadth:
        return Decision(previous, "WAIT_BREADTH")
    if name == "R6" and previous >= 0.5:
        return Decision(0.5, "WAIT_ANCHOR")
    if previous >= 0.75 and (s.slow_mean is None or s.index.level < s.slow_mean):
        return Decision(previous, "WAIT_SLOW")
    return Decision(min(previous + 0.25, 1.0), "SURGE" if fast_path else "STEP")


@cache
def _target_type(target: float) -> type[MarketState]:
    """Specialize only the budget method so the frozen V1 account stays replayable."""
    if target not in BANDS:
        raise ValueError("invalid allocation")

    class TargetState(MarketState):
        def budget(self, rule: Rule) -> float:
            return target

    return TargetState


def path(
    snapshots: dict[date, Snapshot], name: str, cfg: Config = DEFAULT
) -> tuple[dict[date, MarketState], dict[date, Decision]]:
    market: dict[date, MarketState] = {}
    decisions = {}
    previous, weak = 1.0, False
    for day, s in sorted(snapshots.items()):
        decision = decide(name, s, previous, weak, cfg)
        decisions[day] = decision
        market[day] = _target_type(decision.target)(*s.index)
        previous, weak = decision.target, s.index.weak
    return market, decisions
