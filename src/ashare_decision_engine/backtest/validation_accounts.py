"""Isolated, replay-only C/R6 research ledgers. No access to brokers or personal balances."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date
from types import SimpleNamespace
from typing import Any

from ashare_decision_engine.backtest.joint_account import LOT, Bar, Event, _Book
from ashare_decision_engine.backtest.regime import ANCHOR, _target_type
from ashare_decision_engine.backtest.timing_account import _Intent
from ashare_decision_engine.backtest.validation_metrics import CAPITAL
from ashare_decision_engine.backtest.validation_plan import ARMS, COOLDOWN, COSTS, SLOTS, codes

type Row = dict[str, Any]


def _event(code: str, previous: date, day: date, value: Row) -> Event:
    if value["record"] != previous.isoformat() or value["ex"] != day.isoformat():
        raise ValueError("misdated entitlement")
    return (
        code,
        previous,
        date.fromisoformat(value["pay"]) if value["pay"] else None,
        date.fromisoformat(value["listing"]) if value["listing"] else None,
        float(value["cash"]),
        float(value["bonus"]),
    )


@dataclass
class Ledger:
    name: str
    cost: int
    book: _Book = field(default_factory=lambda: _Book(CAPITAL))
    intent: _Intent = field(default_factory=_Intent)
    pause: Counter[str] = field(default_factory=Counter)
    deferred: set[str] = field(default_factory=set)
    daily: list[Row] = field(default_factory=list)
    trades: list[Row] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.name not in ARMS or self.cost not in COSTS:
            raise ValueError("unregistered account")

    def decide(self, signal: Row, news: Row) -> tuple[dict[str, int], dict[str, str], Row]:
        """No execution-day data accepted here. The shared timing policy performs sizing."""
        code_list = codes(signal["roster"])
        stocks = signal["stocks"]
        when = date.fromisoformat(signal["day"])
        if set(code_list) != stocks.keys() or sorted(news) != sorted(stocks):
            raise ValueError("different eligibility sets")
        if not signal["reset"] and code_list != self.intent.candidates:
            raise ValueError("changed monthly basket")
        technical = "_TECH" in self.name or self.name.endswith("_ENTER")
        mode = replace(ANCHOR, enter=technical, exit_low="_TECH" in self.name)
        r6 = signal["r6"]
        target = r6["target"] if self.name.startswith("R6") else 1.0
        market = _target_type(target)(r6["level"], r6["mean"], r6["volatility"], r6["weak"], False)
        if signal["reset"] or target != self.intent.budget:
            self.deferred.clear()
        prior = {}
        flags: Any = {}
        for c in code_list:
            r = stocks[c]
            t = r["technical"]
            prior[when, c] = Bar(0, r["close"] / 100, 0, 0, None, 0, False)
            if t["available"]:
                flags[when, c] = SimpleNamespace(enter=t["enter"], exit=t["exit"])
            if "_NEWS" in self.name and news[c]["pause"]:
                self.pause[c] = COOLDOWN
        nav = self.daily[-1]["nav"] if self.daily else CAPITAL
        desired, why = self.intent.decide(
            when,
            code_list if signal["reset"] else None,
            self.book,
            nav,
            SLOTS,
            prior,
            mode,
            flags,
            market,
        )
        log: Row = dict(
            delayed=[], riskBlocked=[], paused=sorted(c for c in self.pause if self.pause[c] > 0)
        )
        for c in code_list:
            r = stocks[c]
            qty = self.book.shares[c]
            if r["state"] == "VETO":
                self.intent.stopped.add(c)
                # A veto overrides a pending technical entry immediately, including its display.
                self.intent.waiting.discard(c)
                if qty:
                    desired[c] = 0
                    why[c] = "COMMON_VETO"
                else:
                    desired.pop(c, None)
            if c in self.intent.stopped or not target:
                self.deferred.discard(c)
            if c in self.deferred and c not in desired:
                gate = r["technical"]
                if technical and not (gate["available"] and gate["enter"]):
                    continue
                goal = int(nav * target / SLOTS / prior[when, c].cl / LOT) * LOT
                if goal > qty:
                    desired[c] = goal
                    why[c] = "RECHECK"
                else:
                    self.deferred.discard(c)
            if c not in desired:
                continue
            self.deferred.discard(c)
            if desired[c] > qty and (not r["eligible"] or self.pause[c] > 0):
                log["riskBlocked" if not r["eligible"] else "delayed"].append(c)
                self.deferred.add(c)
                del desired[c]
        return desired, why, log

    def mark(
        self, prev: str, day: str, prices: Row, tape: Row, signal: Row | None, news: Row
    ) -> None:
        old, today = date.fromisoformat(prev), date.fromisoformat(day)
        if (
            old >= today
            or (self.daily and self.daily[-1]["day"] != prev)
            or (signal and signal["day"] != prev)
        ):
            raise ValueError("noncausal daily ledger")
        if signal is not None:
            desired, why, log = self.decide(signal, news)
        else:
            # Only mark assets and entitlements across unattended sessions. No retrospective signals.
            desired, why, log = {}, {}, dict(delayed=[], riskBlocked=[], paused=[])
        quotes = {}
        events = []
        for c, b in tape.items():
            if c not in prices or prices[c]["close"] != b["prior"]:
                raise ValueError("prior close changed across receipts")
            info = prices[c]
            quotes[old, c] = Bar(0, b["prior"] / 100, 0, 0, None, 0, False)
            quotes[today, c] = Bar(
                b["open"] / 100,
                b["close"] / 100,
                b.get("ceiling", 0) / 100,
                b.get("floor", 0) / 100,
                "1" if b["ordinary"] else None,
                info.get("meanAmount") or 0,
                b["halt"],
            )
            if a := b["action"]:
                events.append(_event(c, old, today, a))
        if (
            any(q and c not in tape for c, q in self.book.shares.items())
            or not desired.keys() <= tape.keys()
        ):
            raise ValueError("missing mark or execution evidence")
        self.book.distribute(today, events, desired)
        sales = sorted(c for c, v in desired.items() if v < self.book.shares[c])
        adds = [c for c, v in desired.items() if v > self.book.shares[c]]
        orders = []
        for c in sales + adds:
            order = self.book.order(
                today,
                c,
                desired[c] - self.book.shares[c],
                quotes[today, c],
                quotes[old, c],
                SLOTS,
                CAPITAL,
                self.cost,
            )
            order.update(signal_day=prev, trigger=why[c])
            orders.append(order)
        for c in list(self.intent.reduced):
            if c in desired:
                remaining = self.book.shares[c] - desired[c]
                if remaining <= 0 or (remaining < LOT and desired[c] > 0):
                    self.intent.reduced.pop(c)
                else:
                    self.intent.reduced[c] = desired[c]
        self.trades.extend(orders)
        row = self.book.close(today, quotes, orders, SLOTS)
        row.update(
            signal_day=prev if signal else None,
            blocked_orders=sum(not o["filled"] for o in orders),
            fills=sum(o["filled"] > 0 for o in orders),
            budget=self.intent.budget if signal else None,
            waiting=sorted(self.intent.waiting),
            stopped=sorted(self.intent.stopped),
            deferred=sorted(self.deferred),
            **log,
        )
        self.daily.append(row)
        self.pause = Counter({k: n - 1 for k, n in self.pause.items() if n > 1})


def _marks(rows: Row) -> Row:
    """Own only tomorrow's sizing inputs. Never write through to a signed market tape."""
    return {c: dict(close=r["close"], meanAmount=r.get("meanAmount")) for c, r in rows.items()}


@dataclass
class Trial:
    books: dict[tuple[str, int], Ledger] = field(
        default_factory=lambda: {
            (name, cost): Ledger(name, cost) for name in ARMS for cost in COSTS
        }
    )
    latest: Row = field(default_factory=dict)
    pending: Row | None = None
    day: str | None = None
    seen: set[str] = field(default_factory=set)
    history: list[Row] = field(default_factory=list)

    def required(self) -> list[str]:
        """Unsettled candidates plus residual positions, including blocked monthly exits."""
        active = set(self.pending["stocks"] if self.pending else ())
        for ledger in self.books.values():
            active.update(c for c, q in ledger.book.shares.items() if q)
        return sorted(active)

    def accept(self, kind: str, payload: Row) -> None:
        if kind == "SIGNAL":
            if self.pending or self.day not in (None, payload["day"]):
                raise ValueError("unexpected signal")
            for c, s in payload["stocks"].items():
                if c in self.latest and self.latest[c]["close"] != s["close"]:
                    raise ValueError("inconsistent signal mark")
            self.latest.update(_marks(payload["stocks"]))
            self.day = payload["day"]
            self.pending = payload
            return
        if kind != "CLOSE" or self.day is None or self.day != payload["from"]:
            raise ValueError("unknown settlement")
        for day in payload["sessions"]:
            signal = self.pending
            news = payload["news"] if signal else {}
            tape = payload["bars"][day]
            if not set(self.required()) <= tape.keys():
                raise ValueError("uncovered active stocks")
            for item in news.values():
                self.seen.update(item.get("keys", []))
            for book in self.books.values():
                book.mark(self.day, day, self.latest, tape, signal, news)
            self.latest = _marks(tape)
            self.history.append(dict(day=day, signal=signal, news=news))
            self.day = day
            self.pending = None


def replay(items: list[Row]) -> Trial:
    account = Trial()
    for entry in items:
        account.accept(entry["kind"], entry["data"])
    return account
