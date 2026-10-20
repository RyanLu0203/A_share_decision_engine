"""Private immutable contract evidence and read-only SQL batch audits."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.csmar import observations
from ashare_decision_engine.data.csmar_contract import (
    MANUAL_SHA256,
    ContractEvidence,
    evaluate_contract,
)
from ashare_decision_engine.data.csmar_session import session_path
from ashare_decision_engine.data.providers.csmar import FIELDS
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    resolve_existing_root,
)
from ashare_decision_engine.storage.csmar import _rows, replay


def _digest(value: str) -> str:
    if re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("invalid content digest")
    return value


def _folder(root: Path, *, create: bool = False) -> Path:
    if create:
        folder = session_path(root).parent / "contract-evidence"
        if not folder.is_symlink():
            folder.mkdir(mode=0o700, exist_ok=True)
    else:
        folder = root / ".local/csmar/contract-evidence"
    resolve_existing_root(folder)
    info = folder.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("contract evidence directory must be private")
    return folder


def _read(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077 or not 0 < info.st_size <= limit):
        raise ValueError("invalid private contract evidence")
    _, raw = read_regular_file_without_symlinks(path)
    if len(raw) > limit:
        raise ValueError("evidence exceeds budget")
    return raw


def _write(folder: Path, name: str, raw: bytes) -> Path:
    target = folder / name
    if target.exists() or target.is_symlink():
        _read(target, 16_777_216)
    publish_immutable_bytes(root=folder, target=target, payload=raw)
    return target


def load_batch(connection: Any, batch_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    _digest(batch_id)
    receipt = replay(connection, batch_id)  # Verify bytes, metadata and every SQL observation.
    source_format, sha, raw, observed_at, metadata = connection.execute(
        "SELECT source_format,source_sha256,source_bytes,observed_at,request_metadata "
        "FROM csmar.import_batch WHERE batch_id=%s", (batch_id,),
    ).fetchone()
    mapped = observations(_rows(bytes(raw), source_format),
                          observed_date=observed_at.astimezone(ZoneInfo("Asia/Shanghai")).date())
    return {"batch_id": batch_id, "source_sha256": sha, "request_metadata": metadata,
            "observed_at": observed_at.isoformat(), "row_count": receipt["row_count"]}, mapped


def store_evidence(root: Path, evidence: ContractEvidence, manual: bytes) -> str:
    if hashlib.sha256(manual).hexdigest() != MANUAL_SHA256 or not manual.startswith(b"%PDF-"):
        raise ValueError("unit dictionary bytes differ")
    raw = canonical_json_bytes(evidence.model_dump(mode="json"))
    if len(raw) > 262_144:
        raise ValueError("contract evidence exceeds budget")
    folder = _folder(root, create=True)
    _write(folder, f"manual-{MANUAL_SHA256}.pdf", manual)
    sha = hashlib.sha256(raw).hexdigest()
    _write(folder, f"evidence-{sha}.json", raw)
    return sha


def project_field_types(fields: list[dict[str, Any]]) -> dict[str, str]:
    result = {}
    for field in fields:
        code = field.get("field")
        if code in FIELDS:
            kind = field.get("fieldType")
            if code in result or not isinstance(kind, str) or len(kind) > 32:
                raise ValueError("ambiguous field dictionary")
            result[code] = kind
    return result


def audit_batch(connection: Any, root: Path, batch_id: str, evidence_sha: str) -> dict[str, Any]:
    _digest(evidence_sha)
    folder = _folder(root)
    raw = _read(folder / f"evidence-{evidence_sha}.json", 262_144)
    if hashlib.sha256(raw).hexdigest() != evidence_sha:
        raise ValueError("contract evidence digest mismatch")
    evidence = ContractEvidence.model_validate_json(raw)
    if canonical_json_bytes(evidence.model_dump(mode="json")) != raw:
        raise ValueError("evidence must use canonical encoding")
    manual = _read(folder / f"manual-{MANUAL_SHA256}.pdf", 16_777_216)
    if hashlib.sha256(manual).hexdigest() != MANUAL_SHA256:
        raise ValueError("unit dictionary digest mismatch")
    batch, mapped = load_batch(connection, batch_id)
    if (evidence.batch_id != batch_id or evidence.source_sha256 != batch["source_sha256"]
        or evidence.request_metadata != batch["request_metadata"]
        or evidence.capture_started_at < datetime.fromisoformat(batch["observed_at"])):
        raise ValueError("contract evidence does not bind this observed batch")
    # Expanded counts are observational diagnostics only, not an inferred endpoint policy.
    from datetime import date, timedelta

    if evidence.request_metadata:
        end = date.fromisoformat(evidence.request_metadata["end"])
        if (evidence.expanded_end is None) != (evidence.expanded_count is None):
            raise ValueError("incomplete expanded probe")
        if evidence.expanded_end is not None and evidence.expanded_end != end + timedelta(days=1):
            raise ValueError("expanded probe must differ by one civil day")
    elif evidence.source_count is not None or evidence.expanded_end is not None or evidence.expanded_count is not None:
        raise ValueError("CSV evidence cannot claim a scoped API count")
    report = evaluate_contract(evidence, mapped, evidence_sha256=evidence_sha)
    report["batch_observed_at"] = batch["observed_at"]
    payload = canonical_json_bytes(report)
    report_sha = hashlib.sha256(payload).hexdigest()
    _write(folder, f"audit-{report_sha}.json", payload)
    return {**report, "audit_sha256": report_sha}
