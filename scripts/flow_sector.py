"""Point-in-time sector participation for the offline V4 experiment."""

from __future__ import annotations

from collections import Counter, deque
from datetime import date
from itertools import groupby, pairwise
from typing import TYPE_CHECKING, Any

from regime_market import _verify_sessions

from ashare_decision_engine.backtest.flow_context import Sector

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

_MIN_NAMES = 5
_WINDOW = 5

# The industry history table has effective dates but lacks release clocks.
# Use the archived review snapshot with dated industry evidence instead.
_ROSTER = """
SELECT review, security_id, industry,
       regexp_full_match(security_id, '(00|60)[0-9]{4}') AS main,
       quote_date=review AND csmar_id=security_id
         AND regexp_full_match(industry, '[A-IK-Z][0-9]{2}')
         AND try_cast(payload->>'industry_publication' AS DATE)<review
         AND industry_source IN ('CSRC public roster', 'CAPCO dated industry correction',
                                 'Issuer disclosure corroborates CSMAR division') AS supported
FROM dev.top800 WHERE review BETWEEN ? AND ?
"""

_DAILY = f"""
WITH roster AS ({_ROSTER}), trades AS (
    SELECT trade_date, industry, p.security_id,
           try_cast(turnover_cny AS DECIMAL(25,5)) AS amount,
           close_cny>previous_close_cny AS rising, close_cny<previous_close_cny AS falling,
           ((market_code='1' AND starts_with(p.security_id,'60'))
             OR (market_code='4' AND starts_with(p.security_id,'00')))
             AND variants=1 AND volume_shares>0
             AND close_cny>0 AND isfinite(close_cny)
             AND previous_close_cny>0 AND isfinite(previous_close_cny) AS valid
    FROM dev.price_unique p JOIN roster r
      ON p.security_id=r.security_id
     AND date_trunc('month',p.trade_date)=date_trunc('month',r.review) + INTERVAL '1 month'
    WHERE trade_date BETWEEN ? AND ? AND main AND supported
)
SELECT trade_date, industry, count(*), count(DISTINCT security_id),
       countif(valid AND amount>0),
       coalesce(sum(amount) FILTER (rising),0)>coalesce(sum(amount) FILTER (falling),0),
       (sum(amount)*100000)::HUGEINT
FROM trades GROUP BY trade_date, industry ORDER BY trade_date, industry
"""


def load_sectors(
    db: DuckDBPyConnection, days: list[date]
) -> tuple[dict[date, Sector], dict[str, Any]]:
    """Use the previous calendar month's complete review only, never stale members.

    Flat closes contribute to turnover and membership but neither side of the
    direction comparison. Missing trades drop out. Sum fixed-point amounts as
    integers in the trailing window to preserve exact ties across session splits.
    """
    _verify_sessions(db, days)
    reviews = [d for d, nxt in pairwise(days) if d.month != nxt.month]
    if not reviews:
        raise ValueError("sector study requires a previous month-end review")
    bounds = [days[0], reviews[-1]]
    coverage = db.execute(
        f"""SELECT review, count(*), count(DISTINCT security_id), countif(main),
                   countif(main AND supported)
            FROM ({_ROSTER}) GROUP BY review ORDER BY review""",
        bounds,
    ).fetchall()
    if [r[0] for r in coverage] != reviews or any(
        n != 800 or unique != n or not eligible for _, n, unique, _, eligible in coverage
    ):
        raise ValueError("missing, duplicate or incomplete sector review")

    rows = db.execute(_DAILY, [*bounds, days[0], days[-1]]).fetchall()
    history: deque[dict[str, int]] = deque(maxlen=_WINDOW)
    tape: dict[date, Sector] = {}
    for day, groups in groupby(rows, key=lambda row: row[0]):
        industries = members = positive = 0
        amounts = {}
        for _, code, n, unique, valid, advancing, amount in groups:
            if n != unique or valid != n:
                raise ValueError(f"invalid or duplicate sector trade on {day}")
            members += n
            amounts[code] = amount
            if n >= _MIN_NAMES:
                industries += 1
                positive += int(advancing)
        if not industries:
            raise ValueError(f"no qualifying industries on {day}")
        history.append(amounts)
        top3_share = leader = None
        if len(history) == _WINDOW:
            totals: Counter[str] = Counter()
            for session in history:
                totals.update(session)
            top = sorted(totals, key=lambda code: (-totals[code], code))[:3]
            leader = top[0]
            top3_share = sum(totals[code] for code in top) / totals.total()
        tape[day] = Sector(
            diffusion=positive / industries,
            industries=industries,
            members=members,
            top3_share=top3_share,
            leader=leader,
        )
    if list(tape) != [day for day in days if day > reviews[0]]:
        raise ValueError("missing or off-calendar sector observations")

    return tape, {
        "version": "previous-review-sector-turnover.v1",
        "sources": ["dev.calendar", "dev.top800", "dev.price_unique"],
        "scope": "Prior calendar month-end top 800, nonfinancial 00/60 names with dated industry corroboration before review. No missing trade imputation.",
        "reviews": len(reviews),
        "first": min(tape).isoformat(),
        "last": max(tape).isoformat(),
        "sessions": len(tape),
        "sessions_without_prior_review": len(days) - len(tape),
        "eligible_name_months": sum(row[4] for row in coverage),
        "excluded_main_board_name_months": sum(row[3] - row[4] for row in coverage),
        "minimum_members": min(s.members for s in tape.values()),
        "maximum_members": max(s.members for s in tape.values()),
        "minimum_industries": min(s.industries for s in tape.values()),
        "maximum_industries": max(s.industries for s in tape.values()),
        "minimum_names_per_industry": _MIN_NAMES,
        "diffusion": "Share of qualifying industries with rising turnover > falling turnover by close vs previous close. Not net inflows.",
        "concentration_sessions": _WINDOW,
        "top3_share": "Trailing turnover of three busiest industries / all matched turnover, including small industries and flat closes. Leader ties by ascending code.",
    }
