"""Immutable, source-backed announcement metadata and pure PIT resolution.

The contract deliberately stores no announcement body, extracted quote, summary,
sentiment, event score, or LLM output.  A document hash is admissible only when it
was computed from bytes actually retrieved from an authoritative source; hashing a
URL, title, or locally constructed metadata envelope does not satisfy this contract.

Published exchange disclosures are immutable documents.  A correction, supplement,
superseding notice, or cancellation of an announced action is therefore a new
document with an explicit relation to an older document.  Relations and later source
visibility evidence never erase the older document from a historical result.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from itertools import pairwise
from typing import Annotated, Any, Final, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)

ANNOUNCEMENT_METADATA_SCHEMA_VERSION: Final[
    Literal["announcement_document_metadata.v1"]
] = "announcement_document_metadata.v1"
ANNOUNCEMENT_DOCUMENT_HASH_BASIS: Final[
    Literal["retrieved_authoritative_document_bytes"]
] = "retrieved_authoritative_document_bytes"
ANNOUNCEMENT_ATTACHMENT_HASH_BASIS: Final[
    Literal["retrieved_authoritative_attachment_bytes"]
] = "retrieved_authoritative_attachment_bytes"
ANNOUNCEMENT_STATUS_HASH_BASIS: Final[
    Literal["retrieved_authoritative_status_evidence_bytes"]
] = "retrieved_authoritative_status_evidence_bytes"
ANNOUNCEMENT_STATUS_TIME_BASIS: Final[
    Literal["first_observed_at_authoritative_source"]
] = "first_observed_at_authoritative_source"
ANNOUNCEMENT_RELATION_ASSERTION_BASIS: Final[Literal["source_explicit"]] = (
    "source_explicit"
)
ANNOUNCEMENT_RETENTION_POLICY: Final[
    Literal["metadata_hash_reference_only"]
] = "metadata_hash_reference_only"

_CANONICAL_SYMBOL = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_CANONICAL_IDENTIFIER = re.compile(
    r"^(?:sse|szse|bse|cninfo):[A-Za-z0-9][A-Za-z0-9._:/-]{0,190}$"
)
_SOURCE_IDENTIFIER = re.compile(r"^[^\s\x00-\x1f\x7f]{1,256}$")
_ATTACHMENT_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_TYPE = re.compile(
    r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$"
)
_SHANGHAI = ZoneInfo("Asia/Shanghai")


class AnnouncementAuthority(StrEnum):
    """Authoritative A-share disclosure venues admitted by schema v1."""

    SSE = "sse"
    SZSE = "szse"
    BSE = "bse"
    CNINFO = "cninfo"


_AUTHORITY_HOST_SUFFIXES: Final[dict[AnnouncementAuthority, tuple[str, ...]]] = {
    AnnouncementAuthority.SSE: ("sse.com.cn",),
    AnnouncementAuthority.SZSE: ("szse.cn",),
    AnnouncementAuthority.BSE: ("bse.cn",),
    AnnouncementAuthority.CNINFO: ("cninfo.com.cn",),
}


class AnnouncementCategory(StrEnum):
    """Small canonical taxonomy for authoritative issuer disclosures."""

    PERIODIC_REPORT = "periodic_report"
    EARNINGS_FORECAST = "earnings_forecast"
    CORPORATE_ACTION = "corporate_action"
    CAPITAL_FINANCING = "capital_financing"
    MAJOR_TRANSACTION = "major_transaction"
    GOVERNANCE = "governance"
    OWNERSHIP_CHANGE = "ownership_change"
    SHARE_PLEDGE = "share_pledge"
    LITIGATION_REGULATORY = "litigation_regulatory"
    RISK_WARNING = "risk_warning"
    TRADING_STATUS = "trading_status"
    OTHER_OFFICIAL_DISCLOSURE = "other_official_disclosure"


class AnnouncementLanguage(StrEnum):
    """Canonical BCP-47 language tags used by the v1 metadata boundary."""

    SIMPLIFIED_CHINESE = "zh-CN"
    ENGLISH = "en"
    MULTIPLE = "mul"


class AnnouncementRelationType(StrEnum):
    """A relation asserted by a newly published authoritative document."""

    CORRECTS = "corrects"
    SUPPLEMENTS = "supplements"
    SUPERSEDES = "supersedes"
    CANCELS_ACTION = "cancels_action"


class AnnouncementPublicationTimeBasis(StrEnum):
    """Precision supplied by the authoritative source."""

    SOURCE_TIMESTAMP = "source_timestamp"
    SOURCE_DATE_END_OF_DAY = "source_date_end_of_day"


class AnnouncementSourceStatus(StrEnum):
    """Observed official-source visibility; never a document tombstone."""

    SOURCE_UNAVAILABLE = "source_unavailable"
    SOURCE_RESTORED = "source_restored"


class AnnouncementDocumentRelation(BaseModel):
    """Typed relation carried by the source document that asserts it."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    relation_type: AnnouncementRelationType
    target_document_id: Annotated[str, Field(pattern=_CANONICAL_IDENTIFIER.pattern)]
    assertion_basis: Literal["source_explicit"] = (
        ANNOUNCEMENT_RELATION_ASSERTION_BASIS
    )

    @field_validator("target_document_id", mode="before")
    @classmethod
    def strip_target_document_id(cls, value: Any) -> Any:
        return _strip_nonblank_text(value, field_name="target_document_id")


class AnnouncementAttachmentEvidence(BaseModel):
    """Hash-only evidence for bytes retrieved from one official attachment."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    attachment_id: Annotated[str, Field(pattern=_ATTACHMENT_IDENTIFIER.pattern)]
    source_reference: Annotated[str, Field(min_length=1, max_length=2048)]
    content_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]
    hash_basis: Literal["retrieved_authoritative_attachment_bytes"] = (
        ANNOUNCEMENT_ATTACHMENT_HASH_BASIS
    )
    media_type: Annotated[str, Field(pattern=_MEDIA_TYPE.pattern)]
    byte_size: Annotated[StrictInt, Field(gt=0)]

    @field_validator("attachment_id", "source_reference", "media_type", mode="before")
    @classmethod
    def strip_text(cls, value: Any, info: ValidationInfo) -> Any:
        return _strip_nonblank_text(value, field_name=info.field_name or "text")


class AnnouncementSourceStatusEvidence(BaseModel):
    """Immutable evidence that an official source hid or restored a document.

    This is nested under the document whose source visibility it describes.  It
    never changes whether the document was historically published and never
    authorizes deleting the document metadata or its relations.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    status_evidence_id: Annotated[str, Field(pattern=_CANONICAL_IDENTIFIER.pattern)]
    status: AnnouncementSourceStatus
    source_reference: Annotated[str, Field(min_length=1, max_length=2048)]
    evidence_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]
    hash_basis: Literal["retrieved_authoritative_status_evidence_bytes"] = (
        ANNOUNCEMENT_STATUS_HASH_BASIS
    )
    first_observed_at: datetime
    time_basis: Literal["first_observed_at_authoritative_source"] = (
        ANNOUNCEMENT_STATUS_TIME_BASIS
    )
    pit: PITMetadata

    @field_validator("status_evidence_id", "source_reference", mode="before")
    @classmethod
    def strip_text(cls, value: Any, info: ValidationInfo) -> Any:
        return _strip_nonblank_text(value, field_name=info.field_name or "text")

    @field_validator("first_observed_at")
    @classmethod
    def normalize_first_observed_at(cls, value: datetime) -> datetime:
        return _normalize_aware_utc(value, field_name="first_observed_at")

    @model_validator(mode="after")
    def validate_identity_and_clocks(self) -> Self:
        if self.pit.source_record_id != self.status_evidence_id:
            raise ValueError(
                "status pit.source_record_id must equal status_evidence_id"
            )
        if self.pit.revision_id is not None:
            raise ValueError("status evidence is immutable and requires pit.revision_id=None")
        if self.pit.event_time != self.first_observed_at:
            raise ValueError(
                "status pit.event_time must equal first_observed_at"
            )
        if self.pit.available_at != self.first_observed_at:
            raise ValueError(
                "status pit.available_at must equal first_observed_at"
            )
        if self.pit.observed_at != self.first_observed_at:
            raise ValueError(
                "status pit.observed_at must equal first_observed_at"
            )
        if self.pit.source_updated_at is not None:
            raise ValueError(
                "first-observed source status requires pit.source_updated_at=None"
            )
        return self


class AnnouncementDocumentMetadata(BaseModel):
    """One immutable official document row with ordered nested evidence.

    ``document_sha256`` is the SHA-256 of the actual official document bytes
    obtained by the ingestion process.  It is not a hash of the URL, title, or
    this metadata model.  The model intentionally has no field capable of
    storing the document body or a derived investment signal.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    schema_version: Literal["announcement_document_metadata.v1"] = (
        ANNOUNCEMENT_METADATA_SCHEMA_VERSION
    )
    document_id: Annotated[str, Field(pattern=_CANONICAL_IDENTIFIER.pattern)]
    source_announcement_id: Annotated[
        str,
        Field(min_length=1, max_length=256, pattern=_SOURCE_IDENTIFIER.pattern),
    ]
    authority: AnnouncementAuthority
    symbols: Annotated[tuple[str, ...], Field(min_length=1)]
    category: AnnouncementCategory
    source_document_type_raw: Annotated[str, Field(min_length=1, max_length=256)]
    language: AnnouncementLanguage
    title: Annotated[str, Field(min_length=1, max_length=512)]
    source_document_reference: Annotated[str, Field(min_length=1, max_length=2048)]
    document_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]
    document_hash_basis: Literal["retrieved_authoritative_document_bytes"] = (
        ANNOUNCEMENT_DOCUMENT_HASH_BASIS
    )
    retention_policy: Literal["metadata_hash_reference_only"] = (
        ANNOUNCEMENT_RETENTION_POLICY
    )
    media_type: Annotated[str, Field(pattern=_MEDIA_TYPE.pattern)]
    byte_size: Annotated[StrictInt, Field(gt=0)]
    attachments: tuple[AnnouncementAttachmentEvidence, ...] = ()
    relations: tuple[AnnouncementDocumentRelation, ...] = ()
    source_status_evidence: tuple[AnnouncementSourceStatusEvidence, ...] = ()
    published_at: datetime
    publication_time_basis: AnnouncementPublicationTimeBasis
    pit: PITMetadata

    @field_validator(
        "document_id",
        "source_announcement_id",
        "source_document_type_raw",
        "title",
        "source_document_reference",
        "media_type",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: Any, info: ValidationInfo) -> Any:
        return _strip_nonblank_text(value, field_name=info.field_name or "text")

    @field_validator("symbols", mode="before")
    @classmethod
    def validate_symbols(cls, value: Any, info: ValidationInfo) -> Any:
        if info.mode == "json" and isinstance(value, list):
            value = tuple(value)
        if not isinstance(value, tuple):
            return value
        if not value:
            raise ValueError("symbols must not be empty")
        if any(type(symbol) is not str or _CANONICAL_SYMBOL.fullmatch(symbol) is None for symbol in value):
            raise ValueError("symbols must contain only canonical A-share symbols")
        if len(value) != len(set(value)):
            raise ValueError("symbols must be unique")
        if value != tuple(sorted(value)):
            raise ValueError("symbols must be in canonical ascending order")
        return value

    @field_validator("published_at")
    @classmethod
    def normalize_published_at(cls, value: datetime) -> datetime:
        return _normalize_aware_utc(value, field_name="published_at")

    @model_validator(mode="after")
    def validate_document_and_nested_evidence(self) -> Self:
        expected_prefix = f"{self.authority.value}:"
        if not self.document_id.startswith(expected_prefix):
            raise ValueError("document_id must be namespaced by authority")
        _validate_authoritative_reference(
            self.source_document_reference,
            authority=self.authority,
            field_name="source_document_reference",
        )

        attachment_order = tuple(
            sorted(self.attachments, key=lambda item: item.attachment_id)
        )
        if self.attachments != attachment_order:
            raise ValueError("attachments must be ordered by attachment_id")
        attachment_ids = tuple(item.attachment_id for item in self.attachments)
        attachment_references = tuple(
            item.source_reference for item in self.attachments
        )
        if len(attachment_ids) != len(set(attachment_ids)):
            raise ValueError("attachment_id values must be unique")
        if len(attachment_references) != len(set(attachment_references)):
            raise ValueError("attachment source references must be unique")
        for attachment in self.attachments:
            _validate_authoritative_reference(
                attachment.source_reference,
                authority=self.authority,
                field_name="attachment.source_reference",
            )

        relation_order = tuple(
            sorted(
                self.relations,
                key=lambda item: (item.relation_type.value, item.target_document_id),
            )
        )
        if self.relations != relation_order:
            raise ValueError("relations must be in canonical relation/target order")
        relation_targets = tuple(item.target_document_id for item in self.relations)
        if len(relation_targets) != len(set(relation_targets)):
            raise ValueError("one document may assert at most one relation per target")
        if self.document_id in relation_targets:
            raise ValueError("a document cannot relate to itself")

        status_order = tuple(
            sorted(
                self.source_status_evidence,
                key=_source_status_sort_key,
            )
        )
        if self.source_status_evidence != status_order:
            raise ValueError("source_status_evidence must be in canonical PIT order")
        status_ids = tuple(
            item.status_evidence_id for item in self.source_status_evidence
        )
        if len(status_ids) != len(set(status_ids)):
            raise ValueError("status_evidence_id values must be unique")
        for status_evidence in self.source_status_evidence:
            if not status_evidence.status_evidence_id.startswith(expected_prefix):
                raise ValueError("status_evidence_id must be namespaced by authority")
            if status_evidence.pit.provider != self.pit.provider:
                raise ValueError(
                    "nested status evidence provider must match document provider"
                )
            if status_evidence.first_observed_at < self.published_at:
                raise ValueError(
                    "source status first observation cannot predate document publication"
                )
            _validate_authoritative_reference(
                status_evidence.source_reference,
                authority=self.authority,
                field_name="status.source_reference",
            )

        if self.pit.source_record_id != self.document_id:
            raise ValueError("pit.source_record_id must equal document_id")
        if self.pit.revision_id is not None:
            raise ValueError("published documents are immutable and require pit.revision_id=None")
        _validate_publication_clocks(
            published_at=self.published_at,
            publication_time_basis=self.publication_time_basis,
            pit=self.pit,
            subject="document",
        )
        return self

    @property
    def primary_key(self) -> str:
        """Return the globally namespaced immutable document identity."""

        return self.document_id


def validate_announcement_metadata_history(
    records: Iterable[AnnouncementDocumentMetadata],
) -> QualityReport:
    """Validate one complete immutable document corpus without PIT selection."""

    materialized = tuple(records)
    issues: list[QualityIssue] = []
    if not materialized:
        issues.append(
            _issue(
                "EMPTY_DATASET",
                "announcement metadata history must not be empty",
            )
        )

    canonical_records: list[AnnouncementDocumentMetadata] = []
    for candidate in materialized:
        canonical, validation_issues = _defensively_revalidate_record(candidate)
        issues.extend(validation_issues)
        if canonical is not None:
            canonical_records.append(canonical)

    by_document_id: dict[str, list[AnnouncementDocumentMetadata]] = defaultdict(list)
    by_source_identity: dict[
        tuple[AnnouncementAuthority, str],
        list[AnnouncementDocumentMetadata],
    ] = defaultdict(list)
    by_reference: dict[str, list[AnnouncementDocumentMetadata]] = defaultdict(list)
    by_authoritative_object_reference: dict[
        str,
        list[tuple[str, str, str, int]],
    ] = defaultdict(list)
    for record in canonical_records:
        by_document_id[record.document_id].append(record)
        by_source_identity[(record.authority, record.source_announcement_id)].append(
            record
        )
        by_reference[record.source_document_reference].append(record)
        by_authoritative_object_reference[record.source_document_reference].append(
            (
                f"document:{record.document_id}",
                record.document_sha256,
                record.media_type,
                record.byte_size,
            )
        )
        for attachment in record.attachments:
            by_authoritative_object_reference[attachment.source_reference].append(
                (
                    f"attachment:{record.document_id}:{attachment.attachment_id}",
                    attachment.content_sha256,
                    attachment.media_type,
                    attachment.byte_size,
                )
            )
        if record.pit.available_at is None:
            issues.append(
                _issue(
                    "MISSING_AVAILABLE_AT",
                    "announcement document has no conservative availability timestamp",
                    record.document_id,
                )
            )
        issues.extend(_validate_nested_status_history(record))

    for document_id in sorted(by_document_id):
        duplicates = by_document_id[document_id]
        if len(duplicates) <= 1:
            continue
        code = (
            "DUPLICATE_PRIMARY_KEY"
            if len({_document_fingerprint(record) for record in duplicates}) == 1
            else "CONFLICTING_DOCUMENT_ID"
        )
        message = (
            "duplicate immutable announcement document primary key"
            if code == "DUPLICATE_PRIMARY_KEY"
            else "one document_id maps to conflicting immutable metadata"
        )
        issues.append(_issue(code, message, document_id))
        authorities = {record.authority for record in duplicates}
        providers = {record.pit.provider for record in duplicates}
        if len(authorities) > 1:
            issues.append(
                _issue(
                    "DOCUMENT_AUTHORITY_DRIFT",
                    "one document identity cannot change authoritative source",
                    document_id,
                    *(authority.value for authority in sorted(authorities, key=lambda item: item.value)),
                )
            )
        if len(providers) > 1:
            issues.append(
                _issue(
                    "DOCUMENT_PROVIDER_DRIFT",
                    "one document identity cannot change ingestion provider",
                    document_id,
                    *sorted(providers),
                )
            )

    for source_identity in sorted(
        by_source_identity,
        key=lambda item: (item[0].value, item[1]),
    ):
        documents = by_source_identity[source_identity]
        document_ids = tuple(sorted({record.document_id for record in documents}))
        if len(document_ids) > 1:
            issues.append(
                _issue(
                    "SOURCE_ANNOUNCEMENT_ID_CONFLICT",
                    "one authority/source announcement ID maps to multiple documents",
                    source_identity[0].value,
                    source_identity[1],
                    *document_ids,
                )
            )

    for source_reference in sorted(by_reference):
        documents = by_reference[source_reference]
        document_ids = tuple(sorted({record.document_id for record in documents}))
        if len(document_ids) > 1:
            issues.append(
                _issue(
                    "SOURCE_REFERENCE_REUSED",
                    "one authoritative document reference maps to multiple document IDs",
                    source_reference,
                    *document_ids,
                )
            )

    for source_reference in sorted(by_authoritative_object_reference):
        observations = by_authoritative_object_reference[source_reference]
        byte_evidence = {
            (content_sha256, media_type, byte_size)
            for _, content_sha256, media_type, byte_size in observations
        }
        if len(byte_evidence) > 1:
            issues.append(
                _issue(
                    "AUTHORITATIVE_REFERENCE_EVIDENCE_CONFLICT",
                    "one authoritative object reference has conflicting byte evidence",
                    source_reference,
                    *(sorted(owner for owner, *_ in observations)),
                )
            )

    unique_records = {
        document_id: records_for_id[0]
        for document_id, records_for_id in by_document_id.items()
        if len(records_for_id) == 1
    }
    issues.extend(_validate_document_relations(unique_records))

    return QualityReport(
        dataset=DatasetName.ANNOUNCEMENT,
        row_count=len(materialized),
        issues=tuple(sorted(issues, key=_issue_sort_key)),
    )


def announcement_metadata_at(
    records: Iterable[AnnouncementDocumentMetadata],
    decision_time: datetime,
    *,
    symbols: Iterable[str] | None = None,
) -> tuple[AnnouncementDocumentMetadata, ...]:
    """Return documents and nested status evidence visible by ``decision_time``.

    Both ``published_at`` and ``pit.available_at`` are hard eligibility cutoffs.
    Every eligible immutable document remains in the result after a correction,
    supplement, superseding notice, cancellation-of-action notice, or source
    unavailability observation.  Future nested source-status evidence is removed
    from the returned projection so it cannot leak through model serialization.
    """

    normalized_decision_time = _normalize_aware_utc(
        decision_time,
        field_name="decision_time",
    )
    normalized_symbols = _materialize_symbols(symbols)
    materialized = tuple(records)
    report = validate_announcement_metadata_history(materialized)
    report.raise_for_errors()
    canonical_records = tuple(
        AnnouncementDocumentMetadata.model_validate(
            record.model_dump(mode="python", warnings=False)
        )
        for record in materialized
    )

    selected: list[AnnouncementDocumentMetadata] = []
    for record in canonical_records:
        available_at = record.pit.available_at
        if (
            record.published_at > normalized_decision_time
            or available_at is None
            or available_at > normalized_decision_time
        ):
            continue
        if normalized_symbols is not None and not set(record.symbols).intersection(
            normalized_symbols
        ):
            continue
        visible_status = tuple(
            status
            for status in record.source_status_evidence
            if status.first_observed_at <= normalized_decision_time
            and status.pit.available_at is not None
            and status.pit.available_at <= normalized_decision_time
        )
        payload = record.model_dump(mode="python", warnings=False)
        payload["source_status_evidence"] = visible_status
        selected.append(AnnouncementDocumentMetadata.model_validate(payload))

    return tuple(sorted(selected, key=_document_sort_key))


def _validate_nested_status_history(
    record: AnnouncementDocumentMetadata,
) -> tuple[QualityIssue, ...]:
    issues: list[QualityIssue] = []
    statuses = record.source_status_evidence
    for status in statuses:
        if status.pit.available_at is None:
            issues.append(
                _issue(
                    "MISSING_STATUS_AVAILABLE_AT",
                    "source status evidence has no conservative availability timestamp",
                    record.document_id,
                    status.status_evidence_id,
                )
            )

    for previous, current in pairwise(statuses):
        if previous.status is current.status:
            issues.append(
                _issue(
                    "REPEATED_SOURCE_STATUS",
                    "source availability evidence must alternate unavailable/restored",
                    record.document_id,
                    previous.status_evidence_id,
                    current.status_evidence_id,
                )
            )
        previous_available = previous.pit.available_at
        current_available = current.pit.available_at
        if (
            previous_available is not None
            and current_available is not None
            and current_available <= previous_available
        ):
            issues.append(
                _issue(
                    "SOURCE_STATUS_TIME_CONFLICT",
                    "source status evidence availability must increase strictly",
                    record.document_id,
                    previous.status_evidence_id,
                    current.status_evidence_id,
                )
            )

    if statuses and statuses[0].status is not AnnouncementSourceStatus.SOURCE_UNAVAILABLE:
        issues.append(
            _issue(
                "INVALID_INITIAL_SOURCE_STATUS",
                "the first exceptional source status must be source_unavailable",
                record.document_id,
                statuses[0].status_evidence_id,
            )
        )
    return tuple(issues)


def _validate_document_relations(
    records_by_id: dict[str, AnnouncementDocumentMetadata],
) -> tuple[QualityIssue, ...]:
    issues: list[QualityIssue] = []
    graph: dict[str, set[str]] = defaultdict(set)
    for document_id in sorted(records_by_id):
        record = records_by_id[document_id]
        for relation in record.relations:
            target = records_by_id.get(relation.target_document_id)
            relation_key = (
                document_id,
                relation.relation_type.value,
                relation.target_document_id,
            )
            if target is None:
                issues.append(
                    _issue(
                        "RELATION_TARGET_MISSING",
                        "announcement relation target is absent from the supplied corpus",
                        *relation_key,
                    )
                )
                continue
            graph[document_id].add(target.document_id)
            if not set(record.symbols).intersection(target.symbols):
                issues.append(
                    _issue(
                        "RELATION_SYMBOL_SCOPE_MISMATCH",
                        "related announcement documents must share a canonical symbol",
                        *relation_key,
                    )
                )
            target_available_at = target.pit.available_at
            source_available_at = record.pit.available_at
            if target.published_at > record.published_at:
                issues.append(
                    _issue(
                        "RELATION_TARGET_PUBLISHED_LATER",
                        "a document cannot relate to a document published later",
                        *relation_key,
                    )
                )
            if (
                target_available_at is not None
                and source_available_at is not None
                and target_available_at > source_available_at
            ):
                issues.append(
                    _issue(
                        "RELATION_TARGET_AVAILABLE_LATER",
                        "relation target must be PIT-available no later than its source",
                        *relation_key,
                    )
                )

    cycle = _first_relation_cycle(graph)
    if cycle is not None:
        issues.append(
            _issue(
                "RELATION_CYCLE",
                "announcement document relations must form an acyclic graph",
                *cycle,
            )
        )
    return tuple(issues)


def _first_relation_cycle(graph: dict[str, set[str]]) -> tuple[str, ...] | None:
    visited: set[str] = set()
    active: set[str] = set()
    path: list[str] = []

    def visit(node: str) -> tuple[str, ...] | None:
        if node in active:
            cycle_start = path.index(node)
            return (*path[cycle_start:], node)
        if node in visited:
            return None
        active.add(node)
        path.append(node)
        for target in sorted(graph.get(node, ())):
            cycle = visit(target)
            if cycle is not None:
                return cycle
        path.pop()
        active.remove(node)
        visited.add(node)
        return None

    for node in sorted(graph):
        cycle = visit(node)
        if cycle is not None:
            return cycle
    return None


def _defensively_revalidate_record(
    candidate: object,
) -> tuple[AnnouncementDocumentMetadata | None, tuple[QualityIssue, ...]]:
    if type(candidate) is not AnnouncementDocumentMetadata:
        return None, (
            _issue(
                "INVALID_ANNOUNCEMENT_RECORD",
                "history contains an object that is not AnnouncementDocumentMetadata",
            ),
        )
    record_key = _defensive_document_key(candidate)
    try:
        canonical = AnnouncementDocumentMetadata.model_validate(
            candidate.model_dump(mode="python", warnings=False)
        )
    except (AttributeError, TypeError, ValidationError, ValueError) as error:
        return None, (
            _issue(
                _validation_error_code(error),
                "announcement record failed defensive model revalidation",
                record_key,
            ),
        )
    return canonical, ()


def _validation_error_code(error: Exception) -> str:
    message = str(error)
    if "source_record_id must equal" in message:
        return "SOURCE_RECORD_ID_MISMATCH"
    if "revision_id=None" in message:
        return "UNSUPPORTED_DOCUMENT_REVISION"
    if "event_time must equal published_at" in message:
        return "PUBLICATION_EVENT_TIME_MISMATCH"
    if "available_at cannot precede published_at" in message:
        return "PUBLISHED_AFTER_AVAILABILITY"
    if "source_updated_at cannot be later than available_at" in message:
        return "SOURCE_UPDATED_AFTER_AVAILABILITY"
    if "source_date_end_of_day" in message:
        return "INVALID_PUBLICATION_TIME_BASIS"
    if (
        "does not match the declared authority" in message
        or "namespaced by authority" in message
        or "matching authority-native scheme" in message
        or "authoritative hostname" in message
    ):
        return "INVALID_AUTHORITY_EVIDENCE"
    return "INVALID_ANNOUNCEMENT_RECORD"


def _validate_publication_clocks(
    *,
    published_at: datetime,
    publication_time_basis: AnnouncementPublicationTimeBasis,
    pit: PITMetadata,
    subject: str,
) -> None:
    if pit.event_time != published_at:
        raise ValueError(f"{subject} pit.event_time must equal published_at")
    if published_at > pit.observed_at:
        raise ValueError(f"{subject} published_at cannot be later than observed_at")
    if pit.available_at is not None and pit.available_at < published_at:
        raise ValueError(f"{subject} available_at cannot precede published_at")
    if (
        pit.available_at is not None
        and pit.source_updated_at is not None
        and pit.source_updated_at > pit.available_at
    ):
        raise ValueError(
            f"{subject} source_updated_at cannot be later than available_at"
        )

    if publication_time_basis is AnnouncementPublicationTimeBasis.SOURCE_DATE_END_OF_DAY:
        local_publication = published_at.astimezone(_SHANGHAI)
        if local_publication.timetz().replace(tzinfo=None) != time.max:
            raise ValueError(
                f"{subject} source_date_end_of_day requires published_at at exact "
                "Asia/Shanghai end of day"
            )
        next_local_midnight = datetime.combine(
            local_publication.date() + timedelta(days=1),
            time.min,
            tzinfo=_SHANGHAI,
        ).astimezone(UTC)
        if pit.available_at is not None and pit.available_at < next_local_midnight:
            raise ValueError(
                f"{subject} source_date_end_of_day availability cannot precede "
                "the next Asia/Shanghai day"
            )


def _validate_authoritative_reference(
    reference: str,
    *,
    authority: AnnouncementAuthority,
    field_name: str,
) -> None:
    if any(character.isspace() for character in reference):
        raise ValueError(f"{field_name} must not contain whitespace")
    parsed = urlsplit(reference)
    if parsed.fragment:
        raise ValueError(f"{field_name} must not contain a fragment")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} must not contain credentials")

    if parsed.scheme == authority.value:
        if not parsed.netloc and not parsed.path:
            raise ValueError(f"{field_name} source-native reference is incomplete")
        return
    if parsed.scheme != "https":
        raise ValueError(
            f"{field_name} must use HTTPS or the matching authority-native scheme"
        )
    hostname = parsed.hostname
    if hostname is None:
        raise ValueError(f"{field_name} must contain an authoritative hostname")
    allowed_suffixes = _AUTHORITY_HOST_SUFFIXES[authority]
    if not any(
        hostname == suffix or hostname.endswith(f".{suffix}")
        for suffix in allowed_suffixes
    ):
        raise ValueError(f"{field_name} does not match the declared authority")
    if not parsed.path or parsed.path == "/":
        raise ValueError(f"{field_name} must identify an authoritative source object")


def _normalize_aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _strip_nonblank_text(value: Any, *, field_name: str) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be blank")
    return stripped


def _materialize_symbols(symbols: Iterable[str] | None) -> frozenset[str] | None:
    if symbols is None:
        return None
    if isinstance(symbols, str):
        raise ValueError("symbols must be an iterable of canonical A-share symbols")
    try:
        materialized = tuple(symbols)
    except TypeError as error:
        raise ValueError(
            "symbols must be an iterable of canonical A-share symbols"
        ) from error
    if not materialized:
        raise ValueError("symbols must not be empty")
    if any(
        type(symbol) is not str or _CANONICAL_SYMBOL.fullmatch(symbol) is None
        for symbol in materialized
    ):
        raise ValueError("symbols must contain only canonical A-share symbols")
    if len(materialized) != len(set(materialized)):
        raise ValueError("symbols must be unique")
    return frozenset(materialized)


def _source_status_sort_key(
    evidence: AnnouncementSourceStatusEvidence,
) -> tuple[datetime, str]:
    available_at = evidence.pit.available_at or datetime.max.replace(tzinfo=UTC)
    return (available_at, evidence.status_evidence_id)


def _document_sort_key(
    record: AnnouncementDocumentMetadata,
) -> tuple[datetime, str]:
    return (record.published_at, record.document_id)


def _document_fingerprint(record: AnnouncementDocumentMetadata) -> str:
    return record.model_dump_json(exclude_none=False)


def _defensive_document_key(candidate: AnnouncementDocumentMetadata) -> str:
    document_id = getattr(candidate, "document_id", None)
    return document_id if type(document_id) is str else "<invalid-document-id>"


def _issue(code: str, message: str, *record_key: str) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.ERROR,
        message=message,
        record_key=record_key,
    )


def _issue_sort_key(issue: QualityIssue) -> tuple[str, tuple[str, ...], str]:
    return (issue.code, issue.record_key, issue.message)
