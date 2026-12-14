"""Read-only market adapter for the archived main-board monthly comparison."""

from __future__ import annotations

import math
import re
import warnings
from collections import defaultdict
from datetime import date, time
from typing import TYPE_CHECKING

from ashare_decision_engine.backtest.joint_account import Bar, Event

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

type Key = tuple[date, str]
type Market = tuple[
    list[date], dict[Key, Bar], dict[date, list[Event]], set[Key], dict[date, float]
]
type Moment = tuple[date, time]


def _calendar(
    db: DuckDBPyConnection, start: date, end: date
) -> tuple[list[date], list[date], dict[date, float]]:
    tape = db.execute(
        """SELECT trade_date, bool_or(is_open), bool_and(is_open)
           FROM dev.calendar WHERE market_code='1' AND trade_date BETWEEN ? AND ?
           GROUP BY trade_date ORDER BY trade_date""",
        [date(2014, 4, 2), end],
    ).fetchall()
    if any(a != b or a is None for _, a, b in tape):
        raise ValueError("ambiguous exchange calendar")
    days = [d for d, opened, _ in tape if opened and d >= start]
    warmup = [d for d, opened, _ in tape if opened and d < start][-20:]
    if not days or days[0] != start or days[-1] != end:
        raise ValueError("expected open sessions on both market boundaries")
    # Both individual nulls and exact copies occur in the archived index exports.
    levels = db.execute(
        """SELECT DISTINCT trade_date, close_level FROM dev.benchmarks
           WHERE benchmark='H00906' AND trade_date BETWEEN ? AND ? AND close_level IS NOT NULL
           ORDER BY trade_date""",
        [start, end],
    ).fetchall()
    benchmark = {}
    for day, level in levels:
        value = float(level)
        if day in benchmark or not math.isfinite(value) or value <= 0:
            raise ValueError(f"conflicting or invalid H00906 close on {day}")
        benchmark[day] = value
    if list(benchmark) != days:
        raise ValueError("expected one H00906 close per trading session")
    return days, warmup, benchmark


def _suspensions(
    db: DuckDBPyConnection, codes: list[str], start: date, end: date
) -> dict[str, list[tuple[Moment, Moment]]]:
    rows = db.execute(
        """SELECT DISTINCT security_id, effective_date, payload->>'Susptime',
                  (payload->>'Resmdate')::DATE, payload->>'Resmtime'
           FROM dev.tradability
           WHERE logical_table='TSR_Stkstat' AND source_state IN ('1','3')
             AND security_id IN (SELECT unnest(?)) AND effective_date <= ?
             AND coalesce((payload->>'Resmdate')::DATE, DATE '9999-12-31') >= ?""",
        [codes, end, start],
    ).fetchall()
    intervals: dict[str, list[tuple[Moment, Moment]]] = defaultdict(list)
    for code, day, begin, restart, resume in rows:
        left = (day, time.fromisoformat((begin or "00:00").zfill(5)))
        right = (restart or date.max, time.fromisoformat((resume or "00:00").zfill(5)))
        if right <= left:
            raise ValueError(f"invalid suspension for {code} on {day}")
        intervals[code].append((left, right))
    return intervals


def _bars(
    db: DuckDBPyConnection, codes: list[str], days: list[date], warmup: list[date]
) -> dict[Key, Bar]:
    halts = _suspensions(db, codes, days[0], days[-1])
    by_day = {d: d for d in days}
    symbols = {c: c for c in codes}
    prices = db.execute(
        """WITH grid AS (
             SELECT * FROM (SELECT unnest(?) AS trade_date)
             CROSS JOIN (SELECT unnest(?) AS security_id)
           ), tape AS (
             SELECT security_id, trade_date, open_cny::DOUBLE AS op, close_cny::DOUBLE AS cl,
                    up_limit_cny::DOUBLE AS up, down_limit_cny::DOUBLE AS dn, trade_status,
                    avg(coalesce(turnover_cny,0)) OVER (
                        PARTITION BY security_id ORDER BY trade_date
                        ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING
                    ) AS adv,
                    count(*) OVER (PARTITION BY security_id,trade_date) AS variants
             FROM grid LEFT JOIN dev.price_unique USING (security_id,trade_date)
           )
           SELECT * FROM tape WHERE variants > 1 OR (trade_date >= ? AND cl IS NOT NULL)""",
        [warmup + days, codes, days[0]],
    )
    bars = {}
    while batch := prices.fetchmany(20000):
        for code, day, op, cl, up, dn, status, adv, count in batch:
            if count > 1:
                raise ValueError(f"duplicate price for {code} on {day}")
            moment = (day, time(9, 30))
            halted = any(a <= moment < b for a, b in halts.get(code, ()))
            bars[by_day[day], symbols[code]] = Bar(
                op or 0.0, cl, up or 0.0, dn or 0.0, status, adv or 0.0, halted
            )
    return bars


def _actions(
    db: DuckDBPyConnection, codes: list[str], days: list[date]
) -> tuple[dict[date, list[Event]], set[Key]]:
    start, end = days[0], days[-1]
    sessions = set(days)
    events: dict[date, list[Event]] = defaultdict(list)
    rights: set[Key] = set()
    seen: dict[Key, tuple[float, float]] = {}
    rows = db.execute(
        """SELECT security_id,record_date,ex_date,payment_date,bonus_share_listing_date,
                  coalesce((payload->>'Btperdiv')::DOUBLE,0),
                  coalesce((payload->>'Perspt')::DOUBLE,0) + coalesce((payload->>'Pertran')::DOUBLE,0)
           FROM dev.fiscal_dividends
           WHERE stage='implementation' AND security_id IN (SELECT unnest(?))
             AND ((ex_date > ? AND ex_date <= ?)
                  OR (ex_date IS NULL AND record_date >= ? AND record_date < ?))
           ORDER BY security_id,ex_date,record_date,6,7""",
        [codes, start, end, start, end],
    ).fetchall()
    for code, record, ex, pay, listing, dividend, stock in rows:
        if ex is None:
            warnings.warn(f"MISSING_EX_DATE {code} record={record}", stacklevel=2)
            continue
        if (
            ex not in sessions
            or record is None
            or record >= ex
            or (record >= start and record not in sessions)
            or not all(math.isfinite(v) and v >= 0 for v in (dividend, stock))
            or not (dividend or stock)
        ):
            raise ValueError(f"invalid entitlement for {code} on {ex}")
        if (ex, code) in seen:
            warnings.warn(f"DUPLICATE_ENTITLEMENT {code} ex={ex} record={record}", stacklevel=2)
        for amount, release in ((dividend, pay), (stock, listing)):
            if amount and (release is None or release < ex):
                warnings.warn(f"INVALID_RELEASE_DATE {code} ex={ex} record={record}", stacklevel=2)
            elif amount and release <= end and release not in sessions:
                raise ValueError(f"release outside calendar for {code} on {ex}")
        seen.setdefault((ex, code), (dividend, stock))
        events[ex].append((code, record, pay, listing, dividend, stock))

    actions = db.execute(
        """SELECT DISTINCT security_id,ex_date,source_state,(payload->>'Amount')::DOUBLE
           FROM dev.capital_actions WHERE logical_table='TRD_Cptl'
             AND security_id IN (SELECT unnest(?)) AND ex_date > ? AND ex_date <= ?
           ORDER BY security_id,ex_date,source_state,4""",
        [codes, start, end],
    ).fetchall()
    checked = set()
    for code, ex, kind, amount in actions:
        if (code, ex, kind) in checked or ex not in sessions:
            raise ValueError(f"conflicting capital action for {code} on {ex}")
        checked.add((code, ex, kind))
        key = (ex, code)
        if kind == "RO":
            rights.add(key)
        elif kind in ("CA", "SD"):
            if key not in seen:
                raise ValueError(f"missing {kind} implementation for {code} on {ex}")
            if amount is None or not math.isclose(
                amount, seen[key][int(kind == "SD")], abs_tol=1e-7
            ):
                warnings.warn(f"ACTION_RATIO_MISMATCH {kind} {code} ex={ex}", stacklevel=2)
        else:
            warnings.warn(f"UNSUPPORTED_ACTION {kind} {code} ex={ex}", stacklevel=2)
    return dict(events), rights


def load_market(db: DuckDBPyConnection, codes: list[str], start: date, end: date) -> Market:
    """Return unadjusted marks, dated entitlements and CSI 800 total-return index levels.

    The first session is a formation close. Entitlements start on the subsequent open.
    Missing quotes stay absent. Prior turnover uses zero on a session without a quote.
    """
    if (
        type(start) is not date
        or type(end) is not date
        or start >= end
        or not codes
        or len(codes) != len(set(codes))
        or any(not re.fullmatch(r"(?:00|60)[0-9]{4}", code) for code in codes)
    ):
        raise ValueError("expected unique main-board codes and increasing session dates")
    ids = db.execute(
        """SELECT DISTINCT security_id,csmar_id FROM dev.top800
           WHERE security_id IN (SELECT unnest(?))""",
        [codes],
    ).fetchall()
    if set(ids) != {(code, code) for code in codes}:
        raise ValueError("missing or ambiguous market identity")
    days, warmup, benchmark = _calendar(db, start, end)
    events, rights = _actions(db, codes, days)
    return days, _bars(db, codes, days, warmup), events, rights, benchmark
