"""Synthetic main-board tape, isolated from the historical archive."""

from datetime import date, timedelta
from pathlib import Path
from runpy import run_path

import duckdb
import pytest

from ashare_decision_engine.backtest.regime import Participation

load = run_path(str(Path(__file__).resolve().parents[1] / "scripts/regime_market.py"))[
    "load_participation"
]
START = date(2014, 4, 2)
DAYS = [
    START + timedelta(days=i)
    for i in range(36)
    if (START + timedelta(days=i)).weekday() < 5
    and (START + timedelta(days=i)) not in {date(2014, 4, 7), date(2014, 5, 1), date(2014, 5, 2)}
]


@pytest.fixture
def sample():
    with duckdb.connect() as db:
        db.execute("""
            CREATE SCHEMA dev;
            CREATE TABLE dev.calendar(trade_date DATE, market_code VARCHAR, is_open BOOLEAN);
            CREATE TABLE dev.price_unique(
                trade_date DATE, market_code VARCHAR, security_id VARCHAR, close_cny DOUBLE,
                previous_close_cny DOUBLE, turnover_cny DOUBLE, volume_shares BIGINT, variants INT);
        """)
        db.execute(
            """INSERT INTO dev.calendar
               SELECT d, venue, true FROM unnest(?) t(d) CROSS JOIN (VALUES ('1'),('4')) v(venue)""",
            [DAYS],
        )
        db.execute("""
            INSERT INTO dev.price_unique
                SELECT trade_date, market_code,
                       CASE WHEN market_code='1' THEN '600001' ELSE '000002' END,
                       CASE WHEN market_code='1' THEN 11 ELSE 5 END,
                       CASE WHEN market_code='1' THEN 10 ELSE 5 END,
                       100, 100, 1 FROM dev.calendar;
            INSERT INTO dev.calendar VALUES ('2014-04-02','1',true);
            INSERT INTO dev.price_unique VALUES
                ('2014-04-02','16','300001',200,100,9999,100,1),
                ('2014-04-02','32','688001',200,100,9999,100,1),
                ('2014-04-02','4','002088',8,10,20,100,1),
                ('2024-04-01','1','600001',0,0,0,0,0);
        """)
        yield db


def test_breadth_is_dated_and_only_uses_main_board_trades(sample):
    tape, diag = load(sample, DAYS)
    assert list(tape) == DAYS
    # A flat ex-rights close is included in the denominator. A missing name drops out.
    assert tape[START] == Participation(1 / 3, 3, 220, None)
    assert tape[DAYS[1]] == Participation(0.5, 2, 200, None)
    assert diag["observations"] == 2 * len(DAYS) + 1
    assert (diag["minimum_names"], diag["maximum_names"]) == (2, 3)


def test_amount_uses_exactly_20_preceding_sessions_and_no_current_or_future_data(sample):
    tape, _ = load(sample, DAYS[:20])
    assert all(r.relative_amount is None for r in tape.values())
    sample.execute(
        "UPDATE dev.price_unique SET turnover_cny=500,close_cny=2 WHERE trade_date=?",
        [DAYS[20]],
    )
    full, _ = load(sample, DAYS)
    assert tape == {d: full[d] for d in DAYS[:20]}
    assert full[DAYS[20]].rising == 0.0
    assert full[DAYS[20]].relative_amount == pytest.approx(1000 / 201)
    assert full[DAYS[21]].relative_amount == pytest.approx(200 / 240)


@pytest.mark.parametrize(
    "bad",
    [
        "turnover_cny=0",
        "turnover_cny='Infinity'",
        "turnover_cny=NULL",
        "previous_close_cny=NULL",
        "close_cny='NaN'",
        "volume_shares=0",
        "variants=2",
        "security_id='000001'",
        "market_code='16'",
    ],
)
def test_rejects_invalid_market_evidence(sample, bad):
    sample.execute(f"UPDATE dev.price_unique SET {bad} WHERE security_id='600001'")
    with pytest.raises(ValueError, match="observations"):
        load(sample, DAYS)


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM dev.price_unique WHERE market_code='1'",
        "DELETE FROM dev.price_unique WHERE trade_date='2014-04-03'",
        "INSERT INTO dev.price_unique SELECT * FROM dev.price_unique",
        "INSERT INTO dev.price_unique VALUES ('2014-04-07','4','000002',2,3,80,100,1)",
        "DELETE FROM dev.calendar WHERE market_code='4'",
        "INSERT INTO dev.calendar VALUES ('2014-04-02','4',false)",
        "INSERT INTO dev.calendar VALUES ('2014-04-02','1',NULL)",
    ],
)
def test_rejects_conflicting_or_incomplete_market_days(sample, statement):
    sample.execute(statement)
    with pytest.raises(ValueError):
        load(sample, DAYS)


@pytest.mark.parametrize(
    "days",
    [[], DAYS[1:], [START, DAYS[2]], [START, START], [*DAYS, date(2024, 4, 1)]],
)
def test_incomplete_warmup_or_out_of_scope_sessions_fail(sample, days):
    with pytest.raises(ValueError):
        load(sample, days)
