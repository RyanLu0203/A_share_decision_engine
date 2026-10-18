from __future__ import annotations

import hashlib
import shutil
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.announcements import (
    ANNOUNCEMENT_ATTACHMENT_HASH_BASIS,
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
    validate_announcement_metadata_history,
)
from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.corporate_actions import (
    AnnouncementTimeBasis,
    CapitalizationTerm,
    CashDividendTerm,
    ConsolidationTerm,
    CorporateActionKind,
    CorporateActionLifecycleStatus,
    CorporateActionRecord,
    CorporateActionRevisionKind,
    CorporateActionSchedule,
    CorporateActionSourceAuthority,
    RightsIssueTerm,
    SplitTerm,
    StockDividendTerm,
    validate_corporate_action_history,
)
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)
from ashare_decision_engine.storage import silver
from ashare_decision_engine.storage.announcements import (
    load_announcement_metadata_history,
    publish_announcement_metadata_history,
)
from ashare_decision_engine.storage.corporate_actions import (
    load_corporate_action_history,
    publish_corporate_action_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    ManifestIntegrityError,
    canonical_manifest_bytes,
    sha256_file,
)
from ashare_decision_engine.storage.silver import (
    ANNOUNCEMENT_METADATA_HISTORY_SPEC,
    CORPORATE_ACTION_HISTORY_SPEC,
    PublishedSilverDataset,
    SilverStorageError,
    SilverWriteContext,
    load_reference_dataset,
    publish_reference_dataset,
)

_PROVIDER = "official_fixture"
_RUN_ID = "run-event-storage-001"
_ANNOUNCED_AT = datetime(2025, 4, 1, 8, tzinfo=UTC)
_CREATED_AT = datetime(2025, 6, 1, 8, tzinfo=UTC)
_RECORD_DATE = date(2025, 5, 20)
_EX_DATE = date(2025, 5, 21)


def _layout(root: Path) -> LakeLayout:
    return LakeLayout(
        root=root / "data",
        artifacts_root=root / "artifacts",
        state_db=root / "data" / "state" / "state.sqlite3",
    )


def _context(
    *,
    run_ids: tuple[str, ...] = (_RUN_ID,),
    providers: tuple[str, ...] = (_PROVIDER,),
    created_at: datetime = _CREATED_AT,
) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=run_ids,
        providers=providers,
        request_fingerprints=tuple(f"request-{run_id}" for run_id in run_ids),
        source_schema_fingerprints=("event-source-schema.v1",),
        code_commit="commit-event-storage",
        config_hash="config-event-storage",
        created_at=created_at,
    )


def _corporate_pit(
    *,
    revision_id: str,
    announced_at: datetime,
    run_id: str = _RUN_ID,
    provider: str = _PROVIDER,
) -> PITMetadata:
    available_at = announced_at + timedelta(hours=1)
    observed_at = available_at + timedelta(minutes=5)
    return PITMetadata(
        event_time=announced_at,
        available_at=available_at,
        observed_at=observed_at,
        ingested_at=observed_at + timedelta(minutes=1),
        provider=provider,
        source_record_id=f"source-{revision_id}",
        source_updated_at=announced_at,
        revision_id=revision_id,
        ingestion_run_id=run_id,
    )


def _announcement_pit(
    *,
    record_id: str,
    published_at: datetime,
    run_id: str = _RUN_ID,
    provider: str = _PROVIDER,
) -> PITMetadata:
    available_at = published_at + timedelta(minutes=1)
    return PITMetadata(
        event_time=published_at,
        available_at=available_at,
        observed_at=available_at + timedelta(minutes=1),
        ingested_at=available_at + timedelta(minutes=2),
        provider=provider,
        source_record_id=record_id,
        source_updated_at=published_at,
        revision_id=None,
        ingestion_run_id=run_id,
    )


def _status_evidence(
    *,
    run_id: str = _RUN_ID,
    provider: str = _PROVIDER,
) -> AnnouncementSourceStatusEvidence:
    first_observed_at = datetime(2025, 4, 5, 1, 1, tzinfo=UTC)
    return AnnouncementSourceStatusEvidence(
        status_evidence_id="cninfo:doc-1:status-1",
        status=AnnouncementSourceStatus.SOURCE_UNAVAILABLE,
        source_reference="https://www.cninfo.com.cn/status/doc-1",
        evidence_sha256="3" * 64,
        hash_basis=ANNOUNCEMENT_STATUS_HASH_BASIS,
        first_observed_at=first_observed_at,
        time_basis=ANNOUNCEMENT_STATUS_TIME_BASIS,
        pit=PITMetadata(
            event_time=first_observed_at,
            available_at=first_observed_at,
            observed_at=first_observed_at,
            ingested_at=first_observed_at + timedelta(minutes=1),
            provider=provider,
            source_record_id="cninfo:doc-1:status-1",
            source_updated_at=None,
            revision_id=None,
            ingestion_run_id=run_id,
        ),
    )


def _announcement(
    *,
    document_id: str = "cninfo:doc-1",
    source_announcement_id: str = "doc-1",
    published_at: datetime = datetime(2025, 4, 1, 1, tzinfo=UTC),
    relations: tuple[AnnouncementDocumentRelation, ...] = (),
    statuses: tuple[AnnouncementSourceStatusEvidence, ...] = (),
    run_id: str = _RUN_ID,
    provider: str = _PROVIDER,
) -> AnnouncementDocumentMetadata:
    return AnnouncementDocumentMetadata(
        document_id=document_id,
        source_announcement_id=source_announcement_id,
        authority=AnnouncementAuthority.CNINFO,
        symbols=("600000.SH",),
        category=AnnouncementCategory.CORPORATE_ACTION,
        source_document_type_raw="权益分派公告",
        language=AnnouncementLanguage.SIMPLIFIED_CHINESE,
        title=f"公告 {source_announcement_id}",
        source_document_reference=(
            f"https://www.cninfo.com.cn/new/disclosure/detail/{source_announcement_id}"
        ),
        document_sha256=("1" if document_id.endswith("1") else "2") * 64,
        media_type="application/pdf",
        byte_size=4096,
        attachments=(
            AnnouncementAttachmentEvidence(
                attachment_id=f"attachment-{source_announcement_id}",
                source_reference=(
                    "https://static.cninfo.com.cn/finalpage/"
                    f"{source_announcement_id}.pdf"
                ),
                content_sha256="4" * 64,
                hash_basis=ANNOUNCEMENT_ATTACHMENT_HASH_BASIS,
                media_type="application/pdf",
                byte_size=2048,
            ),
        ),
        relations=relations,
        source_status_evidence=statuses,
        published_at=published_at,
        publication_time_basis=AnnouncementPublicationTimeBasis.SOURCE_TIMESTAMP,
        pit=_announcement_pit(
            record_id=document_id,
            published_at=published_at,
            run_id=run_id,
            provider=provider,
        ),
    )


def _cash_action(
    *,
    symbol: str = "600000.SH",
    source_action_id: str = "distribution-1",
    revision_sequence: int = 0,
    provider: str = _PROVIDER,
    run_id: str = _RUN_ID,
) -> CorporateActionRecord:
    revision_id = f"revision-{revision_sequence}"
    announced_at = _ANNOUNCED_AT + timedelta(days=revision_sequence)
    return CorporateActionRecord(
        symbol=symbol,
        source_action_id=source_action_id,
        action_kind=CorporateActionKind.DISTRIBUTION,
        lifecycle_status=CorporateActionLifecycleStatus.IMPLEMENTATION_ANNOUNCED,
        revision_id=revision_id,
        revision_sequence=revision_sequence,
        revision_kind=(
            CorporateActionRevisionKind.INITIAL
            if revision_sequence == 0
            else CorporateActionRevisionKind.TERMS_CORRECTION
        ),
        supersedes_revision_id=(
            None if revision_sequence == 0 else f"revision-{revision_sequence - 1}"
        ),
        announced_at=announced_at,
        announcement_time_basis=AnnouncementTimeBasis.SOURCE_TIMESTAMP,
        source_authority=CorporateActionSourceAuthority.CNINFO,
        source_document_id=f"cninfo:document-{source_action_id}-{revision_id}",
        source_document_reference=(
            f"cninfo://corporate-action/{source_action_id}/{revision_id}"
        ),
        source_document_sha256=(
            hashlib.sha256(
                f"{source_action_id}/{revision_id}".encode()
            ).hexdigest()
        ),
        source_document_media_type="application/pdf",
        source_document_byte_size=4096,
        terms=(CashDividendTerm(gross_cash_per_share_cny=Decimal("0.10")),),
        schedule=CorporateActionSchedule(
            entitlement_record_date=_RECORD_DATE,
            ex_entitlement_date=_EX_DATE,
            cash_payment_date=_EX_DATE + timedelta(days=2),
        ),
        pit=_corporate_pit(
            revision_id=revision_id,
            announced_at=announced_at,
            run_id=run_id,
            provider=provider,
        ),
    )


def _all_term_actions() -> tuple[CorporateActionRecord, ...]:
    distribution = _cash_action().model_copy(
        update={
            "terms": (
                CashDividendTerm(gross_cash_per_share_cny=Decimal("0.10")),
                StockDividendTerm(shares_per_existing_share=Decimal("0.20")),
                CapitalizationTerm(shares_per_existing_share=Decimal("0.30")),
            ),
            "schedule": CorporateActionSchedule(
                entitlement_record_date=_RECORD_DATE,
                ex_entitlement_date=_EX_DATE,
                cash_payment_date=_EX_DATE + timedelta(days=2),
                shares_credit_date=_EX_DATE + timedelta(days=2),
                shares_listing_date=_EX_DATE + timedelta(days=3),
            ),
        }
    )
    rights = _cash_action(source_action_id="rights-1").model_copy(
        update={
            "action_kind": CorporateActionKind.RIGHTS_ISSUE,
            "terms": (
                RightsIssueTerm(
                    rights_per_existing_share=Decimal("0.25"),
                    subscription_price_per_share_cny=Decimal("7.50"),
                ),
            ),
            "schedule": CorporateActionSchedule(
                entitlement_record_date=_RECORD_DATE,
                ex_entitlement_date=_EX_DATE,
                rights_subscription_start_date=_EX_DATE,
                rights_subscription_end_date=_EX_DATE + timedelta(days=5),
                shares_credit_date=_EX_DATE + timedelta(days=10),
                shares_listing_date=_EX_DATE + timedelta(days=11),
            ),
        }
    )
    split = _cash_action(source_action_id="split-1").model_copy(
        update={
            "action_kind": CorporateActionKind.SPLIT,
            "terms": (
                SplitTerm(
                    post_event_shares_per_pre_event_share=Decimal("2")
                ),
            ),
            "schedule": CorporateActionSchedule(
                entitlement_record_date=_RECORD_DATE,
                ex_entitlement_date=_EX_DATE,
                conversion_effective_date=_EX_DATE,
            ),
        }
    )
    consolidation = _cash_action(source_action_id="consolidation-1").model_copy(
        update={
            "action_kind": CorporateActionKind.CONSOLIDATION,
            "terms": (
                ConsolidationTerm(
                    post_event_shares_per_pre_event_share=Decimal("0.5")
                ),
            ),
            "schedule": CorporateActionSchedule(
                entitlement_record_date=_RECORD_DATE,
                ex_entitlement_date=_EX_DATE,
                conversion_effective_date=_EX_DATE,
            ),
        }
    )
    return (distribution, rights, split, consolidation)


def _forge_corporate_artifact(
    published: PublishedSilverDataset,
    *,
    case: str,
) -> PublishedSilverDataset:
    table = pq.ParquetFile(published.parquet_path).read()
    rows = table.to_pylist()
    if case == "domain":
        rows[0]["security_class"] = "fund"
        forged_table = pa.Table.from_pylist(
            rows,
            schema=CORPORATE_ACTION_HISTORY_SPEC.arrow_schema,
        )
    elif case == "schema":
        forged_table = table.replace_schema_metadata(None)
    else:  # pragma: no cover - callers own the closed case set
        raise AssertionError(f"unsupported forge case: {case}")

    dataset_version = silver._dataset_version(
        forged_table,
        CORPORATE_ACTION_HISTORY_SPEC,
        published.manifest.quality,
    )
    version_directory = published.version_directory.parent / f"version={dataset_version}"
    if not version_directory.exists():
        version_directory.mkdir()
    parquet_path = version_directory / published.parquet_path.name
    pq.write_table(forged_table, parquet_path)
    manifest_file = published.manifest.files[0].model_copy(
        update={
            "size_bytes": parquet_path.stat().st_size,
            "sha256": sha256_file(parquet_path),
        }
    )
    manifest = published.manifest.model_copy(
        update={"dataset_version": dataset_version, "files": (manifest_file,)}
    )
    manifest_bytes = canonical_manifest_bytes(manifest)
    manifest_path = version_directory / "manifest.json"
    manifest_path.write_bytes(manifest_bytes)
    return PublishedSilverDataset(
        version_directory=version_directory,
        parquet_path=parquet_path,
        manifest_path=manifest_path,
        manifest=manifest,
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        created=True,
    )


def _forge_announcement_artifact(
    published: PublishedSilverDataset,
    *,
    nested_run_id: str,
) -> PublishedSilverDataset:
    rows = pq.ParquetFile(published.parquet_path).read().to_pylist()
    statuses = cast(list[dict[str, object]], rows[0]["source_status_evidence"])
    pit = dict(cast(dict[str, object], statuses[0]["pit"]))
    pit["ingestion_run_id"] = nested_run_id
    statuses[0]["pit"] = pit
    table = pa.Table.from_pylist(
        rows,
        schema=ANNOUNCEMENT_METADATA_HISTORY_SPEC.arrow_schema,
    )
    dataset_version = silver._dataset_version(
        table,
        ANNOUNCEMENT_METADATA_HISTORY_SPEC,
        published.manifest.quality,
    )
    version_directory = published.version_directory.parent / f"version={dataset_version}"
    version_directory.mkdir()
    parquet_path = version_directory / published.parquet_path.name
    pq.write_table(table, parquet_path)
    manifest_file = published.manifest.files[0].model_copy(
        update={
            "size_bytes": parquet_path.stat().st_size,
            "sha256": sha256_file(parquet_path),
        }
    )
    manifest = published.manifest.model_copy(
        update={"dataset_version": dataset_version, "files": (manifest_file,)}
    )
    manifest_bytes = canonical_manifest_bytes(manifest)
    manifest_path = version_directory / "manifest.json"
    manifest_path.write_bytes(manifest_bytes)
    return PublishedSilverDataset(
        version_directory=version_directory,
        parquet_path=parquet_path,
        manifest_path=manifest_path,
        manifest=manifest,
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        created=True,
    )


def test_corporate_action_spec_covers_exact_model_and_nested_values() -> None:
    schema = CORPORATE_ACTION_HISTORY_SPEC.arrow_schema

    assert schema.names == list(CorporateActionRecord.model_fields)
    assert schema.field("security_class").nullable is False
    assert schema.field("revision_sequence").type == pa.int32()
    assert schema.field("announced_at").type == pa.timestamp("us", tz="UTC")
    term_type = cast(pa.ListType, schema.field("terms").type).value_type
    assert isinstance(term_type, pa.StructType)
    assert term_type.names == [
        "term_type",
        "gross_cash_per_share_cny",
        "amount_basis",
        "currency",
        "shares_per_existing_share",
        "rights_per_existing_share",
        "subscription_price_per_share_cny",
        "post_event_shares_per_pre_event_share",
    ]
    assert CORPORATE_ACTION_HISTORY_SPEC.primary_key == (
        "symbol",
        "source_action_id",
        "revision_id",
    )
    assert CORPORATE_ACTION_HISTORY_SPEC.date_column == "announced_at"


def test_corporate_action_round_trip_and_permutation_are_idempotent(
    tmp_path: Path,
) -> None:
    records = _all_term_actions()
    layout = _layout(tmp_path)

    first = publish_corporate_action_history(
        layout=layout,
        records=tuple(reversed(records)),
        context=_context(),
    )
    second = publish_corporate_action_history(
        layout=layout,
        records=records,
        context=_context(run_ids=(_RUN_ID, "supporting-run")),
    )
    replayed = load_corporate_action_history(
        first.manifest_path,
        expected_manifest_sha256=first.manifest_sha256,
    )

    expected = tuple(sorted(records, key=lambda item: item.primary_key))
    assert replayed == expected
    assert first.created is True
    assert second.created is False
    assert second.manifest_sha256 == first.manifest_sha256
    assert pq.ParquetFile(first.parquet_path).read().schema.equals(
        CORPORATE_ACTION_HISTORY_SPEC.arrow_schema,
        check_metadata=True,
    )


def test_corporate_action_load_requires_explicit_hash_and_verified_content(
    tmp_path: Path,
) -> None:
    published = publish_corporate_action_history(
        layout=_layout(tmp_path),
        records=(_cash_action(),),
        context=_context(),
    )

    with pytest.raises(ValueError, match="explicit lower-case SHA-256"):
        load_corporate_action_history(
            published.manifest_path,
            expected_manifest_sha256=published.manifest_sha256.upper(),
        )
    with pytest.raises(SilverStorageError, match="explicit lower-case"):
        load_reference_dataset(
            published.manifest_path,
            CORPORATE_ACTION_HISTORY_SPEC,
        )
    with pytest.raises(ManifestIntegrityError, match="SHA-256"):
        load_corporate_action_history(
            published.manifest_path,
            expected_manifest_sha256="0" * 64,
        )

    published.parquet_path.write_bytes(b"tampered parquet")
    with pytest.raises(ManifestIntegrityError):
        load_corporate_action_history(
            published.manifest_path,
            expected_manifest_sha256=published.manifest_sha256,
        )


@pytest.mark.parametrize("case", ["schema", "domain"])
def test_corporate_action_replay_rejects_self_consistent_tamper(
    tmp_path: Path,
    case: str,
) -> None:
    published = publish_corporate_action_history(
        layout=_layout(tmp_path),
        records=(_cash_action(),),
        context=_context(),
    )
    forged = _forge_corporate_artifact(published, case=case)

    with pytest.raises(SilverStorageError):
        load_corporate_action_history(
            forged.manifest_path,
            expected_manifest_sha256=forged.manifest_sha256,
        )


def test_corporate_action_replay_rejects_noncanonical_location(
    tmp_path: Path,
) -> None:
    published = publish_corporate_action_history(
        layout=_layout(tmp_path),
        records=(_cash_action(),),
        context=_context(),
    )
    copied_directory = tmp_path / "detached-copy"
    copied_directory.mkdir()
    copied_manifest = copied_directory / "manifest.json"
    shutil.copy2(published.manifest_path, copied_manifest)
    shutil.copy2(published.parquet_path, copied_directory / published.parquet_path.name)

    with pytest.raises(SilverStorageError, match="content-addressed location"):
        load_corporate_action_history(
            copied_manifest,
            expected_manifest_sha256=published.manifest_sha256,
        )


def test_generic_corporate_action_admission_recomputes_quality_and_identity(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    record = _cash_action()
    rows = (record.model_dump(mode="python"),)
    forged_quality = QualityReport(
        dataset=DatasetName.CORPORATE_ACTION,
        row_count=1,
        issues=(
            QualityIssue(
                code="forged.warning",
                severity=QualitySeverity.WARNING,
                message="forged",
            ),
        ),
    )

    with pytest.raises(SilverStorageError, match="recomputed canonical report"):
        publish_reference_dataset(
            layout=layout,
            spec=CORPORATE_ACTION_HISTORY_SPEC,
            rows=rows,
            quality_report=forged_quality,
            context=_context(),
        )
    with pytest.raises(SilverStorageError, match="CORPORATE_ACTION_HISTORY_SPEC"):
        publish_reference_dataset(
            layout=layout,
            spec=replace(CORPORATE_ACTION_HISTORY_SPEC),
            rows=rows,
            quality_report=validate_corporate_action_history((record,)),
            context=_context(),
        )
    assert not layout.silver.exists()


@pytest.mark.parametrize(
    ("records", "context"),
    [
        pytest.param(
            (_cash_action(provider="other_provider"),),
            _context(),
            id="provider",
        ),
        pytest.param(
            (_cash_action(run_id="undeclared-run"),),
            _context(),
            id="run",
        ),
    ],
)
def test_corporate_action_admission_binds_provider_and_run_lineage(
    tmp_path: Path,
    records: tuple[CorporateActionRecord, ...],
    context: SilverWriteContext,
) -> None:
    with pytest.raises(SilverStorageError):
        publish_corporate_action_history(
            layout=_layout(tmp_path),
            records=records,
            context=context,
        )


def test_generic_corporate_action_admission_rejects_noncanonical_nested_row(
    tmp_path: Path,
) -> None:
    record = _cash_action()
    row = record.model_dump(mode="python")
    term = dict(cast(dict[str, object], row["terms"][0]))
    term["unknown_nested_evidence"] = "forged"
    row["terms"] = (term,)

    with pytest.raises(SilverStorageError, match="domain validation"):
        publish_reference_dataset(
            layout=_layout(tmp_path),
            spec=CORPORATE_ACTION_HISTORY_SPEC,
            rows=(row,),
            quality_report=validate_corporate_action_history((record,)),
            context=_context(),
        )


def test_generic_corporate_action_admission_replays_document_evidence_conflicts(
    tmp_path: Path,
) -> None:
    first = _cash_action()
    conflicting = _cash_action(
        symbol="000001.SZ",
        source_action_id="distribution-2",
    ).model_copy(update={"source_document_id": first.source_document_id})
    forged_green = QualityReport(
        dataset=DatasetName.CORPORATE_ACTION,
        row_count=2,
    )

    with pytest.raises(SilverStorageError, match="recomputed RED"):
        publish_reference_dataset(
            layout=_layout(tmp_path),
            spec=CORPORATE_ACTION_HISTORY_SPEC,
            rows=tuple(
                record.model_dump(mode="python")
                for record in (first, conflicting)
            ),
            quality_report=forged_green,
            context=_context(),
        )


def test_announcement_spec_covers_exact_model_and_nested_evidence() -> None:
    schema = ANNOUNCEMENT_METADATA_HISTORY_SPEC.arrow_schema

    assert schema.names == list(AnnouncementDocumentMetadata.model_fields)
    assert schema.field("published_at").type == pa.timestamp("us", tz="UTC")
    assert schema.field("byte_size").type == pa.int64()
    relation_type = cast(pa.ListType, schema.field("relations").type).value_type
    status_type = cast(
        pa.ListType,
        schema.field("source_status_evidence").type,
    ).value_type
    assert isinstance(relation_type, pa.StructType)
    assert isinstance(status_type, pa.StructType)
    assert relation_type.names == list(AnnouncementDocumentRelation.model_fields)
    assert status_type.names == list(AnnouncementSourceStatusEvidence.model_fields)
    assert status_type.field("pit").type.equals(
        CORPORATE_ACTION_HISTORY_SPEC.arrow_schema.field("pit").type
    )
    assert ANNOUNCEMENT_METADATA_HISTORY_SPEC.primary_key == ("document_id",)
    assert ANNOUNCEMENT_METADATA_HISTORY_SPEC.date_column == "published_at"


def test_announcement_round_trip_and_permutation_are_idempotent(
    tmp_path: Path,
) -> None:
    original = _announcement(statuses=(_status_evidence(),))
    correction = _announcement(
        document_id="cninfo:doc-2",
        source_announcement_id="doc-2",
        published_at=datetime(2025, 4, 2, 1, tzinfo=UTC),
        relations=(
            AnnouncementDocumentRelation(
                relation_type=AnnouncementRelationType.CORRECTS,
                target_document_id=original.document_id,
            ),
        ),
    )
    layout = _layout(tmp_path)

    first = publish_announcement_metadata_history(
        layout=layout,
        records=(correction, original),
        context=_context(),
    )
    second = publish_announcement_metadata_history(
        layout=layout,
        records=(original, correction),
        context=_context(run_ids=(_RUN_ID, "supporting-announcement-run")),
    )
    replayed = load_announcement_metadata_history(
        first.manifest_path,
        expected_manifest_sha256=first.manifest_sha256,
    )

    assert replayed == (original, correction)
    assert replayed[0].source_status_evidence == (_status_evidence(),)
    assert replayed[1].relations[0].assertion_basis == "source_explicit"
    assert first.created is True
    assert second.created is False
    assert second.manifest_sha256 == first.manifest_sha256
    assert pq.ParquetFile(first.parquet_path).read().schema.equals(
        ANNOUNCEMENT_METADATA_HISTORY_SPEC.arrow_schema,
        check_metadata=True,
    )


def test_announcement_load_requires_explicit_lowercase_hash(
    tmp_path: Path,
) -> None:
    published = publish_announcement_metadata_history(
        layout=_layout(tmp_path),
        records=(_announcement(),),
        context=_context(),
    )

    with pytest.raises(ValueError, match="explicit lower-case SHA-256"):
        load_announcement_metadata_history(
            published.manifest_path,
            expected_manifest_sha256=published.manifest_sha256.upper(),
        )
    with pytest.raises(SilverStorageError, match="explicit lower-case"):
        load_reference_dataset(
            published.manifest_path,
            ANNOUNCEMENT_METADATA_HISTORY_SPEC,
        )
    with pytest.raises(ManifestIntegrityError, match="SHA-256"):
        load_announcement_metadata_history(
            published.manifest_path,
            expected_manifest_sha256="f" * 64,
        )


def test_announcement_replay_checks_nested_evidence_lineage(
    tmp_path: Path,
) -> None:
    published = publish_announcement_metadata_history(
        layout=_layout(tmp_path),
        records=(_announcement(statuses=(_status_evidence(),)),),
        context=_context(),
    )
    forged = _forge_announcement_artifact(
        published,
        nested_run_id="undeclared-nested-status-run",
    )

    with pytest.raises(SilverStorageError, match="ingestion_run_id"):
        load_announcement_metadata_history(
            forged.manifest_path,
            expected_manifest_sha256=forged.manifest_sha256,
        )


def test_generic_announcement_admission_recomputes_quality_and_spec_identity(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    record = _announcement()
    rows = (record.model_dump(mode="python"),)
    forged_quality = QualityReport(
        dataset=DatasetName.ANNOUNCEMENT,
        row_count=1,
        issues=(
            QualityIssue(
                code="FORGED_WARNING",
                severity=QualitySeverity.WARNING,
                message="forged",
            ),
        ),
    )

    with pytest.raises(SilverStorageError, match="recomputed canonical report"):
        publish_reference_dataset(
            layout=layout,
            spec=ANNOUNCEMENT_METADATA_HISTORY_SPEC,
            rows=rows,
            quality_report=forged_quality,
            context=_context(),
        )
    with pytest.raises(
        SilverStorageError,
        match="ANNOUNCEMENT_METADATA_HISTORY_SPEC",
    ):
        publish_reference_dataset(
            layout=layout,
            spec=replace(ANNOUNCEMENT_METADATA_HISTORY_SPEC),
            rows=rows,
            quality_report=validate_announcement_metadata_history((record,)),
            context=_context(),
        )
    assert not layout.silver.exists()


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(
            _announcement(provider="other_provider"),
            id="top-level-provider",
        ),
        pytest.param(
            _announcement(
                statuses=(_status_evidence(run_id="undeclared-status-run"),)
            ),
            id="nested-status-run",
        ),
        pytest.param(
            _announcement(
                statuses=(
                    _status_evidence().model_copy(
                        update={
                            "pit": _status_evidence().pit.model_copy(
                                update={
                                    "ingested_at": _CREATED_AT
                                    + timedelta(microseconds=1)
                                }
                            )
                        }
                    ),
                )
            ),
            id="nested-status-after-artifact",
        ),
    ],
)
def test_announcement_admission_binds_all_provider_run_lineage(
    tmp_path: Path,
    record: AnnouncementDocumentMetadata,
) -> None:
    with pytest.raises(SilverStorageError):
        publish_announcement_metadata_history(
            layout=_layout(tmp_path),
            records=(record,),
            context=_context(),
        )


def test_generic_announcement_admission_rejects_inferred_relation_evidence(
    tmp_path: Path,
) -> None:
    original = _announcement()
    correction = _announcement(
        document_id="cninfo:doc-2",
        source_announcement_id="doc-2",
        published_at=datetime(2025, 4, 2, 1, tzinfo=UTC),
        relations=(
            AnnouncementDocumentRelation(
                relation_type=AnnouncementRelationType.CORRECTS,
                target_document_id=original.document_id,
            ),
        ),
    )
    row = correction.model_dump(mode="python")
    relation = dict(cast(dict[str, object], row["relations"][0]))
    relation["assertion_basis"] = "title_inference"
    row["relations"] = (relation,)

    with pytest.raises(SilverStorageError, match="domain validation"):
        publish_reference_dataset(
            layout=_layout(tmp_path),
            spec=ANNOUNCEMENT_METADATA_HISTORY_SPEC,
            rows=(row,),
            quality_report=validate_announcement_metadata_history(
                (original, correction)
            ),
            context=_context(),
        )
