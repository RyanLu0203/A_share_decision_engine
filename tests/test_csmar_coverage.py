from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.csmar import observations
from ashare_decision_engine.data.csmar_coverage import CoverageEvidence, evaluate_coverage
from ashare_decision_engine.data.providers.szse_coverage import (
    MEMO_URL,
    MONTH_URL,
    SzseCoverageClient,
    parse_memo,
    parse_month,
    replay_sources,
    source_hashes,
)
from ashare_decision_engine.storage import csmar_coverage as storage
from ashare_decision_engine.storage.csmar import import_api_rows
from ashare_decision_engine.storage.csmar_contract import load_batch
from test_csmar import db as db
from test_csmar import native
from test_csmar import postgres_database as postgres_database


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode()


def month_rows():
    # Intentionally synthetic explicit states, not a real exchange calendar.
    return {"data": [{"jyrq": f"2025-01-{day:02}", "jybz": "1" if day in {2, 3} else "0"}
                     for day in range(1, 32)]}


def event_row(**changes):
    return {"zqdm": "000001", "zqjc": "synthetic", "tpkssj": "", "fpkssj": "",
            "tpsj": "", "tpyy": "synthetic", **changes}


def memo(rows=None, *, page=1, total=None):
    rows = rows or []
    total = len(rows) if total is None else total
    return [{"metadata": {"catalogid": "1798", "name": "停复牌提示", "tabkey": "tab1",
        "recordcount": total, "pagecount": (total+9)//10, "pagesize": 10, "pageno": page,
        "conditions": [{"name": "txtDmorjc", "defaultValue": "000001"},
                       {"name": "txtKsrq", "defaultValue": ""}, {"name": "txtZzrq", "defaultValue": ""}],
        "cols": {"zqdm": "证券代码", "zqjc": "证券简称", "tpkssj": "停牌时间", "fpkssj": "复牌时间",
                 "tpsj": "停牌期限", "tpyy": "停牌原因"}}, "data": rows}]


def proof(raws=None, **changes):
    now = datetime.now(UTC)
    values = {"batch_id": "a"*64, "source_sha256": "b"*64, "symbol": "000001.SZ",
        "start_date": date(2025, 1, 1), "end_date": date(2025, 1, 3),
        "capture_started_at": now, "capture_completed_at": now,
        "source_hashes": source_hashes(raws or [encode(month_rows()), encode(memo())])}
    return CoverageEvidence(**{**values, **changes})


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "unknown", "boolean", "wrong_month", "empty"])
def test_calendar_never_infers_missing_days_or_coerces_states(mutation):
    source = month_rows()
    if mutation == "missing":
        source["data"].pop()
    elif mutation == "duplicate":
        source["data"][-1] = source["data"][0]
    elif mutation == "unknown":
        source["data"][0]["jybz"] = "上午休市"
    elif mutation == "boolean":
        source["data"][0]["jybz"] = True
    elif mutation == "wrong_month":
        source["data"][0]["jyrq"] = "2025-02-01"
    else:
        source["data"] = []
    with pytest.raises(ValueError):
        parse_month(encode(source), "2025-01")


@pytest.mark.parametrize("mutation", ["wrong_page", "wrong_symbol", "filtered", "schema", "boolean_count", "oversized"])
def test_memo_requires_exact_scope_schema_and_pagination(mutation):
    table = memo([event_row()])
    meta = table[0]["metadata"]
    if mutation == "wrong_page":
        meta["pageno"] = 2
    elif mutation == "wrong_symbol":
        table[0]["data"][0]["zqdm"] = "300001"
    elif mutation == "filtered":
        meta["conditions"][1]["defaultValue"] = "2025-01-01"
    elif mutation == "schema":
        meta["cols"].pop("tpsj")
    elif mutation == "boolean_count":
        meta["recordcount"] = True
    else:
        meta["recordcount"] = 101
    with pytest.raises(ValueError):
        parse_memo(encode(table), "000001.SZ", 1)


def test_pagination_detects_missing_duplicate_and_revised_pages():
    rows = [event_row(tpyy=f"synthetic-{i}") for i in range(11)]
    raw_month = encode(month_rows())
    page1, page2 = memo(rows[:10], total=11), memo(rows[10:], page=2, total=11)
    assert len(replay_sources([raw_month, encode(page1), encode(page2)], "000001.SZ", "2025-01")[1]) == 11
    with pytest.raises(ValueError, match="missing"):
        replay_sources([raw_month, encode(page1)], "000001.SZ", "2025-01")
    duplicate = copy.deepcopy(page2)
    duplicate[0]["data"][0] = rows[0]
    sessions, duplicate_events = replay_sources([raw_month, encode(page1), encode(duplicate)], "000001.SZ", "2025-01")
    mapped = observations([native(),native(Trddt="2025-01-03")], observed_date=date(2025,1,4))
    duplicate_report = evaluate_coverage(proof(),mapped,sessions,duplicate_events,evidence_sha256="c"*64)
    assert duplicate_report["duplicate_published_event_rows"] == 1 and not duplicate_report["scoped_checks_passed"]
    with pytest.raises(ValueError):
        replay_sources([raw_month, encode(page1), encode(memo([], page=2, total=10))], "000001.SZ", "2025-01")


def test_observed_calendar_coverage_does_not_attest_negative_suspension_or_pit():
    raws = [encode(month_rows()), encode(memo())]
    sessions, events = replay_sources(raws, "000001.SZ", "2025-01")
    mapped = observations([native(), native(Trddt="2025-01-03")], observed_date=date(2025,1,4))
    result = evaluate_coverage(proof(raws), mapped, sessions, events, evidence_sha256="c"*64)
    assert result["open_dates"] == ["2025-01-02", "2025-01-03"]
    assert result["closed_dates"] == ["2025-01-01"] and not result["missing_open_dates"]
    assert result["scoped_checks_passed"] and result["status"] == "BLOCKED"
    states = {check["check"]: check["status"] for check in result["checks"]}
    assert states["MISSING_SESSION_SUSPENSION_EXPLANATION"] == "NOT_REQUIRED"
    assert states["ATTESTED_FULL_DAY_AND_NEGATIVE_SUSPENSION_STATE"] == "NOT_CHECKED"
    assert result["actionable"] is result["policy_use_authorized"] is False


@pytest.mark.parametrize("duration,start,resume", [
    ("1小时", "2025-01-03 09:30", "2025-01-03 10:30"),
    ("今起复牌", "", "2025-01-03 开市"), ("停牌", "2025-01-03 开市", ""),
])
def test_intraday_resumption_and_unknown_duration_cannot_explain_missing_bar(duration, start, resume):
    raws = [encode(month_rows()), encode(memo([event_row(tpsj=duration,tpkssj=start,fpkssj=resume)]))]
    sessions, events = replay_sources(raws, "000001.SZ", "2025-01")
    mapped = observations([native()], observed_date=date(2025,1,4))
    result = evaluate_coverage(proof(raws), mapped, sessions, events, evidence_sha256="c"*64)
    assert not result["scoped_checks_passed"] and result["unexplained_missing_dates"] == ["2025-01-03"]


def test_full_day_interval_is_half_open_and_never_promotes_or_allows_positive_turnover():
    raws = [encode(month_rows()), encode(memo([event_row(tpsj="1天",tpkssj="2025-01-02 开市",fpkssj="2025-01-03 开市")]))]
    sessions, events = replay_sources(raws, "000001.SZ", "2025-01")
    mapped = observations([native(Trddt="2025-01-03")], observed_date=date(2025,1,4))
    result = evaluate_coverage(proof(raws), mapped, sessions, events, evidence_sha256="c"*64)
    assert result["scoped_checks_passed"] and result["missing_open_dates"] == ["2025-01-02"]
    assert result["status"] == "BLOCKED" and not result["policy_use_authorized"]
    positive = observations([native(), native(Trddt="2025-01-03")], observed_date=date(2025,1,4))
    bad = evaluate_coverage(proof(raws), positive, sessions, events, evidence_sha256="c"*64)
    assert bad["suspension_volume_conflicts"] == ["2025-01-02"] and not bad["scoped_checks_passed"]
    zero = [dict(row) for row in positive]
    zero[0]["volume_shares"] = Decimal(0)
    assert evaluate_coverage(proof(raws), zero, sessions, events, evidence_sha256="c"*64)["scoped_checks_passed"]


def test_closed_session_row_is_an_error():
    sessions, events = replay_sources([encode(month_rows()), encode(memo())], "000001.SZ", "2025-01")
    mapped = observations([native(Trddt="2025-01-01")], observed_date=date(2025,1,4))
    report = evaluate_coverage(proof(), mapped, sessions, events, evidence_sha256="c"*64)
    assert report["closed_session_bar_dates"] == ["2025-01-01"] and not report["scoped_checks_passed"]


def test_one_day_label_cannot_explain_a_multi_session_or_cross_month_gap():
    for start, resume in [("2025-01-02 开市", "2025-01-04 开市"),
                          ("2024-12-31 开市", "2025-01-03 开市")]:
        raws = [encode(month_rows()), encode(memo([event_row(tpsj="1天",tpkssj=start,fpkssj=resume)]))]
        sessions, events = replay_sources(raws, "000001.SZ", "2025-01")
        mapped = observations([native(Trddt="2025-01-03")], observed_date=date(2025,1,4))
        result = evaluate_coverage(proof(raws), mapped, sessions, events, evidence_sha256="c"*64)
        assert not result["scoped_checks_passed"] and result["unexplained_missing_dates"] == ["2025-01-02"]


def test_public_transport_is_fixed_bounded_and_credential_free():
    calls = []

    def handle(request):
        calls.append(request)
        assert "Token" not in request.headers and "Authorization" not in request.headers
        if str(request.url).startswith(MONTH_URL):
            assert dict(request.url.params) == {"month": "2025-01"}
            return httpx.Response(200, content=encode(month_rows()))
        assert str(request.url).startswith(MEMO_URL)
        assert dict(request.url.params) == {"SHOWTYPE": "JSON", "CATALOGID": "1798", "txtDmorjc": "000001", "PAGENO": "1"}
        return httpx.Response(200, content=encode(memo()))

    client = SzseCoverageClient(transport=httpx.MockTransport(handle))
    assert len(client.capture("000001.SZ",date(2025,1,1),date(2025,1,3))) == 2
    with pytest.raises(ValueError):
        client.capture("600000.SH",date(2025,1,1),date(2025,1,3))
    with pytest.raises(ValueError):
        client.capture("000001.SZ",date(2025,1,1),date(2025,2,1))
    assert len(calls) == 2


@pytest.mark.parametrize("status", [302, 401])
def test_public_transport_failures_do_not_echo_server_messages(status):
    client = SzseCoverageClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(status, content=b"secret echo")))
    with pytest.raises(ValueError) as error:
        client.capture("000001.SZ",date(2025,1,1),date(2025,1,3))
    assert "secret echo" not in str(error.value)


def test_postgres_offline_replay_is_bound_private_and_non_mutating(db, tmp_path, monkeypatch):
    imported = import_api_rows(db, [native(), native(Trddt="2025-01-03")],
        {"symbol":"000001.SZ", "start":"2025-01-01", "end":"2025-01-03"})
    batch, _ = load_batch(db, imported["batch_id"])
    before = db.execute("SELECT * FROM csmar.import_batch").fetchall()
    raws = [encode(month_rows()), encode(memo())]
    evidence = proof(raws, batch_id=batch["batch_id"], source_sha256=batch["source_sha256"])
    sha = storage.store_evidence(tmp_path, evidence, raws)
    monkeypatch.setattr(SzseCoverageClient, "_get", lambda *a, **k: pytest.fail("offline provider call"))
    report = storage.audit_batch(db,tmp_path,batch["batch_id"],sha)
    assert report["scoped_checks_passed"] and report["status"] == "BLOCKED"
    assert db.execute("SELECT * FROM csmar.import_batch").fetchall() == before
    folder = tmp_path/".local/csmar/contract-evidence"
    assert (folder/f"coverage-audit-{report['audit_sha256']}.json").stat().st_mode & 0o077 == 0
    source_path = folder/f"szse-source-{evidence.source_hashes[0]}.json"
    source_path.write_bytes(b"{}")
    with pytest.raises(ValueError, match="digest"):
        storage.audit_batch(db,tmp_path,batch["batch_id"],sha)


def test_coverage_probe_requires_optin_and_csv_cannot_infer_scope():
    assert CliRunner().invoke(app,["csmar","probe-coverage","a"*64]).exit_code != 0
    with pytest.raises(ValueError, match="scoped"):
        storage.batch_scope({"request_metadata": {}})


def test_offline_wrong_binding_or_public_evidence_cannot_pass(db, tmp_path):
    imported = import_api_rows(db, [native()],
        {"symbol":"000001.SZ", "start":"2025-01-01", "end":"2025-01-03"})
    batch, _ = load_batch(db, imported["batch_id"])
    raws = [encode(month_rows()), encode(memo())]
    sha = storage.store_evidence(tmp_path, proof(raws, batch_id=batch["batch_id"]), raws)
    with pytest.raises(ValueError, match="bind"):
        storage.audit_batch(db,tmp_path,batch["batch_id"],sha)
    right = proof(raws, batch_id=batch["batch_id"], source_sha256=batch["source_sha256"])
    sha = storage.store_evidence(tmp_path, right, raws)
    path = tmp_path/f".local/csmar/contract-evidence/coverage-evidence-{sha}.json"
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        storage.audit_batch(db,tmp_path,batch["batch_id"],sha)


@pytest.mark.parametrize("fail", [False, True])
def test_offline_cli_readonly_and_blocked_or_sanitized_failure(monkeypatch, tmp_path, fail):
    from contextlib import nullcontext

    from ashare_decision_engine.interfaces import csmar_cli
    from ashare_decision_engine.storage import postgres

    statements = []
    class Connection:
        def execute(self, sql):
            statements.append(sql)

    connection = Connection()
    monkeypatch.setattr(csmar_cli, "_root", lambda root: tmp_path)
    monkeypatch.setattr(postgres,"connect",lambda root: nullcontext(connection))
    def audit(conn, root, batch, sha):
        assert conn is connection and root == tmp_path and batch == "a"*64 and sha == "b"*64
        assert statements == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"]
        if fail:
            raise ValueError("secret synthetic failure")
        return {"status":"BLOCKED", "policy_use_authorized":False}
    monkeypatch.setattr(storage,"audit_batch",audit)
    result = CliRunner().invoke(app,["csmar","coverage-check","a"*64,"b"*64])
    assert result.exit_code == (1 if fail else 2) and "secret synthetic" not in result.output
    if not fail:
        assert json.loads(result.output)["policy_use_authorized"] is False
