"""Synthetic archive tests. No vendor data or network access."""

from datetime import date
from decimal import Decimal
from pathlib import Path
from runpy import run_path

import duckdb
import pytest


@pytest.fixture
def annual():
    path = Path(__file__).resolve().parents[1] / "scripts/joint_annual.py"
    annual_history = run_path(str(path))["annual_history"]
    with duckdb.connect() as db:
        db.execute("""
            CREATE SCHEMA dev;
            CREATE TABLE dev.statement_versions (
                csmar_id VARCHAR, fiscal_period DATE, field VARCHAR, value_cny DECIMAL(32,7),
                publication_date DATE, first_usable_close DATE, verified_release_time TIME,
                review_only DATE, evidence_type VARCHAR DEFAULT 'issuer_report'
            );
            CREATE TABLE dev.statement_sources (
                security_id VARCHAR, report_period DATE, logical_table VARCHAR,
                source_state VARCHAR, publication_date DATE, first_usable_close DATE, payload JSON
            );
        """)
        yield db, lambda: annual_history(db)


def test_complete_snapshots_and_revenue_vintages(annual):
    db, load = annual
    db.execute("""
        INSERT INTO dev.statement_versions VALUES
        ('000002','2020-12-31','A003100000',110,'2021-03-29','2021-03-30',NULL,NULL,DEFAULT),
        ('000002','2020-12-31','B002000000',20,'2021-03-29','2021-03-30',NULL,NULL,DEFAULT),
        ('000002','2020-12-31','B002000101',18,'2021-03-29','2021-03-30',NULL,NULL,DEFAULT),
        ('000002','2020-12-31','B002000101',15,'2021-04-06','2021-04-07',NULL,NULL,'correction_after');
        INSERT INTO dev.statement_sources VALUES
        ('000002','2020-12-31','IAR_Rept','4','2021-03-29','2021-03-30','{}'),
        ('000002','2020-12-31','FS_Comins','1','2021-04-12','2021-04-13',
          '{"Typrep":"A","B001101000":"152.25","DeclareDate":"2021-04-12"}'),
        ('000002','2020-12-31','FS_Comins','0',NULL,NULL,'{"Typrep":"A","B001101000":"140"}'),
        ('000002','2020-12-31','FS_Comins','0',NULL,NULL,'{"Typrep":"A","B001101000":"140.00"}'),
        ('000002','2020-12-31','FS_Comins','0',NULL,NULL,'{"Typrep":"B","B001101000":"9"}'),
        ('000002','2020-12-31','FS_Comins','0',NULL,NULL,'{"Typrep":"A"}');
    """)
    first, amended, final = load()["000002", 2020]
    assert first == (
        date(2021, 3, 30),
        {"net_profit": 20, "profit": 18, "equity": 110, "revenue": 140},
    )
    assert amended == (date(2021, 4, 7), {**first[1], "profit": 15})
    assert final == (date(2021, 4, 13), {**amended[1], "revenue": Decimal("152.25")})


def test_later_conflict_or_explicit_missing_clears_one_field(annual):
    db, load = annual
    db.execute("""
        INSERT INTO dev.statement_versions VALUES
        ('000003','2020-12-31','B002000000',0,'2021-03-29','2021-03-29','14:59',NULL,DEFAULT),
        ('000003','2020-12-31','B002000000',5,'2021-04-12','2021-04-13',NULL,NULL,DEFAULT),
        ('000003','2020-12-31','B002000000',8,'2021-04-12','2021-04-13',NULL,NULL,DEFAULT),
        ('000003','2020-12-31','B002000000',6,'2021-04-13','2021-04-14',NULL,NULL,DEFAULT),
        ('000003','2020-12-31','B002000000',NULL,'2021-04-14','2021-04-15',NULL,NULL,'unlinked_error_restatement');
        INSERT INTO dev.statement_sources VALUES
        ('000003','2020-12-31','IAR_Rept','4','2021-03-29','2021-03-30','{}'),
        ('000003','2020-12-31','FS_Comins','0',NULL,NULL,'{"Typrep":"A","B001101000":"117"}'),
        ('000003','2020-12-31','FS_Comins','1','2021-04-13','2021-04-14',
          '{"Typrep":"A","B001101000":"151","DeclareDate":"2021-04-13"}'),
        ('000003','2020-12-31','FS_Comins','1','2021-04-13','2021-04-14',
          '{"Typrep":"A","B001101000":"152","DeclareDate":"2021-04-13"}');
    """)
    history = load()["000003", 2020]
    assert [x["net_profit"] for _, x in history] == [0, 0, None, 6, None]
    assert [x["revenue"] for _, x in history] == [None, 117, 117, None, None]
    assert all(x["equity"] is x["profit"] is None for _, x in history)


def test_reject_ambiguous_clocks_and_unsupported_periods(annual):
    db, load = annual
    db.execute("""
        INSERT INTO dev.statement_versions VALUES
        ('000003','2020-12-31','A003100000',1,'2021-03-29','2021-03-29','15:00',NULL,DEFAULT),
        ('000003','2020-12-31','A003100000',1,'2021-03-29','2021-03-29',NULL,NULL,DEFAULT),
        ('000003','2020-12-31','A003100000',1,'2021-03-29','2021-03-28',NULL,NULL,DEFAULT),
        ('000003','2020-12-31','A003100000',1,'2021-03-29','2021-03-30',NULL,'2021-03-31',DEFAULT),
        ('000003','2020-12-31','A003100000',1,'2021-03-29','2021-03-30',NULL,NULL,'correction_before'),
        ('000003','2020-09-30','A003100000',1,'2021-03-29','2021-03-30',NULL,NULL,DEFAULT);
        INSERT INTO dev.statement_sources VALUES
        ('000002','2020-12-31','IAR_Rept','4','2021-03-29','2021-03-30','{}'),
        ('000003','2020-12-31','FS_Comins','0',NULL,NULL,'{"Typrep":"A","B001101000":"140"}'),
        ('000002','2020-12-31','FS_Comins','1','2021-04-13','2021-04-13',
          '{"Typrep":"A","B001101000":"151","DeclareDate":"2021-04-13"}'),
        ('000002','2020-12-31','FS_Comins','1','2021-04-13','2021-04-14',
          '{"Typrep":"A","B001101000":"151","DeclareDate":"2021-04-15"}');
    """)
    assert load() == {}
