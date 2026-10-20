from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal, cast
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.fundamentals import (
    FUNDAMENTAL_FACT_EVIDENCE_KIND,
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    FundamentalUnit,
    PeriodBasis,
    PublicationTimeBasis,
    RevisionStatus,
    StatementType,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage import silver
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.fundamentals import (
    publish_fundamental_fact_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    ManifestQualitySummary,
    canonical_manifest_bytes,
    sha256_file,
)
from ashare_decision_engine.storage.registry import (
    DatasetRegistryError,
    ProviderRunStart,
    complete_provider_run,
    register_published_dataset,
    start_provider_run,
)
from ashare_decision_engine.storage.silver import (
    FUNDAMENTAL_FACT_PIT_SPEC,
    PublishedSilverDataset,
    SilverWriteContext,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_RUN_ID = "run-fundamental-registry-001"
_PROVIDER = "licensed_fundamentals"
_REQUEST_HASH = "request-fundamental-registry-001"
_SOURCE_SCHEMA = "fundamental-source-schema.v1"
_CODE_COMMIT = "commit-fundamental-registry"
_CONFIG_HASH = "config-fundamental-registry"
_PERIOD_END = date(2023, 12, 31)
_STARTED_AT = datetime(2024, 3, 29, 6, tzinfo=UTC)
_CREATED_AT = datetime(2024, 4, 15, 9, tzinfo=UTC)
_ENDED_AT = datetime(2024, 4, 15, 10, tzinfo=UTC)

ForgeCase = Literal[
    "wrong_evidence",
    "invalid_company_type",
    "revision_sequence_gap",
    "undeclared_run",
    "provider_run_mismatch",
    "forged_quality",
]


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    state_connection = connect_legacy_state_database(tmp_path / "state" / "registry.sqlite3")
    initialize_state_database(state_connection)
    try:
        yield state_connection
    finally:
        state_connection.close()


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data" / "state" / "state.sqlite3",
    )


def _fact(sequence: int) -> FundamentalFactRecord:
    revision_id = f"revision-{sequence}"
    published_at = datetime(2024, 3, 29, 7, tzinfo=UTC) + timedelta(
        days=17 * sequence
    )
    available_at = published_at + timedelta(hours=1)
    observed_at = available_at + timedelta(minutes=5)
    return FundamentalFactRecord(
        symbol="600000.SH",
        statement_type=StatementType.INCOME_STATEMENT,
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
        filing_type=FilingType.FY,
        period_basis=PeriodBasis.YEAR_TO_DATE,
        period_start=date(2023, 1, 1),
        period_end=_PERIOD_END,
        metric="revenue",
        value=Decimal("1000000000.25") + Decimal(sequence),
        unit=FundamentalUnit.CURRENCY,
        currency="CNY",
        source_company_type="1",
        revision_id=revision_id,
        revision_sequence=sequence,
        revision_status=(
            RevisionStatus.ORIGINAL if sequence == 0 else RevisionStatus.RESTATED
        ),
        published_at=published_at,
        publication_time_basis=PublicationTimeBasis.SOURCE_TIMESTAMP,
        source_document_reference=(
            f"licensed://filing/600000/2023/fy/{revision_id}"
        ),
        evidence_kind=FUNDAMENTAL_FACT_EVIDENCE_KIND,
        pit=PITMetadata(
            event_time=datetime.combine(_PERIOD_END, time(15), tzinfo=_SHANGHAI),
            available_at=available_at,
            observed_at=observed_at,
            ingested_at=observed_at + timedelta(minutes=1),
            provider=_PROVIDER,
            source_record_id=f"filing-{revision_id}-revenue",
            source_updated_at=published_at,
            revision_id=revision_id,
            ingestion_run_id=_RUN_ID,
        ),
    )


def _publish(layout: LakeLayout) -> PublishedSilverDataset:
    return publish_fundamental_fact_history(
        layout=layout,
        records=(_fact(0), _fact(1)),
        context=SilverWriteContext(
            run_ids=(_RUN_ID,),
            providers=(_PROVIDER,),
            request_fingerprints=(_REQUEST_HASH,),
            source_schema_fingerprints=(_SOURCE_SCHEMA,),
            code_commit=_CODE_COMMIT,
            config_hash=_CONFIG_HASH,
            created_at=_CREATED_AT,
        ),
    )


def _start_run(connection: sqlite3.Connection) -> None:
    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=_RUN_ID,
            provider=_PROVIDER,
            dataset=DatasetName.FUNDAMENTAL_PIT,
            request_hash=_REQUEST_HASH,
            started_at=_STARTED_AT,
            code_commit=_CODE_COMMIT,
            config_hash=_CONFIG_HASH,
            expected_rows=2,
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
        received_rows=2,
        accepted_rows=2,
        rejected_rows=0,
        primary_source_schema_fingerprint=_SOURCE_SCHEMA,
        last_successful_event_date=_PERIOD_END,
    )


def _forge_self_consistent_artifact(
    published: PublishedSilverDataset,
    *,
    case: ForgeCase,
) -> tuple[PublishedSilverDataset, str]:
    rows = pq.ParquetFile(published.parquet_path).read().to_pylist()
    quality = published.manifest.quality
    manifest_providers = published.manifest.providers

    if case == "wrong_evidence":
        invalid_value = "forged_wrong_evidence_marker"
        rows[0]["evidence_kind"] = invalid_value
    elif case == "invalid_company_type":
        invalid_value = "forged/company/type"
        rows[0]["source_company_type"] = invalid_value
    elif case == "revision_sequence_gap":
        invalid_value = "forged_revision_sequence_gap_marker"
        restatement = next(row for row in rows if row["revision_sequence"] == 1)
        restatement["revision_sequence"] = 2
    elif case == "undeclared_run":
        invalid_value = "forged-undeclared-run-marker"
        pit = dict(cast(dict[str, object], rows[0]["pit"]))
        pit["ingestion_run_id"] = invalid_value
        rows[0]["pit"] = pit
    elif case == "provider_run_mismatch":
        invalid_value = "forged_provider_marker"
        for row in rows:
            pit = dict(cast(dict[str, object], row["pit"]))
            pit["provider"] = invalid_value
            row["pit"] = pit
        manifest_providers = (invalid_value,)
    else:
        invalid_value = "FORGED_QUALITY_MARKER"
        quality = ManifestQualitySummary(
            status=QualityStatus.AMBER,
            warning_count=1,
            error_count=0,
            issue_codes=(invalid_value,),
        )

    table = pa.Table.from_pylist(
        rows,
        schema=FUNDAMENTAL_FACT_PIT_SPEC.arrow_schema,
    )
    dataset_version = silver._dataset_version(
        table,
        FUNDAMENTAL_FACT_PIT_SPEC,
        quality,
    )
    version_directory = (
        published.version_directory.parent / f"version={dataset_version}"
    )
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
        update={
            "dataset_version": dataset_version,
            "files": (manifest_file,),
            "providers": manifest_providers,
            "quality": quality,
        }
    )
    manifest_bytes = canonical_manifest_bytes(manifest)
    manifest_path = version_directory / "manifest.json"
    manifest_path.write_bytes(manifest_bytes)
    return (
        PublishedSilverDataset(
            version_directory=version_directory,
            parquet_path=parquet_path,
            manifest_path=manifest_path,
            manifest=manifest,
            manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
            created=True,
        ),
        invalid_value,
    )


def test_valid_fundamental_artifact_registers(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout)
    _start_run(connection)

    _register(connection, published, data_root=layout.root)

    run = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (_RUN_ID,),
    ).fetchone()
    version = connection.execute("SELECT dataset FROM dataset_versions").fetchone()
    watermark = connection.execute(
        "SELECT last_dataset_version FROM watermarks"
    ).fetchone()
    assert run["status"] == "SUCCESS"
    assert version["dataset"] == DatasetName.FUNDAMENTAL_PIT.value
    assert watermark["last_dataset_version"] == published.manifest.dataset_version


def test_registered_version_cannot_be_reused_by_an_unpinned_primary_run(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout)
    _start_run(connection)
    _register(connection, published, data_root=layout.root)

    unrelated_run_id = "run-unrelated-fundamental"
    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=unrelated_run_id,
            provider="other_fundamentals",
            dataset=DatasetName.FUNDAMENTAL_PIT,
            request_hash="unrelated-request",
            started_at=_ENDED_AT + timedelta(minutes=1),
            code_commit="unrelated-commit",
            config_hash="unrelated-config",
            expected_rows=2,
        ),
    )

    with pytest.raises(
        DatasetRegistryError,
        match="primary run disagrees with immutable artifact lineage",
    ):
        register_published_dataset(
            connection,
            published,
            data_root=layout.root,
            primary_run_id=unrelated_run_id,
            ended_at=_ENDED_AT + timedelta(minutes=2),
            received_rows=2,
            accepted_rows=2,
            rejected_rows=0,
            primary_source_schema_fingerprint="unrelated-schema",
            last_successful_event_date=_PERIOD_END,
        )

    unrelated = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (unrelated_run_id,),
    ).fetchone()
    watermark = connection.execute(
        "SELECT last_run_id FROM watermarks WHERE dataset = ?",
        (DatasetName.FUNDAMENTAL_PIT.value,),
    ).fetchone()
    assert unrelated["status"] == "RUNNING"
    assert watermark["last_run_id"] == _RUN_ID


def test_primary_run_cannot_start_after_its_rows_were_ingested(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout)
    late_start = _CREATED_AT + timedelta(days=1)
    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=_RUN_ID,
            provider=_PROVIDER,
            dataset=DatasetName.FUNDAMENTAL_PIT,
            request_hash=_REQUEST_HASH,
            started_at=late_start,
            code_commit=_CODE_COMMIT,
            config_hash=_CONFIG_HASH,
            expected_rows=2,
        ),
    )

    with pytest.raises(DatasetRegistryError, match="ingestion predates"):
        register_published_dataset(
            connection,
            published,
            data_root=layout.root,
            primary_run_id=_RUN_ID,
            ended_at=late_start + timedelta(hours=1),
            received_rows=2,
            accepted_rows=2,
            rejected_rows=0,
            primary_source_schema_fingerprint=_SOURCE_SCHEMA,
            last_successful_event_date=_PERIOD_END,
        )

    run = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (_RUN_ID,),
    ).fetchone()
    assert run["status"] == "RUNNING"
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_supporting_run_must_finish_before_artifact_creation_even_without_rows(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    supporting_run_id = "run-fundamental-supporting"
    supporting_request = "request-fundamental-supporting"
    supporting_schema = "fundamental-supporting-schema.v1"
    published = publish_fundamental_fact_history(
        layout=layout,
        records=(_fact(0), _fact(1)),
        context=SilverWriteContext(
            run_ids=(_RUN_ID, supporting_run_id),
            providers=(_PROVIDER,),
            request_fingerprints=(_REQUEST_HASH, supporting_request),
            source_schema_fingerprints=(_SOURCE_SCHEMA, supporting_schema),
            code_commit=_CODE_COMMIT,
            config_hash=_CONFIG_HASH,
            created_at=_CREATED_AT,
        ),
    )
    _start_run(connection)
    supporting_start = _CREATED_AT + timedelta(minutes=1)
    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=supporting_run_id,
            provider=_PROVIDER,
            dataset=DatasetName.FUNDAMENTAL_PIT,
            request_hash=supporting_request,
            started_at=supporting_start,
            code_commit=_CODE_COMMIT,
            config_hash=_CONFIG_HASH,
            expected_rows=0,
        ),
    )
    assert complete_provider_run(
        connection,
        run_id=supporting_run_id,
        ended_at=supporting_start + timedelta(minutes=1),
        received_rows=0,
        accepted_rows=0,
        rejected_rows=0,
        source_schema_fingerprint=supporting_schema,
    )

    with pytest.raises(DatasetRegistryError, match="artifact creation"):
        _register(connection, published, data_root=layout.root)

    primary = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (_RUN_ID,),
    ).fetchone()
    assert primary["status"] == "RUNNING"
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


@pytest.mark.parametrize(
    "case",
    [
        "wrong_evidence",
        "invalid_company_type",
        "revision_sequence_gap",
        "undeclared_run",
        "provider_run_mismatch",
        "forged_quality",
    ],
)
def test_domain_invalid_but_self_consistent_artifact_cannot_advance_registry(
    tmp_path: Path,
    connection: sqlite3.Connection,
    case: ForgeCase,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout)
    forged, invalid_value = _forge_self_consistent_artifact(published, case=case)
    _start_run(connection)

    with pytest.raises(DatasetRegistryError) as raised:
        _register(connection, forged, data_root=layout.root)

    assert invalid_value not in str(raised.value)
    run = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (_RUN_ID,),
    ).fetchone()
    assert run["status"] == "RUNNING"
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0
