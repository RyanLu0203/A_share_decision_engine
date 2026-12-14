"""R6 is the defensive floor for V3. Only close-time evidence may unlock a trial."""

from __future__ import annotations

from datetime import date
from typing import Any

from ashare_decision_engine.backtest.macro_context import Context
from ashare_decision_engine.backtest.regime import DEFAULT, Decision, Snapshot, _target_type, path
from ashare_decision_engine.backtest.timing import MarketState

VERSION = "c-macro-recovery.study.v3"
CONTROLS = ("C", "V1", "R5", "R6")
EXPLORATORY = ("M6", "M7")
CANDIDATES = ("M0", "M1", "M2", "M3", "M4", "M5")
NAMES = {
    "C": "原 C 组",
    "V1": "60 日线半仓",
    "R5": "五档快速回补",
    "R6": "压力降仓后先回半仓",
    "M0": "只看技术确认",
    "M1": "技术 + 利率",
    "M2": "技术 + 估值",
    "M3": "技术 + 利率 + 估值",
    "M4": "M3 再看股债收益率差",
    "M5": "M4 允许提前加满",
    "M6": "压力后连续修复试验",
    "M7": "M6 加入利率与估值条件",
}
MIN_WINDOWS = 3
RETURN_TOLERANCE = 0.02
RISK_TOLERANCE = 0.02
STOP_BUFFER = 0.02
type Row = dict[str, Any]


def _blocked(rule: str, c: Context) -> str | None:
    if rule in ("M1", "M3", "M4", "M5", "M7") and not c.liquid:
        return "WAIT_RATES"
    if rule in ("M2", "M3", "M4", "M5", "M7") and not c.cheap:
        return "WAIT_VALUE"
    if rule in ("M4", "M5", "M7") and not c.relative_value:
        return "WAIT_SPREAD"
    return None


def technical(s: Snapshot) -> bool:
    return (
        s.confirmed
        and s.fast_mean is not None
        and s.slow_mean is not None
        and s.index.level >= s.slow_mean
        and s.fast_mean > s.slow_mean
        and s.participation.rising >= DEFAULT.breadth
    )


def rapid_signals(snapshots: dict[date, Snapshot]) -> dict[date, bool]:
    """Exploratory only: consecutive broad recovery after stress in the same weak spell."""
    stress = False
    prior: Snapshot | None = None
    signals = {}
    for day, s in sorted(snapshots.items()):
        if not s.index.weak:
            stress = False
        elif s.regime in ("PANIC", "STRESS"):
            stress = True
        signals[day] = (
            stress
            and prior is not None
            and prior.regime == s.regime == "RECOVERY"
            and s.confirmed
            and (s.surge or prior.surge)
        )
        prior = s
    return signals


def recovery_path(
    snapshots: dict[date, Snapshot], context: dict[date, Context], rule: str
) -> tuple[dict[date, MarketState], dict[date, Decision]]:
    """Increment only over an already-established R6 half position, at most once per weak spell."""
    if rule not in NAMES or not snapshots or snapshots.keys() != context.keys():
        raise ValueError("invalid policy or inconsistent context calendar")
    if rule in CONTROLS:
        return path(snapshots, rule)
    _, defense = path(snapshots, "R6")
    rapid = rapid_signals(snapshots) if rule in EXPLORATORY else {}
    previous = 1.0
    used = False
    decisions = {}
    market: dict[date, MarketState] = {}
    for day, s in sorted(snapshots.items()):
        c = context[day]
        if (c.rate_day is not None and c.rate_day >= day) or (
            c.review is not None and c.review > day
        ):
            raise ValueError("future or same-day rate, or future valuation")
        floor = defense[day]
        blocked = _blocked(rule, c)
        if not s.index.weak:
            used = False
            d = floor
        elif floor.target < 0.5 or previous < 0.5 or (previous == 1 and not used):
            # Do not reverse the original cut or skip the first half-position day.
            d = floor
        elif previous > 0.5:
            stop_mean = s.fast_mean if rule in EXPLORATORY else s.slow_mean
            if stop_mean is None or s.index.level < (1 - STOP_BUFFER) * stop_mean:
                d = Decision(0.5, "TRIAL_FAILED")
            elif (
                rule == "M5"
                and previous == 0.75
                and blocked is None
                and technical(s)
                and s.index.mean is not None
                and s.index.level >= s.index.mean
            ):
                d = Decision(1.0, "EARLY_FULL")
            else:
                d = Decision(previous, "KEEP_TRIAL")
        elif used:
            d = Decision(0.5, "RETRY_LOCK")
        elif not (rapid[day] if rule in EXPLORATORY else technical(s)):
            d = Decision(0.5, "WAIT_TECHNICAL")
        elif blocked is not None:
            d = Decision(0.5, blocked)
        else:
            used = True
            d = Decision(0.75, "EARLY_STEP")
        if d.target < floor.target or (floor.target < 0.5 and d.target != floor.target):
            raise ValueError("R6 stress constraint violated")
        market[day] = _target_type(d.target)(*s.index)
        decisions[day] = d
        previous = d.target
    return market, decisions


def passes(candidate: Row, c: Row, defense: Row, segment: str) -> bool:
    """Only realized returns for fully contained spells. No forward labels."""
    stats = candidate[segment + "_windows"]
    res = candidate[segment]
    return bool(
        stats["early"] >= MIN_WINDOWS
        and stats["mean_vs_r6"] is not None
        and stats["mean_vs_r6"] > 0
        and res["annualized_return"] > defense[segment]["annualized_return"]
        and res["annualized_return"] >= c[segment]["annualized_return"] - RETURN_TOLERANCE
        and res["max_drawdown"] > c[segment]["max_drawdown"]
        and res["max_drawdown"] >= defense[segment]["max_drawdown"] - RISK_TOLERANCE
    )


def screen(runs: list[Row]) -> list[str]:
    early = {(r["rule"], r["slots"]): r for r in runs if r["mode"] == "primary" and r["cost"] == 1}
    eligible = [
        k
        for k in CANDIDATES
        if all(passes(early[k, n], early["C", n], early["R6", n], "first") for n in (5, 8))
    ]
    return sorted(
        eligible,
        key=lambda k: (-min(early[k, n]["first_windows"]["mean_vs_r6"] for n in (5, 8)), k),
    )
