"""Offline monthly comparison account, frozen to the archived risk_exit_v2 experiment.

Inputs are unadjusted quotes, prior-session liquidity, and an entitlement ledger.
A missing bar blocks the order and freezes the last marked price, with explicit
stale counts. The finite tape cannot establish final delisting proceeds.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from itertools import pairwise
from typing import Any

LOT = 100
COMMISSION = 0.0003
MIN_COMMISSION = 5.0
SLIPPAGE = 0.0005
PARTICIPATION = 0.01
STAMP_CHANGE = date(2023, 8, 28)
type Event = tuple[str, date, date | None, date | None, float, float]
type Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Bar:
    op: float
    cl: float
    up: float
    dn: float
    status: str | None
    adv: float
    halted: bool


def _price(bar: Bar | None, buy: bool, multiplier: int) -> tuple[float, str]:
    if not bar or not math.isfinite(bar.op) or bar.op <= 0:
        return 0.0, "no_quote"
    if bar.halted:
        return 0.0, "suspended"
    if bar.status not in ("1", "10") and (buy or bar.status != "3"):
        return 0.0, "status"
    if not (0 < bar.dn < bar.up < math.inf and bar.dn <= bar.op <= bar.up):
        return 0.0, "no_limits"
    price = bar.op * (1 + (1 if buy else -1) * multiplier * SLIPPAGE)
    if (buy and price >= bar.up) or (not buy and price <= bar.dn):
        return 0.0, "price_limit"
    if not math.isfinite(bar.adv) or bar.adv <= 0:
        return 0.0, "no_liquidity"
    return price, "ok"


def _fee(value: float, buy: bool, day: date, multiplier: int) -> float:
    # Stress the commission and slippage, never double the statutory sell tax.
    stamp = 0.0 if buy else (0.001 if day < STAMP_CHANGE else 0.0005)
    return max(MIN_COMMISSION, COMMISSION * value) * multiplier + value * stamp


def _valid_close(bar: Bar | None) -> bool:
    return bool(bar and math.isfinite(bar.cl) and bar.cl > 0)


@dataclass
class _Book:
    cash: float
    shares: Counter[str] = field(default_factory=Counter)
    locked: Counter[str] = field(default_factory=Counter)
    releases: defaultdict[date, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    claims: defaultdict[date, float] = field(default_factory=lambda: defaultdict(float))
    marks: dict[str, float] = field(default_factory=dict)
    records: dict[tuple[date, str], int] = field(default_factory=dict)
    stats: Row = field(
        default_factory=lambda: dict.fromkeys(
            (
                "risk_exit_fills",
                "risk_exit_shares",
                "fees_cny",
                "slip_cny",
                "gross_turnover",
                "stale_marks",
                "stale_end",
                "partial",
                "blocked",
                "orders",
                "fills",
                "rights_waived",
                "dividends_cny",
                "bonus_shares",
                "odd_floor",
                "skipped_no_review_quote",
                "skipped_lot",
                "skipped_position_cap",
            ),
            0,
        )
    )

    def distribute(self, day: date, events: list[Event], desired: dict[str, int]) -> None:
        seen = set()
        for code, record, pay, listing, dividend, stock in events:
            if (
                code in seen
                or not record
                or record >= day
                or not all(math.isfinite(v) and v >= 0 for v in (dividend, stock))
            ):
                raise ValueError("duplicate or invalid distribution")
            seen.add(code)
            entitled = self.records.get((record, code), 0)
            if entitled:
                if dividend:
                    if not pay or pay < day:
                        raise ValueError("missing or invalid dividend payment date")
                    self.claims[pay] += entitled * dividend
                    self.stats["dividends_cny"] += entitled * dividend
                if stock:
                    if not listing or listing < day:
                        raise ValueError("missing or invalid bonus listing date")
                    amount = entitled * stock
                    bonus = math.floor(amount + 1e-8)
                    self.stats["odd_floor"] += int(abs(bonus - amount) > 1e-7)
                    self.shares[code] += bonus
                    self.locked[code] += bonus
                    self.releases[listing][code] += bonus
                    self.stats["bonus_shares"] += bonus
                self.marks[code] = (self.marks[code] - dividend) / (1 + stock)
            if code in desired and stock:
                desired[code] = int(desired[code] * (1 + stock) / LOT + 1e-9) * LOT
        self.locked.subtract(self.releases.pop(day, Counter()))

    def order(
        self,
        day: date,
        code: str,
        delta: int,
        bar: Bar | None,
        prior: Bar | None,
        slots: int,
        capital: float,
        multiplier: int,
    ) -> Row:
        buy = delta > 0
        self.stats["orders"] += 1
        order: Row = {
            "day": day.isoformat(),
            "code": code,
            "side": "BUY" if buy else "SELL",
            "requested": abs(delta),
            "filled": 0,
            "price": None,
            "traded": 0.0,
            "fees": 0.0,
            "slip": 0.0,
            "reason": "ok",
        }

        def block(reason: str) -> Row:
            self.stats["blocked"] += 1
            key = "block_" + reason
            self.stats[key] = self.stats.get(key, 0) + 1
            order["reason"] = reason
            return order

        price, reason = _price(bar, buy, multiplier)
        if bar is None or reason != "ok":
            return block(reason)
        ref = prior.cl if prior and _valid_close(prior) else self.marks[code]
        capacity = int(PARTICIPATION * bar.adv / max(price, ref))
        qty = min(capacity, abs(delta))
        if buy:
            if not self.shares[code] and sum(n > 0 for n in self.shares.values()) >= slots:
                self.stats["skipped_position_cap"] += 1
                return block("holdings_cap")
            qty = qty // LOT * LOT
            while qty and qty * price + _fee(qty * price, buy, day, multiplier) > self.cash:
                qty -= LOT
        else:
            qty = min(qty, self.shares[code] - self.locked[code])
            if qty != self.shares[code]:
                qty = qty // LOT * LOT
        if not qty:
            return block("cash_volume_or_lock")
        value = qty * price
        fees = _fee(value, buy, day, multiplier)
        if not buy and self.cash + value < fees:
            return block("tiny_sale")
        self.cash += (-value if buy else value) - fees
        self.shares[code] += qty if buy else -qty
        if self.cash < -1e-6 or not self.shares[code] >= self.locked[code] >= 0:
            raise ValueError("negative cash or inventory")
        slip = abs(price - bar.op) * qty
        self.stats["fills"] += 1
        self.stats["partial"] += int(qty < abs(delta))
        self.stats["gross_turnover"] += value / capital
        self.stats["fees_cny"] += fees
        self.stats["slip_cny"] += slip
        if bar.status == "3":
            self.stats["risk_exit_fills"] += 1
            self.stats["risk_exit_shares"] += qty
        order.update(
            filled=qty,
            price=price,
            traded=value,
            fees=fees,
            slip=slip,
            reason="partial" if qty < abs(delta) else "ok",
        )
        return order

    def close(
        self, day: date, bars: dict[tuple[date, str], Bar], orders: list[Row], slots: int
    ) -> Row:
        # Cash paid today cannot fund this morning's purchases.
        self.cash += self.claims.pop(day, 0.0)
        held = {code: qty for code, qty in self.shares.items() if qty}
        stale = 0
        for code, qty in held.items():
            bar = bars.get((day, code))
            if bar and _valid_close(bar):
                self.marks[code] = bar.cl
            elif code not in self.marks or self.marks[code] <= 0:
                raise ValueError("missing initial closing mark")
            else:
                stale += 1
            self.records[day, code] = qty
        self.stats["stale_marks"] += stale
        self.stats["stale_end"] = stale
        claims = sum(self.claims.values())
        nav = self.cash + claims + sum(qty * self.marks[code] for code, qty in held.items())
        if not (0 < nav < math.inf and 0 <= self.cash <= nav + 1e-6 and len(held) <= slots):
            raise ValueError("account did not reconcile")
        return {
            "day": day.isoformat(),
            "nav": nav,
            "cash": self.cash,
            "claims": claims,
            "names": len(held),
            "stale": stale,
            "holdings": held,
            **{key: sum(o[key] for o in orders) for key in ("traded", "fees", "slip")},
        }


def simulate(
    plan: dict[date, list[str]],
    slots: int,
    capital: float,
    multiplier: int,
    days: list[date],
    bars: dict[tuple[date, str], Bar],
    events: dict[date, list[Event]],
    rights: set[tuple[date, str]],
) -> tuple[list[Row], list[Row], Row]:
    """Replay from a formation close through the final marked session, without liquidation."""
    if not (slots > 0 and math.isfinite(capital) and capital > 0 and 0 <= multiplier <= 10):
        raise ValueError("invalid account settings")
    reviews = {
        prev for prev, day in pairwise(days) if (prev.year, prev.month) != (day.year, day.month)
    }
    if (
        len(days) < 2
        or days != sorted(set(days))
        or days[0] not in reviews
        or plan.keys() != reviews
        or any(len(codes) > slots or len(set(codes)) != len(codes) for codes in plan.values())
    ):
        raise ValueError("expected one unique target list per monthly formation")
    account = _Book(capital)
    nav = capital
    daily = []
    orders = []
    target: list[str] = []
    for prev, day in pairwise(days):
        desired: dict[str, int] = {}
        if prev in plan:
            target = plan[prev]
            for code in target:
                ref = bars.get((prev, code))
                if not ref or not _valid_close(ref):
                    account.stats["skipped_no_review_quote"] += 1
                    continue
                desired[code] = int(nav / slots / ref.cl / LOT) * LOT
                if not desired[code] and not account.shares[code]:
                    account.stats["skipped_lot"] += 1
        account.distribute(day, events.get(day, []), desired)
        account.stats["rights_waived"] += sum(
            1 for c, n in account.shares.items() if n and (day, c) in rights
        )
        # Sell before adding. Full exits retry daily, other unfilled quantities expire.
        today = []
        for code in sorted(account.shares):
            current = account.shares[code]
            goal = desired.get(code, current) if code in target else 0
            if current > goal:
                today.append(
                    account.order(
                        day,
                        code,
                        goal - current,
                        bars.get((day, code)),
                        bars.get((prev, code)),
                        slots,
                        capital,
                        multiplier,
                    )
                )
        for code, goal in desired.items():
            delta = goal - account.shares[code]
            if delta > 0:
                today.append(
                    account.order(
                        day,
                        code,
                        delta,
                        bars.get((day, code)),
                        bars.get((prev, code)),
                        slots,
                        capital,
                        multiplier,
                    )
                )
        orders.extend(today)
        row = account.close(day, bars, today, slots)
        daily.append(row)
        nav = row["nav"]
    return daily, orders, account.stats
