"""Monthly, inception and paired P&L for research-only portfolios. Never infer absent news."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from itertools import groupby
from math import fsum, isclose
from typing import Any

from ashare_decision_engine.backtest.validation_accounts import Ledger, Trial
from ashare_decision_engine.backtest.validation_metrics import CAPITAL, contrast, period
from ashare_decision_engine.backtest.validation_plan import COSTS, PAIRS

type Row = dict[str, Any]


def pending(trial: Trial, coverage: Row) -> list[Row]:
    """Illustrative close-value exposure before the opening, without leaking order instructions."""
    if not trial.pending:
        return []
    preview = []
    for (name, cost), ledger in trial.books.items():
        book = deepcopy(ledger)
        desired, _, log = book.decide(trial.pending, coverage)
        held = book.book.shares.copy()
        for sym, qty in desired.items():
            held[sym] = qty
        nav = ledger.daily[-1]["nav"] if ledger.daily else CAPITAL
        amount = fsum(q * trial.latest[sym]["close"] / 100 for sym, q in held.items() if q)
        preview.append(
            dict(
                rule=name,
                cost=cost,
                budget=book.intent.budget,
                illustrative=amount / nav,
                names=sum(q > 0 for q in held.values()),
                waiting=len(book.intent.waiting),
                paused=len(log["delayed"]),
                riskBlocked=len(log["riskBlocked"]),
            )
        )
    return preview


def _coverage(days: list[Row]) -> Row:
    statuses: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    missing = []
    clocks = []
    for day in days:
        signal = day["signal"]
        if signal is None:
            missing.append(day["day"])
            continue
        clocks.append(signal["asOf"])
        for code, stock in signal["stocks"].items():
            r = day["news"][code]
            statuses[r["status"]] += 1
            counts["adverse"] += int(r["pause"])
            counts["positive"] += int(r["direction"] == 1)
            counts["negative"] += int(r["direction"] == -1)
            counts["flat"] += int(r["direction"] == 0)
            counts["veto"] += int(stock["state"] == "VETO")
            counts["unverified"] += int(stock["state"] == "UNVERIFIED")
            t = stock["technical"]
            counts["technical"] += int(t["available"])
            counts["enter"] += int(t["enter"] is True)
            counts["exit"] += int(t["exit"] is True)
    return dict(
        signals=len(clocks),
        skipped=missing,
        stockDays=statuses.total(),
        eligible=statuses["OBSERVED"],
        statuses=dict(statuses),
        **counts,
    )


def _drawdown(rows: list[Row], before: float, initial_day: str | None) -> Row:
    """Locate the first largest peak-to-trough decline, including loss on the first mark."""
    peak, worst = before, 0.0
    top = initial_day
    start = low = end = None
    lost = 0.0
    for row in rows:
        nav, day = row["nav"], row["day"]
        if nav >= peak:
            if low and end is None:
                end = day
            peak = nav
            top = day
        depth = nav / peak - 1
        if depth < worst:
            start, low, end = top, day, None
            lost = peak - nav
            worst = depth
    return dict(peak=start, trough=low, recovered=end, loss=lost, drawdown=worst)


def _account(book: Ledger, first: int, end: int) -> Row:
    rows = book.daily[first:end]
    before = book.daily[first - 1]["nav"] if first else CAPITAL
    metrics = period(rows, before)
    trades = [o for o in book.trades if metrics["start"] <= o["day"] <= metrics["through"]]
    depth = _drawdown(rows, before, book.daily[first - 1]["day"] if first else None)
    if not isclose(depth["drawdown"], metrics["drawdown"], abs_tol=1e-12):
        raise ValueError("unreconciled drawdown")
    return dict(
        rule=book.name,
        cost=book.cost,
        **metrics,
        worst=depth,
        pnl=metrics["nav"] - before,
        costShare=(metrics["fees"] + metrics["slip"]) / before,
        delayed=sum(len(r["delayed"]) for r in rows),
        paused=sum(len(r["paused"]) for r in rows),
        priorDelay=any(r["delayed"] for r in book.daily[:first]),
        waiting=sum(len(r["waiting"]) for r in rows),
        stopped=sum(len(r["stopped"]) for r in rows),
        riskBlocked=sum(len(r["riskBlocked"]) for r in rows),
        holdings=rows[-1]["holdings"],
        end_claims=rows[-1]["claims"],
        reasons=dict(Counter(o["reason"] for o in trades)),
        triggers=dict(Counter(o["trigger"] for o in trades if o["filled"])),
    )


def _driver(left: list[Row], right: list[Row], lhs: Row, rhs: Row) -> Row:
    """Additive daily contributions relative to the two incoming NAVs, not summed returns."""
    a, b = lhs["initial"], rhs["initial"]
    values = []
    for x, y in zip(left, right, strict=True):
        if x["day"] != y["day"]:
            raise ValueError("different daily marks")
        increment = (x["nav"] - a) / lhs["initial"] - (y["nav"] - b) / rhs["initial"]
        values.append(dict(day=x["day"], contribution=increment))
        a, b = x["nav"], y["nav"]
    if not isclose(fsum(r["contribution"] for r in values), lhs["net"] - rhs["net"], abs_tol=1e-10):
        raise ValueError("excess failed reconciliation")
    return dict(
        best=max(values, key=lambda r: r["contribution"]),
        worst=min(values, key=lambda r: r["contribution"]),
    )


def _pair(left: Row, right: Row, coverage: Row, a: list[Row], b: list[Row]) -> Row:
    news = ("_NEWS" in left["rule"]) != ("_NEWS" in right["rule"])
    status = "OBSERVED"
    if news and not left["delayed"]:
        status = (
            "CARRY" if left["priorDelay"] else "NO_EFFECT" if coverage["eligible"] else "NO_NEWS"
        )
    result: Row = dict(
        rule=left["rule"], vs=right["rule"], cost=left["cost"], requiresNews=news, status=status
    )
    if status in {"NO_EFFECT", "NO_NEWS"}:
        # Show the shadow balance but never characterize fallback equality as an estimate.
        return {**result, "excess": None, "relief": None, "both": None}
    change = contrast(left, right)
    cost = right["costShare"] - left["costShare"]
    return {
        **result,
        **change,
        **_driver(a, b, left, right),
        "costEffect": cost,
        "beforeCosts": change["excess"] - cost,
    }


def _window(trial: Trial, first: int, end: int) -> Row:
    days = trial.history[first:end]
    coverage = _coverage(days)
    accounts = {k: _account(v, first, end) for k, v in trial.books.items()}
    pairs = []
    for cost in COSTS:
        for name, base in PAIRS:
            left, right = accounts[name, cost], accounts[base, cost]
            a = trial.books[name, cost].daily[first:end]
            b = trial.books[base, cost].daily[first:end]
            pairs.append(_pair(left, right, coverage, a, b))
    return dict(
        start=days[0]["day"],
        through=days[-1]["day"],
        days=len(days),
        coverage=coverage,
        accounts=list(accounts.values()),
        pairs=pairs,
    )


def review(trial: Trial) -> Row:
    if not trial.history:
        return dict(months=[], cumulative=None)
    months = []
    prev = 0
    for month, group in groupby(trial.history, key=lambda r: r["day"][:7]):
        end = prev + len(list(group))
        stub = not prev and trial.history[0]["signal"]["day"][:7] == month
        summary = _window(trial, prev, end)
        closed = end < len(trial.history)
        months.append(
            dict(
                month=month,
                closed=closed,
                firstPartial=stub,
                complete=closed and not stub and not summary["coverage"]["skipped"],
                **summary,
            )
        )
        prev = end
    return dict(months=months, cumulative=_window(trial, 0, len(trial.history)))
