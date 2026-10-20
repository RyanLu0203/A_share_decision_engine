from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal, cast

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.announcements import (
    ANNOUNCEMENT_STATUS_HASH_BASIS,
    ANNOUNCEMENT_STATUS_TIME_BASIS,
    AnnouncementAuthority,
    AnnouncementCategory,
    AnnouncementDocumentMetadata,
    AnnouncementLanguage,
    AnnouncementPublicationTimeBasis,
    AnnouncementSourceStatus,
    AnnouncementSourceStatusEvidence,
)
from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.corporate_actions import (
    AnnouncementTimeBasis,
    CashDividendTerm,
    CorporateActionKind,
    CorporateActionLifecycleStatus,
    CorporateActionRecord,
    CorporateActionRevisionKind,
    CorporateActionSchedule,
    CorporateActionSourceAuthority,
)
from ashare_decision_engine.storage import silver
from ashare_decision_engine.storage.announcements import (
    publish_announcement_metadata_history,
)
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.corporate_actions import (
    publish_corporate_action_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    canonical_manifest_bytes,
    sha256_file,
)
from ashare_decision_engine.storage.registry import (
    DatasetRegistryError,
    ProviderRunStart,
    register_published_dataset,
    start_provider_run,
)
from ashare_decision_engine.storage.silver import (
    ANNOUNCEMENT_METADATA_HISTORY_SPEC,
    CORPORATE_ACTION_HISTORY_SPEC,
    PublishedSilverDataset,
    ReferenceDatasetSpec,
    SilverWriteContext,
)

EventKind = Literal["corporate_action", "announcement"]

_RUN_ID = "run-event-registry-001"
_PROVIDER = "official_fixture"
_REQUEST_HASH = "request-event-registry-001"
_SOURCE_SCHEMA = "event-registry-source.v1"
_CODE_COMMIT = "commit-event-registry"
_CONFIG_HASH = "config-event-registry"
_STARTED_AT = datetime(2025, 3, 31, 23, tzinfo=UTC)
_PUBLISHED_AT = datetime(2025, 4, 1, 1, tzinfo=UTC)
_CREATED_AT = datetime(2025, 4, 7, 8, tzinfo=UTC)
_ENDED_AT = datetime(2025, 4, 7, 9, tzinfo=UTC)
_EVENT_DATE = date(2025, 4, 1)


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    state = connect_legacy_state_database(tmp_path / "state" / "registry.sqlite3")
    initialize_state_database(state)
    try:
        yield state
    finally:
        state.close()


def _layout(root: Path) -> LakeLayout:
    return LakeLayout(
        root=root / "data",
        artifacts_root=root / "artifacts",
        state_db=root / "data" / "state" / "state.sqlite3",
    )


def _context(
    *,
    run_ids: tuple[str, ...] = (_RUN_ID,),
    request_fingerprints: tuple[str, ...] = (_REQUEST_HASH,),
    source_schema_fingerprints: tuple[str, ...] = (_SOURCE_SCHEMA,),
) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=run_ids,
        providers=(_PROVIDER,),
        request_fingerprints=request_fingerprints,
        source_schema_fingerprints=source_schema_fingerprints,
        code_commit=_CODE_COMMIT,
        config_hash=_CONFIG_HASH,
        created_at=_CREATED_AT,
    )


def _pit(
    *,
    record_id: str,
    event_time: datetime = _PUBLISHED_AT,
    available_at: datetime | None = None,
    revision_id: str | None,
    source_updated_at: datetime | None = _PUBLISHED_AT,
) -> PITMetadata:
    available = available_at or event_time + timedelta(minutes=1)
    observed = available + timedelta(minutes=1)
    return PITMetadata(
        event_time=event_time,
        available_at=available,
        observed_at=observed,
        ingested_at=observed + timedelta(minutes=1),
        provider=_PROVIDER,
        source_record_id=record_id,
        source_updated_at=source_updated_at,
        revision_id=revision_id,
        ingestion_run_id=_RUN_ID,
    )


def _corporate_action() -> CorporateActionRecord:
    return CorporateActionRecord(
        symbol="600000.SH",
        source_action_id="distribution-1",
        action_kind=CorporateActionKind.DISTRIBUTION,
        lifecycle_status=CorporateActionLifecycleStatus.IMPLEMENTATION_ANNOUNCED,
        revision_id="revision-0",
        revision_sequence=0,
        revision_kind=CorporateActionRevisionKind.INITIAL,
        announced_at=_PUBLISHED_AT,
        announcement_time_basis=AnnouncementTimeBasis.SOURCE_TIMESTAMP,
        source_authority=CorporateActionSourceAuthority.CNINFO,
        source_document_id="cninfo:document-distribution-1",
        source_document_reference="cninfo://corporate-action/distribution-1",
        source_document_sha256="5" * 64,
        source_document_media_type="application/pdf",
        source_document_byte_size=4096,
        terms=(CashDividendTerm(gross_cash_per_share_cny=Decimal("0.10")),),
        schedule=CorporateActionSchedule(
            entitlement_record_date=date(2025, 5, 20),
            ex_entitlement_date=date(2025, 5, 21),
            cash_payment_date=date(2025, 5, 23),
        ),
        pit=_pit(record_id="corporate-source-1", revision_id="revision-0"),
    )


def _announcement() -> AnnouncementDocumentMetadata:
    first_observed_at = datetime(2025, 4, 5, 1, tzinfo=UTC)
    status = AnnouncementSourceStatusEvidence(
        status_evidence_id="cninfo:doc-1:status-1",
        status=AnnouncementSourceStatus.SOURCE_UNAVAILABLE,
        source_reference="https://www.cninfo.com.cn/status/doc-1",
        evidence_sha256="3" * 64,
        hash_basis=ANNOUNCEMENT_STATUS_HASH_BASIS,
        first_observed_at=first_observed_at,
        time_basis=ANNOUNCEMENT_STATUS_TIME_BASIS,
        pit=_pit(
            record_id="cninfo:doc-1:status-1",
            event_time=first_observed_at,
            available_at=first_observed_at,
            revision_id=None,
            source_updated_at=None,
        ).model_copy(update={"observed_at": first_observed_at}),
    )
    return AnnouncementDocumentMetadata(
        document_id="cninfo:doc-1",
        source_announcement_id="doc-1",
        authority=AnnouncementAuthority.CNINFO,
        symbols=("600000.SH",),
        category=AnnouncementCategory.CORPORATE_ACTION,
        source_document_type_raw="权益分派公告",
        language=AnnouncementLanguage.SIMPLIFIED_CHINESE,
        title="权益分派公告",
        source_document_reference=(
            "https://www.cninfo.com.cn/new/disclosure/detail/doc-1"
        ),
        document_sha256="1" * 64,
        media_type="application/pdf",
        byte_size=4096,
        source_status_evidence=(status,),
        published_at=_PUBLISHED_AT,
        publication_time_basis=AnnouncementPublicationTimeBasis.SOURCE_TIMESTAMP,
        pit=_pit(record_id="cninfo:doc-1", revision_id=None),
    )


def _publish(kind: EventKind, layout: LakeLayout) -> PublishedSilverDataset:
    if kind == "corporate_action":
        return publish_corporate_action_history(
            layout=layout,
            records=(_corporate_action(),),
            context=_context(),
        )
    return publish_announcement_metadata_history(
        layout=layout,
        records=(_announcement(),),
        context=_context(),
    )


def _dataset(kind: EventKind) -> DatasetName:
    if kind == "corporate_action":
        return DatasetName.CORPORATE_ACTION
    return DatasetName.ANNOUNCEMENT


def _spec(kind: EventKind) -> ReferenceDatasetSpec:
    if kind == "corporate_action":
        return CORPORATE_ACTION_HISTORY_SPEC
    return ANNOUNCEMENT_METADATA_HISTORY_SPEC


def _start_run(
    connection: sqlite3.Connection,
    kind: EventKind,
    *,
    expected_rows: int = 1,
) -> None:
    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=_RUN_ID,
            provider=_PROVIDER,
            dataset=_dataset(kind),
            request_hash=_REQUEST_HASH,
            started_at=_STARTED_AT,
            code_commit=_CODE_COMMIT,
            config_hash=_CONFIG_HASH,
            expected_rows=expected_rows,
        ),
    )


def _register(
    connection: sqlite3.Connection,
    published: PublishedSilverDataset,
    *,
    data_root: Path,
) -> None:
    register_published_dataset(
        connection,
        published,
        data_root=data_root,
        primary_run_id=_RUN_ID,
        ended_at=_ENDED_AT,
        received_rows=1,
        accepted_rows=1,
        rejected_rows=0,
        primary_source_schema_fingerprint=_SOURCE_SCHEMA,
        last_successful_event_date=_EVENT_DATE,
    )


def _forge_self_consistent_event_artifact(
    published: PublishedSilverDataset,
    *,
    kind: EventKind,
) -> PublishedSilverDataset:
    rows = pq.ParquetFile(published.parquet_path).read().to_pylist()
    if kind == "corporate_action":
        rows[0]["security_class"] = "fund"
    else:
        statuses = cast(list[dict[str, object]], rows[0]["source_status_evidence"])
        pit = dict(cast(dict[str, object], statuses[0]["pit"]))
        pit["ingestion_run_id"] = "undeclared-nested-status-run"
        statuses[0]["pit"] = pit

    spec = _spec(kind)
    table = pa.Table.from_pylist(rows, schema=spec.arrow_schema)
    dataset_version = silver._dataset_version(
        table,
        spec,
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


@pytest.mark.parametrize("kind", ["corporate_action", "announcement"])
def test_valid_event_artifact_replays_then_registers(
    tmp_path: Path,
    connection: sqlite3.Connection,
    kind: EventKind,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(kind, layout)
    _start_run(connection, kind)

    _register(connection, published, data_root=layout.root)

    run = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (_RUN_ID,),
    ).fetchone()
    version = connection.execute(
        "SELECT dataset FROM dataset_versions"
    ).fetchone()
    watermark = connection.execute(
        "SELECT last_dataset_version FROM watermarks"
    ).fetchone()
    assert run["status"] == "SUCCESS"
    assert version["dataset"] == _dataset(kind).value
    assert watermark["last_dataset_version"] == published.manifest.dataset_version


@pytest.mark.parametrize("kind", ["corporate_action", "announcement"])
def test_invalid_self_consistent_event_cannot_advance_registry_state(
    tmp_path: Path,
    connection: sqlite3.Connection,
    kind: EventKind,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(kind, layout)
    forged = _forge_self_consistent_event_artifact(published, kind=kind)
    _start_run(connection, kind)

    with pytest.raises(DatasetRegistryError, match="canonical domain replay"):
        _register(connection, forged, data_root=layout.root)

    run = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (_RUN_ID,),
    ).fetchone()
    assert run["status"] == "RUNNING"
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_announcement_nested_supporting_run_must_exist_before_registration(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    supporting_run_id = "run-announcement-nested-support"
    supporting_request = "request-announcement-nested-support"
    supporting_schema = "announcement-nested-support.v1"
    record = _announcement()
    status = record.source_status_evidence[0]
    supporting_status = status.model_copy(
        update={
            "pit": status.pit.model_copy(
                update={"ingestion_run_id": supporting_run_id}
            )
        }
    )
    record = record.model_copy(
        update={"source_status_evidence": (supporting_status,)}
    )
    published = publish_announcement_metadata_history(
        layout=layout,
        records=(record,),
        context=_context(
            run_ids=(_RUN_ID, supporting_run_id),
            request_fingerprints=(_REQUEST_HASH, supporting_request),
            source_schema_fingerprints=(_SOURCE_SCHEMA, supporting_schema),
        ),
    )
    _start_run(connection, "announcement")

    with pytest.raises(DatasetRegistryError, match="provider run does not exist"):
        _register(connection, published, data_root=layout.root)

    run = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (_RUN_ID,),
    ).fetchone()
    assert run["status"] == "RUNNING"
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


@pytest.mark.parametrize("kind", ["corporate_action", "announcement"])
def test_event_expected_rows_mismatch_fails_before_registry_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
    kind: EventKind,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(kind, layout)
    _start_run(connection, kind, expected_rows=2)

    with pytest.raises(DatasetRegistryError, match="exactly equal received_rows"):
        _register(connection, published, data_root=layout.root)

    assert connection.in_transaction is False
    run = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (_RUN_ID,),
    ).fetchone()
    assert run["status"] == "RUNNING"
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0
