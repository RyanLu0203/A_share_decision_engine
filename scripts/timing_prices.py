"""Causal reference-price index for technical signals in the development replay.

The market tape's same-session ex-rights reference already incorporates mechanical
price adjustments. This normalized index has no units and never values inventory.
Cash and share entitlements are accounted for separately by the trading ledger.
"""

from __future__ import annotations

import math
import re
from datetime import date
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

    from ashare_decision_engine.backtest.joint_account import Bar

type Key = tuple[date, str]
_FIRST = date(2014, 4, 2)
_LAST = date(2024, 3, 29)


def load_indicators(
    db: DuckDBPyConnection, codes: list[str], days: list[date], bars: dict[Key, Bar]
) -> tuple[dict[Key, float], dict[str, int]]:
    """Compound each close against its own dated reference, using no future factor.

    Include the available April 2014 warm-up before the first review. A missing
    session produces no observation. The next quote links to the last valid level
    using the reference published with that new quote. The opening halt bit alone
    does not invalidate a subsequent close.
    """
    if (
        not codes
        or len(codes) != len(set(codes))
        or any(not re.fullmatch(r"(?:00|60)[0-9]{4}", c) for c in codes)
        or not days
        or days != sorted(set(days))
        or not _FIRST <= days[0] <= days[-1] <= _LAST
    ):
        raise ValueError("expected main-board codes and ordered development sessions")
    calendar = db.execute(
        """SELECT trade_date, bool_and(is_open), bool_or(is_open)
           FROM dev.calendar WHERE market_code='1' AND trade_date BETWEEN ? AND ?
           GROUP BY trade_date ORDER BY trade_date""",
        [_FIRST, days[-1]],
    ).fetchall()
    if any(a is None or a != b for _, a, b in calendar):
        raise ValueError("ambiguous indicator calendar")
    sessions = [d for d, opened, _ in calendar if opened]
    if [d for d in sessions if d >= days[0]] != days:
        raise ValueError("indicator dates do not match market sessions")
    number = {d: i for i, d in enumerate(sessions)}
    out: dict[Key, float] = {}
    diagnostics = {
        "warmup_sessions": len(sessions) - len(days),
        "warmup_quotes": 0,
        "market_quotes": 0,
        "missing_market_quotes": len(codes) * len(days),
        "resumptions_after_gap": 0,
        "changed_reference": 0,
        "open_halt_with_close": 0,
    }
    # Never use lag(close) as the denominator: splits would generate false exits.
    cursor = db.execute(
        """SELECT security_id, trade_date, close_cny::DOUBLE, previous_close_cny::DOUBLE
           FROM dev.price_unique
           WHERE security_id IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
           ORDER BY security_id, trade_date""",
        [codes, _FIRST, days[-1]],
    )
    last: dict[str, tuple[date, float, float]] = {}
    previous_key = None
    while batch := cursor.fetchmany(20000):
        for code, day, close, reference in batch:
            key = (day, code)
            if day not in number or key == previous_key:
                raise ValueError(f"off-calendar or duplicate indicator quote {key}")
            previous_key = key
            if close is None:
                continue
            if not math.isfinite(close) or close <= 0:
                raise ValueError(f"invalid indicator close {key}")
            if day >= days[0]:
                bar = bars.get(key)
                if bar is None or bar.cl != close:
                    raise ValueError(f"indicator and execution close disagree {key}")
                diagnostics["market_quotes"] += 1
                diagnostics["missing_market_quotes"] -= 1
                diagnostics["open_halt_with_close"] += int(bar.halted)
            else:
                diagnostics["warmup_quotes"] += 1
            level = 1.0
            if code in last:
                if reference is None or not math.isfinite(reference) or reference <= 0:
                    raise ValueError(f"invalid ex-rights reference {key}")
                prior, raw, level = last[code]
                diagnostics["changed_reference"] += int(reference != raw)
                diagnostics["resumptions_after_gap"] += int(number[day] - number[prior] > 1)
                level *= close / reference
                if not math.isfinite(level) or level <= 0:
                    raise ValueError(f"invalid indicator level {key}")
            last[code] = day, close, level
            out[key] = level
    requested = set(codes)
    if any(d in number and d >= days[0] and c in requested and (d, c) not in out for d, c in bars):
        raise ValueError("execution close missing from indicator tape")
    return out, diagnostics
