from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from click import unstyle
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data import csmar_contract as contract
from ashare_decision_engine.data.csmar import observations
from ashare_decision_engine.data.providers.csmar import FIELDS, CsmarClient, CsmarError
from ashare_decision_engine.storage import csmar_contract as storage
from ashare_decision_engine.storage.csmar import import_api_rows
from test_csmar import cli_error_colors as cli_error_colors
from test_csmar import db as db
from test_csmar import native
from test_csmar import postgres_database as postgres_database


def schema():
    return {field: "varchar" if field in {"Stkcd", "Trddt"} else "decimal" for field in FIELDS}


def evidence(**changes):
    now = datetime.now(UTC)
    values = dict(batch_id="a"*64, source_sha256="b"*64, capture_started_at=now, observed_at=now,
                  schema_fields=schema(), request_metadata={"symbol": "000001.SZ",
                  "start": "2025-01-01", "end": "2025-01-03"}, source_count=1)
    return contract.ContractEvidence(**{**values, **changes})


@pytest.mark.parametrize("count", [True, -1, 32, "1", 1.0])
def test_source_counts_reject_coercion_and_invalid_cardinality(count):
    client = CsmarClient("synthetic", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"code": 0, "data": count})))
    with pytest.raises(CsmarError):
        client.daily_count("000001.SZ", date(2025, 1, 1), date(2025, 1, 3))
    with pytest.raises(ValueError):
        evidence(source_count=count)


def test_count_and_field_requests_are_fixed_and_bounded():
    calls = []

    def handle(request):
        calls.append(request)
        if request.url.path.endswith("listFields"):
            assert request.url.params["table"] == "TRD_Dalyr"
            return httpx.Response(200, json={"code": 0, "data": [{"field": "Stkcd", "fieldType": "varchar"}]})
        body = json.loads(request.content)
        assert body["table"] == "TRD_Dalyr" and body["condition"] == "Stkcd='000001'"
        return httpx.Response(200, json={"code": 0, "data": 0})

    client = CsmarClient("synthetic", transport=httpx.MockTransport(handle))
    assert client.daily_fields()[0]["field"] == "Stkcd"
    assert client.daily_count("000001.SZ", date(2025, 1, 1), date(2025, 1, 3)) == 0
    with pytest.raises(CsmarError):
        client.daily_count("000001.SZ", date(2025, 1, 1), date(2025, 2, 3))
    assert len(calls) == 2


@pytest.mark.parametrize("changes,failed_check", [
    ({"Dnvaltrd": "99999"}, "TURNOVER_PRICE_CONSISTENCY"),
    ({"Dnshrtrd": "0"}, "TURNOVER_PRICE_CONSISTENCY"),
    ({"Opnprc": "10.0001"}, "DOCUMENTED_NUMERIC_PRECISION"),
])
def test_formal_core_detects_values_research_intake_allows(changes, failed_check):
    rows = observations([native(**changes)], observed_date=date(2025, 1, 3))
    before = [dict(row) for row in rows]
    result = contract.evaluate_contract(evidence(), rows, evidence_sha256="c"*64)
    assert next(c for c in result["checks"] if c["check"] == failed_check)["status"] == "FAIL"
    assert rows == before and result["status"] == "BLOCKED"
    assert not result["policy_use_authorized"] and not result["core_checks_passed"]


def test_source_count_is_not_calendar_completeness_or_endpoint_evidence():
    rows = observations([native()], observed_date=date(2025, 1, 3))
    result = contract.evaluate_contract(evidence(expanded_end=date(2025, 1, 4), expanded_count=1), rows,
                                        evidence_sha256="c"*64)
    assert result["core_checks_passed"] and not result["requested_end_returned"]
    statuses = {c["check"]: c["status"] for c in result["checks"]}
    assert statuses["PROVIDER_QUERY_COUNT"] == "PASS"
    assert statuses["QUERY_ENDPOINT_SEMANTICS"] == statuses["INDEPENDENT_CALENDAR_AND_SUSPENSION_COVERAGE"] == "NOT_CHECKED"
    assert result["status"] == "BLOCKED" and result["actionable"] is False
    changed = contract.evaluate_contract(evidence(source_count=2), rows, evidence_sha256="c"*64)
    assert not changed["core_checks_passed"]


def test_schema_drift_and_duplicate_fields_never_pass():
    rows = observations([native()], observed_date=date(2025, 1, 3))
    result = contract.evaluate_contract(evidence(schema_fields={"Stkcd": "integer"}), rows,
                                        evidence_sha256="c"*64)
    assert not result["core_checks_passed"]
    with pytest.raises(ValueError):
        storage.project_field_types([{"field": "Stkcd", "fieldType": "varchar"}]*2)


@pytest.fixture
def synthetic_manual(monkeypatch):
    raw = b"%PDF- synthetic test evidence, not a vendor document"
    digest = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(contract, "MANUAL_SHA256", digest)
    monkeypatch.setattr(storage, "MANUAL_SHA256", digest)
    return raw, digest


def test_offline_audit_binds_sql_and_private_evidence_without_mutating_batch(db, tmp_path, synthetic_manual, monkeypatch):
    raw, digest = synthetic_manual
    metadata = {"symbol": "000001.SZ", "start": "2025-01-01", "end": "2025-01-03"}
    imported = import_api_rows(db, [native()], metadata)
    batch, _ = storage.load_batch(db, imported["batch_id"])
    before = db.execute("SELECT * FROM csmar.import_batch").fetchall()
    proof = evidence(batch_id=batch["batch_id"], source_sha256=batch["source_sha256"], manual_sha256=digest)
    sha = storage.store_evidence(tmp_path, proof, raw)
    def forbidden(*args, **kwargs):
        pytest.fail("offline audit attempted a provider request")
    monkeypatch.setattr(CsmarClient, "_call", forbidden)
    report = storage.audit_batch(db, tmp_path, batch["batch_id"], sha)
    assert report["core_checks_passed"] and report["status"] == "BLOCKED"
    assert db.execute("SELECT * FROM csmar.import_batch").fetchall() == before
    assert report["policy_use_authorized"] is False
    assert db.execute("SELECT count(*) FROM csmar.daily_observation").fetchone()[0] == 1
    folder = tmp_path / ".local/csmar/contract-evidence"
    assert (folder / f"audit-{report['audit_sha256']}.json").stat().st_mode & 0o077 == 0
    path = folder / f"evidence-{sha}.json"
    path.write_bytes(b"{}")
    path.chmod(0o600)
    with pytest.raises(ValueError, match="digest"):
        storage.audit_batch(db, tmp_path, batch["batch_id"], sha)


def test_unreviewed_manual_and_network_without_optin_are_rejected(tmp_path, cli_error_colors):
    with pytest.raises(ValueError):
        evidence(manual_sha256="f"*64)
    with pytest.raises(ValueError):
        storage.store_evidence(tmp_path, evidence(), b"not the pinned manual")
    result = CliRunner().invoke(app, ["csmar", "probe-contract", "a"*64])
    assert result.exit_code == 2
    assert ("\x1b[" in result.output) is cli_error_colors
    assert "pass --allow-network" in unstyle(result.output)


def test_decimal_context_does_not_change_economics_checks():
    from decimal import localcontext
    rows = observations([native()], observed_date=date(2025, 1, 3))
    with localcontext() as ctx:
        ctx.prec = 2
        result = contract.evaluate_contract(evidence(), rows, evidence_sha256="c"*64)
    assert result["core_checks_passed"] and rows[0]["volume_shares"] == Decimal(100)


@pytest.mark.parametrize("status,payload", [(200,b"changed vendor document"),(302,b"redirect"),(401,b"secret credential echo")])
def test_manual_rejects_redirects_and_unreviewed_bytes_without_credential_transmission(monkeypatch, status, payload):
    from ashare_decision_engine.data.providers.csmar import download_unit_manual
    original_client = httpx.Client
    calls = []

    def handle(request):
        calls.append(request)
        assert str(request.url) == contract.MANUAL_URL
        assert "Token" not in request.headers and "Authorization" not in request.headers
        return httpx.Response(status, content=payload)

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original_client(
        **kwargs, transport=httpx.MockTransport(handle)))
    with pytest.raises(CsmarError) as error:
        download_unit_manual()
    assert "secret credential" not in str(error.value) and len(calls) == 1


def test_offline_binding_and_permissions_reject_wrong_claims(db, tmp_path, synthetic_manual):
    raw, digest = synthetic_manual
    imported = import_api_rows(db, [native()], {
        "symbol": "000001.SZ", "start": "2025-01-01", "end": "2025-01-03"})
    batch, _ = storage.load_batch(db, imported["batch_id"])
    wrong = evidence(batch_id=batch["batch_id"], source_sha256="0"*64, manual_sha256=digest)
    sha = storage.store_evidence(tmp_path, wrong, raw)
    with pytest.raises(ValueError, match="bind"):
        storage.audit_batch(db, tmp_path, batch["batch_id"], sha)
    right = evidence(batch_id=batch["batch_id"], source_sha256=batch["source_sha256"], manual_sha256=digest,
                     expanded_end=date(2025,1,5), expanded_count=1)
    sha = storage.store_evidence(tmp_path, right, raw)
    with pytest.raises(ValueError, match="one civil day"):
        storage.audit_batch(db, tmp_path, batch["batch_id"], sha)
    path = tmp_path / f".local/csmar/contract-evidence/evidence-{sha}.json"
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        storage.audit_batch(db, tmp_path, batch["batch_id"], sha)


def test_partial_count_and_empty_batches_cannot_pass_core():
    rows = observations([native()], observed_date=date(2025,1,3))
    result = contract.evaluate_contract(evidence(source_count=None), rows, evidence_sha256="c"*64)
    assert not result["core_checks_passed"]
    with pytest.raises(ValueError, match="empty"):
        contract.evaluate_contract(evidence(), [], evidence_sha256="c"*64)


@pytest.mark.parametrize("invalid_evidence", [False, True])
def test_offline_cli_uses_readonly_snapshot_and_distinct_blocked_exit(monkeypatch, tmp_path, invalid_evidence):
    from contextlib import nullcontext

    from ashare_decision_engine.interfaces import csmar_cli
    from ashare_decision_engine.storage import postgres

    statements = []

    class ReadonlyConnection:
        def execute(self, statement):
            statements.append(statement)

    connection = ReadonlyConnection()
    monkeypatch.setattr(csmar_cli, "_root", lambda root: tmp_path)
    monkeypatch.setattr(postgres, "connect", lambda root: nullcontext(connection))

    def audit(actual_connection, root, batch_id, evidence_sha):
        assert actual_connection is connection and root == tmp_path
        assert batch_id == "a"*64 and evidence_sha == "b"*64
        assert statements == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"]
        if invalid_evidence:
            raise ValueError("synthetic secret must not reach CLI output")
        return {"status": "BLOCKED", "policy_use_authorized": False, "actionable": False}

    monkeypatch.setattr(storage, "audit_batch", audit)
    result = CliRunner().invoke(app, ["csmar", "contract-check", "a"*64, "b"*64])
    assert result.exit_code == (1 if invalid_evidence else 2)
    assert "synthetic secret" not in result.output
    if not invalid_evidence:
        assert json.loads(result.output)["policy_use_authorized"] is False
