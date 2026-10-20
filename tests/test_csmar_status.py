from __future__ import annotations

import copy
import hashlib
import json
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data import csmar_status as domain
from ashare_decision_engine.data.csmar import observations
from ashare_decision_engine.data.providers.csmar import CsmarClient
from ashare_decision_engine.data.providers.csmar_status import (
    FIELDS,
    LABELS,
    capture,
    replay,
    request,
)
from ashare_decision_engine.storage import csmar_coverage
from ashare_decision_engine.storage import csmar_status as storage
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.csmar import import_api_rows
from ashare_decision_engine.storage.csmar_contract import _folder, _write, load_batch
from test_csmar import db as db
from test_csmar import native
from test_csmar import postgres_database as postgres_database
from test_csmar_coverage import encode, memo, month_rows, proof

START, END = date(2025, 1, 1), date(2025, 1, 3)


def row(day=2, **changes):
    bar = native()
    return {"TradingDate": f"2025-01-{day:02}", "Symbol": "000001", "Filling": "0",
            "StateCode": "0", "Volume": bar["Dnshrtrd"], "Amount": bar["Dnvaltrd"], **changes}


def snapshot():
    return {"request": request("000001.SZ", START, END),
        "metadata": [{"field": field, "fieldName": label, "fieldType": None}
                     for field, label in zip(FIELDS, LABELS, strict=True)],
        "count": 3, "response": {"previewDatas": [row(1, Filling="2", StateCode="2", Volume=0, Amount=0), row(), row(3)]}}


def evidence(**changes):
    now = datetime.now(UTC)
    return domain.StatusEvidence(**{**dict(batch_id="a"*64, coverage_evidence_sha256="b"*64,
        snapshot_sha256=hashlib.sha256(canonical_json_bytes(snapshot())).hexdigest(),
        capture_started_at=now, capture_completed_at=now), **changes})


def audit(source=None, bars=None):
    rows, types = replay(source or snapshot(), "000001.SZ", START, END)
    mapped = observations(bars or [native(), native(Trddt="2025-01-03")], observed_date=date(2025, 1, 4))
    return domain.evaluate_status(evidence(), rows, types, mapped,
        {START: False, date(2025, 1, 2): True, END: True}, START, END)


def test_observed_normal_and_holiday_states_do_not_promote_semantics_or_pit():
    result = audit()
    assert result["scoped_checks_passed"] and result["row_count"] == 3
    assert result["normal_dates"] == ["2025-01-02", "2025-01-03"]
    assert result["closed_dates"] == ["2025-01-01"]
    statuses = {check["check"]: check["status"] for check in result["checks"]}
    assert statuses["LIVE_DICTIONARY_TYPES"] == "UNATTESTED"
    assert statuses["REAL_SUSPENSION_AND_RESUMPTION_SAMPLE"] == "NOT_CHECKED"
    assert result["status"] == "BLOCKED" and not result["policy_use_authorized"] and not result["actionable"]


@pytest.mark.parametrize("mutation", ["count_bool", "count_zero", "count_oversize", "count_mismatch", "scope", "symbol", "date", "duplicate", "extra_price", "state_bool", "unknown", "filling", "negative", "nonfinite", "fractional_shares", "precision", "null", "metadata_missing", "metadata_duplicate", "label_drift"])
def test_invalid_source_never_reaches_observed_checks(mutation):
    source = snapshot()
    target = source["response"]["previewDatas"][1]
    if mutation.startswith("count_"):
        source["count"] = {"count_bool":True, "count_zero":0, "count_oversize":32, "count_mismatch":2}[mutation]
    elif mutation == "scope":
        source["request"]["condition"] = "Symbol='300001'"
    elif mutation == "symbol":
        target["Symbol"] = 1
    elif mutation == "date":
        target["TradingDate"] = "2025-01-04"
    elif mutation == "duplicate":
        source["response"]["previewDatas"][2] = copy.deepcopy(target)
    elif mutation == "extra_price":
        target["ClosePrice"] = 10
    elif mutation in {"state_bool", "unknown"}:
        target["StateCode"] = True if mutation == "state_bool" else "3"
    elif mutation == "filling":
        target["Filling"] = 0
    elif mutation in {"negative", "nonfinite", "fractional_shares", "null"}:
        target["Volume"] = {"negative":-1, "nonfinite":"NaN", "fractional_shares":"1.1", "null":None}[mutation]
    elif mutation == "precision":
        target["Amount"] = "100.0001"
    elif mutation == "metadata_missing":
        source["metadata"].pop()
    elif mutation == "metadata_duplicate":
        source["metadata"].append(source["metadata"][0])
    else:
        source["metadata"][0]["fieldName"] = "changed"
    with pytest.raises(ValueError):
        replay(source, "000001.SZ", START, END)


@pytest.mark.parametrize("mutation,field", [("missing", "missing_state_dates"), ("calendar", "calendar_conflict_dates"), ("filled_normal", "measure_conflict_dates"), ("suspended_volume", "measure_conflict_dates"), ("amount", "bar_conflict_dates")])
def test_consistency_errors_remain_visible(mutation, field):
    source = snapshot()
    target = source["response"]["previewDatas"][1]
    if mutation == "missing":
        source["response"]["previewDatas"].pop(0)
        source["count"] -= 1
    elif mutation == "calendar":
        source["response"]["previewDatas"][0]["StateCode"] = "0"
    elif mutation == "filled_normal":
        target["Filling"] = "1"
    elif mutation == "suspended_volume":
        target.update(StateCode="1", Filling="1")
    else:
        target["Amount"] = "123"
    result = audit(source)
    assert not result["scoped_checks_passed"] and result[field]


def test_suspension_candidate_never_fabricates_a_resumption_event_or_full_day_proof():
    source = snapshot()
    source["response"]["previewDatas"][1].update(StateCode="1", Filling="1", Volume=0, Amount=0)
    result = audit(source, [native(Trddt="2025-01-03")])
    assert result["scoped_checks_passed"] and result["declared_suspended_dates"] == ["2025-01-02"]
    assert "resumption_events" not in result
    assert next(c for c in result["checks"] if c["check"] == "FULL_DAY_VS_INTRADAY_AND_NEGATIVE_STATE_SEMANTICS")["status"] == "NOT_CHECKED"


def test_capture_fixed_three_requests_without_adjusted_prices():
    source = snapshot()
    calls = []
    def handle(req):
        calls.append(req)
        if req.url.path.endswith("listFields"):
            assert req.url.params["table"] == "TRD_BwardQuotation"
            data = source["metadata"]
        else:
            assert json.loads(req.content) == source["request"]
            data = source["count"] if req.url.path.endswith("getDataCount") else source["response"]
        return httpx.Response(200, json={"code":0, "data":data})
    client = CsmarClient("synthetic", transport=httpx.MockTransport(handle))
    assert capture(client, "000001.SZ", START, END) == source and len(calls) == 3
    with pytest.raises(ValueError):
        capture(client, "600000.SH", START, END)
    assert len(calls) == 3


@pytest.mark.parametrize("changes", [{"manual_sha256":"f"*64}, {"capture_completed_at":datetime.now(UTC)+timedelta(days=1)}, {"capture_started_at":datetime.now(UTC)+timedelta(days=1)}, {"batch_id":"../bad"}])
def test_evidence_rejects_forged_manual_and_clocks(changes):
    with pytest.raises(ValueError):
        evidence(**changes)


def test_private_offline_replay_binds_sql_calendar_manual_and_preserves_intake(db, tmp_path, monkeypatch):
    imported = import_api_rows(db, [native(), native(Trddt="2025-01-03")],
        {"symbol":"000001.SZ", "start":START.isoformat(), "end":END.isoformat()})
    batch, _ = load_batch(db, imported["batch_id"])
    before = db.execute("SELECT * FROM csmar.import_batch").fetchall()
    raws = [encode(month_rows()), encode(memo())]
    cov = proof(raws, batch_id=batch["batch_id"], source_sha256=batch["source_sha256"])
    cov_sha = csmar_coverage.store_evidence(tmp_path, cov, raws)
    manual = b"%PDF- synthetic not vendor evidence"
    manual_sha = hashlib.sha256(manual).hexdigest()
    monkeypatch.setattr(domain, "MANUAL_SHA256", manual_sha)
    monkeypatch.setattr(storage, "MANUAL_SHA256", manual_sha)
    _write(_folder(tmp_path), f"manual-{manual_sha}.pdf", manual)
    ev = evidence(batch_id=batch["batch_id"], coverage_evidence_sha256=cov_sha, manual_sha256=manual_sha)
    sha = storage.store_evidence(tmp_path, ev, snapshot())
    monkeypatch.setattr(CsmarClient, "_call", lambda *a, **k: pytest.fail("offline network call"))
    result = storage.audit_batch(db, tmp_path, batch["batch_id"], sha)
    assert result["scoped_checks_passed"] and result["status"] == "BLOCKED"
    assert db.execute("SELECT * FROM csmar.import_batch").fetchall() == before
    assert db.execute("SELECT count(*) FROM csmar.daily_observation").fetchone()[0] == 2
    folder = _folder(tmp_path)
    assert (folder/f"status-audit-{result['audit_sha256']}.json").stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError, match="bind"):
        storage.audit_batch(db, tmp_path, "f"*64, sha)
    path = folder/f"status-source-{ev.snapshot_sha256}.json"
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        storage.audit_batch(db, tmp_path, batch["batch_id"], sha)
    path.chmod(0o600)
    path.write_bytes(b"{}")
    with pytest.raises(ValueError, match="digest"):
        storage.audit_batch(db, tmp_path, batch["batch_id"], sha)


@pytest.mark.parametrize("fail", [False, True])
def test_offline_cli_readonly_blocked_and_sanitized(monkeypatch, tmp_path, fail):
    from ashare_decision_engine.interfaces import csmar_cli
    from ashare_decision_engine.storage import postgres
    statements = []
    class Connection:
        def execute(self, sql):
            statements.append(sql)
    connection = Connection()
    monkeypatch.setattr(csmar_cli, "_root", lambda _: tmp_path)
    monkeypatch.setattr(postgres, "connect", lambda _: nullcontext(connection))
    def check(*args):
        assert statements == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"]
        if fail:
            raise ValueError("secret test error")
        return {"status":"BLOCKED", "policy_use_authorized":False}
    monkeypatch.setattr(storage, "audit_batch", check)
    result = CliRunner().invoke(app, ["csmar", "status-check", "a"*64, "b"*64])
    assert result.exit_code == (1 if fail else 2) and "secret test error" not in result.output
    assert CliRunner().invoke(app, ["csmar", "probe-status", "a"*64, "b"*64]).exit_code != 0
