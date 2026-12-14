"""Replay one frozen C list. Signal generation never sees the execution-day bar."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from itertools import pairwise
from math import isfinite
from typing import Any

from ashare_decision_engine.backtest.joint_account import LOT, Bar, Event, _Book, _valid_close
from ashare_decision_engine.backtest.timing import MarketState, Rule, StockTape

type Row = dict[str, Any]


@dataclass
class _Intent:
    candidates: list[str] = field(default_factory=list)
    waiting: set[str] = field(default_factory=set)
    stopped: set[str] = field(default_factory=set)
    reduced: dict[str, int] = field(default_factory=dict)
    budget: float = 1.0

    def decide(
        self,
        day: date,
        review: list[str] | None,
        account: _Book,
        nav: float,
        slots: int,
        bars: dict[tuple[date, str], Bar],
        rule: Rule,
        stock: StockTape,
        market: MarketState,
    ) -> tuple[dict[str, int], dict[str, str]]:
        """Emit desired shares only on a review, threshold change, breakout or exit."""
        old = self.budget
        self.budget = market.budget(rule)
        reset = review is not None
        if review is not None:
            self.candidates = review
            self.stopped.clear()
            self.waiting.clear()
        if reset or self.budget != old:
            self.reduced.clear()
        if self.budget == 0:
            self.waiting.clear()
        desired = {}
        reasons = {}
        for c in self.candidates:
            held = account.shares[c]
            quote = bars.get((day, c))
            status = stock.get((day, c))
            if rule.exit_low and held and status and status.exit:
                self.stopped.add(c)
            if c in self.stopped or not self.budget:
                self.waiting.discard(c)
                self.reduced.pop(c, None)
                continue
            if not held and rule.enter and (reset or self.budget > old):
                self.waiting.add(c)
            if c in self.waiting and not (status and status.enter):
                continue
            if not (reset or self.budget != old or c in self.waiting or c in self.reduced):
                continue
            if not quote or not _valid_close(quote):
                if (
                    held
                    and rule.market != "constant"
                    and self.budget < 1
                    and (reset or self.budget != old)
                ):
                    self.reduced[c] = -1  # Await a valid pre-trade close to size the reduction.
                if reset:
                    account.stats["skipped_no_review_quote"] += 1
                continue
            goal = int(nav * self.budget / slots / quote.cl / LOT) * LOT
            if (
                c in self.reduced
                or (self.budget < old and not reset and c not in self.waiting)
                or (self.budget < 1 and held > goal and rule.market != "constant")
            ):
                # A mid-month risk cut cannot add exposure or continually rebalance.
                cap = self.reduced.get(c, -1)
                goal = min(held, goal if cap < 0 else cap)
                if goal < held:
                    self.reduced[c] = goal
                else:
                    self.reduced.pop(c, None)
                reason = "RISK_CUT"
            elif reset:
                reason = "MONTHLY"
            elif c in self.waiting and old >= self.budget:
                reason = "DELAYED_ENTRY"
            else:
                reason = "RISK_RESTORE"
            self.waiting.discard(c)
            if not goal and not held:
                account.stats["skipped_lot"] += 1
            desired[c] = goal
            reasons[c] = reason
        for c, qty in account.shares.items():
            if not qty:
                continue
            if c not in self.candidates:
                reasons[c] = "MONTHLY_EXIT"
            elif c in self.stopped:
                reasons[c] = "BREAKDOWN"
            elif not self.budget:
                reasons[c] = "MARKET_EXIT"
            else:
                continue
            desired[c] = 0
        return desired, reasons


def run_timed(
    plan: dict[date, list[str]],
    slots: int,
    capital: float,
    multiplier: int,
    days: list[date],
    bars: dict[tuple[date, str], Bar],
    events: dict[date, list[Event]],
    rights: set[tuple[date, str]],
    *,
    rule: Rule,
    stock: StockTape,
    market: dict[date, MarketState],
) -> tuple[list[Row], list[Row], Row]:
    reviews = {a for a, b in pairwise(days) if (a.year, a.month) != (b.year, b.month)}
    if (
        not slots > 0
        or not isfinite(capital)
        or capital <= 0
        or multiplier not in (1, 2)
        or len(days) < 2
        or days != sorted(set(days))
        or days[0] not in reviews
        or reviews != plan.keys()
        or any(len(p) > slots or len(p) != len(set(p)) for p in plan.values())
        or not set(days[:-1]) <= market.keys()
    ):
        raise ValueError("incomplete C plan, calendar or account settings")
    account = _Book(capital)
    state = _Intent()
    nav = capital
    daily = []
    orders = []
    counts: Counter[str] = Counter()
    for prev, day in pairwise(days):
        signal = market[prev]
        prior_budget = state.budget
        desired, reasons = state.decide(
            prev, plan.get(prev), account, nav, slots, bars, rule, stock, signal
        )
        counts["budget_changes"] += int(prior_budget != state.budget)
        counts["waiting_stock_days"] += len(state.waiting)
        counts["stopped_stock_days"] += len(state.stopped)
        counts["half_days"] += int(state.budget == 0.5)
        counts["flat_days"] += int(state.budget == 0)
        account.distribute(day, events.get(day, []), desired)
        account.stats["rights_waived"] += sum(
            1 for c, n in account.shares.items() if n and (day, c) in rights
        )
        today = []
        reductions = [c for c in sorted(desired) if desired[c] < account.shares[c]]
        additions = [c for c in desired if desired[c] > account.shares[c]]
        for code in reductions + additions:
            order = account.order(
                day,
                code,
                desired[code] - account.shares[code],
                bars.get((day, code)),
                bars.get((prev, code)),
                slots,
                capital,
                multiplier,
            )
            detail = stock.get((prev, code))
            order.update(
                signal_day=prev.isoformat(),
                trigger=reasons[code],
                budget=state.budget,
                stock_close=detail.close if detail else None,
                stock_mean=detail.mean if detail else None,
                prior_low=detail.previous_low if detail else None,
            )
            if order["filled"]:
                counts["filled_" + reasons[code]] += 1
            today.append(order)
        for code in list(state.reduced):
            if code in desired:
                remaining = account.shares[code] - desired[code]
                if remaining <= 0:
                    del state.reduced[code]
                elif remaining < LOT and desired[code] > 0:
                    # Partial sells require full lots. A full exit can still sell the odd lot.
                    counts["odd_lot_remainder"] += 1
                    del state.reduced[code]
                else:
                    state.reduced[code] = desired[code]
        orders.extend(today)
        row = account.close(day, bars, today, slots)
        row.update(
            signal_day=prev.isoformat(),
            budget=state.budget,
            waiting="|".join(sorted(state.waiting)),
            stopped="|".join(sorted(state.stopped)),
            level=signal.level,
            index_mean=signal.mean,
            volatility=signal.volatility,
            weak=signal.weak,
            turbulent=signal.turbulent,
        )
        daily.append(row)
        nav = row["nav"]
    return daily, orders, {**account.stats, **counts}
