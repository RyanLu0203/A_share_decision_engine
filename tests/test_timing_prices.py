"""Causal signal-price tests using only a miniature, synthetic reference tape."""

from datetime import date
from pathlib import Path
from runpy import run_path

import duckdb
import pytest

from ashare_decision_engine.backtest.joint_account import Bar

load_indicators = run_path(str(Path(__file__).resolve().parents[1] / "scripts/timing_prices.py"))[
    "load_indicators"
]
CODE = "600001"
WARM = date(2014, 4, 29)
START = date(2014, 4, 30)
GAP = date(2014, 5, 5)
EX = date(2014, 5, 6)
END = date(2014, 5, 7)
DAYS = [START, GAP, EX, END]


def _bar(value, halt=False):
    return Bar(value, value, 20, 2, "1", 1e6, halt)


@pytest.fixture
def sample():
    with duckdb.connect() as db:
        db.execute("""
          CREATE SCHEMA dev;
          CREATE TABLE dev.calendar(trade_date DATE, market_code VARCHAR,is_open BOOLEAN);
          INSERT INTO dev.calendar VALUES ('2014-04-01','1',true), ('2014-04-29','1',true),
            ('2014-04-30','1',true),('2014-05-01','1',false), ('2014-05-05','1',true),
            ('2014-05-06','1',true),('2014-05-07','1',true);
          CREATE TABLE dev.price_unique(security_id VARCHAR,trade_date DATE,
                                         close_cny DOUBLE,previous_close_cny DOUBLE);
          INSERT INTO dev.price_unique VALUES ('600001','2014-04-01',1,1),
            ('600001','2014-04-29',10,10),('600001','2014-04-30',11,10),
            ('600001','2014-05-06',5,5), ('600001','2014-05-07',5.5,5),
            ('600001','2024-04-01',10,0);
        """)
        yield db, {(START, CODE): _bar(11), (EX, CODE): _bar(5, True), (END, CODE): _bar(5.5)}


def test_combined_cash_dividend_bonus_and_missing_days(sample):
    db, bars = sample
    levels, stats = load_indicators(db, [CODE], DAYS, bars)
    # Last close 11, distribute 1 CNY and one bonus share per share. A flat ex-day
    # price of 5 vs its own reference leaves the indicator level unchanged.
    assert set(levels) == {(WARM, CODE), *bars}
    assert levels[WARM, CODE] == 1
    assert levels[START, CODE] == levels[EX, CODE] == 1.1
    assert levels[END, CODE] == pytest.approx(1.21)
    assert stats == dict(
        warmup_sessions=1,
        warmup_quotes=1,
        market_quotes=3,
        missing_market_quotes=1,
        resumptions_after_gap=1,
        changed_reference=1,
        open_halt_with_close=1,
    )


def test_future_changes_cannot_restate_earlier_signals(sample):
    db, bars = sample
    levels, _ = load_indicators(db, [CODE], DAYS, bars)
    db.execute(
        "UPDATE dev.price_unique SET close_cny=900, previous_close_cny=1 WHERE trade_date=?", [END]
    )
    earlier, _ = load_indicators(db, [CODE], DAYS[:-1], bars)
    assert earlier == {key: v for key, v in levels.items() if key[0] < END}
    bars[END, CODE] = _bar(900)
    changed, _ = load_indicators(db, [CODE], DAYS, bars)
    assert all(changed[key] == v for key, v in earlier.items())


def test_symbols_use_separate_bases_and_missing_prices_are_not_imputed(sample):
    db, bars = sample
    db.execute(
        "INSERT INTO dev.price_unique VALUES ('000123','2014-05-06',130,NULL), ('000123','2014-05-07',NULL,130)"
    )
    bars[EX, "000123"] = _bar(130)
    levels, stats = load_indicators(db, ["000123", CODE], DAYS, bars)
    assert levels[EX, "000123"] == 1.0 and levels[EX, CODE] == 1.1
    assert stats["missing_market_quotes"] == 4


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        (
            "UPDATE dev.price_unique SET previous_close_cny=NULL WHERE trade_date='2014-05-06'",
            "reference",
        ),
        (
            "UPDATE dev.price_unique SET previous_close_cny=0 WHERE trade_date='2014-05-06'",
            "reference",
        ),
        (
            "UPDATE dev.price_unique SET close_cny=-1 WHERE trade_date='2014-05-06'",
            "invalid indicator close",
        ),
        ("UPDATE dev.price_unique SET close_cny=4 WHERE trade_date='2014-05-06'", "disagree"),
        ("DELETE FROM dev.price_unique WHERE trade_date='2014-05-06'", "missing"),
        ("INSERT INTO dev.price_unique SELECT * FROM dev.price_unique", "duplicate"),
        ("INSERT INTO dev.price_unique VALUES ('600001','2014-05-01',10,10)", "off-calendar"),
        ("INSERT INTO dev.calendar VALUES ('2014-05-05','1',false)", "ambiguous"),
    ],
)
def test_invalid_reference_or_price_tape_rejected(sample, query, reason):
    db, bars = sample
    db.execute(query)
    with pytest.raises(ValueError, match=reason):
        load_indicators(db, [CODE], DAYS, bars)


@pytest.mark.parametrize("days", [[], [GAP, START], [START, EX], [START, date(2024, 4, 1)]])
def test_invalid_clock_rejected(sample, days):
    db, bars = sample
    with pytest.raises(ValueError):
        load_indicators(db, [CODE], days, bars)
