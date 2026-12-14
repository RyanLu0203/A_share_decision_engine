"""Close-of-session main-board sentiment for the offline V4 experiment."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from regime_market import _verify_sessions

from ashare_decision_engine.backtest.flow_context import Sentiment

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


def load_sentiment(
    db: DuckDBPyConnection, days: list[date]
) -> tuple[dict[date, Sentiment], dict[str, Any]]:
    """Split V2 turnover by direction and measure closes at observed daily limits.

    A missing or inconsistent limit pair removes a trade only from limit statistics.
    A name must close at its own upper limit on successive open sessions to extend
    a streak. The opening observation has no inferred history before the study.
    """
    _verify_sessions(db, days)
    rows = db.execute(
        """
        WITH trades AS (
            SELECT trade_date, security_id, market_code, close_cny, previous_close_cny,
                   high_cny, up_limit_cny, down_limit_cny,
                   try_cast(turnover_cny AS DECIMAL(25,5)) AS amount,
                   ((market_code='1' AND regexp_full_match(security_id, '60[0-9]{4}'))
                    OR (market_code='4' AND regexp_full_match(security_id, '00[0-9]{4}')))
                     AND variants=1 AND volume_shares>0
                     AND close_cny>0 AND isfinite(close_cny)
                     AND previous_close_cny>0 AND isfinite(previous_close_cny) AS valid,
                   isfinite(up_limit_cny) AND isfinite(down_limit_cny)
                     AND down_limit_cny>0
                     AND down_limit_cny<previous_close_cny AND previous_close_cny<up_limit_cny
                     AND down_limit_cny<=low_cny AND low_cny<=close_cny
                     AND close_cny<=high_cny AND high_cny<=up_limit_cny AS eligible
            FROM dev.price_unique
            WHERE trade_date BETWEEN ? AND ?
              AND (market_code IN ('1','4') OR left(security_id, 2) IN ('00','60'))
        )
        SELECT trade_date, count(*), count(DISTINCT security_id), count(DISTINCT market_code),
               countif(valid AND amount>0), sum(amount),
               sum(amount) FILTER (close_cny>previous_close_cny),
               sum(amount) FILTER (close_cny<previous_close_cny),
               countif(eligible), countif(eligible AND market_code='1'),
               countif(eligible AND close_cny=down_limit_cny),
               countif(eligible AND high_cny=up_limit_cny),
               list(security_id) FILTER (eligible AND close_cny=up_limit_cny)
        FROM trades GROUP BY trade_date ORDER BY trade_date
        """,
        [days[0], days[-1]],
    ).fetchall()
    if [row[0] for row in rows] != days:
        raise ValueError("missing or off-calendar main-board observations")

    tape: dict[date, Sentiment] = {}
    streaks: dict[str, int] = {}
    missing_limits: dict[str, str] = {}
    for (
        day,
        n,
        unique,
        markets,
        valid,
        total,
        up,
        down,
        eligible,
        sh,
        lower,
        touched,
        sealed,
    ) in rows:
        if n != unique or markets != 2 or valid != n:
            raise ValueError(f"invalid, duplicate or incomplete main-board observations on {day}")
        if not eligible:
            raise ValueError(f"no usable daily price limits on {day}")
        if not sh or sh == eligible:
            missing_limits[day.isoformat()] = "1/60" if not sh else "4/00"
        # Replacing this mapping also resets suspensions and missing observations.
        streaks = {code: streaks.get(code, 0) + 1 for code in sealed or ()}
        broken = touched - len(streaks)
        tape[day] = Sentiment(
            count=n,
            amount=float(total),
            up_share=float(up or 0) / float(total),
            down_share=float(down or 0) / float(total),
            eligible=eligible,
            limit_up=len(streaks),
            limit_down=lower,
            touched=touched,
            broken=broken,
            break_rate=broken / touched if touched else None,
            max_streak=max(streaks.values(), default=0),
        )

    observations = sum(s.count for s in tape.values())
    eligible_count = sum(s.eligible for s in tape.values())
    worst = min(tape, key=lambda d: tape[d].eligible / tape[d].count)
    return tape, {
        "version": "main-board-sentiment.v1",
        "sources": ["dev.calendar", "dev.price_unique"],
        "first": days[0].isoformat(),
        "last": days[-1].isoformat(),
        "sessions": len(tape),
        "observations": observations,
        "scope": "V2 traded 1/60 and 4/00 names including risk warnings and flat closes.",
        "amount_shares": "Turnover by close vs previous close / total turnover. No signed order flow.",
        "limits": "Observed daily limits bracketing previous close and containing low, close and high.",
        "eligible_observations": eligible_count,
        "excluded_from_limits": observations - eligible_count,
        "minimum_limit_coverage": tape[worst].eligible / tape[worst].count,
        "minimum_limit_coverage_date": worst.isoformat(),
        "sessions_missing_market_limits": missing_limits,
        "break_rate": "High at upper limit and close below it / all upper touches. Null if no touches.",
        "sessions_without_touches": sum(s.touched == 0 for s in tape.values()),
        "max_streak": "Consecutive upper-limit closes from study start. Missing session resets a name.",
    }
