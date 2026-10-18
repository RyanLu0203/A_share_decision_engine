from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pydantic
import pytest

from ashare_decision_engine.data.announcements import (
    ANNOUNCEMENT_ATTACHMENT_HASH_BASIS,
    ANNOUNCEMENT_DOCUMENT_HASH_BASIS,
    ANNOUNCEMENT_METADATA_SCHEMA_VERSION,
    ANNOUNCEMENT_RELATION_ASSERTION_BASIS,
    ANNOUNCEMENT_RETENTION_POLICY,
    ANNOUNCEMENT_STATUS_HASH_BASIS,
    ANNOUNCEMENT_STATUS_TIME_BASIS,
    AnnouncementAttachmentEvidence,
    AnnouncementAuthority,
    AnnouncementCategory,
    AnnouncementDocumentMetadata,
    AnnouncementDocumentRelation,
    AnnouncementLanguage,
    AnnouncementPublicationTimeBasis,
    AnnouncementRelationType,
    AnnouncementSourceStatus,
    AnnouncementSourceStatusEvidence,
    announcement_metadata_at,
    validate_announcement_metadata_history,
)
from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_DOC_HASH = "1" * 64
_ATTACHMENT_HASH = "2" * 64
_STATUS_HASH = "3" * 64


class _OneShotIterable[T]:
    def __init__(self, values: Iterable[T]) -> None:
        self._values = tuple(values)
        self.iterations = 0

    def __iter__(self) -> Iterator[T]:
        self.iterations += 1
        if self.iterations > 1:
            raise AssertionError("input iterable was consumed more than once")
        yield from self._values


def _pit(
    *,
    record_id: str = "cninfo:doc-1",
    published_at: datetime = datetime(2024, 4, 1, 1, tzinfo=UTC),
    available_at: datetime | None = datetime(2024, 4, 1, 1, 1, tzinfo=UTC),
    observed_at: datetime | None = None,
    ingested_at: datetime | None = None,
    source_updated_at: datetime | None = None,
    provider: str = "cninfo",
    revision_id: str | None = None,
) -> PITMetadata:
    observed = observed_at or available_at or published_at
    ingested = ingested_at or observed + timedelta(minutes=1)
    return PITMetadata(
        event_time=published_at,
        available_at=available_at,
        observed_at=observed,
        ingested_at=ingested,
        provider=provider,
        source_record_id=record_id,
        source_updated_at=source_updated_at,
        revision_id=revision_id,
        ingestion_run_id=f"run-{provider}",
    )


def _attachment(
    *,
    attachment_id: str = "attachment-1",
    source_reference: str = "https://static.cninfo.com.cn/finalpage/doc-1.pdf",
    content_sha256: str = _ATTACHMENT_HASH,
    media_type: str = "application/pdf",
    byte_size: int = 1024,
) -> AnnouncementAttachmentEvidence:
    return AnnouncementAttachmentEvidence(
        attachment_id=attachment_id,
        source_reference=source_reference,
        content_sha256=content_sha256,
        hash_basis=ANNOUNCEMENT_ATTACHMENT_HASH_BASIS,
        media_type=media_type,
        byte_size=byte_size,
    )


def _status(
    *,
    status_evidence_id: str = "cninfo:doc-1:status-1",
    status: AnnouncementSourceStatus = AnnouncementSourceStatus.SOURCE_UNAVAILABLE,
    first_observed_at: datetime = datetime(2024, 4, 5, 1, 1, tzinfo=UTC),
    provider: str = "cninfo",
    source_reference: str = "https://www.cninfo.com.cn/status/doc-1",
) -> AnnouncementSourceStatusEvidence:
    return AnnouncementSourceStatusEvidence(
        status_evidence_id=status_evidence_id,
        status=status,
        source_reference=source_reference,
        evidence_sha256=_STATUS_HASH,
        hash_basis=ANNOUNCEMENT_STATUS_HASH_BASIS,
        first_observed_at=first_observed_at,
        time_basis=ANNOUNCEMENT_STATUS_TIME_BASIS,
        pit=_pit(
            record_id=status_evidence_id,
            published_at=first_observed_at,
            available_at=first_observed_at,
            observed_at=first_observed_at,
            provider=provider,
        ),
    )


def _relation(
    relation_type: AnnouncementRelationType = AnnouncementRelationType.CORRECTS,
    target_document_id: str = "cninfo:doc-1",
) -> AnnouncementDocumentRelation:
    return AnnouncementDocumentRelation(
        relation_type=relation_type,
        target_document_id=target_document_id,
    )


def _document_values(**overrides: Any) -> dict[str, Any]:
    published_at = overrides.get(
        "published_at", datetime(2024, 4, 1, 1, tzinfo=UTC)
    )
    document_id = overrides.get("document_id", "cninfo:doc-1")
    authority = overrides.get("authority", AnnouncementAuthority.CNINFO)
    provider = overrides.pop("provider", "cninfo")
    available_at = overrides.pop(
        "available_at", datetime(2024, 4, 1, 1, 1, tzinfo=UTC)
    )
    values: dict[str, Any] = {
        "document_id": document_id,
        "source_announcement_id": "doc-1",
        "authority": authority,
        "symbols": ("600000.SH",),
        "category": AnnouncementCategory.PERIODIC_REPORT,
        "source_document_type_raw": "年度报告",
        "language": AnnouncementLanguage.SIMPLIFIED_CHINESE,
        "title": "2023 年年度报告",
        "source_document_reference": (
            "https://www.cninfo.com.cn/new/disclosure/detail/doc-1"
        ),
        "document_sha256": _DOC_HASH,
        "document_hash_basis": ANNOUNCEMENT_DOCUMENT_HASH_BASIS,
        "retention_policy": ANNOUNCEMENT_RETENTION_POLICY,
        "media_type": "application/pdf",
        "byte_size": 4096,
        "attachments": (_attachment(),),
        "relations": (),
        "source_status_evidence": (),
        "published_at": published_at,
        "publication_time_basis": AnnouncementPublicationTimeBasis.SOURCE_TIMESTAMP,
        "pit": _pit(
            record_id=document_id,
            published_at=published_at,
            available_at=available_at,
            provider=provider,
        ),
    }
    values.update(overrides)
    return values


def _document(**overrides: Any) -> AnnouncementDocumentMetadata:
    return AnnouncementDocumentMetadata(**_document_values(**overrides))


def _correction(
    *,
    document_id: str = "cninfo:doc-2",
    relation_type: AnnouncementRelationType = AnnouncementRelationType.CORRECTS,
    target_document_id: str = "cninfo:doc-1",
    published_at: datetime = datetime(2024, 4, 2, 1, tzinfo=UTC),
    available_at: datetime = datetime(2024, 4, 2, 1, 1, tzinfo=UTC),
    symbols: tuple[str, ...] = ("600000.SH",),
) -> AnnouncementDocumentMetadata:
    return _document(
        document_id=document_id,
        source_announcement_id=document_id.split(":", maxsplit=1)[1],
        symbols=symbols,
        title="2023 年年度报告更正公告",
        source_document_reference=(
            f"https://www.cninfo.com.cn/new/disclosure/detail/{document_id.split(':')[-1]}"
        ),
        document_sha256="4" * 64,
        attachments=(
            _attachment(
                attachment_id="attachment-2",
                source_reference=(
                    f"https://static.cninfo.com.cn/finalpage/{document_id.split(':')[-1]}.pdf"
                ),
                content_sha256="5" * 64,
            ),
        ),
        relations=(_relation(relation_type, target_document_id),),
        published_at=published_at,
        available_at=available_at,
    )


def _bse_document() -> AnnouncementDocumentMetadata:
    published_at = datetime(2024, 4, 3, 2, tzinfo=UTC)
    return _document(
        document_id="bse:doc-9",
        source_announcement_id="doc-9",
        authority=AnnouncementAuthority.BSE,
        symbols=("430047.BJ",),
        title="年度报告",
        source_document_reference="https://www.bse.cn/disclosure/doc-9",
        document_sha256="9" * 64,
        attachments=(
            _attachment(
                source_reference="https://static.bse.cn/disclosure/doc-9.pdf"
            ),
        ),
        published_at=published_at,
        available_at=published_at + timedelta(minutes=1),
        provider="bse_official",
    )


def _issue_codes(report_or_error: Any) -> set[str]:
    report = (
        report_or_error.report
        if isinstance(report_or_error, DataQualityError)
        else report_or_error
    )
    return {issue.code for issue in report.issues}


def test_contract_constants_and_primary_key() -> None:
    record = _document()

    assert ANNOUNCEMENT_METADATA_SCHEMA_VERSION == "announcement_document_metadata.v1"
    assert ANNOUNCEMENT_DOCUMENT_HASH_BASIS == (
        "retrieved_authoritative_document_bytes"
    )
    assert ANNOUNCEMENT_RETENTION_POLICY == "metadata_hash_reference_only"
    assert ANNOUNCEMENT_RELATION_ASSERTION_BASIS == "source_explicit"
    assert _relation().assertion_basis == "source_explicit"
    assert record.schema_version == ANNOUNCEMENT_METADATA_SCHEMA_VERSION
    assert record.primary_key == "cninfo:doc-1"
    assert record.pit.available_at == datetime(2024, 4, 1, 1, 1, tzinfo=UTC)
    assert record.pit.observed_at == datetime(2024, 4, 1, 1, 1, tzinfo=UTC)
    assert record.pit.ingested_at == datetime(2024, 4, 1, 1, 2, tzinfo=UTC)


def test_models_are_strict_frozen_and_cannot_store_body_or_llm_fields() -> None:
    record = _document()

    with pytest.raises(pydantic.ValidationError):
        record.title = "changed"
    with pytest.raises(pydantic.ValidationError):
        _document(category="periodic_report")
    with pytest.raises(pydantic.ValidationError):
        _document(symbols=["600000.SH"])

    for forbidden in ("body", "summary", "sentiment", "llm_event_type", "score"):
        with pytest.raises(pydantic.ValidationError):
            _document(**{forbidden: "forbidden"})

    with pytest.raises(pydantic.ValidationError):
        AnnouncementDocumentRelation(
            relation_type=AnnouncementRelationType.CORRECTS,
            target_document_id="cninfo:doc-1",
            assertion_basis="title_inference",  # type: ignore[arg-type]
        )


def test_hashes_claim_retrieved_official_bytes_and_are_lowercase_sha256() -> None:
    record = _document()

    assert record.document_hash_basis == "retrieved_authoritative_document_bytes"
    assert record.media_type == "application/pdf"
    assert record.byte_size == 4096
    assert record.source_document_type_raw == "年度报告"
    assert record.attachments[0].hash_basis == (
        "retrieved_authoritative_attachment_bytes"
    )
    with pytest.raises(pydantic.ValidationError):
        _document(document_sha256="A" * 64)
    with pytest.raises(pydantic.ValidationError):
        _document(document_sha256="1" * 63)
    with pytest.raises(pydantic.ValidationError):
        _document(document_hash_basis="url_and_title_metadata")
    with pytest.raises(pydantic.ValidationError):
        _document(media_type="Application/PDF")
    with pytest.raises(pydantic.ValidationError):
        _document(byte_size=0)
    with pytest.raises(pydantic.ValidationError):
        _document(byte_size=4096.0)
    with pytest.raises(pydantic.ValidationError):
        _document(source_document_type_raw="   ")
    with pytest.raises(pydantic.ValidationError):
        _attachment(content_sha256="https://example.invalid/document")


@pytest.mark.parametrize(
    "source_reference",
    [
        "http://www.cninfo.com.cn/new/disclosure/detail/doc-1",
        "https://evil.example/disclosure/doc-1",
        "https://www.cninfo.com.cn/#doc-1",
        "https://user:password@www.cninfo.com.cn/disclosure/doc-1",
        "https://www.cninfo.com.cn/",
    ],
)
def test_document_requires_canonical_authoritative_reference(
    source_reference: str,
) -> None:
    with pytest.raises(pydantic.ValidationError):
        _document(source_document_reference=source_reference)


def test_authority_native_reference_is_accepted_but_wrong_namespace_is_not() -> None:
    record = _document(source_document_reference="cninfo://announcement/doc-1")

    assert record.source_document_reference == "cninfo://announcement/doc-1"
    with pytest.raises(pydantic.ValidationError):
        _document(source_document_reference="sse://announcement/doc-1")
    with pytest.raises(pydantic.ValidationError):
        _document(document_id="sse:doc-1")


def test_symbols_attachments_relations_and_statuses_require_canonical_order() -> None:
    second_attachment = _attachment(
        attachment_id="attachment-2",
        source_reference="https://static.cninfo.com.cn/finalpage/doc-2.pdf",
    )
    second_status = _status(
        status_evidence_id="cninfo:doc-1:status-2",
        status=AnnouncementSourceStatus.SOURCE_RESTORED,
        first_observed_at=datetime(2024, 4, 6, 1, 1, tzinfo=UTC),
    )

    with pytest.raises(pydantic.ValidationError):
        _document(symbols=("600001.SH", "600000.SH"))
    with pytest.raises(pydantic.ValidationError):
        _document(symbols=("600000.SH", "600000.SH"))
    with pytest.raises(pydantic.ValidationError):
        _document(symbols=("600000.sh",))
    with pytest.raises(pydantic.ValidationError):
        _document(attachments=(second_attachment, _attachment()))
    with pytest.raises(pydantic.ValidationError):
        _document(attachments=(_attachment(), _attachment()))
    with pytest.raises(pydantic.ValidationError):
        _document(
            source_status_evidence=(second_status, _status()),
        )
    with pytest.raises(pydantic.ValidationError):
        _document(
            relations=(
                _relation(AnnouncementRelationType.SUPPLEMENTS),
                _relation(AnnouncementRelationType.CORRECTS),
            )
        )
    with pytest.raises(pydantic.ValidationError):
        _document(relations=(_relation(), _relation()))


def test_identity_and_pit_lineage_are_exact() -> None:
    published = datetime(2024, 4, 1, 1, tzinfo=UTC)

    with pytest.raises(pydantic.ValidationError):
        _document(pit=_pit(record_id="cninfo:different", published_at=published))
    with pytest.raises(pydantic.ValidationError):
        _document(
            pit=_pit(
                record_id="cninfo:doc-1",
                published_at=published,
                revision_id="cninfo:revision-1",
            )
        )
    with pytest.raises(pydantic.ValidationError):
        _document(
            pit=_pit(
                record_id="cninfo:doc-1",
                published_at=published + timedelta(seconds=1),
            )
        )


def test_publication_availability_observation_and_update_order_are_enforced() -> None:
    published = datetime(2024, 4, 1, 1, tzinfo=UTC)

    with pytest.raises(pydantic.ValidationError):
        _document(published_at=published.replace(tzinfo=None))
    with pytest.raises(pydantic.ValidationError):
        _document(
            available_at=published - timedelta(seconds=1),
            pit=_pit(
                record_id="cninfo:doc-1",
                published_at=published,
                available_at=published - timedelta(seconds=1),
            ),
        )
    with pytest.raises(pydantic.ValidationError):
        _document(
            pit=_pit(
                record_id="cninfo:doc-1",
                published_at=published,
                available_at=published + timedelta(minutes=1),
                source_updated_at=published + timedelta(minutes=2),
            )
        )


def test_date_only_publication_is_eod_and_unavailable_until_next_shanghai_day() -> None:
    local_date = datetime(2024, 4, 1, 23, 59, 59, 999999, tzinfo=_SHANGHAI)
    published = local_date.astimezone(UTC)
    next_midnight = datetime(2024, 4, 2, tzinfo=_SHANGHAI).astimezone(UTC)
    record = _document(
        published_at=published,
        available_at=next_midnight,
        publication_time_basis=(
            AnnouncementPublicationTimeBasis.SOURCE_DATE_END_OF_DAY
        ),
        pit=_pit(
            record_id="cninfo:doc-1",
            published_at=published,
            available_at=next_midnight,
        ),
    )

    assert record.published_at.astimezone(_SHANGHAI).timetz().replace(tzinfo=None) == time.max
    assert announcement_metadata_at(
        (record,), next_midnight - timedelta(microseconds=1)
    ) == ()
    assert announcement_metadata_at((record,), next_midnight) == (record,)

    with pytest.raises(pydantic.ValidationError):
        _document(
            published_at=published - timedelta(microseconds=1),
            publication_time_basis=(
                AnnouncementPublicationTimeBasis.SOURCE_DATE_END_OF_DAY
            ),
            pit=_pit(
                record_id="cninfo:doc-1",
                published_at=published - timedelta(microseconds=1),
                available_at=next_midnight,
            ),
        )
    with pytest.raises(pydantic.ValidationError):
        _document(
            published_at=published,
            publication_time_basis=(
                AnnouncementPublicationTimeBasis.SOURCE_DATE_END_OF_DAY
            ),
            pit=_pit(
                record_id="cninfo:doc-1",
                published_at=published,
                available_at=next_midnight - timedelta(microseconds=1),
            ),
        )


def test_valid_history_is_green_and_allows_multiple_authorities_and_providers() -> None:
    report = validate_announcement_metadata_history((_bse_document(), _document()))

    assert report.dataset is DatasetName.ANNOUNCEMENT
    assert report.row_count == 2
    assert report.status is QualityStatus.GREEN


def test_empty_and_wrong_object_histories_are_red() -> None:
    empty = validate_announcement_metadata_history(())
    wrong = validate_announcement_metadata_history((object(),))  # type: ignore[arg-type]

    assert empty.status is QualityStatus.RED
    assert _issue_codes(empty) == {"EMPTY_DATASET"}
    assert wrong.status is QualityStatus.RED
    assert _issue_codes(wrong) == {"INVALID_ANNOUNCEMENT_RECORD"}


def test_duplicate_and_conflicting_document_ids_fail_closed() -> None:
    record = _document()
    duplicate = validate_announcement_metadata_history((record, record))
    conflicting_record = _document(title="冲突标题")
    conflicting = validate_announcement_metadata_history((record, conflicting_record))

    assert "DUPLICATE_PRIMARY_KEY" in _issue_codes(duplicate)
    assert "CONFLICTING_DOCUMENT_ID" in _issue_codes(conflicting)


def test_source_identity_and_reference_cannot_map_to_multiple_documents() -> None:
    first = _document()
    same_source_id = _document(
        document_id="cninfo:doc-2",
        source_document_reference="https://www.cninfo.com.cn/disclosure/doc-2",
        document_sha256="6" * 64,
        pit=_pit(record_id="cninfo:doc-2"),
    )
    reused_reference = _document(
        document_id="cninfo:doc-3",
        source_announcement_id="doc-3",
        document_sha256="7" * 64,
        pit=_pit(record_id="cninfo:doc-3"),
    )

    report = validate_announcement_metadata_history(
        (first, same_source_id, reused_reference)
    )

    assert "SOURCE_ANNOUNCEMENT_ID_CONFLICT" in _issue_codes(report)
    assert "SOURCE_REFERENCE_REUSED" in _issue_codes(report)


def test_document_and_attachment_reference_cannot_disagree_on_byte_evidence() -> None:
    shared_reference = "https://static.cninfo.com.cn/finalpage/shared.pdf"
    record = _document(
        source_document_reference=shared_reference,
        attachments=(
            _attachment(
                source_reference=shared_reference,
                content_sha256="8" * 64,
                byte_size=4096,
            ),
        ),
    )

    report = validate_announcement_metadata_history((record,))

    assert report.status is QualityStatus.RED
    assert "AUTHORITATIVE_REFERENCE_EVIDENCE_CONFLICT" in _issue_codes(report)


def test_cross_document_attachment_reference_cannot_change_byte_evidence() -> None:
    shared_reference = "https://static.cninfo.com.cn/finalpage/shared.pdf"
    first = _document(
        attachments=(
            _attachment(source_reference=shared_reference),
        ),
    )
    second = _document(
        document_id="cninfo:doc-2",
        source_announcement_id="doc-2",
        source_document_reference="https://www.cninfo.com.cn/disclosure/doc-2",
        document_sha256="6" * 64,
        attachments=(
            _attachment(
                attachment_id="attachment-2",
                source_reference=shared_reference,
                content_sha256="7" * 64,
            ),
        ),
    )

    report = validate_announcement_metadata_history((first, second))

    assert report.status is QualityStatus.RED
    assert "AUTHORITATIVE_REFERENCE_EVIDENCE_CONFLICT" in _issue_codes(report)


def test_repeated_identical_authoritative_reference_evidence_is_allowed() -> None:
    shared_reference = "https://static.cninfo.com.cn/finalpage/shared.pdf"
    shared_hash = "8" * 64
    first = _document(
        source_document_reference=shared_reference,
        document_sha256=shared_hash,
        attachments=(
            _attachment(
                source_reference=shared_reference,
                content_sha256=shared_hash,
                byte_size=4096,
            ),
        ),
    )
    second = _document(
        document_id="cninfo:doc-2",
        source_announcement_id="doc-2",
        source_document_reference="https://www.cninfo.com.cn/disclosure/doc-2",
        document_sha256="6" * 64,
        attachments=(
            _attachment(
                attachment_id="attachment-2",
                source_reference=shared_reference,
                content_sha256=shared_hash,
                byte_size=4096,
            ),
        ),
    )

    report = validate_announcement_metadata_history((first, second))

    assert report.status is QualityStatus.GREEN


def test_one_document_identity_cannot_drift_provider() -> None:
    first = _document()
    other_provider = _document(provider="official_archive")

    report = validate_announcement_metadata_history((first, other_provider))

    assert "CONFLICTING_DOCUMENT_ID" in _issue_codes(report)
    assert "DOCUMENT_PROVIDER_DRIFT" in _issue_codes(report)


def test_defensive_revalidation_rejects_model_copy_tampering() -> None:
    record = _document()
    tampered = record.model_copy(
        update={"document_hash_basis": "url_and_title_metadata"}
    )

    report = validate_announcement_metadata_history((tampered,))

    assert report.status is QualityStatus.RED
    assert "INVALID_ANNOUNCEMENT_RECORD" in _issue_codes(report)


def test_resolver_uses_defensively_reconstructed_nested_pit() -> None:
    record = _document()
    copied_without_validation = record.model_copy(
        update={"pit": record.pit.model_dump(mode="python")}
    )

    result = announcement_metadata_at(
        (copied_without_validation,), datetime(2024, 4, 2, tzinfo=UTC)
    )

    assert result == (record,)
    assert isinstance(result[0].pit, PITMetadata)


def test_missing_document_or_nested_status_availability_is_red() -> None:
    missing_document_availability = _document(
        available_at=None,
        pit=_pit(record_id="cninfo:doc-1", available_at=None),
    )
    first_report = validate_announcement_metadata_history(
        (missing_document_availability,)
    )

    assert "MISSING_AVAILABLE_AT" in _issue_codes(first_report)


def test_nested_status_evidence_must_use_same_provider_and_authority() -> None:
    with pytest.raises(pydantic.ValidationError):
        _document(source_status_evidence=(_status(provider="archive_mirror"),))
    with pytest.raises(pydantic.ValidationError):
        _document(
            source_status_evidence=(
                _status(
                    source_reference="https://www.sse.com.cn/disclosure/status-1"
                ),
            )
        )
    with pytest.raises(pydantic.ValidationError):
        _document(
            source_status_evidence=(
                _status(status_evidence_id="sse:doc-1:status-1"),
            )
        )


def test_source_status_uses_truthful_first_observed_time_not_publication_time() -> None:
    first_observed_at = datetime(2024, 4, 5, 1, 1, tzinfo=UTC)
    status = _status(first_observed_at=first_observed_at)

    assert status.time_basis == "first_observed_at_authoritative_source"
    assert status.hash_basis == "retrieved_authoritative_status_evidence_bytes"
    assert status.first_observed_at == first_observed_at
    assert status.pit.event_time == first_observed_at
    assert status.pit.available_at == first_observed_at
    assert status.pit.observed_at == first_observed_at

    payload = status.model_dump(mode="python")
    payload["time_basis"] = "source_timestamp"
    with pytest.raises(pydantic.ValidationError):
        AnnouncementSourceStatusEvidence.model_validate(payload)

    payload = status.model_dump(mode="python")
    payload["pit"] = _pit(
        record_id=status.status_evidence_id,
        published_at=first_observed_at,
        available_at=first_observed_at + timedelta(seconds=1),
        observed_at=first_observed_at + timedelta(seconds=1),
    )
    with pytest.raises(pydantic.ValidationError):
        AnnouncementSourceStatusEvidence.model_validate(payload)

    payload = status.model_dump(mode="python")
    payload["pit"] = _pit(
        record_id=status.status_evidence_id,
        published_at=first_observed_at,
        available_at=first_observed_at,
        observed_at=first_observed_at,
        source_updated_at=first_observed_at,
    )
    with pytest.raises(pydantic.ValidationError):
        AnnouncementSourceStatusEvidence.model_validate(payload)


def test_source_status_history_is_evidence_not_a_tombstone() -> None:
    unavailable = _status()
    restored = _status(
        status_evidence_id="cninfo:doc-1:status-2",
        status=AnnouncementSourceStatus.SOURCE_RESTORED,
        first_observed_at=datetime(2024, 4, 6, 1, 1, tzinfo=UTC),
    )
    record = _document(source_status_evidence=(unavailable, restored))

    before = announcement_metadata_at(
        (record,), datetime(2024, 4, 4, 23, tzinfo=UTC)
    )
    after_unavailable = announcement_metadata_at(
        (record,), datetime(2024, 4, 5, 2, tzinfo=UTC)
    )
    after_restored = announcement_metadata_at(
        (record,), datetime(2024, 4, 6, 2, tzinfo=UTC)
    )

    assert len(before) == len(after_unavailable) == len(after_restored) == 1
    assert before[0].source_status_evidence == ()
    assert after_unavailable[0].source_status_evidence == (unavailable,)
    assert after_restored[0].source_status_evidence == (unavailable, restored)
    assert after_unavailable[0].document_sha256 == record.document_sha256


def test_invalid_source_status_sequence_is_red() -> None:
    first = _status()
    repeated = _status(
        status_evidence_id="cninfo:doc-1:status-2",
        first_observed_at=datetime(2024, 4, 6, 1, 1, tzinfo=UTC),
    )
    starts_restored = _status(status=AnnouncementSourceStatus.SOURCE_RESTORED)

    repeated_report = validate_announcement_metadata_history(
        (_document(source_status_evidence=(first, repeated)),)
    )
    initial_report = validate_announcement_metadata_history(
        (_document(source_status_evidence=(starts_restored,)),)
    )

    assert "REPEATED_SOURCE_STATUS" in _issue_codes(repeated_report)
    assert "INVALID_INITIAL_SOURCE_STATUS" in _issue_codes(initial_report)


@pytest.mark.parametrize(
    "relation_type",
    [
        AnnouncementRelationType.CORRECTS,
        AnnouncementRelationType.SUPPLEMENTS,
        AnnouncementRelationType.SUPERSEDES,
        AnnouncementRelationType.CANCELS_ACTION,
    ],
)
def test_later_related_document_never_erases_original(
    relation_type: AnnouncementRelationType,
) -> None:
    original = _document()
    later = _correction(relation_type=relation_type)

    before = announcement_metadata_at(
        (later, original), datetime(2024, 4, 1, 12, tzinfo=UTC)
    )
    after = announcement_metadata_at(
        (original, later), datetime(2024, 4, 2, 12, tzinfo=UTC)
    )

    assert before == (original,)
    assert tuple(record.document_id for record in after) == (
        "cninfo:doc-1",
        "cninfo:doc-2",
    )
    assert after[1].relations == (_relation(relation_type),)


def test_future_correction_and_relation_do_not_leak_through_serialization() -> None:
    original = _document()
    future = _correction(
        published_at=datetime(2024, 4, 10, 1, tzinfo=UTC),
        available_at=datetime(2024, 4, 10, 1, 1, tzinfo=UTC),
    )

    result = announcement_metadata_at(
        (future, original), datetime(2024, 4, 5, tzinfo=UTC)
    )
    serialized = tuple(item.model_dump(mode="json") for item in result)

    assert result == (original,)
    assert "cninfo:doc-2" not in repr(serialized)
    assert "corrects" not in repr(serialized)


def test_relation_requires_existing_earlier_available_target_with_shared_symbol() -> None:
    original = _document()
    missing = _correction(target_document_id="cninfo:missing")
    future_target = _document(
        published_at=datetime(2024, 4, 3, 1, tzinfo=UTC),
        available_at=datetime(2024, 4, 3, 1, 1, tzinfo=UTC),
        pit=_pit(
            record_id="cninfo:doc-1",
            published_at=datetime(2024, 4, 3, 1, tzinfo=UTC),
            available_at=datetime(2024, 4, 3, 1, 1, tzinfo=UTC),
        ),
    )
    wrong_symbol = _correction(symbols=("000001.SZ",))

    missing_report = validate_announcement_metadata_history((original, missing))
    future_report = validate_announcement_metadata_history(
        (future_target, _correction())
    )
    symbol_report = validate_announcement_metadata_history((original, wrong_symbol))

    assert "RELATION_TARGET_MISSING" in _issue_codes(missing_report)
    assert "RELATION_TARGET_PUBLISHED_LATER" in _issue_codes(future_report)
    assert "RELATION_TARGET_AVAILABLE_LATER" in _issue_codes(future_report)
    assert "RELATION_SYMBOL_SCOPE_MISMATCH" in _issue_codes(symbol_report)


def test_relation_cycles_fail_closed_even_with_equal_source_timestamps() -> None:
    published = datetime(2024, 4, 1, 1, tzinfo=UTC)
    first = _document(relations=(_relation(target_document_id="cninfo:doc-2"),))
    second = _document(
        document_id="cninfo:doc-2",
        source_announcement_id="doc-2",
        source_document_reference="https://www.cninfo.com.cn/disclosure/doc-2",
        document_sha256="6" * 64,
        attachments=(),
        relations=(_relation(target_document_id="cninfo:doc-1"),),
        published_at=published,
        available_at=datetime(2024, 4, 1, 1, 1, tzinfo=UTC),
        pit=_pit(record_id="cninfo:doc-2", published_at=published),
    )

    report = validate_announcement_metadata_history((first, second))

    assert "RELATION_CYCLE" in _issue_codes(report)


def test_resolver_uses_both_published_and_available_cutoffs() -> None:
    record = _document(
        available_at=datetime(2024, 4, 2, 1, tzinfo=UTC),
        pit=_pit(
            record_id="cninfo:doc-1",
            available_at=datetime(2024, 4, 2, 1, tzinfo=UTC),
        ),
    )

    before_availability = announcement_metadata_at(
        (record,), datetime(2024, 4, 2, 0, 59, tzinfo=UTC)
    )
    at_availability = announcement_metadata_at(
        (record,), datetime(2024, 4, 2, 1, tzinfo=UTC)
    )

    assert before_availability == ()
    assert at_availability == (record,)
    with pytest.raises(ValueError, match="timezone-aware"):
        announcement_metadata_at((record,), datetime(2024, 4, 2, 1))


def test_resolver_filters_multi_symbol_documents_and_validates_scope() -> None:
    multi = _document(symbols=("000001.SZ", "600000.SH"))
    bse = _bse_document()

    selected = announcement_metadata_at(
        (bse, multi),
        datetime(2024, 4, 4, tzinfo=UTC),
        symbols=("000001.SZ",),
    )

    assert selected == (multi,)
    with pytest.raises(ValueError, match="iterable"):
        announcement_metadata_at(
            (multi,),
            datetime(2024, 4, 4, tzinfo=UTC),
            symbols="000001.SZ",
        )
    with pytest.raises(ValueError, match="canonical"):
        announcement_metadata_at(
            (multi,),
            datetime(2024, 4, 4, tzinfo=UTC),
            symbols=("000001.sz",),
        )
    with pytest.raises(ValueError, match="unique"):
        announcement_metadata_at(
            (multi,),
            datetime(2024, 4, 4, tzinfo=UTC),
            symbols=("000001.SZ", "000001.SZ"),
        )


def test_validator_and_resolver_materialize_inputs_once() -> None:
    record = _document()
    validation_input = _OneShotIterable((record,))
    resolution_input = _OneShotIterable((record,))

    assert validate_announcement_metadata_history(validation_input).status is QualityStatus.GREEN
    assert announcement_metadata_at(
        resolution_input, datetime(2024, 4, 2, tzinfo=UTC)
    ) == (record,)
    assert validation_input.iterations == 1
    assert resolution_input.iterations == 1


def test_resolver_refuses_any_invalid_corpus_before_pit_filtering() -> None:
    valid = _document()
    future_invalid = _correction(target_document_id="cninfo:missing")

    with pytest.raises(DataQualityError) as error:
        announcement_metadata_at(
            (valid, future_invalid), datetime(2024, 4, 1, 12, tzinfo=UTC)
        )

    assert error.value.report.status is QualityStatus.RED
    assert "RELATION_TARGET_MISSING" in _issue_codes(error.value)
