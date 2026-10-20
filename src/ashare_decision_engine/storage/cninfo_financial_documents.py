"""Immutable full-PDF retention and bounded reparse for the original-income epoch.

This closes the raw-byte replay boundary, not the correction-population gate.
It owns no SQL rows, dataset registrations, financial facts or trading authority.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.providers import cninfo_financial as provider
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage._decision_snapshot_io import (
    publish_immutable_bytes,
    resolve_existing_root,
    validate_safe_relative_path,
)
from ashare_decision_engine.storage.cninfo_financial import load_evidence
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

POLICY: Final = "cninfo.original-income-full-pdf-replay.v1"
_PDF_LIMIT = 4_194_304


class PdfByteReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("path")
    @classmethod
    def pdf_path(cls, value: str) -> str:
        validate_safe_relative_path(value)
        if not value.endswith(".pdf"):
            raise ValueError("financial byte reference must name a PDF")
        return value


class FinancialPdfReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    document_id: str
    document_reference: PdfByteReference
    byte_size: int = Field(gt=0, le=_PDF_LIMIT)
    selected_pdf_pages: tuple[int, int]
    selected_page_texts_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class FinancialPdfReplay(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    format: Literal["cninfo.original-income-full-pdf-replay.v1"] = POLICY
    source_capture_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_reference: ManifestRef
    source_observed_at: datetime
    full_documents_retained_at: datetime
    parser: Literal["pypdf-6.19.0-layout-selected-two-pages.v1"] = "pypdf-6.19.0-layout-selected-two-pages.v1"
    documents: tuple[FinancialPdfReference, ...]
    native_statement_count: Literal[2] = 2
    full_pdf_offline_reparse: Literal[True] = True
    full_document_semantic_review_attested: Literal[False] = False
    correction_population_attested: Literal[False] = False
    source_acceptance_complete: Literal[False] = False
    canonical_published: Literal[False] = False
    operationally_registered: Literal[False] = False
    historical_availability_backfilled: Literal[False] = False
    p3_complete: Literal[False] = False
    actionable: Literal[False] = False
    execution_authorized: Literal[False] = False

    @field_validator("source_observed_at", "full_documents_retained_at")
    @classmethod
    def observed_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
            raise ValueError("document replay clocks must be observed UTC")
        if value > datetime.now(UTC):
            raise ValueError("document replay clock is in the future")
        return value


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _layout(root: Path) -> LakeLayout:
    return LakeLayout.from_settings(load_settings(root / "configs/default.yaml"), repo_root=root)


def _read(path: Path, limit: int) -> bytes:
    """Bound reads before allocation and reject links, devices and changing files."""
    path = path.absolute()
    resolve_existing_root(path.parent)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
            raise ValueError("financial document is not a bounded regular file")
        raw = handle.read(limit + 1)
        after = os.fstat(handle.fileno())
    if len(raw) != before.st_size or before.st_size != after.st_size or len(raw) > limit:
        raise ValueError("financial document changed during its bounded read")
    return raw


def _bundle_path(source_sha: str) -> str:
    # ManifestRef validates the digest before it can become a path component.
    ManifestRef(path="source.json", sha256=source_sha)
    return f"bronze/provider=cninfo/financial-document-sources/capture_sha256={source_sha}"


def _reference(replay_sha: str) -> ManifestRef:
    ManifestRef(path="manifest.json", sha256=replay_sha)
    return ManifestRef(
        path=f"_metadata/financial-document-replays/provider=cninfo/replay_sha256={replay_sha}/manifest.json",
        sha256=replay_sha,
    )


def _pdf(
    raw: bytes, source: dict[str, Any], source_sha: str,
) -> FinancialPdfReference:
    identifier = source["metadata"]["selected_announcement_id"]
    profile = provider.FILINGS[identifier]
    if (
        not raw.startswith(b"%PDF-") or len(raw) != profile.byte_size
        or _sha(raw) != profile.document_sha256
    ):
        raise ValueError("full financial PDF differs from the pinned original")
    pages = provider.selected_pdf_pages(raw, profile.first_page_index)
    provider.table_values(pages, profile)
    if pages != source["selected_pages"]:
        raise ValueError("full PDF reparse differs from captured table evidence")
    return FinancialPdfReference(
        document_id=identifier,
        document_reference=PdfByteReference(
            path=f"{_bundle_path(source_sha)}/document_id={identifier}/sha256={_sha(raw)}.pdf",
            sha256=_sha(raw),
        ),
        byte_size=len(raw),
        selected_pdf_pages=(profile.first_page_index + 1, profile.first_page_index + 2),
        selected_page_texts_sha256=_sha(canonical_bytes(pages)),
    )


def _build(
    payload: dict[str, Any], documents: tuple[FinancialPdfReference, ...], retained: datetime,
) -> FinancialPdfReplay:
    result = provider.source_result(payload)
    source_sha = _sha(canonical_bytes(payload))
    if retained < result.observed_at:
        raise ValueError("full-document retention precedes source observation")
    return FinancialPdfReplay(
        source_capture_sha256=source_sha,
        source_reference=ManifestRef(path=f"{_bundle_path(source_sha)}/source.json", sha256=source_sha),
        source_observed_at=result.observed_at,
        full_documents_retained_at=retained,
        documents=documents,
    )


def _bytes(value: FinancialPdfReplay) -> bytes:
    return canonical_bytes(value.model_dump(mode="json"))


def _decode(raw: bytes) -> FinancialPdfReplay:
    value = FinancialPdfReplay.model_validate_json(raw)
    if _bytes(value) != raw:
        raise ValueError("financial PDF replay manifest is not canonical")
    return value


def _verify(layout: LakeLayout, value: FinancialPdfReplay) -> None:
    source_sha = value.source_capture_sha256
    expected_source = ManifestRef(path=f"{_bundle_path(source_sha)}/source.json", sha256=source_sha)
    if value.source_reference != expected_source:
        raise ValueError("financial PDF source reference is outside its exact bundle")
    raw = _read(layout.root / expected_source.path, 1_048_576)
    if _sha(raw) != source_sha:
        raise ValueError("retained native financial evidence changed")
    # The production decoder checks all metadata, source identities, native
    # counts, table semantics and original acquisition clocks before PDF reads.
    payload = json.loads(raw)
    provider.source_result(payload)
    if canonical_bytes(payload) != raw:
        raise ValueError("retained financial source bytes are not canonical")
    sources = {d["metadata"]["selected_announcement_id"]: d for d in payload["documents"]}
    if tuple(x.document_id for x in value.documents) != tuple(sorted(sources)):
        raise ValueError("financial PDF cohort is missing, duplicated or reordered")
    documents = []
    for old in value.documents:
        profile = provider.FILINGS[old.document_id]
        expected_path = f"{_bundle_path(source_sha)}/document_id={old.document_id}/sha256={profile.document_sha256}.pdf"
        if old.document_reference != PdfByteReference(path=expected_path, sha256=profile.document_sha256):
            raise ValueError("financial PDF reference differs from its pinned source")
        body = _read(layout.root / expected_path, _PDF_LIMIT)
        documents.append(_pdf(body, sources[old.document_id], source_sha))
    expected = _build(payload, tuple(documents), value.full_documents_retained_at)
    if value != expected:
        raise ValueError("financial PDF counts, clocks, authority or parser evidence changed")


def replay_full_documents(root: Path, replay_sha: str) -> dict[str, Any]:
    """Read-only full original-byte and isolated selected-table reparse."""
    layout = _layout(root)
    ref = _reference(replay_sha)
    raw = _read(layout.root / ref.path, 65_536)
    if _sha(raw) != ref.sha256:
        raise ValueError("financial PDF replay manifest checksum differs")
    value = _decode(raw)
    origin = layout.root / _bundle_path(value.source_capture_sha256) / "retention.json"
    if _read(origin, 65_536) != raw:
        raise ValueError("financial PDF first-retention identity changed")
    _verify(layout, value)
    return {**value.model_dump(mode="json"), "reference": ref.model_dump(mode="json")}


def archive_full_documents(
    root: Path, source_sha: str, annual_pdf: Path, interim_pdf: Path,
) -> dict[str, Any]:
    """Retain both reviewed original PDFs; never fetch, register or normalize."""
    payload = load_evidence(root, source_sha)
    provider.source_result(payload)
    sources = {d["metadata"]["selected_announcement_id"]: d for d in payload["documents"]}
    identifiers = sorted(sources)
    inputs = (annual_pdf, interim_pdf)
    bodies = tuple(_read(path, _PDF_LIMIT) for path in inputs)
    documents = tuple(_pdf(body, sources[i], source_sha) for i, body in zip(identifiers, bodies, strict=True))
    # Both files and their reparsed table evidence pass before any durable write.
    layout = _layout(root)
    origin = layout.root / _bundle_path(source_sha) / "retention.json"
    if origin.exists() or origin.is_symlink():
        value = _decode(_read(origin, 65_536))
        if value != _build(payload, documents, value.full_documents_retained_at):
            raise ValueError("financial PDF first-retention bundle differs")
        _verify(layout, value)
    else:
        value = _build(payload, documents, datetime.now(UTC))
        layout.ensure()
        source = canonical_bytes(payload)
        publish_immutable_bytes(root=layout.root, target=layout.root / value.source_reference.path, payload=source)
        for reference, body in zip(documents, bodies, strict=True):
            publish_immutable_bytes(root=layout.root, target=layout.root / reference.document_reference.path, payload=body)
        publish_immutable_bytes(root=layout.root, target=origin, payload=_bytes(value))
    raw = _bytes(value)
    ref = _reference(_sha(raw))
    publish_immutable_bytes(root=layout.root, target=layout.root / ref.path, payload=raw)
    return replay_full_documents(root, ref.sha256)
