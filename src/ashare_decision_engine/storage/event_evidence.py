"""Immutable local source bytes, extraction traces and event research bundles."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, overload

from pydantic import BaseModel

from ashare_decision_engine.data.announcements import AnnouncementDocumentMetadata
from ashare_decision_engine.data.event_evidence import (
    EXTRACTION_PROMPT,
    EventEvidencePolicy,
    EventExtractionManifest,
    EventSourceManifest,
    EvidenceFileRef,
    ExtractionResponse,
    validate_quotes,
)
from ashare_decision_engine.data.event_text import ParsedEventExtraction
from ashare_decision_engine.orchestration.contracts import canonical_model_bytes
from ashare_decision_engine.storage._decision_snapshot_io import (
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    strict_json_object,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

ArtifactKind = Literal[
    "source-body",
    "source",
    "response",
    "extraction",
    "request",
    "report",
    "features",
    "cards",
    "bundle",
    "text-document",
    "text-extraction",
    "invocation",
    "model-request",
    "model-response",
]
JsonKind = Literal["source", "response", "extraction", "request", "report", "bundle", "text-document", "text-extraction", "invocation", "model-request", "model-response"]
FileKind = Literal["source-body", "features", "cards"]
DEFAULT_POLICY = EventEvidencePolicy()
_LOCATIONS: dict[str, tuple[str, str]] = {
    "source-body": ("bronze/event_evidence", "bin"),
    "source": ("bronze/event_evidence", "json"),
    "response": ("bronze/event_evidence", "json"),
    "extraction": ("bronze/event_evidence", "json"),
    "request": ("gold/event_evidence", "json"),
    "report": ("gold/event_evidence", "json"),
    "features": ("gold/event_evidence", "parquet"),
    "cards": ("reports/event_evidence", "md"),
    "bundle": ("gold/event_evidence", "json"),
    "text-document": ("bronze/event_evidence", "json"),
    "text-extraction": ("bronze/event_evidence", "json"),
    "invocation": ("bronze/event_evidence", "json"),
    "model-request": ("bronze/event_evidence", "json"),
    "model-response": ("bronze/event_evidence", "json"),
}


@overload
def artifact_reference(kind: JsonKind, payload: bytes) -> ManifestRef: ...


@overload
def artifact_reference(kind: FileKind, payload: bytes) -> EvidenceFileRef: ...


def artifact_reference(kind: ArtifactKind, payload: bytes) -> ManifestRef | EvidenceFileRef:
    digest = sha256_bytes(payload)
    prefix, extension = _LOCATIONS[kind]
    model = ManifestRef if extension == "json" else EvidenceFileRef
    return model(path=f"{prefix}/{kind}/{digest}.{extension}", sha256=digest)


@overload
def put_artifact(layout: LakeLayout, kind: JsonKind, payload: bytes) -> ManifestRef: ...


@overload
def put_artifact(layout: LakeLayout, kind: FileKind, payload: bytes) -> EvidenceFileRef: ...


def put_artifact(
    layout: LakeLayout,
    kind: ArtifactKind,
    payload: bytes,
) -> ManifestRef | EvidenceFileRef:
    layout.ensure()
    reference = artifact_reference(kind, payload)
    publish_immutable_bytes(root=layout.root, target=layout.root / reference.path, payload=payload)
    return reference


def get_artifact(
    layout: LakeLayout,
    kind: ArtifactKind,
    reference: ManifestRef | EvidenceFileRef,
) -> bytes:
    # Validate location before touching the filesystem, including caller-forged models.
    reference = type(reference).model_validate(reference.model_dump(mode="python"), strict=True)
    prefix, extension = _LOCATIONS[kind]
    if reference.path != f"{prefix}/{kind}/{reference.sha256}.{extension}":
        raise ValueError("event artifact has a noncanonical path")
    _, payload = read_regular_file_without_symlinks(layout.root / reference.path)
    if sha256_bytes(payload) != reference.sha256:
        raise ValueError("event artifact content hash mismatch")
    return payload


def load_model[T: BaseModel](
    layout: LakeLayout,
    kind: JsonKind,
    reference: ManifestRef,
    model: type[T],
) -> T:
    payload = get_artifact(layout, kind, reference)
    strict_json_object(payload)
    parsed = model.model_validate_json(payload, strict=True)
    if canonical_model_bytes(parsed) != payload:
        raise ValueError("event artifact JSON is not canonical")
    return parsed


def retain_event_source(
    *,
    layout: LakeLayout,
    metadata: AnnouncementDocumentMetadata,
    body: bytes,
    retained_at: datetime,
    retention_basis: Literal["synthetic_fixture", "user_attested_local_research"],
    retention_reference: str,
    policy: EventEvidencePolicy = DEFAULT_POLICY,
) -> ManifestRef:
    """Import supplied bytes with separate local-retention evidence; never fetch a URL."""
    metadata = AnnouncementDocumentMetadata.model_validate(
        metadata.model_dump(mode="python"),
        strict=True,
    )
    policy = EventEvidencePolicy.model_validate(policy.model_dump(mode="python"), strict=True)
    if type(body) is not bytes or not body or len(body) > policy.maximum_source_bytes:
        raise ValueError("source body is empty or exceeds the versioned byte limit")
    if len(body) != metadata.byte_size or sha256_bytes(body) != metadata.document_sha256:
        raise ValueError("source bytes differ from the P3 document hash or size")
    source = EventSourceManifest(
        metadata=metadata,
        body=artifact_reference("source-body", body),
        retained_at=retained_at,
        retention_basis=retention_basis,
        retention_reference=retention_reference,
    )
    put_artifact(layout, "source-body", body)
    return put_artifact(layout, "source", canonical_model_bytes(source))


def load_event_source(
    layout: LakeLayout,
    reference: ManifestRef,
    *,
    policy: EventEvidencePolicy,
) -> tuple[EventSourceManifest, bytes]:
    source = load_model(layout, "source", reference, EventSourceManifest)
    body = get_artifact(layout, "source-body", source.body)
    if len(body) != source.metadata.byte_size or len(body) > policy.maximum_source_bytes:
        raise ValueError("retained source size differs from metadata or policy")
    return source, body


def source_text(source: EventSourceManifest, body: bytes) -> str | None:
    """Only literal UTF-8 text is admitted in v1; binary/PDF content is retained opaque."""
    if source.metadata.media_type != "text/plain":
        return None
    try:
        text = body.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    if not text.strip() or any(ord(c) < 32 and c not in "\n\r\t" for c in text):
        return None
    return text


def record_event_extraction(
    *,
    layout: LakeLayout,
    source_reference: ManifestRef,
    response_bytes: bytes,
    model: str,
    prompt: str,
    generated_at: datetime,
    recorded_at: datetime,
    policy: EventEvidencePolicy = DEFAULT_POLICY,
) -> ManifestRef:
    """Validate an externally produced response and persist exact bytes/provenance.

    The caller must use the versioned prompt. This adapter never invokes a model or
    executes instructions embedded in a document. Semantic labels remain unverified.
    """
    policy = EventEvidencePolicy.model_validate(policy.model_dump(mode="python"), strict=True)
    if prompt != EXTRACTION_PROMPT:
        raise ValueError("submitted prompt differs from the supported version")
    source, body = load_event_source(layout, source_reference, policy=policy)
    text = source_text(source, body)
    if text is None:
        raise ValueError("source media has no supported deterministic text parser")
    response = _parse_response(response_bytes, policy)
    validate_quotes(response, text, source.metadata.symbols)
    trace = EventExtractionManifest(
        source=source_reference,
        model=model,
        prompt=prompt,
        response=artifact_reference("response", response_bytes),
        generated_at=generated_at,
        recorded_at=recorded_at,
    )
    if trace.generated_at < source.retained_at:
        raise ValueError("extraction generation predates retained source bytes")
    put_artifact(layout, "response", response_bytes)
    return put_artifact(layout, "extraction", canonical_model_bytes(trace))


def load_event_extraction(
    layout: LakeLayout,
    reference: ManifestRef,
    *,
    policy: EventEvidencePolicy,
) -> tuple[EventExtractionManifest | ParsedEventExtraction, ExtractionResponse]:
    if reference.path.startswith("bronze/event_evidence/text-extraction/"):
        from ashare_decision_engine.storage.event_text import load_parsed_extraction

        return load_parsed_extraction(layout, reference, policy=policy)
    trace = load_model(layout, "extraction", reference, EventExtractionManifest)
    source, body = load_event_source(layout, trace.source, policy=policy)
    text = source_text(source, body)
    if text is None or trace.generated_at < source.retained_at:
        raise ValueError("extraction has invalid source text or knowledge clocks")
    response = _parse_response(get_artifact(layout, "response", trace.response), policy)
    validate_quotes(response, text, source.metadata.symbols)
    return trace, response


def _parse_response(payload: bytes, policy: EventEvidencePolicy) -> ExtractionResponse:
    if type(payload) is not bytes or len(payload) > policy.maximum_response_bytes:
        raise ValueError("extraction exceeds the versioned response byte limit")
    strict_json_object(payload)
    return ExtractionResponse.model_validate_json(payload, strict=True)
