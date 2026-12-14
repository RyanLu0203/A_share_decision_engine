"""Fixed development screen for early re-entry. No portfolio or trading authority."""

from __future__ import annotations

from typing import Any

from ashare_decision_engine.backtest.regime import CANDIDATES

type Row = dict[str, Any]

SPLIT = "2019-05-01"
TOLERANCE = 0.02
DRAWDOWN_GOAL = 0.25


def passes(run: Row, base: Row, period: str) -> bool:
    r, c = run[period], base[period]
    difference = run[period + "_events"]["mean_excess_v1"]
    return bool(
        difference is not None
        and difference > 0
        and r["max_drawdown"] > c["max_drawdown"]
        and r["annualized_return"] >= c["annualized_return"] - TOLERANCE
    )


def select(runs: list[Row]) -> list[str]:
    """Rank qualifiers by their weaker account's average recovery-window advantage."""
    data = {(r["rule"], r["slots"]): r for r in runs if r["mode"] == "primary" and r["cost"] == 1}
    qualified = [
        name
        for name in CANDIDATES
        if all(passes(data[name, n], data["C", n], "first") for n in (5, 8))
    ]
    return sorted(
        qualified,
        key=lambda name: (
            -min(data[name, n]["first_events"]["mean_excess_v1"] for n in (5, 8)),
            name,
        ),
    )
