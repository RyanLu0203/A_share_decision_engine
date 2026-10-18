"""PIT event evidence sidecars over exact P3 (and optional P9) snapshots."""

from __future__ import annotations

from datetime import timedelta
from html import escape
from typing import Literal

import pyarrow as pa
import pyarrow.parquet as pq

from ashare_decision_engine.config import ProjectSettings
from ashare_decision_engine.data.announcements import AnnouncementDocumentMetadata
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.event_evidence import (
    EventClaim,
    EventEvidenceCard,
    EventEvidenceReport,
    EventEvidenceRequest,
    EventExtractionManifest,
    EventSourceManifest,
    EvidenceFileRef,
    EvidenceModel,
    EvidenceStatus,
    ExtractionResponse,
)
from ashare_decision_engine.data.event_text import ParsedEventExtraction
from ashare_decision_engine.orchestration.contracts import canonical_model_bytes
from ashare_decision_engine.orchestration.daily import (
    DailyOperationsError,
    replay_daily_decision_snapshot,
)
from ashare_decision_engine.storage.decision_snapshot import (
    LoadedDecisionInputSnapshot,
    load_decision_input_snapshot,
)
from ashare_decision_engine.storage.event_evidence import (
    get_artifact,
    load_event_extraction,
    load_event_source,
    load_model,
    put_artifact,
    source_text,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef


class EventEvidenceBundle(EvidenceModel):
    schema_version: Literal["event-evidence-bundle.v1"] = "event-evidence-bundle.v1"
    request: ManifestRef
    report: ManifestRef
    features: EvidenceFileRef
    cards: EvidenceFileRef


def run_event_evidence(
    request: EventEvidenceRequest,
    *,
    layout: LakeLayout,
    settings: ProjectSettings,
) -> ManifestRef:
    """Publish immutable evidence; never modify a daily decision or policy weight."""
    request = EventEvidenceRequest.model_validate(request.model_dump(mode="python"), strict=True)
    report = _rebuild(request, layout=layout, settings=settings)
    table = event_feature_table(report)
    buffer = pa.BufferOutputStream()
    pq.write_table(table, buffer, compression="zstd")
    bundle = EventEvidenceBundle(
        request=put_artifact(layout, "request", canonical_model_bytes(request)),
        report=put_artifact(layout, "report", canonical_model_bytes(report)),
        features=put_artifact(layout, "features", buffer.getvalue().to_pybytes()),
        cards=put_artifact(layout, "cards", render_event_cards(report)),
    )
    return put_artifact(layout, "bundle", canonical_model_bytes(bundle))


def replay_event_evidence(
    reference: ManifestRef,
    *,
    layout: LakeLayout,
    settings: ProjectSettings,
) -> EventEvidenceReport:
    """Verify all bytes and reconstruct source selection, quotes and feature rows offline."""
    bundle = load_model(layout, "bundle", reference, EventEvidenceBundle)
    request = load_model(layout, "request", bundle.request, EventEvidenceRequest)
    rebuilt = _rebuild(request, layout=layout, settings=settings)
    if get_artifact(layout, "report", bundle.report) != canonical_model_bytes(rebuilt):
        raise ValueError("event report differs from deterministic replay")
    if get_artifact(layout, "cards", bundle.cards) != render_event_cards(rebuilt):
        raise ValueError("event cards differ from deterministic replay")
    table = pq.read_table(pa.BufferReader(get_artifact(layout, "features", bundle.features)))
    if not table.equals(event_feature_table(rebuilt), check_metadata=True):
        raise ValueError("event feature table differs from deterministic replay")
    return rebuilt


def _rebuild(
    request: EventEvidenceRequest,
    *,
    layout: LakeLayout,
    settings: ProjectSettings,
) -> EventEvidenceReport:
    inputs = load_decision_input_snapshot(layout, request.decision_snapshot)
    if request.decision_time != inputs.snapshot.decision_time:
        raise ValueError("event decision time differs from the pinned P3 snapshot")
    if request.daily_snapshot is not None:
        try:
            daily = replay_daily_decision_snapshot(
                reference=request.daily_snapshot,
                layout=layout,
                settings=settings,
            )
        except DailyOperationsError as error:
            raise ValueError("pinned P9 evidence failed replay") from error
        if daily.loaded.request.decision_snapshot_reference != request.decision_snapshot:
            raise ValueError("P9 sidecar must use the same exact P3 reference")
        if daily.loaded.request.decision_time != request.decision_time:
            raise ValueError("P9 sidecar decision time mismatch")
    documents = pinned_announcements(inputs, layout=layout)
    if len(documents) > request.policy.maximum_documents:
        raise ValueError("pinned announcement scope exceeds the document limit")
    by_id = {doc.document_id: doc for doc in documents}
    sources: dict[str, tuple[ManifestRef, EventSourceManifest, bytes]] = {}
    for reference in request.sources:
        source, body = load_event_source(layout, reference, policy=request.policy)
        doc_id = source.metadata.document_id
        if doc_id not in by_id or source.metadata != by_id[doc_id]:
            raise ValueError("source is outside the exact pinned P3 announcement projection")
        if doc_id in sources:
            raise ValueError("multiple source bodies for one pinned document")
        sources[doc_id] = (reference, source, body)
    extractions: dict[str, tuple[ManifestRef, EventExtractionManifest | ParsedEventExtraction, ExtractionResponse]] = {}
    source_refs = {reference.path: doc_id for doc_id, (reference, _, _) in sources.items()}
    for reference in request.extractions:
        trace, response = load_event_extraction(layout, reference, policy=request.policy)
        extracted_doc_id = source_refs.get(trace.source.path)
        if extracted_doc_id is None or trace.source != sources[extracted_doc_id][0]:
            raise ValueError("extraction source is absent from the requested source closure")
        if extracted_doc_id in extractions:
            raise ValueError("ambiguous extraction selection for one document")
        extractions[extracted_doc_id] = (reference, trace, response)

    cards: list[EventEvidenceCard] = []
    for doc in documents:
        status: EvidenceStatus = "SOURCE_MISSING"
        available_at = max(
            doc.published_at,
            doc.pit.available_at or doc.published_at,
            doc.pit.observed_at,
            doc.pit.ingested_at,
        )
        source_ref = None
        extraction_ref = None
        response = ExtractionResponse(claims=())
        if item := sources.get(doc.document_id):
            source_ref, source, body = item
            available_at = max(available_at, source.retained_at)
            status = "EXTRACTION_MISSING"
            if source.retained_at > request.decision_time:
                status = "SOURCE_UNAVAILABLE"
            elif source_text(source, body) is None and not (
                doc.document_id in extractions
                and isinstance(extractions[doc.document_id][1], ParsedEventExtraction)
            ):
                status = "UNSUPPORTED_MEDIA"
            elif extracted := extractions.get(doc.document_id):
                extraction_ref, trace, candidate = extracted
                available_at = max(available_at, trace.generated_at, trace.recorded_at)
                if available_at > request.decision_time:
                    status = "EXTRACTION_UNAVAILABLE"
                else:
                    response = candidate
                    status = "QUOTED_RESEARCH" if response.claims else "NO_CLAIMS"
        if request.decision_time - doc.published_at > timedelta(
            hours=request.policy.maximum_age_hours,
        ):
            status = "STALE"
            response = ExtractionResponse(claims=())
        cards.append(
            EventEvidenceCard(
                document_id=doc.document_id,
                title=doc.title,
                symbols=doc.symbols,
                source_reference=doc.source_document_reference,
                document_sha256=doc.document_sha256,
                published_at=doc.published_at,
                available_at=available_at,
                relations=tuple(
                    f"{r.relation_type.value}:{r.target_document_id}" for r in doc.relations
                ),
                status=status,
                source=source_ref,
                extraction=extraction_ref,
                claims=response.claims,
            )
        )
    return EventEvidenceReport(
        request_sha256=sha256_bytes(canonical_model_bytes(request)),
        decision_time=request.decision_time,
        input_snapshot_id=inputs.snapshot.snapshot_id,
        cards=tuple(cards),
    )


def pinned_announcements(
    inputs: LoadedDecisionInputSnapshot,
    *,
    layout: LakeLayout,
) -> tuple[AnnouncementDocumentMetadata, ...]:
    inputs.require_storage_attestation(layout)
    projection = next(p for p in inputs.replay.projections if p.dataset is DatasetName.ANNOUNCEMENT)
    if not isinstance(projection.rows, tuple):
        raise ValueError("announcement projection must contain canonical metadata")
    documents = tuple(
        AnnouncementDocumentMetadata.model_validate(row.model_dump(mode="python"), strict=True)
        for row in projection.rows
    )
    return tuple(sorted(documents, key=lambda d: d.document_id))


_FEATURE_SCHEMA = pa.schema(
    [
        ("document_id", pa.string()),
        ("symbol", pa.string()),
        ("status", pa.string()),
        ("decision_time", pa.timestamp("us", tz="UTC")),
        ("published_at", pa.timestamp("us", tz="UTC")),
        ("available_at", pa.timestamp("us", tz="UTC")),
        ("document_sha256", pa.string()),
        ("event_type", pa.string()),
        ("polarity", pa.string()),
        ("confidence", pa.string()),
        ("quote", pa.string()),
        ("quote_start", pa.int64()),
        ("quote_end", pa.int64()),
        ("policy_use_authorized", pa.bool_()),
    ],
    metadata={
        b"schema_version": b"event-evidence-features.v1",
        b"interpretation": b"unverified_model_inference; not policy input",
    },
)


def event_feature_table(report: EventEvidenceReport) -> pa.Table:
    rows: list[dict[str, object]] = []
    for card in report.cards:
        for symbol in card.symbols:
            claims: list[EventClaim | None] = [
                claim for claim in card.claims if claim.symbol == symbol
            ]
            for claim in claims or [None]:
                rows.append(
                    {
                        "document_id": card.document_id,
                        "symbol": symbol,
                        "status": "NO_CLAIMS"
                        if claim is None and card.status == "QUOTED_RESEARCH"
                        else card.status,
                        "decision_time": report.decision_time,
                        "published_at": card.published_at,
                        "available_at": card.available_at,
                        "document_sha256": card.document_sha256,
                        "event_type": claim.event_type if claim else None,
                        "polarity": claim.polarity if claim else None,
                        "confidence": claim.confidence if claim else None,
                        "quote": claim.quote if claim else None,
                        "quote_start": claim.start if claim else None,
                        "quote_end": claim.end if claim else None,
                        "policy_use_authorized": False,
                    }
                )
    return pa.Table.from_pylist(rows, schema=_FEATURE_SCHEMA)


def _safe(text: str) -> str:
    result = escape(text)
    for c in "\\`*_{}[]()#+-.!|>":
        result = result.replace(c, "\\" + c)
    return result.replace("\r", " ").replace("\n", " ")


def render_event_cards(report: EventEvidenceReport) -> bytes:
    lines = [
        "# Event evidence",
        "",
        f"Decision time: {report.decision_time.isoformat()}",
        "",
        "Scope: pinned P3 disclosures only; coverage is not market completeness.",
        "Model labels are unverified interpretations; policy use is disabled.",
        "",
    ]
    if not report.cards:
        lines.append(
            "No announcements in the pinned scope; this does not prove no events occurred."
        )
    for card in report.cards:
        lines.extend(
            [
                f"## {_safe(card.document_id)}",
                "",
                _safe(card.title),
                "",
                f"Status: {card.status}",
                f"Source: {_safe(card.source_reference)}",
                f"SHA-256: {card.document_sha256}",
                f"Published: {card.published_at.isoformat()}",
                f"Evidence available: {card.available_at.isoformat()}",
                "",
            ]
        )
        for relation in card.relations:
            lines.append(f"Relation: {_safe(relation)}")
        if card.extraction is not None and "/text-extraction/" in card.extraction.path:
            lines.append("Quotes use retained PDF-derived Unicode text offsets, not original PDF bytes. "
                         "The extraction trace binds parser version, original hash and page mapping.")
        for claim in card.claims:
            lines.extend(
                [
                    f"- {_safe(claim.symbol)} / {claim.event_type} / {claim.polarity} "
                    f"/ model confidence: {claim.confidence} (unverified)",
                    f"  Quote [{claim.start}:{claim.end}]: {_safe(claim.quote)}",
                ]
            )
        lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")
