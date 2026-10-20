from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.csmar_trading_sources import DAILY_FIELDS, EVENT_FIELDS
from ashare_decision_engine.data.market_data import SuspensionState
from ashare_decision_engine.data.normalizers.csmar_market import (
    CSMAR_DAILY_OBSERVED_V1,
    normalize_csmar_daily_bars,
    normalize_csmar_suspensions,
)
from ashare_decision_engine.data.providers.csmar_trading import PROFILE, observed_result
from ashare_decision_engine.storage import csmar_market as storage
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.csmar_suspension_samples import store_evidence
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import DAILY_BAR_SPEC
from ashare_decision_engine.storage.market_normalization import (
    MarketNormalizationIntegrityError,
    derive_primary_market_normalization,
)
from ashare_decision_engine.storage.partitioned_manifest import BatchScope, PartitionKey
from ashare_decision_engine.storage.state_connection import PostgresStateConnection
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database
from test_csmar_coverage import encode, month_rows
from test_csmar_suspension_samples import END, START, setup_private, source
from test_csmar_trading_sources import daily_rows, events, probe, store_probe
from test_postgres_state import pg as pg


def payload():
    daily = probe("TRDNEW_Dalyr", DAILY_FIELDS, daily_rows())
    history_end = datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)
    notices = probe("TSR_Stkstat", EVENT_FIELDS, events(), date(1997, 3, 3), history_end)
    return {"profile": PROFILE, "daily_probe": daily, "event_probe": notices,
            "legacy_snapshot": source(), "calendar_hex": encode(month_rows()).hex(),
            "closure_observed_at": datetime.now(UTC).isoformat(), "source_audit_sha256": "a"*64}


def result(value=None, dataset=DatasetName.DAILY_BAR):
    return observed_result(payload() if value is None else value, dataset=dataset,
                           symbol="000001.SZ", start=START, end=END)


def test_quotes_exclude_fills_and_are_not_available_at_historical_decision():
    source_result = result()
    bars = normalize_csmar_daily_bars(source_result).records
    assert len(bars) == 1 and bars[0].trade_date == date(2025, 1, 3)
    assert bars[0].pit.provider == "csmar"
    assert bars[0].pit.available_at == source_result.observed_at
    assert not bars[0].pit.is_available_by(datetime(2025, 1, 4, tzinfo=UTC))
    assert len(source_result.request.options["daily_probe"]["response"]["previewDatas"]) == 2


def test_dated_event_expansion_retains_full_day_and_resumption():
    source_result = result(dataset=DatasetName.SUSPENSION)
    records = normalize_csmar_suspensions(source_result).records
    assert [(str(row.trade_date), row.state) for row in records] == [
        ("2025-01-02", SuspensionState.FULL_DAY_SUSPENSION),
        ("2025-01-03", SuspensionState.RESUMPTION)]
    assert all(row.pit.available_at == source_result.observed_at for row in records)


def test_intraday_normalization_does_not_explain_a_missing_daily_bar():
    value = payload()
    value["daily_probe"]["response"]["previewDatas"][0].update(Filling="0", Dnshrtrd=100, Dnvaltrd=1100)
    value["legacy_snapshot"]["response"]["previewDatas"][0].update(Filling="0", StateCode="0", Volume=100, Amount=1100)
    notice = value["event_probe"]["response"]["previewDatas"][0]
    notice.update(Resmdate="2025-01-02", Resmtime="10:30", Timeperd=1)
    records = normalize_csmar_suspensions(result(value, DatasetName.SUSPENSION)).records
    assert len(records) == 1 and records[0].state is SuspensionState.INTRADAY_SUSPENSION
    assert not records[0].explains_missing_daily_bar
    assert records[0].intraday_window.end_time.hour == 10


@pytest.mark.parametrize("change", ["amount", "count", "calendar", "future", "duration", "columns"])
def test_changed_source_closure_is_rejected(change):
    value = payload()
    if change == "amount":
        value["daily_probe"]["response"]["previewDatas"][1]["Dnvaltrd"] = 1100.01
    elif change == "count":
        value["daily_probe"]["count"] = 1
    elif change == "calendar":
        value["calendar_hex"] = b"{}".hex()
    elif change == "future":
        value["closure_observed_at"] = (datetime.now(UTC)+timedelta(days=1)).isoformat()
    elif change == "duration":
        value["event_probe"]["response"]["previewDatas"][0]["Timeperd"] = 2
    else:
        value["daily_probe"]["request"]["columns"].pop()
    with pytest.raises(ValueError):
        result(value)


def test_projection_forgery_cannot_pass_normalizer():
    original = result()
    forged = original.model_copy(update={"rows": ({**original.rows[0], "Clsprc": "10.5"},)})
    with pytest.raises(ValueError, match="projection differs"):
        normalize_csmar_daily_bars(forged)


def test_bronze_replay_accepts_explicit_csmar_profile_without_weakening_tushare(tmp_path):
    layout = LakeLayout(root=tmp_path/"data", artifacts_root=tmp_path/"artifacts", state_db=tmp_path/"data/state/locator")
    original = result()
    bronze = publish_bronze_result(layout=layout, result=original)
    loaded = load_bronze_result(layout.root, bronze.reference)
    scope = BatchScope(start_date=START, end_date=END, symbols=("000001.SZ",), full_expected_universe=False,
                       expected_universe_snapshot=None, affected_partitions=(PartitionKey(year=2025, month=1),))
    kwargs = dict(spec=DAILY_BAR_SPEC, primary_run_id=original.request_id,
                  source_runs=(bronze.source_lineage,), bronze_results=(loaded,), scope=scope, expected_universe=None)
    replayed = derive_primary_market_normalization(normalizer_version=CSMAR_DAILY_OBSERVED_V1, **kwargs)
    assert replayed.table.num_rows == replayed.observed_rows == 1
    assert replayed.table.column("provider").to_pylist() == ["csmar"]
    with pytest.raises(MarketNormalizationIntegrityError, match="provider"):
        derive_primary_market_normalization(normalizer_version="tushare.daily.unadjusted.primary-all-in-scope.v1", **kwargs)


def test_postgresql_capture_is_idempotent_and_preserves_bytes(db):
    value = payload()
    digest = storage._capture(db, value)
    assert storage._capture(db, value) == digest
    assert db.execute("SELECT count(*) FROM csmar.trading_source_capture WHERE capture_sha256=%s", (digest,)).fetchone()[0] == 1
    db.execute("UPDATE csmar.trading_source_capture SET source_bytes=%s WHERE capture_sha256=%s", (b"{}", digest))
    with pytest.raises(ValueError, match="replay mismatch"):
        storage._capture(db, value)


def test_real_postgres_to_p2_publication_is_replayable_and_still_blocks_p3(db, pg, tmp_path, monkeypatch):
    from ashare_decision_engine.data.providers.csmar import CsmarClient

    repo = Path(__file__).resolve().parents[1]
    (tmp_path/"configs").mkdir()
    (tmp_path/"configs/default.yaml").write_bytes((repo/"configs/default.yaml").read_bytes())
    evidence, _ = setup_private(db, tmp_path, monkeypatch)
    session = store_evidence(tmp_path, evidence)
    daily = store_probe(tmp_path, probe("TRDNEW_Dalyr", DAILY_FIELDS, daily_rows()))
    history_end = datetime.now(ZoneInfo("Asia/Shanghai")).date()-timedelta(days=1)
    event = store_probe(tmp_path, probe("TSR_Stkstat", EVENT_FIELDS, events(), date(1997, 3, 3), history_end))
    monkeypatch.setattr(CsmarClient, "_call", lambda *a, **k: pytest.fail("offline publication used network"))
    monkeypatch.setattr(storage, "connect_state_database", lambda _: PostgresStateConnection(pg.root, schema=pg.schema))
    first = storage.publish_observed_trading(db, tmp_path, session, daily, event)
    second = storage.publish_observed_trading(db, tmp_path, session, daily, event)
    assert first == second and first["status"] == "BOUNDED_P2_PUBLISHED"
    assert first["datasets"]["daily_bar"]["accepted_rows"] == 1
    assert first["datasets"]["suspension"]["accepted_rows"] == 2
    assert not first["p3_complete"] and not first["policy_use_authorized"]
    assert pg.execute("SELECT count(*) AS n FROM dataset_versions").fetchone()["n"] == 2
    db.execute("UPDATE csmar.trading_source_capture SET source_bytes=%s WHERE capture_sha256=%s", (b"{}", first["capture_sha256"]))
    with pytest.raises(ValueError, match="PostgreSQL capture"):
        storage.publish_observed_trading(db, tmp_path, session, daily, event)
