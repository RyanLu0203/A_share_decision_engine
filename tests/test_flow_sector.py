"""Synthetic point-in-time rosters and turnover, independent of the archive."""

from datetime import date
from pathlib import Path
from runpy import run_path

import duckdb
import pytest

from ashare_decision_engine.backtest.flow_context import Sector

DAYS = [
    date(2014, 4, 2),
    date(2014, 4, 30),
    *(date(2014, 5, i) for i in range(5, 10)),
    date(2014, 5, 30),
    date(2014, 6, 3),
]


@pytest.fixture
def load(monkeypatch):
    folder = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(folder))
    return run_path(str(folder / "flow_sector.py"))["load_sectors"]


@pytest.fixture
def sample():
    with duckdb.connect() as db:
        db.execute("CREATE SCHEMA dev")
        db.execute(
            """CREATE TABLE dev.calendar AS
               SELECT d AS trade_date, venue AS market_code, true AS is_open
               FROM unnest(?) t(d) CROSS JOIN (VALUES ('1'), ('4')) v(venue)""",
            [DAYS],
        )
        db.execute("""
            CREATE TABLE dev.top800 AS
            SELECT review, review AS quote_date,
                   CASE WHEN i<=22 THEN '60' ELSE '30' END || lpad(i::varchar,4,'0') AS security_id,
                   security_id AS csmar_id,
                   CASE WHEN i<=5 AND review='2014-04-30' THEN 'A01'
                        WHEN i BETWEEN 6 AND 10 THEN 'B02'
                        WHEN i<=15 THEN 'C03'
                        WHEN i<=20 THEN 'D04' ELSE 'E05' END AS industry,
                   CASE WHEN i=22 THEN 'effective date only' ELSE 'CSRC public roster' END AS industry_source,
                   CASE WHEN i=21 AND review='2014-05-30'
                        THEN '{"industry_publication":"2014-06-12"}'
                        ELSE '{"industry_publication":"2014-04-10"}' END::JSON AS payload
            FROM (VALUES (DATE '2014-04-30'),(DATE '2014-05-30')) t(review)
            CROSS JOIN range(1,801) nums(i);

            CREATE TABLE dev.price_unique AS
            SELECT trade_date, '1' AS market_code, security_id,
                   CASE WHEN i=1 OR i BETWEEN 6 AND 10 OR i=16 THEN 11
                        WHEN i=5 OR i BETWEEN 11 AND 15 THEN 10 ELSE 9 END AS close_cny,
                   10 AS previous_close_cny,
                   CASE WHEN i=1 THEN 120 WHEN i BETWEEN 6 AND 10 OR i=21 THEN 40
                        WHEN i=16 THEN 80 WHEN i>21 THEN 9999 ELSE 20 END AS turnover_cny,
                   10 AS volume_shares, 1 AS variants
            FROM dev.calendar CROSS JOIN (
                SELECT security_id, right(security_id,4)::int AS i
                FROM dev.top800 WHERE review='2014-04-30'
            ) u WHERE market_code='1' AND i<=23;
        """)
        yield db


def test_sector_diffusion_and_turnover_concentration_have_distinct_denominators(sample, load):
    tape, diag = load(sample, DAYS)
    assert list(tape) == DAYS[2:]
    # A01 has one rising name outweighing three falling ones. C03 is flat and
    # D04 ties. Single-name E05 counts only for concentration and member count.
    for day in DAYS[2:6]:
        assert tape[day] == Sector(0.5, 4, 21, None, None)
    assert tape[DAYS[6]] == Sector(0.5, 4, 21, 560 / 700, "A01")
    assert diag["eligible_name_months"] == 41
    assert diag["excluded_main_board_name_months"] == 3


def test_next_review_does_not_reclassify_previous_trades_or_leak_publications(sample, load):
    prefix, _ = load(sample, DAYS[:-1])
    tape, _ = load(sample, DAYS)
    assert prefix == {day: tape[day] for day in DAYS[2:-1]}
    assert tape[DAYS[-2]] == Sector(0.5, 4, 21, 560 / 700, "A01")
    # A01 is reclassified into C03, E05 has only future evidence. Earlier
    # traded amounts stay in their original industry within the rolling window.
    assert tape[DAYS[-1]] == Sector(2 / 3, 3, 20, 2600 / 3460, "B02")


def test_absent_member_not_carried_forward(sample, load):
    sample.execute(
        "DELETE FROM dev.price_unique WHERE trade_date=? AND security_id='600001'", [DAYS[3]]
    )
    tape, _ = load(sample, DAYS)
    assert tape[DAYS[3]] == Sector(1 / 3, 3, 20, None, None)
    assert tape[DAYS[4]].members == 21
    assert tape[DAYS[6]].top3_share == (2800 - 120) / (3500 - 120)
    assert tape[DAYS[6]].leader == "B02"


@pytest.mark.parametrize(
    "bad",
    [
        "DELETE FROM dev.top800 WHERE review='2014-05-30'",
        "UPDATE dev.top800 SET security_id='600002' WHERE security_id='600001'",
        "DELETE FROM dev.price_unique WHERE trade_date='2014-05-09'",
        "INSERT INTO dev.price_unique SELECT * FROM dev.price_unique",
        "UPDATE dev.price_unique SET previous_close_cny=NULL WHERE security_id='600001'",
        "UPDATE dev.price_unique SET turnover_cny=0 WHERE security_id='600001'",
        "UPDATE dev.price_unique SET market_code='4' WHERE security_id='600001'",
        "UPDATE dev.price_unique SET variants=2 WHERE security_id='600001'",
    ],
)
def test_invalid_snapshot_or_tape_fails_closed(sample, load, bad):
    sample.execute(bad)
    with pytest.raises(ValueError, match="sector"):
        load(sample, DAYS)


def test_missing_calendar_or_held_out_days_fail(sample, load):
    for days in (DAYS[:2], DAYS[1:], [*DAYS, date(2024, 4, 1)]):
        with pytest.raises(ValueError):
            load(sample, days)
