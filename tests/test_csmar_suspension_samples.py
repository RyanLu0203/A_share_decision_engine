from __future__ import annotations

import copy
import hashlib
from contextlib import nullcontext
from datetime import UTC, date, datetime

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.csmar import observations
from ashare_decision_engine.data.csmar_status import SessionStatusEvidence, evaluate_status
from ashare_decision_engine.data.csmar_suspension_samples import compare_sample
from ashare_decision_engine.data.providers.csmar import CsmarClient
from ashare_decision_engine.data.providers.csmar_status import replay, request
from ashare_decision_engine.data.providers.szse_coverage import MemoSampleEvent, sample_events
from ashare_decision_engine.storage import csmar_coverage
from ashare_decision_engine.storage import csmar_suspension_samples as storage
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.csmar import import_api_rows
from ashare_decision_engine.storage.csmar_contract import _folder, _write
from test_csmar import db as db
from test_csmar import native
from test_csmar import postgres_database as postgres_database
from test_csmar_coverage import encode, event_row, memo, month_rows, proof
from test_csmar_status import evidence as civil_evidence
from test_csmar_status import row, snapshot

START, END = date(2025, 1, 1), date(2025, 1, 3)


def selected(kind="ONE_DAY_INTERVAL", **changes):
    now = datetime.now(UTC)
    return SessionStatusEvidence(
        **{
            **dict(
                batch_id="a" * 64,
                coverage_evidence_sha256="b" * 64,
                snapshot_sha256="c" * 64,
                probe_sha256="d" * 64,
                calendar_sha256="e" * 64,
                sample_kind=kind,
                event_row_hashes=("f" * 64,),
                capture_started_at=now,
                capture_completed_at=now,
            ),
            **changes,
        }
    )


def source():
    value = snapshot()
    value["response"]["previewDatas"].pop(0)
    value["response"]["previewDatas"][0].update(Filling="1", StateCode="1", Volume=0, Amount=0)
    value["count"] = 2
    return value


def calendar():
    return {date(2025, 1, day): day in {2, 3} for day in range(1, 32)}


def event(kind="ONE_DAY_INTERVAL", start=date(2025, 1, 2), resume=END, digest="f" * 64):
    return MemoSampleEvent(kind, start, resume, digest)


@pytest.mark.parametrize(
    "begin,resume,duration,kind",
    [
        ("2025-01-02 开市", "2025-01-03 开市", "1天", "ONE_DAY_INTERVAL"),
        ("2025-01-02 开市", "", "特停", "OPENING_SUSPENSION_NOTICE"),
        ("", "2025-01-03 开市", "今起复牌", "OPENING_RESUMPTION_NOTICE"),
        ("", "2025-01-03 开市", "取消停牌", "UNRESOLVED"),
        ("2025-01-02 开市", "2025-01-02 10:30:00", "1小时", "DECLARED_ONE_HOUR_INTRADAY"),
        ("2025-01-02 开市", "2025-01-03 10:30:00", "1小时", "UNRESOLVED"),
        ("2025-01-02 开市", "2025-01-02 11:30:00", "1小时", "UNRESOLVED"),
        ("2025-01-02 13:00:00", "", "特停", "UNRESOLVED"),
    ],
)
def test_additional_memo_semantics_are_narrow_and_do_not_change_v1(begin, resume, duration, kind):
    raws = [
        encode(month_rows()),
        encode(memo([event_row(tpkssj=begin, fpkssj=resume, tpsj=duration)])),
    ]
    rows = sample_events(raws, "000001.SZ", "2025-01")
    assert len(rows) == 1 and rows[0].kind == kind


def test_v2_requires_open_sessions_without_inventing_missing_closed_states_or_rewriting_v1():
    rows, types = replay(source(), "000001.SZ", START, END)
    bars = observations([native(Trddt="2025-01-03")], observed_date=date(2025, 1, 4))
    older = evaluate_status(civil_evidence(), rows, types, bars, calendar(), START, END)
    newer = evaluate_status(selected(), rows, types, bars, calendar(), START, END)
    assert not older["scoped_checks_passed"] and older["missing_state_dates"] == ["2025-01-01"]
    assert newer["scoped_checks_passed"]
    assert newer["contract_version"].endswith("v2") and newer["missing_state_dates"] == []
    assert newer["unobserved_closed_dates"] == ["2025-01-01"] and newer["closed_dates"] == []
    assert not newer["closed_day_state_coverage_attested"] and not newer["policy_use_authorized"]


def test_missing_open_state_still_fails():
    value = source()
    value["response"]["previewDatas"].pop(0)
    value["count"] = 1
    rows, types = replay(value, "000001.SZ", START, END)
    bars = observations([native(Trddt="2025-01-03")], observed_date=date(2025, 1, 4))
    result = evaluate_status(selected(), rows, types, bars, calendar(), START, END)
    assert not result["scoped_checks_passed"] and result["missing_state_dates"] == ["2025-01-02"]


def test_explicit_one_day_is_half_open_and_resumption_requires_positive_normal_observation():
    rows, _ = replay(source(), "000001.SZ", START, END)
    result = compare_sample(selected(), rows, calendar(), [event()])
    assert result["selected_sample_match"] and result["observed_suspension_session_dates"] == [
        "2025-01-02"
    ]
    assert (
        not result["canonical_suspension_events_created"]
        and not result["historical_availability_attested"]
    )
    value = source()
    value["response"]["previewDatas"][1].update(StateCode="1", Filling="1", Volume=0, Amount=0)
    changed, _ = replay(value, "000001.SZ", START, END)
    assert not compare_sample(selected(), changed, calendar(), [event()])["selected_sample_match"]


def test_notice_pair_is_observed_corroboration_not_a_vendor_interval():
    rows, _ = replay(source(), "000001.SZ", START, END)
    events = [
        event("OPENING_SUSPENSION_NOTICE", resume=None),
        event("OPENING_RESUMPTION_NOTICE", start=None, digest="1" * 64),
    ]
    evidence = selected("NOTICE_PAIR", event_row_hashes=("f" * 64, "1" * 64))
    assert compare_sample(evidence, rows, calendar(), events)["selected_sample_match"]
    with pytest.raises(ValueError, match="explicit"):
        compare_sample(
            evidence,
            rows,
            calendar(),
            [events[0], event("UNRESOLVED", start=None, digest="1" * 64)],
        )


def test_carry_in_is_checked_against_actual_source_start_within_complete_month():
    value = source()
    value["request"] = request("000001.SZ", date(2025, 1, 2), END)
    rows, _ = replay(value, "000001.SZ", date(2025, 1, 2), END)
    sessions = calendar()
    sessions[START] = True
    evidence = selected("NOTICE_PAIR", event_row_hashes=("f" * 64, "1" * 64))
    events = [
        event("OPENING_SUSPENSION_NOTICE", start=START, resume=None),
        event("OPENING_RESUMPTION_NOTICE", start=None, digest="1" * 64),
    ]
    result = compare_sample(evidence, rows, sessions, events)
    assert result["selected_sample_match"] and result["source_start_date"] == "2025-01-01"


def test_positive_intraday_counterexample_is_not_negative_state_proof():
    value = source()
    value["response"]["previewDatas"][0] = row()
    rows, _ = replay(value, "000001.SZ", START, END)
    result = compare_sample(
        selected("INTRADAY_COUNTEREXAMPLE"),
        rows,
        calendar(),
        [event("DECLARED_ONE_HOUR_INTRADAY", resume=date(2025, 1, 2))],
    )
    assert result["selected_sample_match"] and result["normal_state_with_declared_intraday_stop"]
    assert (
        result["observed_suspension_session_dates"] == []
        and not result["canonical_suspension_events_created"]
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "absent",
        "duplicate",
        "closed_boundary",
        "cross_month",
        "multi_day_label",
        "missing_resume_state",
    ],
)
def test_sample_selection_and_boundaries_fail_closed(mutation):
    rows, _ = replay(source(), "000001.SZ", START, END)
    events = [event()]
    sessions = calendar()
    if mutation == "absent":
        events = []
    elif mutation == "duplicate":
        events *= 2
    elif mutation == "closed_boundary":
        sessions[END] = False
    elif mutation == "cross_month":
        sessions[date(2024, 12, 31)] = True
        events = [event(start=date(2024, 12, 31))]
    elif mutation == "multi_day_label":
        sessions[START] = True
        events = [event(start=START)]
    else:
        rows = rows[:1]
    with pytest.raises(ValueError):
        compare_sample(selected(), rows, sessions, events)


def setup_private(db, root, monkeypatch, duplicate_elsewhere=True):
    source_snapshot = source()
    daily_rows = [native(Trddt="2025-01-03")]
    metadata = {"symbol": "000001.SZ", "start": str(START), "end": str(END)}
    imported = import_api_rows(db, daily_rows, metadata)
    public_event = event_row(tpkssj="2025-01-02 开市", fpkssj="2025-01-03 开市", tpsj="1天")
    event_rows = [public_event] + ([event_row(), event_row()] if duplicate_elsewhere else [])
    raws = [encode(month_rows()), encode(memo(event_rows))]
    history = proof(raws)
    history_sha = csmar_coverage.store_evidence(root, history, raws)
    calendar_sha = hashlib.sha256(raws[0]).hexdigest()
    now = datetime.now(UTC)
    probe = {
        "format": "csmar.suspension-sample-probe.v1",
        **metadata,
        "capture_started_at": now.isoformat(),
        "capture_completed_at": now.isoformat(),
        "calendar_sha256": calendar_sha,
        "snapshot": source_snapshot,
        "daily_count": 1,
        "daily_rows": daily_rows,
    }
    probe_raw = canonical_json_bytes(probe)
    probe_sha = hashlib.sha256(probe_raw).hexdigest()
    _write(_folder(root), f"suspension-probe-{probe_sha}.json", probe_raw)
    manual = b"%PDF- synthetic sample dictionary"
    manual_sha = hashlib.sha256(manual).hexdigest()
    monkeypatch.setattr(storage, "MANUAL_SHA256", manual_sha)
    _write(_folder(root), f"manual-{manual_sha}.pdf", manual)
    digest = sample_events(raws, "000001.SZ", "2025-01")[0].source_row_sha256
    evidence = selected(
        batch_id=imported["batch_id"],
        coverage_evidence_sha256=history_sha,
        snapshot_sha256=hashlib.sha256(canonical_json_bytes(source_snapshot)).hexdigest(),
        probe_sha256=probe_sha,
        calendar_sha256=calendar_sha,
        event_row_hashes=(digest,),
        capture_started_at=now,
        capture_completed_at=now,
    )
    return evidence, probe


def test_offline_replay_preserves_sql_and_reports_global_duplicates_separately(
    db, tmp_path, monkeypatch
):
    evidence, _ = setup_private(db, tmp_path, monkeypatch)
    before = db.execute("SELECT * FROM csmar.import_batch").fetchall()
    sha = storage.store_evidence(tmp_path, evidence)
    monkeypatch.setattr(CsmarClient, "_call", lambda *a, **k: pytest.fail("offline network call"))
    result = storage.audit_batch(db, tmp_path, evidence.batch_id, sha)
    assert result["state_checks_passed"] and result["selected_sample_match"]
    assert result["event_catalog_duplicate_rows"] == 1 and not result["scoped_checks_passed"]
    assert result["status"] == "BLOCKED" and not result["actionable"]
    assert db.execute("SELECT * FROM csmar.import_batch").fetchall() == before
    assert (
        _folder(tmp_path) / f"session-status-audit-{result['audit_sha256']}.json"
    ).stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("mutation", ["count", "rows", "scope", "snapshot", "calendar", "clock"])
def test_probe_binding_cannot_be_forged_by_rehashing_manifest(db, tmp_path, monkeypatch, mutation):
    evidence, probe = setup_private(db, tmp_path, monkeypatch)
    probe = copy.deepcopy(probe)
    if mutation == "count":
        probe["daily_count"] = True
    elif mutation == "rows":
        probe["daily_rows"][0]["Clsprc"] = "999"
    elif mutation == "scope":
        probe["end"] = "2025-01-04"
    elif mutation == "snapshot":
        probe["snapshot"]["count"] = 3
    elif mutation == "calendar":
        probe["calendar_sha256"] = "a" * 64
    else:
        probe["capture_completed_at"] = "2020-01-01T00:00:00+00:00"
    raw = canonical_json_bytes(probe)
    sha = hashlib.sha256(raw).hexdigest()
    _write(_folder(tmp_path), f"suspension-probe-{sha}.json", raw)
    changed = evidence.model_copy(update={"probe_sha256": sha})
    evidence_sha = storage.store_evidence(tmp_path, changed)
    with pytest.raises(ValueError, match="bind"):
        storage.audit_batch(db, tmp_path, evidence.batch_id, evidence_sha)


@pytest.mark.parametrize("fail", [False, True])
def test_session_cli_readonly_and_sanitized(monkeypatch, tmp_path, fail):
    from ashare_decision_engine.interfaces import csmar_cli
    from ashare_decision_engine.storage import postgres

    statements = []

    class Connection:
        def execute(self, sql):
            statements.append(sql)

    monkeypatch.setattr(csmar_cli, "_root", lambda _: tmp_path)
    monkeypatch.setattr(postgres, "connect", lambda _: nullcontext(Connection()))

    def check(*args):
        assert statements == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"]
        if fail:
            raise ValueError("secret sample exception")
        return {"status": "BLOCKED", "actionable": False}

    monkeypatch.setattr(storage, "audit_batch", check)
    result = CliRunner().invoke(app, ["csmar", "session-status-check", "a" * 64, "b" * 64])
    assert result.exit_code == (1 if fail else 2) and "secret sample" not in result.output
