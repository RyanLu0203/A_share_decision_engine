"""Private daily-state evidence and offline, read-only PostgreSQL cross-checks."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.data.csmar_contract import MANUAL_SHA256
from ashare_decision_engine.data.csmar_coverage import CoverageEvidence
from ashare_decision_engine.data.csmar_status import StatusEvidence, evaluate_status
from ashare_decision_engine.data.providers.csmar import _object
from ashare_decision_engine.data.providers.csmar_status import replay
from ashare_decision_engine.data.providers.szse_coverage import replay_sources
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.csmar_contract import (
    _digest,
    _folder,
    _read,
    _write,
    load_batch,
)
from ashare_decision_engine.storage.csmar_coverage import batch_scope


def _hashed(root: Path, name: str, digest: str, limit: int = 4_194_304) -> bytes:
    _digest(digest)
    raw = _read(_folder(root)/f"{name}-{digest}.json", limit)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("status dependency digest mismatch")
    return raw


def load_context(connection: Any, root: Path, batch_id: str, coverage_sha: str) -> tuple[dict[str, Any], list[dict[str, Any]], CoverageEvidence, dict[date, bool]]:
    raw = _hashed(root, "coverage-evidence", coverage_sha, 262_144)
    coverage = CoverageEvidence.model_validate_json(raw)
    if canonical_json_bytes(coverage.model_dump(mode="json")) != raw:
        raise ValueError("noncanonical coverage dependency")
    batch, mapped = load_batch(connection, batch_id)
    if (coverage.batch_id != batch_id or coverage.source_sha256 != batch["source_sha256"]
        or (coverage.symbol, coverage.start_date, coverage.end_date) != batch_scope(batch)
        or coverage.capture_started_at < datetime.fromisoformat(batch["observed_at"])):
        raise ValueError("coverage does not bind observed batch")
    raws = [_hashed(root, "szse-source", sha, 1_048_576) for sha in coverage.source_hashes]
    sessions, _ = replay_sources(raws, coverage.symbol, coverage.start_date.strftime("%Y-%m"))
    return batch, mapped, coverage, sessions


def store_evidence(root: Path, evidence: StatusEvidence, snapshot: dict[str, Any]) -> str:
    raw = canonical_json_bytes(snapshot)
    if not 0 < len(raw) <= 4_194_304 or hashlib.sha256(raw).hexdigest() != evidence.snapshot_sha256:
        raise ValueError("status snapshot does not bind evidence")
    folder = _folder(root, create=True)
    _write(folder, f"status-source-{evidence.snapshot_sha256}.json", raw)
    payload = canonical_json_bytes(evidence.model_dump(mode="json"))
    sha = hashlib.sha256(payload).hexdigest()
    _write(folder, f"status-evidence-{sha}.json", payload)
    return sha


def audit_batch(connection: Any, root: Path, batch_id: str, evidence_sha: str) -> dict[str, Any]:
    raw = _hashed(root, "status-evidence", evidence_sha, 262_144)
    evidence = StatusEvidence.model_validate_json(raw)
    if evidence.batch_id != batch_id or canonical_json_bytes(evidence.model_dump(mode="json")) != raw:
        raise ValueError("status evidence does not bind batch or canonical encoding")
    batch, mapped, coverage, sessions = load_context(connection, root, batch_id, evidence.coverage_evidence_sha256)
    if evidence.capture_started_at < max(coverage.capture_completed_at, datetime.fromisoformat(batch["observed_at"])):
        raise ValueError("status capture predates dependencies")
    manual = _read(_folder(root)/f"manual-{MANUAL_SHA256}.pdf", 16_777_216)
    if not manual.startswith(b"%PDF-") or hashlib.sha256(manual).hexdigest() != MANUAL_SHA256:
        raise ValueError("status dictionary version changed")
    snapshot_raw = _hashed(root, "status-source", evidence.snapshot_sha256)
    snapshot = json.loads(snapshot_raw, object_pairs_hook=_object,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite status source")))
    if canonical_json_bytes(snapshot) != snapshot_raw:
        raise ValueError("noncanonical status snapshot")
    rows, types_verified = replay(snapshot, coverage.symbol, coverage.start_date, coverage.end_date)
    report = evaluate_status(evidence, rows, types_verified, mapped, sessions, coverage.start_date, coverage.end_date)
    report.update(evidence_sha256=evidence_sha, batch_observed_at=batch["observed_at"],
                  source_sha256=batch["source_sha256"])
    payload = canonical_json_bytes(report)
    sha = hashlib.sha256(payload).hexdigest()
    _write(_folder(root), f"status-audit-{sha}.json", payload)
    return {**report, "audit_sha256": sha}
