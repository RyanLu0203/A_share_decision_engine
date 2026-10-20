"""Original nonbank source retention and twelve-fact replay, without admission.

Two native document rows describe six financial statements. They do not become
twelve provider observations or complete correction-population evidence.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.config import load_settings, settings_sha256
from ashare_decision_engine.data.fundamental_metric_resources import (
    load_fundamental_metric_dictionary_resource,
)
from ashare_decision_engine.data.normalizers.cninfo_nonbank_financial import (
    DICTIONARY_FILE,
    DICTIONARY_SHA256,
    NORMALIZER,
    normalize_original_statements,
)
from ashare_decision_engine.data.providers.cninfo_financial import selected_pdf_pages
from ashare_decision_engine.data.providers.cninfo_nonbank_financial import (
    FILINGS,
    PROFILE,
    source_result,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage._decision_snapshot_io import (
    publish_immutable_bytes,
    resolve_silver_reference,
)
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.cninfo_financial_documents import PdfByteReference, _read
from ashare_decision_engine.storage.csmar_contract import _folder, _write
from ashare_decision_engine.storage.fundamental_dictionary import (
    load_fundamental_metric_dictionary,
    publish_fundamental_metric_dictionary,
)
from ashare_decision_engine.storage.fundamentals import (
    load_fundamental_fact_history,
    publish_fundamental_fact_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import load_manifest
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.silver import SilverWriteContext

DDL = """
CREATE TABLE IF NOT EXISTS csmar.public_nonbank_financial_evidence (
    capture_sha256 text PRIMARY KEY CHECK (capture_sha256 ~ '^[0-9a-f]{64}$'),
    profile text NOT NULL CHECK (profile = 'cninfo.001356-original-statements-evidence.v1'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 1048576),
    observed_at timestamptz NOT NULL,
    native_document_count integer NOT NULL CHECK (native_document_count = 2),
    stored_at timestamptz NOT NULL DEFAULT now(),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
"""
_FLAGS = ("operationally_registered", "correction_population_attested", "source_acceptance_complete",
          "p3_complete", "actionable", "execution_authorized")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _layout(root: Path) -> LakeLayout:
    return LakeLayout.from_settings(load_settings(root / "configs/default.yaml"), repo_root=root)


def _reference(digest: str) -> ManifestRef:
    ManifestRef(path="manifest.json", sha256=digest)
    return ManifestRef(path=f"_metadata/nonbank-fundamental-normalizations/sha256={digest}/manifest.json", sha256=digest)


def _facts_bytes(facts: Any) -> bytes:
    values = []
    for fact in facts:
        value = fact.model_dump(mode="json")
        value["value"] = format(fact.value.normalize(), "f")
        values.append(value)
    return canonical_bytes(sorted(values, key=canonical_bytes))


def _verify_pdf(raw: bytes, source: dict[str, Any]) -> None:
    profile = FILINGS[source["metadata"]["announcementId"]]
    if not raw.startswith(b"%PDF-") or len(raw) != profile.byte_size or _sha(raw) != profile.document_sha256:
        raise ValueError("nonbank original PDF bytes differ")
    for pair in source["selected_page_pairs"]:
        if selected_pdf_pages(raw, pair["first_page_index"]) != pair["pages"]:
            raise ValueError("nonbank full-PDF reparse differs from source pages")


def publish_original_statements(
    connection: Any, root: Path, payload: dict[str, Any], *, pdf_paths: dict[str, Path],
) -> dict[str, Any]:
    """Retain original bytes, native PostgreSQL/Bronze and current-column facts."""
    result = source_result(payload)
    raw = canonical_bytes(payload)
    if len(raw) > 1_048_576:
        raise ValueError("nonbank source evidence exceeds budget")
    capture_sha = _sha(raw)
    folder = _folder(root)
    pointer = folder / f"nonbank-financial-normalization-{capture_sha}.json"
    if pointer.exists():
        ref = ManifestRef.model_validate_json(_read(pointer, 4096))
        if ref != _reference(ref.sha256):
            raise ValueError("nonbank normalization pointer differs")
        receipt = replay_original_statements(connection, root, ref.sha256)
        if receipt["capture_sha256"] != capture_sha:
            raise ValueError("nonbank pointer selects another source")
        return receipt
    if set(pdf_paths) != set(FILINGS):
        raise ValueError("nonbank original PDF cohort differs")
    documents = {}
    for source in payload["documents"]:
        identifier = source["metadata"]["announcementId"]
        body = _read(pdf_paths[identifier], 4_194_304)
        _verify_pdf(body, source)
        documents[identifier] = body
    dictionary = load_fundamental_metric_dictionary_resource(root / "configs" / DICTIONARY_FILE, expected_sha256=DICTIONARY_SHA256)
    normalized = datetime.now(UTC)
    facts = normalize_original_statements(payload, dictionary, normalized_at=normalized)
    with connection.transaction():
        connection.execute(DDL)
        connection.execute("INSERT INTO csmar.public_nonbank_financial_evidence(capture_sha256,profile,source_bytes,observed_at,native_document_count) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                           (capture_sha, PROFILE, raw, result.observed_at, len(result.rows)))
        row = connection.execute("SELECT source_bytes,observed_at,native_document_count,profile FROM csmar.public_nonbank_financial_evidence WHERE capture_sha256=%s", (capture_sha,)).fetchone()
        if row is None or (bytes(row[0]), row[1], row[2], row[3]) != (raw, result.observed_at, 2, PROFILE):
            raise ValueError("nonbank PostgreSQL source replay differs")
    _write(folder, f"nonbank-financial-evidence-{capture_sha}.json", raw)
    layout = _layout(root)
    layout.ensure()
    pdf_refs = {}
    for identifier, body in sorted(documents.items()):
        path = f"bronze/provider=cninfo/nonbank-originals/capture_sha256={capture_sha}/document_id={identifier}/sha256={_sha(body)}.pdf"
        publish_immutable_bytes(root=layout.root, target=layout.root / path, payload=body)
        pdf_refs[identifier] = {"path": path, "sha256": _sha(body)}
    bronze = publish_bronze_result(layout=layout, result=result)
    dictionary_artifact = publish_fundamental_metric_dictionary(layout.silver, dictionary)
    settings_hash = settings_sha256(load_settings(root / "configs/default.yaml"))
    code = "working-tree." + _sha(b"".join(p.read_bytes() for p in sorted((root / "src").rglob("*.py"))))
    bronze_loaded = load_bronze_result(layout.root, bronze.reference)
    published = publish_fundamental_fact_history(layout=layout, records=facts, context=SilverWriteContext(
        run_ids=(result.request_id,), providers=("cninfo",), request_fingerprints=(result.request_fingerprint,),
        source_schema_fingerprints=(bronze_loaded.source_lineage.source_schema_fingerprint,),
        code_commit=code, config_hash=settings_hash, created_at=normalized))
    receipt = {"format": "cninfo.original-nonbank-statements-normalization.v1", "profile": PROFILE,
        "normalizer": NORMALIZER, "capture_sha256": capture_sha,
        "bronze_reference": bronze.reference.model_dump(mode="json"),
        "dictionary_reference": dictionary_artifact.reference.model_dump(mode="json"),
        "silver_reference": {"path": published.manifest_path.relative_to(layout.silver).as_posix(), "sha256": published.manifest_sha256},
        "pdf_references": pdf_refs, "native_document_count": len(result.rows), "source_statement_scope_count": 6,
        "canonical_fact_count": len(facts), "records_sha256": _sha(_facts_bytes(facts)),
        "observed_at": result.observed_at.isoformat(), "normalized_at": normalized.isoformat(),
        "code_version": code, "config_sha256": settings_hash, "canonical_published": True,
        "comparative_columns_published_as_originals": False, **{key: False for key in _FLAGS}}
    value = canonical_bytes(receipt)
    ref = _reference(_sha(value))
    publish_immutable_bytes(root=layout.root, target=layout.root / ref.path, payload=value)
    verified = replay_original_statements(connection, root, ref.sha256)
    _write(folder, pointer.name, canonical_bytes(ref.model_dump(mode="json")))
    return verified


def replay_original_statements(connection: Any, root: Path, digest: str) -> dict[str, Any]:
    """Read-only native, full-document, dictionary and typed-fact closure replay."""
    layout, ref = _layout(root), _reference(digest)
    raw = _read(layout.root / ref.path, 131_072)
    value = json.loads(raw)
    keys = {"format", "profile", "normalizer", "capture_sha256", "bronze_reference", "dictionary_reference",
        "silver_reference", "pdf_references", "native_document_count", "source_statement_scope_count",
        "canonical_fact_count", "records_sha256", "observed_at", "normalized_at", "code_version",
        "config_sha256", "canonical_published", "comparative_columns_published_as_originals", *_FLAGS}
    if (_sha(raw) != digest or canonical_bytes(value) != raw or set(value) != keys
        or value["format"] != "cninfo.original-nonbank-statements-normalization.v1"
        or value["profile"] != PROFILE or value["normalizer"] != NORMALIZER
        or value["canonical_published"] is not True
        or value["comparative_columns_published_as_originals"] is not False
        or any(value[k] is not False for k in _FLAGS)):
        raise ValueError("nonbank normalization format, identity or authority differs")
    capture_sha = value["capture_sha256"]
    ManifestRef(path="source.json", sha256=capture_sha)
    source_raw = _read(_folder(root) / f"nonbank-financial-evidence-{capture_sha}.json", 1_048_576)
    if _sha(source_raw) != capture_sha:
        raise ValueError("nonbank original source checksum differs")
    payload = json.loads(source_raw)
    if canonical_bytes(payload) != source_raw:
        raise ValueError("nonbank original source encoding differs")
    result = source_result(payload)
    row = connection.execute("SELECT source_bytes,observed_at,native_document_count,profile FROM csmar.public_nonbank_financial_evidence WHERE capture_sha256=%s", (capture_sha,)).fetchone()
    if row is None or (bytes(row[0]), row[1], row[2], row[3]) != (source_raw, result.observed_at, 2, PROFILE):
        raise ValueError("nonbank PostgreSQL original differs")
    bronze = load_bronze_result(layout.root, ManifestRef.model_validate(value["bronze_reference"]))
    if bronze.result != result or set(value["pdf_references"]) != set(FILINGS):
        raise ValueError("nonbank Bronze or PDF cohort differs")
    for source in payload["documents"]:
        identifier = source["metadata"]["announcementId"]
        pdf_ref = PdfByteReference.model_validate(value["pdf_references"][identifier])
        expected_path = f"bronze/provider=cninfo/nonbank-originals/capture_sha256={capture_sha}/document_id={identifier}/sha256={FILINGS[identifier].document_sha256}.pdf"
        if pdf_ref.path != expected_path or pdf_ref.sha256 != FILINGS[identifier].document_sha256:
            raise ValueError("nonbank PDF is outside its pinned source bundle")
        _verify_pdf(_read(layout.root / pdf_ref.path, 4_194_304), source)
    dictionary = load_fundamental_metric_dictionary(layout.silver, ManifestRef.model_validate(value["dictionary_reference"])).dictionary
    normalized = datetime.fromisoformat(value["normalized_at"])
    facts = normalize_original_statements(payload, dictionary, normalized_at=normalized)
    silver_ref = ManifestRef.model_validate(value["silver_reference"])
    silver = resolve_silver_reference(layout, silver_ref)
    loaded = load_fundamental_fact_history(silver, expected_manifest_sha256=silver_ref.sha256)
    if (_facts_bytes(facts) != _facts_bytes(loaded) or value["records_sha256"] != _sha(_facts_bytes(facts))
        or value["observed_at"] != result.observed_at.isoformat()
        or any(type(value[k]) is not int or value[k] != count for k, count in (
            ("native_document_count", 2), ("source_statement_scope_count", 6), ("canonical_fact_count", 12)))):
        raise ValueError("nonbank facts, native counts or clocks differ")
    manifest = load_manifest(silver, expected_sha256=silver_ref.sha256, verify_files=True).manifest
    if (manifest.providers != ("cninfo",) or manifest.run_ids != (result.request_id,)
        or manifest.request_fingerprints != (result.request_fingerprint,)
        or manifest.source_schema_fingerprints != (bronze.source_lineage.source_schema_fingerprint,)
        or manifest.created_at != normalized or manifest.code_commit != value["code_version"]
        or manifest.config_hash != value["config_sha256"]):
        raise ValueError("nonbank Silver source lineage differs")
    return {**value, "reference": ref.model_dump(mode="json")}
