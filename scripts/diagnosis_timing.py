"""Causal, date-bounded input bridge for the diagnosis V2 development experiment."""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
from datetime import date
from math import isfinite
from typing import Any

from ashare_decision_engine.features.diagnosis_zones import CONFIG, Candle, diagnose, screens

type Row = dict[str, Any]
type Key = tuple[date, str]
FIRST = date(2014, 4, 2)
LAST = date(2024, 3, 29)


@dataclass(frozen=True, slots=True)
class Flags:
    close: float
    mean: float
    previous_low: float | None
    enter: bool
    exit: bool


def in_scope(days: list[date], plans: list[dict[date, list[str]]]) -> set[Key]:
    """Restrict computation to names known at the current review. Never screen on future inclusion."""
    keys = set()
    for plan in plans:
        current: list[str] = []
        for day in days[:-1]:
            current = plan.get(day, current)
            keys.update((day, code) for code in current)
    return keys


def sequences(
    days: list[date], raw: list[tuple[Any, ...]], wanted: set[Key], execution: dict[Key, Any]
) -> tuple[dict[str, dict[Key, Flags]], Row, list[Row]]:
    """Scale the full OHLC bar by its own day-specific reference. Reset after a missing trade.

    The synthetic scale is used for features only. Raw opens and corporate entitlements
    remain in the original execution ledger.
    """
    if not days or days != sorted(set(days)) or days[0] < FIRST or days[-1] > LAST:
        raise ValueError("invalid development calendar")
    order = {d: i for i, d in enumerate(days)}
    observed: set[Key] = set()
    series: deque[Candle] = deque(maxlen=CONFIG["window"])
    stats: Counter[str] = Counter()
    lookup: dict[str, dict[Key, Flags]] = {k: {} for k in ("trend", "volume", "zones", "combined")}
    last = None
    prior = None
    factor = 1.0
    logs = []
    for code, d, op, hi, lo, cl, ref, vol, amount in raw:
        key = (d, code)
        if d not in order or (last is not None and (code, d) <= last):
            raise ValueError("off-calendar, duplicate or unordered daily input")
        if last is None or code != last[0] or order[d] != order[last[1]] + 1:
            if series and last and code == last[0]:
                stats["resets"] += 1
            series.clear()
            factor = 1.0
            prior = None
        last = (code, d)
        if key in wanted:
            observed.add(key)
            quote = execution.get(key)
            if cl is not None and (not quote or quote.cl != cl):
                raise ValueError("inconsistent stock close across ledgers")
        if any(x is None or x <= 0 or not isfinite(x) for x in (op, hi, lo, cl, ref, vol, amount)):
            stats["invalid_or_suspended"] += 1
            series.clear()
            factor = 1.0
            prior = None
            continue
        if prior is not None and ref != prior:
            factor *= prior / ref
            stats["changed_reference"] += 1
        prior = cl
        series.append(
            Candle(
                d.isoformat(),
                op * factor,
                hi * factor,
                lo * factor,
                cl * factor,
                vol,
                amount,
                factor,
            )
        )
        if key not in wanted:
            continue
        z = diagnose(list(series), inspect_retests=False)
        if not z["available"]:
            stats["warming_up"] += 1
            continue
        flags = screens(z)
        support = z["support"]
        for name, (enter, exit_) in flags.items():
            lookup[name][key] = Flags(
                z["price"], z["ma20"], support["low"] if support else None, enter, exit_
            )
            stats[name + "_enter"] += int(enter)
            stats[name + "_exit"] += int(exit_)
        logs.append(
            dict(
                signal_day=d.isoformat(),
                symbol=code,
                frozen_at=z["frozenAt"],
                adjusted_close=z["price"] / factor,
                atr=z["atr"] / factor,
                adx=z["adx"],
                volume_ratio=z["volumeRatio"],
                obv_change=z["obvChange"],
                support_low=support["low"] / factor if support else None,
                resistance_high=z["resistance"]["high"] / factor if z["resistance"] else None,
                breakout=z["breakout"],
                breakdown=z["below"],
                **{name + "_enter": a for name, (a, b) in flags.items()},
                **{name + "_exit": b for name, (a, b) in flags.items()},
            )
        )
    stats.update(requested=len(wanted), computed=len(logs), missing_rows=len(wanted - observed))
    return lookup, dict(stats), logs


def signals(
    db: Any, days: list[date], plans: list[dict[date, list[str]]], bars: dict[Key, Any]
) -> tuple[dict[str, dict[Key, Flags]], Row, list[Row]]:
    wanted = in_scope(days, plans)
    codes = sorted({k[1] for k in wanted})
    calendar = db.execute(
        """
        SELECT trade_date,bool_and(is_open),bool_or(is_open) FROM dev.calendar
        WHERE market_code='1' AND trade_date BETWEEN ? AND ? GROUP BY 1 ORDER BY 1
    """,
        [FIRST, days[-1]],
    ).fetchall()
    sessions = [d for d, a, b in calendar if a]
    if (
        any(a is None or a != b for d, a, b in calendar)
        or [d for d in sessions if d >= days[0]] != days
    ):
        raise ValueError("inconsistent development sessions")
    raw = db.execute(
        """
        SELECT security_id,trade_date,open_cny::DOUBLE,high_cny::DOUBLE,low_cny::DOUBLE,
               close_cny::DOUBLE,previous_close_cny::DOUBLE,volume_shares::DOUBLE,turnover_cny::DOUBLE
        FROM dev.price_unique WHERE trade_date BETWEEN ? AND ?
           AND security_id IN (SELECT unnest(?)) ORDER BY 1,2
    """,
        [FIRST, days[-1], codes],
    ).fetchall()
    return sequences(sessions, raw, wanted, bars)


def restore_filter(
    path: tuple[Row, Row], plan: dict[date, list[str]], signals: dict[str, dict[Key, Flags]]
) -> tuple[Row, Row]:
    """Exploratory. Constrain only the first 50→75% increment in each pre-existing trial.

    A strict majority of the selected basket must have a positive volume flag or trend
    flag and no broken support. Missing rows abstain, retaining the whole denominator.
    Subsequent defensive cuts and full restoration always follow the original path.
    """
    from ashare_decision_engine.backtest.regime import Decision, _target_type

    states, targets = path
    revised, choices = {}, {}
    current: list[str] = []
    previous = 1.0
    for day, decision in sorted(targets.items()):
        current = plan.get(day, current)
        accepted = 0
        if decision.target == 0.75 and previous != 0.75:
            for code in current:
                key = day, code
                z = signals["zones"].get(key)
                if (
                    z
                    and not z.exit
                    and any((s := signals[k].get(key)) and s.enter for k in ("volume", "trend"))
                ):
                    accepted += 1
            if 2 * accepted <= len(current) or previous != 0.5:
                decision = Decision(0.5, "WAIT_BASKET")
            else:
                decision = Decision(0.75, "BASKET_CONFIRMED")
        choices[day] = decision
        revised[day] = _target_type(decision.target)(*states[day])
        previous = decision.target
    return revised, choices
