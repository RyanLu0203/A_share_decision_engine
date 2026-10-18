"""Explicit bounded recapture of one already-verified CSMAR sample."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.data.csmar_session import load_token
from ashare_decision_engine.data.csmar_status import SessionStatusEvidence
from ashare_decision_engine.data.providers.csmar import CsmarClient
from ashare_decision_engine.data.providers.csmar_status import capture
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.csmar import import_api_rows
from ashare_decision_engine.storage.csmar_contract import _folder, _write, load_batch
from ashare_decision_engine.storage.csmar_coverage import batch_scope
from ashare_decision_engine.storage.csmar_status import _hashed
from ashare_decision_engine.storage.csmar_suspension_samples import audit_batch, store_evidence
from ashare_decision_engine.storage.postgres import connect


def recapture_sample(root: Path, batch_id: str, evidence_sha: str) -> dict[str, Any]:
    """Five fixed-table requests, no retry; reuse the exact independent historical context.

    Reauthentication and a new capture do not attest precision or event identity.
    SQL intake remains research-only, and no state registry or policy is advanced.
    """
    with connect(root) as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        audit_batch(connection, root, batch_id, evidence_sha)
        previous = SessionStatusEvidence.model_validate_json(
            _hashed(root, "session-status-evidence", evidence_sha, 262_144),
        )
        batch, _ = load_batch(connection, batch_id)
        symbol, start, end = batch_scope(batch)
    client = CsmarClient(load_token(root))
    started = datetime.now(UTC)
    snapshot = capture(client, symbol, start, end)
    daily_count = client.daily_count(symbol, start, end)
    daily_rows = client.query_daily(symbol, start, end)
    completed = datetime.now(UTC)
    if daily_count != len(daily_rows):
        raise ValueError("daily count changed during explicit recapture")
    probe = {
        "format": "csmar.suspension-sample-probe.v1",
        "symbol": symbol, "start": start.isoformat(), "end": end.isoformat(),
        "capture_started_at": started.isoformat(), "capture_completed_at": completed.isoformat(),
        "calendar_sha256": previous.calendar_sha256, "snapshot": snapshot,
        "daily_count": daily_count, "daily_rows": daily_rows,
    }
    probe_raw = canonical_json_bytes(probe)
    probe_sha = hashlib.sha256(probe_raw).hexdigest()
    _write(_folder(root), f"suspension-probe-{probe_sha}.json", probe_raw)
    with connect(root) as connection:
        imported = import_api_rows(connection, daily_rows, {
            "symbol": symbol, "start": start.isoformat(), "end": end.isoformat(),
        })
    snapshot_sha = hashlib.sha256(canonical_json_bytes(snapshot)).hexdigest()
    evidence = SessionStatusEvidence(
        batch_id=imported["batch_id"], coverage_evidence_sha256=previous.coverage_evidence_sha256,
        snapshot_sha256=snapshot_sha,
        probe_sha256=probe_sha, calendar_sha256=previous.calendar_sha256,
        sample_kind=previous.sample_kind, event_row_hashes=previous.event_row_hashes,
        capture_started_at=started, capture_completed_at=completed,
    )
    sha = store_evidence(root, evidence)
    receipt = {
        "contract_version": "csmar.sample-recapture.v1",
        "batch_id": evidence.batch_id, "evidence_sha256": sha,
        "previous_batch_id": batch_id, "previous_evidence_sha256": evidence_sha,
        "daily_source_bytes_changed": imported["batch_id"] != batch_id,
        "state_snapshot_changed": snapshot_sha != previous.snapshot_sha256,
        "request_count": 5, "source_count": daily_count,
        "calendar_and_memo_context": "EXACT_PREVIOUS_HISTORICAL_EVIDENCE_NOT_REFRESHED",
        "capture_completed_at": completed.isoformat(),
        "policy_use_authorized": False, "actionable": False,
    }
    raw = canonical_json_bytes(receipt)
    digest = hashlib.sha256(raw).hexdigest()
    _write(_folder(root), f"recapture-{digest}.json", raw)
    return {**receipt, "recapture_sha256": digest}
