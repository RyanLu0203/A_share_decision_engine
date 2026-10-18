"""Hash-first, read-only replay of CSMAR reconciliation diagnostics."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ashare_decision_engine.data.csmar_coverage import CoverageEvidence
from ashare_decision_engine.data.csmar_reconciliation import (
    PROFILE,
    acceptance_blockers,
    memo_identity_diagnostics,
    report_scope,
    turnover_diagnostics,
)
from ashare_decision_engine.data.csmar_status import SessionStatusEvidence
from ashare_decision_engine.data.providers.csmar_status import query_dictionary_attestation, replay
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.csmar_contract import _folder, _write, load_batch
from ashare_decision_engine.storage.csmar_coverage import batch_scope
from ashare_decision_engine.storage.csmar_status import _hashed
from ashare_decision_engine.storage.csmar_suspension_samples import audit_batch


def reconcile_batch(connection: Any, root: Path, batch_id: str, evidence_sha: str) -> dict[str, Any]:
    # Reconstruct the original audit from SQL and its entire immutable source closure first.
    original = audit_batch(connection, root, batch_id, evidence_sha)
    evidence = SessionStatusEvidence.model_validate_json(
        _hashed(root, "session-status-evidence", evidence_sha, 262_144),
    )
    probe = json.loads(_hashed(root, "suspension-probe", evidence.probe_sha256))
    batch, bars = load_batch(connection, batch_id)
    symbol, start, end = batch_scope(batch)
    states, _ = replay(probe["snapshot"], symbol, start, end)
    history = CoverageEvidence.model_validate_json(
        _hashed(root, "coverage-evidence", evidence.coverage_evidence_sha256, 262_144),
    )
    raws = [_hashed(root, "szse-source", digest, 1_048_576) for digest in history.source_hashes]
    dictionary = query_dictionary_attestation(probe["snapshot"])
    original_blockers = acceptance_blockers(original["checks"])
    resolved = ([{"check": "LIVE_DICTIONARY_TYPES", "basis": dictionary["profile"]}]
                if dictionary["status"] == "PASS" else [])
    blockers = [item for item in original_blockers
                if not (item["check"] == "LIVE_DICTIONARY_TYPES" and resolved)]
    if dictionary["status"] == "FAIL":
        blockers.append({"check": "QUERY_FIELD_DICTIONARY", "status": "FAIL"})
    report = {
        "contract_version": PROFILE, "status": "BLOCKED",
        "batch_id": batch_id, "source_sha256": batch["source_sha256"],
        "scope": report_scope(symbol, start, end), "checked_at": original["checked_at"],
        "session_evidence_sha256": evidence_sha,
        "original_session_audit_sha256": original["audit_sha256"],
        "turnover": turnover_diagnostics(states, bars),
        "memo_identity": memo_identity_diagnostics(raws, symbol, history.start_date.strftime("%Y-%m")),
        "query_dictionary": dictionary,
        "original_blockers": original_blockers, "resolved_blockers": resolved,
        "blockers": blockers,
        "selected_sample_match": original["selected_sample_match"],
        "original_audit_status": original["status"],
        "source_rows_changed": False, "acceptance_criteria_changed": False,
        "policy_use_authorized": False, "actionable": False, "execution_authorized": False,
    }
    payload = canonical_json_bytes(report)
    digest = hashlib.sha256(payload).hexdigest()
    _write(_folder(root), f"reconciliation-{digest}.json", payload)
    return {**report, "reconciliation_sha256": digest}
