"""Public financial-source evidence in PostgreSQL/Bronze, without P3 promotion."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, cast

from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.providers.cninfo_financial import (
    PARSER,
    PROFILE,
    UNIT_DICTIONARY,
    capture,
    source_result,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

DDL = """
CREATE TABLE IF NOT EXISTS csmar.public_financial_evidence (
    capture_sha256 text PRIMARY KEY CHECK (capture_sha256 ~ '^[0-9a-f]{64}$'),
    profile text NOT NULL CHECK (profile = 'cninfo.000001-original-income-evidence.v1'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 1048576),
    observed_at timestamptz NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT now(),
    canonical_published boolean NOT NULL DEFAULT false CHECK (NOT canonical_published),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
"""


def load_metadata(root: Path, digest: str) -> dict[str, Any]:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid public financial metadata digest")
    raw = _read(_folder(root) / f"official-filing-metadata-{digest}.json", 1_048_576)
    value = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != digest or canonical_bytes(value) != raw:
        raise ValueError("public financial metadata changed")
    return cast(dict[str, Any], value)


def load_evidence(root: Path, digest: str) -> dict[str, Any]:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid public financial evidence digest")
    raw = _read(_folder(root) / f"financial-evidence-{digest}.json", 1_048_576)
    value = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != digest or canonical_bytes(value) != raw:
        raise ValueError("public financial evidence changed")
    return cast(dict[str, Any], value)


def store_evidence(connection: Any, root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Replay pinned native table evidence before any SQL or Bronze write.

    This is the pre-normalization source boundary. Two native statements do not
    become six accepted canonical facts, a registered dataset or a P3 input.
    """
    result = source_result(payload)
    native_rows = result.model_dump(mode="json")["rows"]
    folder = _folder(root)
    raw = canonical_bytes(payload)
    if len(raw) > 1_048_576:
        raise ValueError("public financial evidence exceeds storage budget")
    digest = hashlib.sha256(raw).hexdigest()
    with connection.transaction():
        connection.execute(DDL)
        connection.execute("INSERT INTO csmar.public_financial_evidence(capture_sha256,profile,source_bytes,observed_at) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                           (digest, PROFILE, raw, result.observed_at))
        saved = connection.execute("SELECT source_bytes,observed_at FROM csmar.public_financial_evidence WHERE capture_sha256=%s", (digest,)).fetchone()
        if saved is None or bytes(saved[0]) != raw or saved[1] != result.observed_at:
            raise ValueError("PostgreSQL public financial evidence replay mismatch")
    _write(folder, f"financial-evidence-{digest}.json", raw)
    layout = LakeLayout.from_settings(load_settings(root / "configs/default.yaml"), repo_root=root)
    layout.ensure()
    receipt_path = folder / f"financial-evidence-receipt-{digest}.json"
    if receipt_path.exists():
        receipt_raw = _read(receipt_path, 131_072)
        receipt = json.loads(receipt_raw)
        if canonical_bytes(receipt) != receipt_raw or receipt["capture_sha256"] != digest or receipt["profile"] != PROFILE:
            raise ValueError("public financial evidence receipt changed")
        bronze = load_bronze_result(layout.root, ManifestRef.model_validate(receipt["bronze_reference"]))
        if bronze.result != result or receipt["native_statements"] != native_rows:
            raise ValueError("public financial Bronze or receipt differs from pinned source replay")
        return cast(dict[str, Any], receipt)
    published = publish_bronze_result(layout=layout, result=result)
    receipt = {"format": "cninfo.financial-source-evidence-receipt.v1", "profile": PROFILE,
        "parser": PARSER, "unit_dictionary": UNIT_DICTIONARY, "capture_sha256": digest,
        "bronze_reference": published.reference.model_dump(mode="json"), "native_statement_count": len(result.rows),
        "native_statements": native_rows, "observed_at": result.observed_at.isoformat(),
        "status": "PINNED_NATIVE_EVIDENCE_STORED", "document_bodies_retained": False,
        "source_projection_replay": True, "full_pdf_offline_reparse": False,
        "correction_population_attested": False, "canonical_published": False,
        "p3_complete": False, "actionable": False, "execution_authorized": False}
    _write(folder, receipt_path.name, canonical_bytes(receipt))
    return receipt


def capture_evidence(connection: Any, root: Path, annual_metadata_sha: str, interim_metadata_sha: str) -> dict[str, Any]:
    metadata = tuple(load_metadata(root, digest) for digest in (annual_metadata_sha, interim_metadata_sha))
    return store_evidence(connection, root, capture(metadata))
