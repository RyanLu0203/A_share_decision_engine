"""Independent decimal reconciliation of simulated settlements against sealed opening tapes.

Never ask the strategy for a target and never call an execution function here. Reprice the
published fills, follow receivables and restricted shares, and reconstruct every closing NAV.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ashare_decision_engine.backtest.joint_account import STAMP_CHANGE
from ashare_decision_engine.backtest.validation_plan import ARMS, COSTS
from ashare_decision_engine.backtest.validation_plan import PROTOCOL as P

if TYPE_CHECKING:
    from ashare_decision_engine.backtest.validation_accounts import Ledger, Trial

type Row = dict[str, Any]
ERROR = "simulated settlement did not reconcile"
# The production ledger uses unrounded floating point. Permit a millionth of one yuan.
EPS = Decimal("0.000001")


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError(ERROR)


def _number(value: Any) -> Decimal:
    n = Decimal(str(value))
    _require(n.is_finite())
    return n


def _same(value: Any, expected: Decimal) -> None:
    _require(abs(_number(value) - expected) <= EPS)


@dataclass
class _Balance:
    cash: Decimal = field(default_factory=lambda: _number(P["capital"]))
    shares: Counter[str] = field(default_factory=Counter)
    claims: defaultdict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    locked: Counter[str] = field(default_factory=Counter)
    releases: defaultdict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    pauses: dict[str, int] = field(default_factory=dict)

    def distributions(self, previous: str, day: str, bars: Row) -> None:
        for code, qty in self.shares.items():
            event = bars[code]["action"]
            if not event:
                continue
            _require(event["record"] == previous and event["ex"] == day)
            cash, bonus = _number(event["cash"]), _number(event["bonus"])
            _require(cash >= 0 and bonus >= 0)
            if cash:
                _require(event["pay"] >= day)
                self.claims[event["pay"]] += qty * cash
            if bonus:
                _require(event["listing"] >= day)
                addition = int(qty * bonus)
                self.shares[code] += addition
                self.locked[code] += addition
                self.releases[event["listing"]][code] += addition
        self.locked.subtract(self.releases.pop(day, Counter()))

    def fill(self, trade: Row, cost: int, bar: Row, prior: Row) -> None:
        code = trade["code"]
        qty = trade["filled"]
        buy = trade["side"] == "BUY"
        _require(type(qty) is int and 0 <= qty <= trade["requested"] and trade["requested"] > 0)
        if not qty:
            _require(trade["price"] is None and trade["reason"] not in ("partial", "ok"))
            _require(all(trade[k] == 0 for k in ("fees", "slip", "traded")))
            return
        _require(trade["reason"] == ("ok" if qty == trade["requested"] else "partial"))
        _require(bar["ordinary"] and not bar["halt"] and bar["prior"] == prior["close"])
        _require(bar["floor"] <= bar["open"] <= bar["ceiling"])
        opening = Decimal(bar["open"]) / 100
        shift = opening * cost * _number(P["slippage"])
        price = opening + shift if buy else opening - shift
        _require(price * 100 < bar["ceiling"] if buy else price * 100 > bar["floor"])
        _same(trade["price"], price)
        _same(trade["slip"], qty * shift)
        capacity = _number(P["participation"]) * _number(prior["meanAmount"])
        _require(qty * max(price, Decimal(bar["prior"]) / 100) <= capacity + EPS)
        value = price * qty
        fees = max(_number(P["minimum"]), _number(P["commission"]) * value) * cost
        if buy:
            _require(not self.pauses.get(code) and prior["eligible"])
            _require(qty % P["lot"] == 0)
            self.cash -= value
            self.shares[code] += qty
        else:
            fees += value * (
                _number(P["taxSell"])
                if trade["day"] >= STAMP_CHANGE.isoformat()
                else Decimal("0.001")
            )
            _require(qty <= self.shares[code] - self.locked[code])
            _require(qty == self.shares[code] or qty % P["lot"] == 0)
            self.cash += value
            self.shares[code] -= qty
            if not self.shares[code]:
                del self.shares[code]
        _same(trade["traded"], value)
        _same(trade["fees"], fees)
        self.cash -= fees
        _require(self.cash >= -EPS and len(self.shares) <= P["slots"])

    def close(self, row: Row, session: Row, orders: list[Row], cost: int, use_news: bool) -> None:
        bars, previous, day = session["bars"], session["previous"], session["day"]
        signal = session["signal"]
        _require(row["day"] == day and row["signal_day"] == (previous if signal else None))
        _require(bool(signal) or not orders)
        _require(not set(row["stopped"]).intersection(row["waiting"]))
        self.distributions(previous, day, bars)
        if use_news:
            for code, item in session["news"].items():
                if item["pause"]:
                    _require(item["status"] == "OBSERVED")
                    self.pauses[code] = P["newsPause"]
        seen: set[str] = set()
        adding = False
        for order in orders:
            code, side = order["code"], order["side"]
            _require(code not in seen and order["signal_day"] == previous)
            _require(side == "BUY" or (side == "SELL" and not adding))
            adding = side == "BUY"
            seen.add(code)
            self.fill(order, cost, bars[code], session["prior"][code])
        self.pauses = {c: n - 1 for c, n in self.pauses.items() if n > 1}
        self.cash += self.claims.pop(day, Decimal(0))
        due = sum(self.claims.values(), Decimal(0))
        marked = sum(
            (q * Decimal(bars[c]["close"]) / 100 for c, q in self.shares.items()), Decimal(0)
        )
        _require(dict(self.shares) == row["holdings"] and len(self.shares) == row["names"])
        _same(row["cash"], self.cash)
        _same(row["claims"], due)
        _same(row["nav"], self.cash + due + marked)
        _require(row["fills"] == sum(o["filled"] > 0 for o in orders))
        _require(row["blocked_orders"] + row["fills"] == len(orders))
        for k in ("fees", "traded", "slip"):
            _same(row[k], sum((_number(o[k]) for o in orders), Decimal(0)))


def _sessions(entries: list[Row]) -> list[Row]:
    result = []
    prior: Row = {}
    signal = None
    for entry in entries:
        item = entry["data"]
        if entry["kind"] == "SIGNAL":
            prior = {**prior, **item["stocks"]}
            signal = item
            continue
        previous = item["from"]
        for day in item["sessions"]:
            bars = item["bars"][day]
            result.append(
                dict(
                    day=day,
                    previous=previous,
                    prior=prior,
                    bars=bars,
                    signal=signal,
                    news=item["news"] if signal else {},
                )
            )
            previous, prior, signal = day, bars, None
    return result


def _check_book(ledger: Ledger, sessions: list[Row]) -> None:
    book = _Balance()
    trades = defaultdict(list)
    for trade in ledger.trades:
        trades[trade["day"]].append(trade)
    for row, session in zip(ledger.daily, sessions, strict=True):
        book.close(row, session, trades.pop(row["day"], []), ledger.cost, "_NEWS" in ledger.name)
    _require(not trades)


def reconcile(trial: Trial, entries: list[Row]) -> None:
    """Any discrepancy stops publication, leaving the previous checkpoint readable."""
    try:
        sessions = _sessions(entries)
        _require(set(trial.books) == {(name, cost) for name in ARMS for cost in COSTS})
        for key, ledger in trial.books.items():
            _require(key == (ledger.name, ledger.cost))
            _check_book(ledger, sessions)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise ValueError(ERROR) from exc
