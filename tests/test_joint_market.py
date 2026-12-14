"""Exclusively synthetic DuckDB market inputs for the monthly portfolio comparison."""

from datetime import date
from pathlib import Path
from runpy import run_path

import duckdb
import pytest

START = date(2014, 4, 30)
FIRST = date(2014, 5, 5)
END = date(2014, 5, 6)
CODE = "600003"
load_market = run_path(str(Path(__file__).resolve().parents[1] / "scripts/joint_market.py"))[
    "load_market"
]


@pytest.fixture
def db():
    with duckdb.connect() as con:
        con.execute("""
            CREATE SCHEMA dev;
            CREATE TABLE dev.top800(security_id VARCHAR, csmar_id VARCHAR);
            INSERT INTO dev.top800 VALUES ('600003','600003');
            CREATE TABLE dev.calendar(trade_date DATE, is_open BOOLEAN, market_code VARCHAR);
            INSERT INTO dev.calendar VALUES ('2014-04-01',true,'1'),('2014-04-28',true,'1'),
              ('2014-04-29',true,'1'),('2014-04-30',true,'1'),('2014-05-01',false,'1'),
              ('2014-05-05',true,'1'),('2014-05-05',true,'1'),('2014-05-06',true,'1');
            CREATE TABLE dev.benchmarks(benchmark VARCHAR, trade_date DATE, close_level DOUBLE);
            INSERT INTO dev.benchmarks VALUES ('H00906','2014-04-30',100),
              ('H00906','2014-05-05',NULL),('H00906','2014-05-05',105),
              ('H00906','2014-05-05',105),('H00906','2014-05-06',102);
            CREATE TABLE dev.price_unique(security_id VARCHAR, trade_date DATE, open_cny DOUBLE,
              close_cny DOUBLE, up_limit_cny DOUBLE, down_limit_cny DOUBLE, trade_status VARCHAR,
              turnover_cny DOUBLE);
            INSERT INTO dev.price_unique VALUES ('600003','2014-04-01',10,10,11,9,'1',1e8),
              ('600003','2014-04-28',10,10,11,9,'1',90),
              ('600003','2014-04-30',10,10,11,9,'1',60),
              ('600003','2014-05-05',10,10,11,9,'1',1e6),
              ('600003','2014-05-06',10,11,11,9,'1',200);
            CREATE TABLE dev.tradability(logical_table VARCHAR, source_state VARCHAR,
              security_id VARCHAR, effective_date DATE, payload JSON);
            INSERT INTO dev.tradability VALUES ('TSR_Stkstat','1','600003','2014-05-05',
              '{"Susptime":"9:30","Resmdate":"2014-05-06","Resmtime":"9:30"}');
            CREATE TABLE dev.fiscal_dividends(security_id VARCHAR, stage VARCHAR, record_date DATE,
              ex_date DATE, payment_date DATE, bonus_share_listing_date DATE, payload JSON);
            INSERT INTO dev.fiscal_dividends VALUES ('600003','implementation','2014-04-30',
              '2014-05-05','2014-05-06','2014-05-06',
              '{"Btperdiv":0.3,"Perspt":0.2,"Pertran":0.3}');
            CREATE TABLE dev.capital_actions(security_id VARCHAR, logical_table VARCHAR,
              ex_date DATE, source_state VARCHAR, payload JSON);
            INSERT INTO dev.capital_actions VALUES ('600003','TRD_Cptl','2014-05-05','CA','{"Amount":0.3}'),
              ('600003','TRD_Cptl','2014-05-05','SD','{"Amount":0.5}'),
              ('600003','TRD_Cptl','2014-05-06','RO','{"Amount":0.2}');
        """)
        yield con


def test_open_halt_and_adv_omit_current_turnover(db):
    days, bars, events, rights, benchmark = load_market(db, [CODE], START, END)
    assert days == [START, FIRST, END]
    assert benchmark == {START: 100, FIRST: 105, END: 102}
    assert set(bars) == {(d, CODE) for d in days}
    assert bars[START, CODE].adv == 45
    assert bars[FIRST, CODE].adv == 50
    assert bars[FIRST, CODE].halted and not bars[END, CODE].halted
    assert events == {FIRST: [(CODE, START, END, END, 0.3, 0.5)]}
    assert rights == {(END, CODE)}


def test_missing_quote_and_missing_open_do_not_form_prices(db):
    db.execute("UPDATE dev.price_unique SET open_cny=NULL WHERE trade_date=?", [FIRST])
    db.execute("DELETE FROM dev.price_unique WHERE trade_date=?", [END])
    _, bars, *_ = load_market(db, [CODE], START, END)
    assert (END, CODE) not in bars
    assert bars[FIRST, CODE].op == 0


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("UPDATE dev.top800 SET csmar_id=NULL", "identity"),
        ("INSERT INTO dev.calendar VALUES ('2014-04-30',false,'1')", "calendar"),
        ("DELETE FROM dev.calendar WHERE trade_date='2014-04-30'", "boundaries"),
        ("DELETE FROM dev.benchmarks WHERE trade_date='2014-05-06'", "H00906"),
        ("INSERT INTO dev.benchmarks VALUES ('H00906','2014-05-06',98)", "H00906"),
        ("INSERT INTO dev.price_unique SELECT * FROM dev.price_unique LIMIT 2", "duplicate price"),
        ("DELETE FROM dev.fiscal_dividends", "missing CA"),
        ("UPDATE dev.fiscal_dividends SET record_date=ex_date", "entitlement"),
        (
            "UPDATE dev.fiscal_dividends SET payment_date='2014-05-01',ex_date='2014-05-01'",
            "entitlement",
        ),
    ],
)
def test_unknown_or_conflicting_records_fail_closed(db, sql, reason):
    db.execute(sql)
    with pytest.raises(ValueError, match=reason):
        load_market(db, [CODE], START, END)


def test_duplicate_entitlements_are_retained_and_disclosed(db):
    db.execute("INSERT INTO dev.fiscal_dividends SELECT * FROM dev.fiscal_dividends")
    with pytest.warns(UserWarning, match="DUPLICATE_ENTITLEMENT"):
        _, _, events, _, _ = load_market(db, [CODE], START, END)
    assert len(events[FIRST]) == 2


def test_unresolved_release_and_ratio_discrepancy_are_disclosed(db):
    db.execute("UPDATE dev.fiscal_dividends SET payment_date=NULL")
    db.execute(
        """UPDATE dev.capital_actions SET payload='{"Amount":0.4}' WHERE source_state='CA'"""
    )
    with pytest.warns(UserWarning) as caught:
        _, _, events, _, _ = load_market(db, [CODE], START, END)
    assert {str(w.message).split()[0] for w in caught} == {
        "INVALID_RELEASE_DATE",
        "ACTION_RATIO_MISMATCH",
    }
    assert events[FIRST][0][2] is None
    assert events[FIRST][0][4] == 0.3
