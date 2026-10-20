"""Synthetic evidence only; source replay grants no security-master authority."""
from __future__ import annotations

from datetime import time
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
    validate_calendar_coverage,
)
from ashare_decision_engine.storage import csmar_risk_status as storage
from ashare_decision_engine.storage.reference import publish_trading_calendar
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database
from test_csmar_risk_status import CUTOFF, END, SESSIONS, START, capture, rows
from test_reference_storage import _context, _layout, _pit


@pytest.fixture
def source(tmp_path):
    layout = _layout(tmp_path)
    calendar = derive_open_session_links(tuple(TradingSessionRecord(
        exchange=Exchange.SZSE, session_date=day, is_open=opened, rule_version="synthetic-calendar.v1",
        open_time=time(9, 30) if opened else None, close_time=time(15) if opened else None, pit=_pit(day),
    ) for day, opened in SESSIONS.items()))
    published = publish_trading_calendar(layout=layout, records=calendar, context=_context(),
        quality_report=validate_calendar_coverage(calendar, start_date=START, end_date=END, exchanges=(Exchange.SZSE,)),
        start_date=START, end_date=END, exchanges=(Exchange.SZSE,))
    payload = {"format": storage.FORMAT, "symbol": "001356.SZ", "start_date": str(START), "end_date": str(END),
        "decision_time": CUTOFF.isoformat(), "calendar_reference": {
            "path": published.manifest_path.relative_to(layout.silver).as_posix(), "sha256": published.manifest_sha256},
        "captures": [capture()]}
    return layout, payload


def test_exact_sql_and_parquet_roundtrip_is_idempotent_and_has_no_master_authority(db, source):
    layout, payload = source
    rows(payload["captures"][0])[1]["Trdsta"] = "2.0"
    rows(payload["captures"][0])[2]["Trdsta"] = 3.0
    result = storage.publish_risk_status_observations(db, layout, payload)
    assert result == storage.publish_risk_status_observations(db, layout, payload)
    assert result == storage.replay_risk_status_observations(db, layout, result["source_sha256"])
    assert result["native_rows"] == 3 and result["observed_session_rows"] == 2
    assert result["excluded_filled_dates"] == [str(START)] and result["missing_session_dates"] == []
    assert result["complete_session_observations"] is True
    assert all(result[k] is False for k in ["security_master_published", "continuous_risk_history_attested",
        "source_acceptance_complete", "expected_universe_published", "p9_decision_produced", "execution_authorized"])
    table = pq.ParquetFile(Path(result["report_path"]).with_name("observations.parquet")).read()
    assert table.column("risk_warning_status").to_pylist() == ["ST", "STAR_ST"]
    assert all(value < CUTOFF for value in table.column("available_at").to_pylist())
    assert "effective_from" not in table.column_names and not layout.state_db.exists()
    assert db.execute("SELECT count(*) FROM csmar.risk_status_source_evidence").fetchone()[0] == 1


@pytest.mark.parametrize("empty", [False, True])
def test_filled_or_zero_responses_keep_explicit_gaps_instead_of_normal_records(db, source, empty):
    layout, payload = source
    native = payload["captures"][0]
    if empty:
        rows(native).clear()
        native["calls"][0]["data"] = 0
    else:
        rows(native)[1]["Filling"] = "1"
    result = storage.publish_risk_status_observations(db, layout, payload)
    assert not result["complete_session_observations"]
    assert len(result["missing_session_dates"]) == (2 if empty else 1)
    assert result["observed_session_rows"] == (0 if empty else 1)
    assert not result["security_master_published"]


@pytest.mark.parametrize("change", ["parquet", "manifest", "report", "sql", "missing_sql", "calendar"])
def test_replay_rejects_modified_or_missing_source_and_files(db, source, change):
    layout, payload = source
    result = storage.publish_risk_status_observations(db, layout, payload)
    folder = Path(result["report_path"]).parent
    if change in ["parquet", "manifest", "report"]:
        name = {"parquet": "observations.parquet", "manifest": "manifest.json", "report": "report.md"}[change]
        (folder / name).write_bytes(b"modified")
    elif change == "sql":
        db.execute("UPDATE csmar.risk_status_source_evidence SET source_bytes=%s", (b"{}",))
    elif change == "missing_sql":
        db.execute("DELETE FROM csmar.risk_status_source_evidence")
    else:
        (layout.silver / payload["calendar_reference"]["path"]).write_bytes(b"modified")
    with pytest.raises(ValueError):
        storage.replay_risk_status_observations(db, layout, result["source_sha256"])


@pytest.mark.parametrize("change", ["format", "extra", "future", "naive", "calendar_hash", "path", "scope", "unknown_status", "failed_call", "duplicate", "empty_captures", "capture_budget", "byte_budget"])
def test_invalid_closures_fail_before_sql_storage(db, source, change):
    layout, payload = source
    if change == "format":
        payload["format"] = "unreviewed"
    elif change == "extra":
        payload["security_master_published"] = True
    elif change == "future":
        payload["decision_time"] = "2099-01-01T00:00:00+00:00"
    elif change == "naive":
        payload["decision_time"] = "2026-10-19T00:00:00"
    elif change == "calendar_hash":
        payload["calendar_reference"]["sha256"] = "f" * 64
    elif change == "path":
        payload["calendar_reference"]["path"] = "../outside.json"
    elif change == "scope":
        payload["symbol"] = "001356.SH"
    elif change == "unknown_status":
        rows(payload["captures"][0])[1]["Trdsta"] = 16
    elif change == "failed_call":
        payload["captures"][0]["calls"][1]["status"] = "SANITIZED_PROVIDER_REJECTION"
    elif change == "duplicate":
        payload["captures"].append(payload["captures"][0])
    elif change == "empty_captures":
        payload["captures"] = []
    elif change == "capture_budget":
        payload["captures"] *= 513
    else:
        payload["symbol"] = "x" * 4_194_304
    with pytest.raises(ValueError):
        storage.publish_risk_status_observations(db, layout, payload)
    assert db.execute("SELECT to_regclass('csmar.risk_status_source_evidence')").fetchone()[0] is None


def test_filesystem_interruption_keeps_sql_evidence_and_retries_without_new_source(db, source, monkeypatch):
    layout, payload = source
    original = storage.publish_immutable_bytes

    def interrupted(**kwargs):
        raise OSError("synthetic interrupted filesystem publication")

    monkeypatch.setattr(storage, "publish_immutable_bytes", interrupted)
    with pytest.raises(OSError):
        storage.publish_risk_status_observations(db, layout, payload)
    assert db.execute("SELECT count(*) FROM csmar.risk_status_source_evidence").fetchone()[0] == 1
    assert not list(layout.reports.rglob("manifest.json"))
    monkeypatch.setattr(storage, "publish_immutable_bytes", original)
    result = storage.publish_risk_status_observations(db, layout, payload)
    assert result == storage.replay_risk_status_observations(db, layout, result["source_sha256"])
    assert db.execute("SELECT count(*) FROM csmar.risk_status_source_evidence").fetchone()[0] == 1
