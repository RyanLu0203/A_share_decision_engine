from __future__ import annotations

import copy
from contextlib import nullcontext
from datetime import date
from decimal import Decimal, localcontext

import httpx
import pytest
from click import unstyle
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.csmar import observations
from ashare_decision_engine.data.csmar_reconciliation import (
    memo_identity_diagnostics,
    turnover_diagnostics,
)
from ashare_decision_engine.data.providers.csmar import CsmarClient, CsmarError
from ashare_decision_engine.data.providers.csmar_status import (
    FIELDS,
    LABELS,
    DailyStateObservation,
    query_dictionary_attestation,
)
from ashare_decision_engine.storage import csmar_reconciliation as storage
from ashare_decision_engine.storage.csmar_suspension_samples import store_evidence
from test_csmar import cli_error_colors as cli_error_colors
from test_csmar import db as db
from test_csmar import native
from test_csmar import postgres_database as postgres_database
from test_csmar_coverage import encode, event_row, memo, month_rows
from test_csmar_suspension_samples import setup_private


def with_query_dictionary(snapshot):
    snapshot = copy.deepcopy(snapshot)
    kinds = ("Datetime", "Nvarchar", "Nvarchar", "Nvarchar", "decimal", "decimal")
    explanations = ("以YYYY-MM-DD表示。", None,
        "0=不填充，正常交易数据。1=非节假日填充，2=节假日填充。",  # noqa: RUF001 — exact vendor text
        "0=正常交易，1=交易日停牌，2=节假日休市", None,  # noqa: RUF001 — exact vendor text
        "A股以人民币元计，上海B以美元计，深圳B以港币计。")  # noqa: RUF001 — exact vendor text
    snapshot["response"]["fieldQueryVos"] = [
        {"field": field, "fieldTitle": label, "fieldType": kind, "fieldExplain": explanation}
        for field, label, kind, explanation in zip(FIELDS, LABELS, kinds, explanations, strict=True)
    ]
    return snapshot


@pytest.mark.parametrize("mutation,status", [
    ("valid", "PASS"), ("absent", "UNATTESTED"), ("missing", "FAIL"),
    ("duplicate", "FAIL"), ("type", "FAIL"), ("label", "FAIL"),
    ("meaning", "FAIL"), ("extra", "FAIL"), ("unknown_field", "FAIL"),
])
def test_query_dictionary_attests_actual_source_types_without_inference(mutation, status):
    from test_csmar_status import snapshot

    value = with_query_dictionary(snapshot())
    rows = value["response"]["fieldQueryVos"]
    if mutation == "absent":
        del value["response"]["fieldQueryVos"]
    elif mutation == "missing":
        rows.pop()
    elif mutation == "duplicate":
        rows[0] = copy.deepcopy(rows[1])
    elif mutation == "type":
        rows[0]["fieldType"] = None
    elif mutation == "label":
        rows[0]["fieldTitle"] = "changed"
    elif mutation == "meaning":
        rows[3]["fieldExplain"] = "0=不明"
    elif mutation == "extra":
        rows[0]["unexpected"] = True
    elif mutation == "unknown_field":
        rows[0]["field"] = "ClosePrice"
    result = query_dictionary_attestation(value)
    assert result["status"] == status
    if status == "PASS":
        assert not result["precision_rule_attested"]
        assert not result["full_day_or_negative_intraday_coverage_attested"]


def test_reconciliation_v2_resolves_only_query_attested_type_gate(db, tmp_path, monkeypatch):
    import test_csmar_suspension_samples as helpers

    source = helpers.source
    monkeypatch.setattr(helpers, "source", lambda: with_query_dictionary(source()))
    evidence, _ = setup_private(db, tmp_path, monkeypatch)
    sha = store_evidence(tmp_path, evidence)
    report = storage.reconcile_batch(db, tmp_path, evidence.batch_id, sha)
    assert report["contract_version"] == "csmar.source-reconciliation.v2"
    assert report["query_dictionary"]["status"] == "PASS"
    assert any(gate["check"] == "LIVE_DICTIONARY_TYPES" for gate in report["original_blockers"])
    assert not any(gate["check"] == "LIVE_DICTIONARY_TYPES" for gate in report["blockers"])
    assert report["resolved_blockers"][0]["check"] == "LIVE_DICTIONARY_TYPES"
    assert report["blockers"] and report["status"] == "BLOCKED"


@pytest.mark.parametrize("http_status,code", [
    (401, "CSMAR_AUTH_REQUIRED"), (403, "CSMAR_ACCESS_DENIED"),
    (429, "CSMAR_RATE_LIMITED"), (503, "CSMAR_UPSTREAM_UNAVAILABLE"),
    (302, "CSMAR_HTTP_REJECTED"),
])
def test_http_failure_classified_without_body_or_retry(http_status, code):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(http_status, json={"code": -3004, "message": "secret-echo"})

    with pytest.raises(CsmarError) as error:
        CsmarClient("synthetic-token", transport=httpx.MockTransport(handle)).databases()
    assert error.value.code == code
    assert len(calls) == 1 and "secret" not in str(error.value)


def test_legacy_200_expired_envelope_has_same_recovery_code():
    client = CsmarClient("synthetic", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"code": -3004, "message": "secret-echo"}),
    ))
    with pytest.raises(CsmarError) as error:
        client.databases()
    assert error.value.code == "CSMAR_AUTH_REQUIRED"


def test_cli_expired_session_gives_local_login_step_without_secret(monkeypatch, tmp_path):
    from ashare_decision_engine.data import csmar_session
    from ashare_decision_engine.interfaces import csmar_cli

    monkeypatch.setattr(csmar_cli, "_root", lambda _: tmp_path)
    monkeypatch.setattr(csmar_session, "load_token", lambda _: "secret-token")

    def expired(_):
        raise CsmarError("secret-server-message", code="CSMAR_AUTH_REQUIRED")

    monkeypatch.setattr(CsmarClient, "databases", expired)
    result = CliRunner().invoke(app, ["csmar", "check-access", "--allow-network"])
    assert result.exit_code == 1
    assert "CSMAR_AUTH_REQUIRED" in result.output and "csmar login" in result.output
    assert "secret" not in result.output


def compare(daily_amount="1100.49", state_amount="1100", volume="100"):
    bars = observations([native(Dnvaltrd=daily_amount)], observed_date=date(2025, 1, 3))
    states = [DailyStateObservation(date(2025, 1, 2), "000001.SZ", "0", "0",
                                    Decimal(volume), Decimal(state_amount))]
    return turnover_diagnostics(states, bars)


@pytest.mark.parametrize("daily,state,pattern", [
    ("1100.49", "1100", True), ("1100.50", "1101", True),
    ("1100.49", "1101", False), ("1100.49", "1100.48", False),
])
def test_rounding_hypothesis_never_turns_difference_into_exact_match(daily, state, pattern):
    result = compare(daily, state)
    assert not result["exact_match"] and not result["rounding_rule_attested"]
    assert result["differences"][0]["consistent_with_whole_cny_half_up"] is pattern
    assert result["differences"][0]["daily_amount_cny"] == daily


def test_volume_conflict_cannot_be_explained_as_rounding():
    result = compare(volume="101")
    assert not result["differences"][0]["volume_exact_match"]
    assert not result["differences"][0]["consistent_with_whole_cny_half_up"]


def test_reconciliation_uses_fixed_decimal_precision():
    bars = observations([native(Dnvaltrd="1100.49")], observed_date=date(2025, 1, 3))
    states = [DailyStateObservation(date(2025, 1, 2), "000001.SZ", "0", "0", Decimal(100), Decimal(1100))]
    with localcontext() as context:
        context.prec = 3
        low_precision = turnover_diagnostics(states, bars)
    assert low_precision == compare()


def test_missing_state_or_bar_and_non_normal_bar_never_pass():
    bars = observations([native()], observed_date=date(2025, 1, 3))
    suspended = DailyStateObservation(date(2025, 1, 2), "000001.SZ", "1", "1", Decimal(0), Decimal(0))
    result = turnover_diagnostics([suspended], bars)
    assert not result["exact_match"] and result["bar_on_non_normal_state_dates"]
    normal = DailyStateObservation(date(2025, 1, 3), "000001.SZ", "0", "0", Decimal(100), Decimal(1100))
    result = turnover_diagnostics([normal], bars)
    assert not result["exact_match"] and result["normal_dates_missing_bar"] and result["bar_dates_missing_state"]


def test_undated_content_collisions_preserve_all_event_rows():
    undated = event_row(tpkssj="", fpkssj="")
    dated = event_row(tpkssj="2025-01-02 开市", fpkssj="2025-01-03 开市")
    raws = [encode(month_rows()), encode(memo([undated, undated, dated, dated]))]
    result = memo_identity_diagnostics(raws, "000001.SZ", "2025-01")
    assert result["repeated_projected_rows"] == 2
    assert result["undated_collision_groups"] == result["dated_collision_groups"] == 1
    assert result["rows_removed"] == 0 and not result["event_identity_attested"]
    assert sum(len(group["occurrences"]) for group in result["collisions"]) == 4


def test_memo_diagnostics_reject_incomplete_pagination():
    raw = memo([event_row()])
    raw[0]["metadata"].update(recordcount=11, pagecount=2)
    with pytest.raises(ValueError):
        memo_identity_diagnostics([encode(month_rows()), encode(raw)], "000001.SZ", "2025-01")


def test_private_reconciliation_replays_every_source_and_preserves_sql(db, tmp_path, monkeypatch):
    evidence, _ = setup_private(db, tmp_path, monkeypatch)
    sha = store_evidence(tmp_path, evidence)
    before = db.execute("SELECT * FROM csmar.import_batch").fetchall()
    monkeypatch.setattr(CsmarClient, "_call", lambda *a, **k: pytest.fail("network forbidden"))
    report = storage.reconcile_batch(db, tmp_path, evidence.batch_id, sha)
    assert report["turnover"]["exact_match"] and report["selected_sample_match"]
    assert report["status"] == "BLOCKED" and report["blockers"]
    assert not report["policy_use_authorized"] and not report["execution_authorized"]
    assert db.execute("SELECT * FROM csmar.import_batch").fetchall() == before
    path = tmp_path / ".local/csmar/contract-evidence" / f"reconciliation-{report['reconciliation_sha256']}.json"
    assert path.stat().st_mode & 0o077 == 0
    probe_path = tmp_path / ".local/csmar/contract-evidence" / f"suspension-probe-{evidence.probe_sha256}.json"
    probe_path.write_bytes(b"{}")
    with pytest.raises(ValueError):
        storage.reconcile_batch(db, tmp_path, evidence.batch_id, sha)


@pytest.mark.parametrize("fail", [False, True])
def test_cli_reconciliation_is_readonly_and_sanitized(monkeypatch, tmp_path, fail):
    from ashare_decision_engine.interfaces import csmar_cli
    from ashare_decision_engine.storage import postgres

    statements = []

    class Connection:
        def execute(self, statement):
            statements.append(statement)

    monkeypatch.setattr(csmar_cli, "_root", lambda _: tmp_path)
    monkeypatch.setattr(postgres, "connect", lambda _: nullcontext(Connection()))

    def reconcile(*args):
        assert statements == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"]
        if fail:
            raise ValueError("secret SQL exception")
        return copy.deepcopy({"status": "BLOCKED", "policy_use_authorized": False})

    monkeypatch.setattr(storage, "reconcile_batch", reconcile)
    result = CliRunner().invoke(app, ["csmar", "reconciliation-check", "a" * 64, "b" * 64])
    assert result.exit_code == (1 if fail else 2)
    assert "secret" not in result.output


@pytest.mark.parametrize("changed", [False, True])
def test_explicit_recapture_preserves_old_batch_and_replays_new_evidence(db, tmp_path, monkeypatch, changed):
    from ashare_decision_engine.orchestration import csmar_reconciliation as operations

    evidence, probe = setup_private(db, tmp_path, monkeypatch)
    sha = store_evidence(tmp_path, evidence)
    before = db.execute("SELECT source_bytes,quality FROM csmar.import_batch WHERE batch_id=%s", (evidence.batch_id,)).fetchone()
    statements = []

    class Connection:
        def execute(self, statement, *args):
            statements.append(statement)
            if statement.startswith("SET TRANSACTION"):
                return None
            return db.execute(statement, *args)

        def __getattr__(self, key):
            return getattr(db, key)

    calls = []
    daily_rows = copy.deepcopy(probe["daily_rows"])
    if changed:
        daily_rows[0]["Clsprc"] = "11.1"

    def handle(request):
        calls.append(request)
        if request.url.path.endswith("listFields"):
            payload = probe["snapshot"]["metadata"]
        else:
            import json
            body = json.loads(request.content)
            assert body["table"] in {"TRD_BwardQuotation", "TRD_Dalyr"}
            if body["table"] == "TRD_BwardQuotation":
                payload = probe["snapshot"]["count"] if request.url.path.endswith("getDataCount") else probe["snapshot"]["response"]
            else:
                payload = 1 if request.url.path.endswith("getDataCount") else {"previewDatas": daily_rows}
        return httpx.Response(200, json={"code": 0, "data": payload})

    client = CsmarClient("synthetic", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(operations, "CsmarClient", lambda _: client)
    monkeypatch.setattr(operations, "load_token", lambda _: "synthetic")
    monkeypatch.setattr(operations, "connect", lambda _: nullcontext(Connection()))
    result = operations.recapture_sample(tmp_path, evidence.batch_id, sha)
    assert len(calls) == result["request_count"] == 5
    assert result["daily_source_bytes_changed"] is changed
    assert not result["state_snapshot_changed"]
    assert statements.count("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY") == 1
    assert db.execute("SELECT source_bytes,quality FROM csmar.import_batch WHERE batch_id=%s", (evidence.batch_id,)).fetchone() == before
    replayed = storage.reconcile_batch(db, tmp_path, result["batch_id"], result["evidence_sha256"])
    assert replayed["status"] == "BLOCKED" and replayed["selected_sample_match"]
    assert not replayed["policy_use_authorized"]


def test_recapture_requires_explicit_network_before_any_probe(monkeypatch, cli_error_colors):
    from ashare_decision_engine.orchestration import csmar_reconciliation as operations

    monkeypatch.setattr(operations, "recapture_sample", lambda *a: pytest.fail("network not authorized"))
    result = CliRunner().invoke(app, ["csmar", "probe-reconciliation", "a" * 64, "b" * 64])
    assert result.exit_code == 2
    assert ("\x1b[" in result.output) is cli_error_colors
    assert "pass --allow-network" in unstyle(result.output)


@pytest.mark.parametrize("failure", ["expired", "changed_count"])
def test_recapture_failure_cannot_import_or_rewrite_sources(db, tmp_path, monkeypatch, failure):
    from ashare_decision_engine.orchestration import csmar_reconciliation as operations

    evidence, probe = setup_private(db, tmp_path, monkeypatch)
    sha = store_evidence(tmp_path, evidence)
    before = db.execute("SELECT * FROM csmar.import_batch").fetchall()
    before_probes = set((tmp_path / ".local/csmar/contract-evidence").glob("suspension-probe-*.json"))

    class Connection:
        def execute(self, statement, *args):
            if statement.startswith("SET TRANSACTION"):
                return None
            return db.execute(statement, *args)

    class Client:
        def daily_count(self, *args):
            return 2

        def query_daily(self, *args):
            return probe["daily_rows"]

    def capture(*args):
        if failure == "expired":
            raise CsmarError("expired", code="CSMAR_AUTH_REQUIRED")
        return probe["snapshot"]

    monkeypatch.setattr(operations, "connect", lambda _: nullcontext(Connection()))
    monkeypatch.setattr(operations, "load_token", lambda _: "synthetic")
    monkeypatch.setattr(operations, "CsmarClient", lambda _: Client())
    monkeypatch.setattr(operations, "capture", capture)
    with pytest.raises(ValueError):
        operations.recapture_sample(tmp_path, evidence.batch_id, sha)
    assert db.execute("SELECT * FROM csmar.import_batch").fetchall() == before
    assert set((tmp_path / ".local/csmar/contract-evidence").glob("suspension-probe-*.json")) == before_probes
