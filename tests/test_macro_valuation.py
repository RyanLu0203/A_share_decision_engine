"""Synthetic issuer-month evidence only, independent of the paid archive."""

from datetime import date
from decimal import Context, localcontext
from pathlib import Path
from runpy import run_path

import duckdb
import pytest

from ashare_decision_engine.backtest.macro_context import Valuation
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes

CLOSE = date(2018, 4, 27)


@pytest.fixture
def adapter(monkeypatch):
    folder = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(folder))
    return run_path(str(folder / "macro_valuation.py"))


@pytest.fixture
def sample(tmp_path, adapter):
    peer = tmp_path / "peer.csv"
    sector = tmp_path / "industry.csv"
    peer.write_text(
        "review,code,tape,industry,fiscal_year,price,ordinary_shares,book,bp,ordinary_profit,ep,bp_grade,profit_evidence_grade,profit_publication,profit_first\n"
        "2018-04-27,000001,000001,C13,2017,10,10,50,0.5,-10,-0.1,proxy,supported,2018-04-11,2018-04-12\n"
        "2018-04-27,600001,600001,D42,2017,20,20,100,0.25,40,0.1,approved,reference,2018-04-11,2018-04-12\n"
        "2018-04-27,000003,000003,J66,2017,10,10,50,0.5,10,0.1,proxy,reference,2018-04-11,2018-04-12\n"
        "2018-04-27,600004,600004,D42,2017,10,10,50,0.5,10,0.1,proxy,reference,2018-04-11,2018-04-12\n"
        "2018-04-27,300005,300005,D42,2017,10,10,50,0.5,10,0.1,proxy,reference,2018-04-11,2018-04-12\n"
    )
    sector.write_text(
        "review,code,industry,industry_usable\n"
        "2018-04-27,000001,C13,true\n2018-04-27,600001,D42,true\n"
        "2018-04-27,000003,J66,true\n2018-04-27,600004,D42,false\n2018-04-27,300005,D42,true\n"
    )
    with duckdb.connect() as db:
        db.execute(
            """
            CREATE SCHEMA dev;
            CREATE TABLE dev.top800 AS SELECT review::date AS review,code AS security_id,
                tape AS csmar_id,industry,review::date AS quote_date,
                '{"industry_publication":"2018-04-05"}'::JSON AS payload
                FROM read_csv_auto(?, all_varchar=true)""",
            [str(peer)],
        )
        db.execute("""
            CREATE TABLE dev.statement_versions AS
            SELECT csmar_id, DATE '2017-12-31' fiscal_period, DATE '2018-04-12' first_usable_close,
                   field, 10 value_cny, DATE '2018-04-11' publication_date,
                   NULL::TIME verified_release_time,NULL::DATE review_only, 'issuer_report' evidence_type
            FROM dev.top800 CROSS JOIN (VALUES ('A003100000'),('B002000101')) fields(field)
        """)
        yield db, peer, lambda: adapter["_aggregate"](db, peer, sector)


def test_same_universe_for_both_ratios_including_losses(sample):
    _, _, load = sample
    with localcontext(Context(prec=1)):
        series, diag = load()
    assert series == {CLOSE: Valuation(0.06, 0.3, 2)}
    assert diag[str(CLOSE)] == dict(
        universe=2,
        included=2,
        losses=1,
        proxy_book=1,
        reference_profit=1,
        missing_version=0,
        missing_or_stale=0,
    )


@pytest.mark.parametrize(
    "change",
    [
        "first_usable_close='2018-05-02'",
        "value_cny=NULL",
        "publication_date='2018-04-12', verified_release_time='15:00'",
        "review_only='2018-04-11'",
        "evidence_type='correction_before'",
        "fiscal_period='2016-12-31'",
    ],
)
def test_missing_annual_evidence_removes_single_name_from_both_ratios(sample, change):
    db, _, load = sample
    db.execute(
        "UPDATE dev.statement_versions SET "
        + change
        + " WHERE csmar_id='600001' AND field='A003100000'"
    )
    series, diag = load()
    assert series == {CLOSE: Valuation(-0.10, 0.50, 1)}
    assert diag[str(CLOSE)]["missing_version"] == 1


def test_later_revision_cannot_change_earlier_month_or_revive_conflict(sample):
    db, _, load = sample
    initial = load()
    db.execute("""INSERT INTO dev.statement_versions SELECT * REPLACE (
        NULL AS value_cny, DATE '2018-05-02' AS first_usable_close)
        FROM dev.statement_versions WHERE csmar_id='000001' AND field='B002000101'""")
    assert load() == initial
    db.execute(
        "UPDATE dev.statement_versions SET first_usable_close='2018-04-27' WHERE value_cny IS NULL"
    )
    assert load()[0][CLOSE] == Valuation(0.1, 0.25, 1)


@pytest.mark.parametrize(
    "before, after",
    [
        ("0.5,-10", "0.8,-10"),
        ("0.5,-10", "NaN,-10"),
        ("2018-04-12", "2018-05-02"),
    ],
)
def test_reject_inconsistent_panel_values_and_future_clocks(sample, before, after):
    _, peer, load = sample
    peer.write_text(peer.read_text().replace(before, after))
    with pytest.raises(ValueError, match="cross-section"):
        load()


def test_duplicate_and_empty_sets_stop_publication(sample):
    db, _, load = sample
    db.execute("INSERT INTO dev.top800 SELECT * FROM dev.top800 WHERE security_id='000001'")
    with pytest.raises(ValueError, match="duplicate"):
        load()
    db.execute(
        "DELETE FROM dev.top800 WHERE security_id='000001'; DELETE FROM dev.statement_versions"
    )
    with pytest.raises(ValueError, match="empty"):
        load()


def test_sibling_archive_digest_must_match_joint_manifest(adapter, tmp_path):
    payload = canonical_json_bytes(
        dict(
            policy="main-board-value-quality.v1",
            development_only=True,
            as_of="2024-03-29T15:00:00+08:00",
            sha256={adapter["PEER"]: "0" * 64},
        )
    )
    folder = tmp_path / sha256_bytes(payload)
    folder.mkdir()
    (folder / "manifest.json").write_bytes(payload)
    for name in ("PEER", "SECTOR"):
        p = tmp_path / adapter[name]
        p.parent.mkdir(parents=True)
        p.write_bytes(b"not archived")
    with pytest.raises(ValueError, match="digest mismatch"):
        adapter["load_valuation"](folder, tmp_path / adapter["DATABASE"])
