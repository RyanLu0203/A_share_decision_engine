"""Daily main-board participation for the offline regime study."""

from __future__ import annotations

from collections import deque
from datetime import date
from math import fsum, isfinite
from typing import TYPE_CHECKING, Any

from ashare_decision_engine.backtest.regime import Participation

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

_FIRST = date(2014, 4, 2)
_LAST = date(2024, 3, 29)
_WINDOW = 20


def _verify_sessions(db: DuckDBPyConnection, days: list[date]) -> None:
    if not days or days != sorted(set(days)) or days[0] != _FIRST or days[-1] > _LAST:
        raise ValueError("expected ordered development sessions including warm-up")
    calendar = db.execute(
        """SELECT trade_date, bool_or(is_open), count(DISTINCT market_code),
                  count(DISTINCT is_open), count(*) - count(is_open)
           FROM dev.calendar
           WHERE market_code IN ('1','4') AND trade_date BETWEEN ? AND ?
           GROUP BY trade_date ORDER BY trade_date""",
        [days[0], days[-1]],
    ).fetchall()
    # Both archive calendars contain repeated rows. All copies must agree.
    if any(markets != 2 or states != 1 or nulls for _, _, markets, states, nulls in calendar):
        raise ValueError("incomplete or conflicting main-board calendars")
    if [day for day, opened, *_ in calendar if opened] != days:
        raise ValueError("participation sessions do not match market calendar")


def load_participation(
    db: DuckDBPyConnection, days: list[date]
) -> tuple[dict[date, Participation], dict[str, Any]]:
    """Observe traded names each close, independent of C membership and subsequent survival.

    Includes flat closes and risk-warning shares. A security with no trade row does
    not contribute a flat return or a zero amount. The resulting cross-section is
    sensitive to suspensions and gaps in the archive. It is not an index roster.
    """
    _verify_sessions(db, days)
    # Keep the archive's fixed-point precision through the cross-sectional sum.
    rows = db.execute(
        """SELECT trade_date, count(*) AS n, count(DISTINCT security_id),
                  count(DISTINCT market_code), countif(close_cny > previous_close_cny),
                  sum(try_cast(turnover_cny AS DECIMAL(25,5))),
                  countif(
                    ((market_code='1' AND regexp_full_match(security_id, '60[0-9]{4}'))
                     OR (market_code='4' AND regexp_full_match(security_id, '00[0-9]{4}')))
                    AND variants=1 AND volume_shares>0
                    AND close_cny>0 AND isfinite(close_cny)
                    AND previous_close_cny>0 AND isfinite(previous_close_cny)
                    AND try_cast(turnover_cny AS DECIMAL(25,5))>0)
           FROM dev.price_unique
           WHERE trade_date BETWEEN ? AND ?
             AND (market_code IN ('1','4') OR left(security_id, 2) IN ('00','60'))
           GROUP BY trade_date ORDER BY trade_date""",
        [days[0], days[-1]],
    ).fetchall()
    if [row[0] for row in rows] != days:
        raise ValueError("missing or off-calendar main-board observations")

    history: deque[float] = deque(maxlen=_WINDOW)
    tape = {}
    for day, n, unique, markets, advances, total, valid in rows:
        if n != unique or markets != 2 or valid != n:
            raise ValueError(f"invalid, duplicate or incomplete main-board observations on {day}")
        amount = float(total)
        if not isfinite(amount) or amount <= 0:
            raise ValueError(f"invalid main-board turnover on {day}")
        relative = amount / (fsum(history) / _WINDOW) if len(history) == _WINDOW else None
        tape[day] = Participation(advances / n, n, amount, relative)
        history.append(amount)

    counts = [r.count for r in tape.values()]
    return tape, {
        "version": "main-board-participation.v1",
        "sources": ["dev.calendar", "dev.price_unique"],
        "scope": "Daily traded pairs 1/60 and 4/00, including risk warnings. Suspension and archive gaps change coverage.",
        "rising": "count(close_cny > previous_close_cny) / count(traded names)",
        "amount": "sum(turnover_cny)",
        "relative_amount": "amount / mean(previous complete trading sessions' amounts)",
        "prior_sessions": _WINDOW,
        "sessions": len(tape),
        "observations": sum(counts),
        "minimum_names": min(counts),
        "maximum_names": max(counts),
        "first": days[0].isoformat(),
        "last": days[-1].isoformat(),
    }
