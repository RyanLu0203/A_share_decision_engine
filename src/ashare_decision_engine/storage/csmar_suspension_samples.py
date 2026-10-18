"""Offline sample replay binds licensed probe bytes, SQL, calendar and memo pages."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.data.csmar_contract import MANUAL_SHA256
from ashare_decision_engine.data.csmar_coverage import CoverageEvidence
from ashare_decision_engine.data.csmar_status import SessionStatusEvidence, evaluate_status
from ashare_decision_engine.data.csmar_suspension_samples import compare_sample
from ashare_decision_engine.data.providers.csmar import _object
from ashare_decision_engine.data.providers.csmar_status import replay
from ashare_decision_engine.data.providers.szse_coverage import parse_month, sample_events
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.csmar import _json
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write, load_batch
from ashare_decision_engine.storage.csmar_coverage import batch_scope
from ashare_decision_engine.storage.csmar_status import _hashed


def store_evidence(root: Path, evidence: SessionStatusEvidence) -> str:
    # Inputs already exist as private immutable source artifacts, never copied into Git.
    _hashed(root, "suspension-probe", evidence.probe_sha256)
    raw = canonical_json_bytes(evidence.model_dump(mode="json"))
    sha = hashlib.sha256(raw).hexdigest()
    _write(_folder(root), f"session-status-evidence-{sha}.json", raw)
    return sha


def audit_batch(connection: Any, root: Path, batch_id: str, evidence_sha: str) -> dict[str, Any]:
    raw = _hashed(root, "session-status-evidence", evidence_sha, 262_144)
    evidence = SessionStatusEvidence.model_validate_json(raw)
    if evidence.batch_id != batch_id or canonical_json_bytes(evidence.model_dump(mode="json")) != raw:
        raise ValueError("sample evidence does not bind canonical batch")
    batch, mapped = load_batch(connection, batch_id)
    symbol, start, end = batch_scope(batch)
    probe_raw = _hashed(root, "suspension-probe", evidence.probe_sha256)
    probe = json.loads(probe_raw, object_pairs_hook=_object,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite sample probe")))
    expected_keys = {"format", "symbol", "start", "end", "capture_started_at", "capture_completed_at",
                     "calendar_sha256", "snapshot", "daily_count", "daily_rows"}
    if (not isinstance(probe, dict) or set(probe) != expected_keys or canonical_json_bytes(probe) != probe_raw
        or probe["format"] != "csmar.suspension-sample-probe.v1"
        or (probe["symbol"], date.fromisoformat(probe["start"]), date.fromisoformat(probe["end"])) != (symbol, start, end)
        or probe["calendar_sha256"] != evidence.calendar_sha256
        or hashlib.sha256(canonical_json_bytes(probe["snapshot"])).hexdigest() != evidence.snapshot_sha256
        or (datetime.fromisoformat(probe["capture_started_at"]), datetime.fromisoformat(probe["capture_completed_at"])) != (evidence.capture_started_at, evidence.capture_completed_at)
        or type(probe["daily_count"]) is not int or probe["daily_count"] != len(mapped)
        or hashlib.sha256(_json(probe["daily_rows"])).hexdigest() != batch["source_sha256"]):
        raise ValueError("sample probe does not bind exact SQL source, scope, clocks or count")
    calendar_raw = _hashed(root, "szse-source", evidence.calendar_sha256, 1_048_576)
    sessions = parse_month(calendar_raw, start.strftime("%Y-%m"))
    event_raw = _hashed(root, "coverage-evidence", evidence.coverage_evidence_sha256, 262_144)
    history = CoverageEvidence.model_validate_json(event_raw)
    if (canonical_json_bytes(history.model_dump(mode="json")) != event_raw or history.symbol != symbol
        or history.capture_completed_at > evidence.capture_started_at):
        raise ValueError("event history does not bind symbol or actual observation order")
    event_sources = [_hashed(root, "szse-source", sha, 1_048_576) for sha in history.source_hashes]
    events = sample_events(event_sources, symbol, history.start_date.strftime("%Y-%m"))
    manual = _read(_folder(root)/f"manual-{MANUAL_SHA256}.pdf", 16_777_216)
    if not manual.startswith(b"%PDF-") or hashlib.sha256(manual).hexdigest() != MANUAL_SHA256:
        raise ValueError("sample manual digest changed")
    rows, types_verified = replay(probe["snapshot"], symbol, start, end)
    report = evaluate_status(evidence, rows, types_verified, mapped, sessions, start, end)
    sample = compare_sample(evidence, rows, sessions, events)
    report["state_checks_passed"] = report["scoped_checks_passed"]
    report.update(sample)
    report["checks"].extend([
        {"check": "EXPLICIT_SELECTED_MEMO_SAMPLE", "status": "PASS" if sample["selected_sample_match"] else "FAIL"},
        {"check": "EVENT_CATALOG_GLOBAL_UNIQUENESS", "status": "FAIL" if sample["event_catalog_duplicate_rows"] else "PASS"},
        {"check": "COMPLETE_INTRADAY_NEGATIVE_STATE_COVERAGE", "status": "UNATTESTED"},
    ])
    report["scoped_checks_passed"] = not any(check["status"] == "FAIL" for check in report["checks"])
    report.update(evidence_sha256=evidence_sha, probe_sha256=evidence.probe_sha256,
                  calendar_sha256=evidence.calendar_sha256, source_sha256=batch["source_sha256"],
                  batch_observed_at=batch["observed_at"], event_history_observed_at=history.capture_completed_at.isoformat())
    report["limitations"].extend(["SOURCE_CAPTURE_AND_SQL_INTAKE_CLOCKS_REMAIN_DISTINCT",
        "SELECTED_POSITIVE_SAMPLES_NOT_POPULATION_ACCEPTANCE", "NOTICE_PAIR_NOT_VENDOR_ATTESTED_INTERVAL",
        "V2_OPEN_SESSION_SCOPE_DOES_NOT_REWRITE_V1_CIVIL_DAY_RESULTS"])
    payload = canonical_json_bytes(report)
    sha = hashlib.sha256(payload).hexdigest()
    _write(_folder(root), f"session-status-audit-{sha}.json", payload)
    return {**report, "audit_sha256": sha}
