from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.industry_membership import IndustryMembershipRecord
from ashare_decision_engine.storage import silver
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    canonical_manifest_bytes,
    sha256_file,
)
from ashare_decision_engine.storage.reference import (
    publish_industry_membership_history,
)
from ashare_decision_engine.storage.registry import (
    DatasetRegistryError,
    ProviderRunStart,
    register_published_dataset,
    start_provider_run,
)
from ashare_decision_engine.storage.silver import (
    INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
    PublishedSilverDataset,
    SilverWriteContext,
)

_RUN_ID = "run-membership-registry-001"
_PROVIDER = "licensed_fixture"
_REQUEST_HASH = "request-membership-registry-001"
_SOURCE_SCHEMA = "membership-source-schema.v1"
_CODE_COMMIT = "commit-membership-registry"
_CONFIG_HASH = "config-membership-registry"
_STARTED_AT = datetime(2026, 9, 2, 7, tzinfo=UTC)
_CREATED_AT = datetime(2026, 9, 2, 8, tzinfo=UTC)
_ENDED_AT = datetime(2026, 9, 2, 9, tzinfo=UTC)
_EFFECTIVE_FROM = date(2024, 1, 1)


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


def _record() -> IndustryMembershipRecord:
    event_time = datetime(2023, 12, 31, 16, tzinfo=UTC)
    available_at = event_time + timedelta(hours=1)
    observed_at = _STARTED_AT + timedelta(minutes=5)
    return IndustryMembershipRecord(
        symbol="600000.SH",
        taxonomy="CITIC",
        taxonomy_version="2024",
        level=1,
        industry_code="10",
        industry_name="银行",
        effective_from=_EFFECTIVE_FROM,
        effective_to=None,
        published_at=available_at - timedelta(minutes=15),
        source_document_reference="licensed://citic/2024/600000",
        evidence_kind="historical_effective_interval",
        pit=PITMetadata(
            event_time=event_time,
            available_at=available_at,
            observed_at=observed_at,
            ingested_at=observed_at + timedelta(minutes=1),
            provider=_PROVIDER,
            source_record_id="membership-source-001",
            source_updated_at=available_at - timedelta(minutes=30),
            revision_id="membership-revision-001",
            ingestion_run_id=_RUN_ID,
        ),
    )


def _publish(layout: LakeLayout) -> PublishedSilverDataset:
    return publish_industry_membership_history(
        layout=layout,
        records=(_record(),),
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
            dataset=DatasetName.INDUSTRY_MEMBERSHIP,
            request_hash=_REQUEST_HASH,
            started_at=_STARTED_AT,
            code_commit=_CODE_COMMIT,
            config_hash=_CONFIG_HASH,
            expected_rows=1,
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
        last_successful_event_date=_EFFECTIVE_FROM,
    )


def _forge_self_consistent_artifact(
    published: PublishedSilverDataset,
    *,
    case: Literal["current_snapshot", "undeclared_run"],
) -> tuple[PublishedSilverDataset, str]:
    rows = pq.ParquetFile(published.parquet_path).read().to_pylist()
    if case == "current_snapshot":
        invalid_value = "current_snapshot"
        rows[0]["evidence_kind"] = invalid_value
    else:
        invalid_value = "undeclared-raw-ingestion-run"
        pit = dict(cast(dict[str, object], rows[0]["pit"]))
        pit["ingestion_run_id"] = invalid_value
        rows[0]["pit"] = pit

    table = pa.Table.from_pylist(
        rows,
        schema=INDUSTRY_MEMBERSHIP_HISTORY_SPEC.arrow_schema,
    )
    dataset_version = silver._dataset_version(
        table,
        INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
        published.manifest.quality,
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


def test_valid_industry_membership_artifact_registers(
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
    assert version["dataset"] == DatasetName.INDUSTRY_MEMBERSHIP.value
    assert watermark["last_dataset_version"] == published.manifest.dataset_version


@pytest.mark.parametrize("case", ["current_snapshot", "undeclared_run"])
def test_domain_invalid_but_self_consistent_artifact_cannot_advance_registry(
    tmp_path: Path,
    connection: sqlite3.Connection,
    case: Literal["current_snapshot", "undeclared_run"],
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout)
    forged, invalid_value = _forge_self_consistent_artifact(published, case=case)
    _start_run(connection)

    with pytest.raises(
        DatasetRegistryError,
        match="failed canonical domain replay",
    ) as raised:
        _register(connection, forged, data_root=layout.root)

    assert invalid_value not in str(raised.value)
    run = connection.execute(
        "SELECT status FROM provider_runs WHERE run_id = ?",
        (_RUN_ID,),
    ).fetchone()
    assert run["status"] == "RUNNING"
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0
