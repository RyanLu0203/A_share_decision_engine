"""Immutable public-source coverage evidence, bound to an unchanged SQL batch."""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.data.csmar_coverage import CoverageEvidence, evaluate_coverage
from ashare_decision_engine.data.providers.szse_coverage import (
    replay_sources,
    source_hashes,
    supported_scope,
)
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.csmar_contract import (
    _digest,
    _folder,
    _read,
    _write,
    load_batch,
)


def batch_scope(batch: dict[str, Any]) -> tuple[str, date, date]:
    metadata = batch["request_metadata"]
    if set(metadata) != {"symbol", "start", "end"}:
        raise ValueError("coverage v1 requires an explicitly scoped API batch, not CSV-inferred dates")
    symbol, start, end = metadata["symbol"], date.fromisoformat(metadata["start"]), date.fromisoformat(metadata["end"])
    supported_scope(symbol, start, end)
    return symbol, start, end


def store_evidence(root: Path, evidence: CoverageEvidence, raws: list[bytes]) -> str:
    if source_hashes(raws) != evidence.source_hashes:
        raise ValueError("source bytes do not bind evidence")
    replay_sources(raws, evidence.symbol, evidence.start_date.strftime("%Y-%m"))
    folder = _folder(root, create=True)
    for sha, raw in zip(evidence.source_hashes, raws, strict=True):
        _write(folder, f"szse-source-{sha}.json", raw)
    payload = canonical_json_bytes(evidence.model_dump(mode="json"))
    sha = hashlib.sha256(payload).hexdigest()
    _write(folder, f"coverage-evidence-{sha}.json", payload)
    return sha


def audit_batch(connection: Any, root: Path, batch_id: str, evidence_sha: str) -> dict[str, Any]:
    _digest(evidence_sha)
    folder = _folder(root)
    raw = _read(folder/f"coverage-evidence-{evidence_sha}.json", 262_144)
    if hashlib.sha256(raw).hexdigest() != evidence_sha:
        raise ValueError("coverage evidence digest mismatch")
    evidence = CoverageEvidence.model_validate_json(raw)
    if canonical_json_bytes(evidence.model_dump(mode="json")) != raw:
        raise ValueError("noncanonical evidence")
    batch, mapped = load_batch(connection, batch_id)
    if (evidence.batch_id != batch_id or evidence.source_sha256 != batch["source_sha256"]
        or (evidence.symbol, evidence.start_date, evidence.end_date) != batch_scope(batch)
        or evidence.capture_started_at < datetime.fromisoformat(batch["observed_at"])):
        raise ValueError("coverage evidence does not bind the observed batch")
    raws = []
    for sha in evidence.source_hashes:
        payload = _read(folder/f"szse-source-{sha}.json", 1_048_576)
        if hashlib.sha256(payload).hexdigest() != sha:
            raise ValueError("coverage source digest mismatch")
        raws.append(payload)
    sessions, events = replay_sources(raws, evidence.symbol, evidence.start_date.strftime("%Y-%m"))
    report = evaluate_coverage(evidence, mapped, sessions, events, evidence_sha256=evidence_sha)
    report["batch_observed_at"] = batch["observed_at"]
    payload = canonical_json_bytes(report)
    sha = hashlib.sha256(payload).hexdigest()
    _write(folder, f"coverage-audit-{sha}.json", payload)
    return {**report, "audit_sha256": sha}
