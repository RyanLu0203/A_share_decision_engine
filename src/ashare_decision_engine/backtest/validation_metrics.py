"""Common accounting for dated validation paths. Include the incoming NAV in every drawdown."""

from __future__ import annotations

from itertools import groupby
from math import fsum
from typing import Any

from ashare_decision_engine.backtest.joint_metrics import summarize

type Row = dict[str, Any]
CAPITAL = 100_000.0
EPS = 1e-12


def period(rows: list[Row], initial: float) -> Row:
    """No annualization of partial periods. Cash, fees and slippage are already in NAV."""
    stats = summarize(rows, capital=initial)
    previous = initial
    turns = []
    for row in rows:
        turns.append(row["traded"] / (2 * previous))
        previous = row["nav"]
    return dict(
        start=rows[0]["day"],
        through=rows[-1]["day"],
        days=len(rows),
        initial=initial,
        nav=previous,
        net=stats["total_return"],
        drawdown=stats["max_drawdown"],
        exposure=1 - stats["average_cash_weight"],
        turnover=fsum(turns),
        fees=stats["total_fees"],
        slip=stats["total_slip"],
        blocked=sum(r["blocked_orders"] for r in rows),
        fills=sum(r["fills"] for r in rows),
        stale=sum(r["stale"] for r in rows),
        end_names=rows[-1]["names"],
        end_cash=rows[-1]["cash"],
    )


def monthly(rows: list[Row], initial: float = CAPITAL) -> list[Row]:
    """A month starts at the prior mark. Track inception drawdown separately."""
    reports: list[Row] = []
    peak, worst = initial, 0.0
    last = ""
    for month, group in groupby(rows, key=lambda r: r["day"][:7]):
        batch = list(group)
        if month <= last:
            raise ValueError("unordered monthly ledger")
        stats = period(batch, initial)
        for mark in batch:
            peak = max(peak, mark["nav"])
            worst = min(worst, mark["nav"] / peak - 1)
        initial = stats["nav"]
        reports.append(
            dict(month=month, **stats, inception_dd=worst, below_peak=initial / peak - 1)
        )
        last = month
    return reports


def contrast(left: Row, right: Row) -> Row:
    if any(left[k] != right[k] for k in ("start", "through", "days")):
        raise ValueError("unmatched observation period")
    net = left["net"] - right["net"]
    relief = left["drawdown"] - right["drawdown"]
    return dict(
        excess=net,
        relief=relief,
        both=net > EPS and relief > EPS,
        less_exposure=right["exposure"] - left["exposure"],
        added_cost=left["fees"] + left["slip"] - right["fees"] - right["slip"],
    )
