"""Offline V4 main-board loader tests on synthetic trade and calendar rows."""

from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from runpy import run_path
from typing import Any, cast

import duckdb
import pytest

from ashare_decision_engine.backtest.flow_context import Sentiment

type Loader = Callable[
    [duckdb.DuckDBPyConnection, list[date]], tuple[dict[date, Sentiment], dict[str, Any]]
]
DAYS = [date(2014, 4, d) for d in (2, 3, 4, 8, 9)]


@pytest.fixture
def load(monkeypatch: pytest.MonkeyPatch) -> Loader:
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    return cast(Loader, run_path(str(scripts / "flow_sentiment.py"))["load_sentiment"])


@pytest.fixture
def sample() -> Iterator[duckdb.DuckDBPyConnection]:
    with duckdb.connect() as db:
        db.execute("""
            CREATE SCHEMA dev;
            CREATE TABLE dev.calendar(trade_date DATE, market_code VARCHAR, is_open BOOLEAN);
            CREATE TABLE dev.price_unique(
                trade_date DATE, market_code VARCHAR, security_id VARCHAR, turnover_cny DECIMAL(25,5),
                previous_close_cny DOUBLE, close_cny DOUBLE, high_cny DOUBLE, low_cny DOUBLE,
                up_limit_cny DOUBLE, down_limit_cny DOUBLE, volume_shares BIGINT, variants INT);
        """)
        db.execute(
            """INSERT INTO dev.calendar
               SELECT d, venue, true FROM unnest(?) t(d) CROSS JOIN (VALUES ('1'),('4')) v(venue)""",
            [DAYS],
        )
        db.execute("""
            INSERT INTO dev.price_unique
                SELECT trade_date, market_code,
                       CASE WHEN market_code='1' THEN '600001' ELSE '000001' END,
                       10, 10, 10, 10, 10, 11, 9, 100, 1 FROM dev.calendar;
            INSERT INTO dev.price_unique VALUES
                ('2014-04-02','1','600002',20,10,10.5,10.5,10.5,10.5,9.5,100,1),
                ('2014-04-02','4','002003',30,10,9,11,9,11,9,100,1),
                ('2014-04-02','4','000004',10,10,11,11,10,NULL,NULL,100,1),
                ('2014-04-02','16','300001',9999,10,11,11,11,11,9,100,1),
                ('2014-04-02','32','688001',9999,10,11,11,11,11,9,100,1);
        """)
        yield db


def test_uses_actual_limits_and_all_main_board_turnover(
    load: Loader, sample: duckdb.DuckDBPyConnection
) -> None:
    tape, diag = load(sample, DAYS)
    # A 5% upper close, a failed touch closing limit down, and an unbounded advance.
    assert tape[DAYS[0]] == Sentiment(5, 80, 30 / 80, 30 / 80, 4, 1, 1, 2, 1, 0.5, 1)
    assert tape[DAYS[1]] == Sentiment(2, 20, 0, 0, 2, 0, 0, 0, 0, None, 0)
    assert diag["observations"] == 13
    assert diag["excluded_from_limits"] == 1
    assert diag["minimum_limit_coverage"] == 4 / 5
    assert diag["sessions_without_touches"] == 4


def test_streak_uses_open_sessions_and_resets_across_a_missing_name(
    load: Loader, sample: duckdb.DuckDBPyConnection
) -> None:
    sample.execute("""
        INSERT INTO dev.price_unique
            SELECT trade_date, '1', '600003', 10, 10, 11, 11, 10, 11, 9, 100, 1
            FROM dev.calendar WHERE market_code='1' AND trade_date != '2014-04-03'
    """)
    prefix, _ = load(sample, DAYS[:3])
    full, _ = load(sample, DAYS)
    assert prefix == {day: full[day] for day in DAYS[:3]}
    assert [day.max_streak for day in full.values()] == [1, 0, 1, 2, 3]
    assert full[DAYS[3]].break_rate == 0


@pytest.mark.parametrize(
    "bad",
    ["up_limit_cny='Infinity'", "down_limit_cny=10", "high_cny=12", "low_cny=NULL"],
)
def test_unusable_limits_only_exclude_limit_evidence(
    load: Loader, sample: duckdb.DuckDBPyConnection, bad: str
) -> None:
    sample.execute(f"UPDATE dev.price_unique SET {bad} WHERE security_id='600002'")
    tape, _ = load(sample, DAYS)
    assert tape[DAYS[0]] == Sentiment(5, 80, 30 / 80, 30 / 80, 3, 0, 1, 1, 1, 1, 0)


def test_reports_a_market_wide_limit_gap_without_changing_amount(
    load: Loader, sample: duckdb.DuckDBPyConnection
) -> None:
    sample.execute("""
        UPDATE dev.price_unique SET up_limit_cny=NULL
        WHERE market_code='1' AND trade_date='2014-04-03'
    """)
    tape, diag = load(sample, DAYS)
    assert tape[DAYS[1]] == Sentiment(2, 20, 0, 0, 1, 0, 0, 0, 0, None, 0)
    assert diag["minimum_limit_coverage"] == 0.5
    assert diag["minimum_limit_coverage_date"] == DAYS[1].isoformat()
    assert diag["sessions_missing_market_limits"] == {DAYS[1].isoformat(): "1/60"}


def test_turnover_sums_keep_fixed_precision_regardless_of_trade_order(
    load: Loader, sample: duckdb.DuckDBPyConnection
) -> None:
    sample.execute("""
        INSERT INTO dev.price_unique
        SELECT '2014-04-02', '1', (601000+i)::VARCHAR,
               0.00001, 10, 10.2, 10.3, 10, 11, 9, 100, 1 FROM range(1000) s(i)
    """)
    tape, _ = load(sample, DAYS[:1])
    assert tape[DAYS[0]].amount == 80.01
    assert tape[DAYS[0]].up_share == 30.01 / 80.01
    sample.execute("""
        CREATE OR REPLACE TABLE dev.price_unique AS
        SELECT * FROM dev.price_unique ORDER BY turnover_cny, security_id
    """)
    assert load(sample, DAYS[:1])[0] == tape


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM dev.price_unique WHERE market_code='1'",
        "DELETE FROM dev.price_unique WHERE trade_date='2014-04-03'",
        "INSERT INTO dev.price_unique SELECT * FROM dev.price_unique",
        "UPDATE dev.price_unique SET variants=2 WHERE security_id='600001'",
        "UPDATE dev.price_unique SET market_code='4' WHERE security_id='600001'",
        "UPDATE dev.price_unique SET turnover_cny=0",
        "UPDATE dev.price_unique SET up_limit_cny=NULL",
        "UPDATE dev.calendar SET is_open=false WHERE market_code='1'",
    ],
)
def test_rejects_corrupt_or_incomplete_tape(
    load: Loader, sample: duckdb.DuckDBPyConnection, statement: str
) -> None:
    sample.execute(statement)
    with pytest.raises(ValueError):
        load(sample, DAYS)


@pytest.mark.parametrize("days", [[], DAYS[1:], DAYS[::2], [*DAYS, date(2024, 4, 1)]])
def test_rejects_incomplete_or_out_of_scope_sessions(
    load: Loader, sample: duckdb.DuckDBPyConnection, days: list[date]
) -> None:
    with pytest.raises(ValueError):
        load(sample, days)
