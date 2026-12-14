"""V4 tests one early 75% target per weak spell above a frozen R6 path."""

from __future__ import annotations

from datetime import date
from typing import Any

from ashare_decision_engine.backtest.flow_context import THRESHOLDS, Flow
from ashare_decision_engine.backtest.macro_context import Context
from ashare_decision_engine.backtest.macro_recovery import NAMES as MACRO_NAMES
from ashare_decision_engine.backtest.macro_recovery import STOP_BUFFER, passes, recovery_path
from ashare_decision_engine.backtest.regime import DEFAULT, Decision, Snapshot, _target_type, path
from ashare_decision_engine.backtest.timing import MarketState

VERSION = "c-flow-recovery.study.v4"
CONTROLS = ("C", "V1", "R6", "M0", "M3", "M7")
CANDIDATES = ("F1", "F2", "F3", "F4", "F5", "F6")
NAMES = {
    **{k: MACRO_NAMES[k] for k in CONTROLS},
    "F0": "短线修复 + 利率与估值",
    "F1": "F0 + 涨跌停情绪",
    "F2": "F0 + 放量与成交方向",
    "F3": "F0 + 行业扩散",
    "F4": "F0 + 融资扩张",
    "F5": "F0 + 融资及另两项",
    "F6": "F0 + 任意三项",
}
type Row = dict[str, Any]


def fast(s: Snapshot) -> bool:
    return s.confirmed and s.participation.rising >= DEFAULT.breadth


def waiting(rule: str, s: Snapshot, c: Context, f: Flow) -> str | None:
    if not fast(s):
        return "WAIT_RECOVERY"
    if not c.liquid:
        return "WAIT_RATES"
    if not c.cheap:
        return "WAIT_VALUE"
    if rule == "F1" and not f.sentiment_ok:
        return "WAIT_LIMITS"
    if rule == "F2" and not f.turnover_ok:
        return "WAIT_TURNOVER"
    if rule == "F3" and not f.diffusion_ok:
        return "WAIT_DIFFUSION"
    if rule in ("F4", "F5") and not f.margin_ok:
        return "WAIT_MARGIN"
    if rule in ("F5", "F6") and f.votes < THRESHOLDS.votes:
        return "WAIT_CONFIRMATION"
    return None


def flow_path(
    snapshots: dict[date, Snapshot],
    macro: dict[date, Context],
    signals: dict[date, Flow],
    rule: str,
) -> tuple[dict[date, MarketState], dict[date, Decision]]:
    if rule not in NAMES or not snapshots or not snapshots.keys() == macro.keys() == signals.keys():
        raise ValueError("unknown rule or inconsistent V4 dates")
    if rule in CONTROLS:
        return recovery_path(snapshots, macro, rule)
    _, r6 = path(snapshots, "R6")
    previous = 1.0
    used = False
    decisions = {}
    market: dict[date, MarketState] = {}
    for day, s in sorted(snapshots.items()):
        c, f = macro[day], signals[day]
        if (
            any(d is not None and d >= day for d in (c.rate_day, f.margin_day))
            or (c.review is not None and c.review > day)
            or (c.rate_day is None and c.liquid)
            or (c.review is None and c.cheap)
            or (f.margin_day is None and f.margin_ok)
        ):
            raise ValueError("unavailable flow or macro evidence")
        floor = r6[day]
        if not s.index.weak:
            used = False
            d = floor
        elif floor.target != 0.5 or previous < 0.5 or previous == 1.0:
            # Pressure always wins. Never skip the cut or the first half-position day.
            d = floor
        elif previous == 0.75:
            if s.fast_mean is None or s.index.level < (1 - STOP_BUFFER) * s.fast_mean:
                d = Decision(0.5, "TRIAL_FAILED")
            else:
                d = Decision(0.75, "KEEP_TRIAL")
        elif used:
            d = Decision(0.5, "RETRY_LOCK")
        elif reason := waiting(rule, s, c, f):
            d = Decision(0.5, reason)
        else:
            d = Decision(0.75, "EARLY_STEP")
            used = True
        if d.target != floor.target and (floor.target != 0.5 or d.target != 0.75):
            raise ValueError("V4 exceeded permitted adjustment")
        market[day] = _target_type(d.target)(*s.index)
        decisions[day] = d
        previous = d.target
    return market, decisions


def screen(runs: list[Row]) -> list[str]:
    """Screen on the first 60 months only. F0 is a comparator, not a candidate."""
    sample = {(r["rule"], r["slots"]): r for r in runs if r["mode"] == "primary" and r["cost"] == 1}
    eligible = [
        k
        for k in CANDIDATES
        if all(passes(sample[k, n], sample["C", n], sample["R6", n], "first") for n in (5, 8))
    ]
    return sorted(
        eligible,
        key=lambda k: (-min(sample[k, n]["first_windows"]["mean_vs_r6"] for n in (5, 8)), k),
    )
