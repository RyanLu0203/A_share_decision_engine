from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityReport
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
    transaction,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.registry import (
    DatasetRegistrationResult,
    DatasetRegistryConflictError,
    DatasetRegistryError,
    ProviderRunStart,
    complete_provider_run,
    fail_provider_run,
    register_published_dataset,
    start_provider_run,
)
from ashare_decision_engine.storage.silver import (
    PublishedSilverDataset,
    ReferenceDatasetSpec,
    SilverWriteContext,
    publish_reference_dataset,
)

_STARTED_AT = datetime(2026, 9, 2, 7, tzinfo=UTC)
_ENDED_AT = datetime(2026, 9, 2, 8, tzinfo=UTC)
_SOURCE_SCHEMA = "source-schema-v1"
_CODE_COMMIT = "commit-abc"
_CONFIG_HASH = "config-abc"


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


def _spec() -> ReferenceDatasetSpec:
    return ReferenceDatasetSpec(
        dataset=DatasetName.SECURITY_MASTER,
        table="registry_fixture",
        schema_version="registry_fixture.v1",
        normalizer_version="registry_fixture.normalizer.v1",
        arrow_schema=pa.schema(
            [
                pa.field("symbol", pa.string(), nullable=False),
                pa.field("effective_from", pa.date32(), nullable=False),
            ],
            metadata={b"canonical_schema": b"registry_fixture.v1"},
        ),
        primary_key=("symbol", "effective_from"),
        date_column="effective_from",
    )


def _rows() -> list[dict[str, object]]:
    return [
        {"symbol": "600001.SH", "effective_from": date(2020, 1, 2)},
        {"symbol": "000001.SZ", "effective_from": date(2020, 1, 1)},
    ]


def _publish(
    layout: LakeLayout,
    *,
    run_id: str,
    request_hash: str,
    rows: list[dict[str, object]] | None = None,
) -> PublishedSilverDataset:
    canonical_rows = _rows() if rows is None else rows
    return publish_reference_dataset(
        layout=layout,
        spec=_spec(),
        rows=canonical_rows,
        quality_report=QualityReport(
            dataset=DatasetName.SECURITY_MASTER,
            row_count=len(canonical_rows),
        ),
        context=SilverWriteContext(
            run_ids=(run_id,),
            providers=("fixture",),
            request_fingerprints=(request_hash,),
            source_schema_fingerprints=(_SOURCE_SCHEMA,),
            code_commit=_CODE_COMMIT,
            config_hash=_CONFIG_HASH,
            created_at=_STARTED_AT,
        ),
    )


def _run(run_id: str, request_hash: str) -> ProviderRunStart:
    return ProviderRunStart(
        run_id=run_id,
        provider="fixture",
        dataset=DatasetName.SECURITY_MASTER,
        request_hash=request_hash,
        started_at=_STARTED_AT,
        code_commit=_CODE_COMMIT,
        config_hash=_CONFIG_HASH,
        expected_rows=2,
    )


def _register(
    connection: sqlite3.Connection,
    published: PublishedSilverDataset,
    *,
    data_root: Path,
    run_id: str,
    ended_at: datetime = _ENDED_AT,
) -> DatasetRegistrationResult:
    return register_published_dataset(
        connection,
        published,
        data_root=data_root,
        primary_run_id=run_id,
        ended_at=ended_at,
        received_rows=2,
        accepted_rows=2,
        rejected_rows=0,
        primary_source_schema_fingerprint=_SOURCE_SCHEMA,
        last_successful_event_date=date(2020, 1, 2),
    )


def test_publish_and_register_is_atomic_and_same_call_is_idempotent(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-001", request_hash="request-001")

    assert start_provider_run(connection, _run("run-001", "request-001"))
    assert not start_provider_run(connection, _run("run-001", "request-001"))
    first = _register(
        connection,
        published,
        data_root=layout.root,
        run_id="run-001",
    )
    second = _register(
        connection,
        published,
        data_root=layout.root,
        run_id="run-001",
    )

    assert first.created_version
    assert not first.run_already_complete
    assert not second.created_version
    assert second.run_already_complete
    run = connection.execute("SELECT * FROM provider_runs WHERE run_id = 'run-001'").fetchone()
    version = connection.execute("SELECT * FROM dataset_versions").fetchone()
    watermark = connection.execute("SELECT * FROM watermarks").fetchone()
    assert run["status"] == "SUCCESS"
    assert run["accepted_rows"] == published.manifest.row_count
    assert version["manifest_path"] == (
        f"silver/dataset=security_master/version={published.manifest.dataset_version}/manifest.json"
    )
    assert version["manifest_hash"] == published.manifest_sha256
    assert watermark["last_dataset_version"] == published.manifest.dataset_version
    assert watermark["last_run_id"] == "run-001"
    with pytest.raises(DatasetRegistryConflictError, match="watermark disagrees"):
        register_published_dataset(
            connection,
            published,
            data_root=layout.root,
            primary_run_id="run-001",
            ended_at=_ENDED_AT,
            received_rows=2,
            accepted_rows=2,
            rejected_rows=0,
            primary_source_schema_fingerprint=_SOURCE_SCHEMA,
            last_successful_event_date=date(2020, 1, 1),
        )


def test_same_content_from_a_new_run_reuses_version_and_advances_run_lineage(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    first = _publish(layout, run_id="run-001", request_hash="request-001")
    start_provider_run(connection, _run("run-001", "request-001"))
    _register(connection, first, data_root=layout.root, run_id="run-001")

    second = _publish(
        layout,
        run_id="run-002",
        request_hash="request-002",
        rows=list(reversed(_rows())),
    )
    assert not second.created
    start_provider_run(
        connection,
        replace(
            _run("run-002", "request-002"),
            started_at=_STARTED_AT + timedelta(hours=1),
        ),
    )
    result = _register(
        connection,
        second,
        data_root=layout.root,
        run_id="run-002",
        ended_at=_ENDED_AT + timedelta(hours=1),
    )

    assert not result.created_version
    assert not result.run_already_complete
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 1
    assert (
        connection.execute(
            "SELECT last_run_id FROM watermarks WHERE dataset = 'security_master'"
        ).fetchone()[0]
        == "run-002"
    )


def test_new_multi_source_version_requires_successful_supporting_runs(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    rows = _rows()
    published = publish_reference_dataset(
        layout=layout,
        spec=_spec(),
        rows=rows,
        quality_report=QualityReport(
            dataset=DatasetName.SECURITY_MASTER,
            row_count=len(rows),
        ),
        context=SilverWriteContext(
            run_ids=("run-primary", "run-fallback"),
            providers=("fixture", "fallback"),
            request_fingerprints=("request-primary", "request-fallback"),
            source_schema_fingerprints=(_SOURCE_SCHEMA, "fallback-schema-v1"),
            code_commit=_CODE_COMMIT,
            config_hash=_CONFIG_HASH,
            created_at=_STARTED_AT,
        ),
    )
    start_provider_run(connection, _run("run-primary", "request-primary"))
    start_provider_run(
        connection,
        replace(
            _run("run-fallback", "request-fallback"),
            provider="fallback",
        ),
    )

    with pytest.raises(DatasetRegistryConflictError, match="supporting manifest runs"):
        _register(
            connection,
            published,
            data_root=layout.root,
            run_id="run-primary",
        )
    complete_provider_run(
        connection,
        run_id="run-fallback",
        ended_at=_ENDED_AT - timedelta(minutes=15),
        received_rows=2,
        accepted_rows=2,
        rejected_rows=0,
        source_schema_fingerprint="fallback-schema-v1",
    )
    result = _register(
        connection,
        published,
        data_root=layout.root,
        run_id="run-primary",
    )

    assert result.created_version
    statuses = {
        row["run_id"]: row["status"]
        for row in connection.execute("SELECT run_id, status FROM provider_runs")
    }
    assert statuses == {"run-fallback": "SUCCESS", "run-primary": "SUCCESS"}


def test_nonpublishing_completion_records_actual_rows_independently_of_expectation(
    connection: sqlite3.Connection,
) -> None:
    """A request expectation must not overwrite or reject its observed count."""

    run = _run("run-comparison", "request-comparison")
    assert run.expected_rows == 2
    assert start_provider_run(connection, run)

    assert complete_provider_run(
        connection,
        run_id=run.run_id,
        ended_at=_ENDED_AT,
        received_rows=1,
        accepted_rows=1,
        rejected_rows=0,
        source_schema_fingerprint=_SOURCE_SCHEMA,
    )

    stored = connection.execute(
        "SELECT status, expected_rows, received_rows FROM provider_runs WHERE run_id = ?",
        (run.run_id,),
    ).fetchone()
    assert tuple(stored) == ("SUCCESS", 2, 1)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_failed_run_is_idempotent_and_never_advances_a_watermark(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-failed", request_hash="request-failed")
    start_provider_run(connection, _run("run-failed", "request-failed"))
    assert fail_provider_run(
        connection,
        run_id="run-failed",
        ended_at=_ENDED_AT,
        error_category="provider_unavailable",
        received_rows=0,
        accepted_rows=0,
        rejected_rows=0,
    )
    assert not fail_provider_run(
        connection,
        run_id="run-failed",
        ended_at=_ENDED_AT,
        error_category="provider_unavailable",
        received_rows=0,
        accepted_rows=0,
        rejected_rows=0,
    )
    with pytest.raises(DatasetRegistryConflictError, match="terminal"):
        _register(
            connection,
            published,
            data_root=layout.root,
            run_id="run-failed",
        )

    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_invalid_counts_and_times_leave_run_running(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-invalid", request_hash="request-invalid")
    start_provider_run(connection, _run("run-invalid", "request-invalid"))

    with pytest.raises(DatasetRegistryError, match="must equal received_rows"):
        register_published_dataset(
            connection,
            published,
            data_root=layout.root,
            primary_run_id="run-invalid",
            ended_at=_ENDED_AT,
            received_rows=2,
            accepted_rows=1,
            rejected_rows=0,
            primary_source_schema_fingerprint=_SOURCE_SCHEMA,
            last_successful_event_date=date(2020, 1, 2),
        )
    with pytest.raises(DatasetRegistryError, match="earlier than started_at"):
        _register(
            connection,
            published,
            data_root=layout.root,
            run_id="run-invalid",
            ended_at=_STARTED_AT - timedelta(seconds=1),
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        _register(
            connection,
            published,
            data_root=layout.root,
            run_id="run-invalid",
            ended_at=datetime(2026, 9, 2, 8),
        )

    run = connection.execute(
        "SELECT status, ended_at FROM provider_runs WHERE run_id = 'run-invalid'"
    ).fetchone()
    assert tuple(run) == ("RUNNING", None)
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_dataset_version_conflict_rolls_back_run_completion_and_watermark(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-conflict", request_hash="request-conflict")
    start_provider_run(connection, _run("run-conflict", "request-conflict"))
    with transaction(connection):
        connection.execute(
            """
            INSERT INTO dataset_versions(
                dataset_version, dataset, manifest_path, manifest_hash, created_at,
                row_count, min_event_time, max_event_time, quality_status
            ) VALUES (?, 'security_master', 'silver/conflict/manifest.json', ?, ?, 2, ?, ?, 'GREEN')
            """,
            (
                published.manifest.dataset_version,
                "f" * 64,
                "2026-09-02T07:00:00.000000Z",
                "2019-12-31T16:00:00.000000Z",
                "2020-01-01T16:00:00.000000Z",
            ),
        )

    with pytest.raises(DatasetRegistryConflictError, match="immutable manifest"):
        _register(
            connection,
            published,
            data_root=layout.root,
            run_id="run-conflict",
        )

    run = connection.execute(
        "SELECT status, ended_at FROM provider_runs WHERE run_id = 'run-conflict'"
    ).fetchone()
    assert tuple(run) == ("RUNNING", None)
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_trigger_abort_rolls_back_version_run_and_watermark_as_one_unit(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-trigger", request_hash="request-trigger")
    start_provider_run(connection, _run("run-trigger", "request-trigger"))
    connection.execute(
        """
        CREATE TRIGGER abort_registry_watermark
        BEFORE INSERT ON watermarks
        BEGIN
            SELECT RAISE(ABORT, 'injected watermark failure');
        END
        """
    )

    with pytest.raises(sqlite3.IntegrityError, match="injected watermark failure"):
        _register(
            connection,
            published,
            data_root=layout.root,
            run_id="run-trigger",
        )

    assert connection.in_transaction is False
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0
    run = connection.execute(
        "SELECT status, ended_at FROM provider_runs WHERE run_id = 'run-trigger'"
    ).fetchone()
    assert tuple(run) == ("RUNNING", None)


def test_watermark_cannot_regress_and_failed_transition_rolls_back(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    latest = _publish(layout, run_id="run-latest", request_hash="request-latest")
    start_provider_run(connection, _run("run-latest", "request-latest"))
    _register(connection, latest, data_root=layout.root, run_id="run-latest")

    older_rows = [{"symbol": "000001.SZ", "effective_from": date(2020, 1, 1)}]
    older = _publish(
        layout,
        run_id="run-older",
        request_hash="request-older",
        rows=older_rows,
    )
    start_provider_run(
        connection,
        replace(_run("run-older", "request-older"), expected_rows=1),
    )
    with pytest.raises(DatasetRegistryConflictError, match="cannot move backward"):
        register_published_dataset(
            connection,
            older,
            data_root=layout.root,
            primary_run_id="run-older",
            ended_at=_ENDED_AT + timedelta(hours=1),
            received_rows=1,
            accepted_rows=1,
            rejected_rows=0,
            primary_source_schema_fingerprint=_SOURCE_SCHEMA,
            last_successful_event_date=date(2020, 1, 1),
        )

    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 1
    watermark = connection.execute("SELECT * FROM watermarks").fetchone()
    assert watermark["last_successful_event_date"] == "2020-01-02"
    assert watermark["last_run_id"] == "run-latest"
    run = connection.execute(
        "SELECT status, ended_at FROM provider_runs WHERE run_id = 'run-older'"
    ).fetchone()
    assert tuple(run) == ("RUNNING", None)


def test_manifest_outside_data_root_and_symlink_are_rejected_before_transaction(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path / "source")
    published = _publish(layout, run_id="run-path", request_hash="request-path")
    start_provider_run(connection, _run("run-path", "request-path"))
    unrelated_root = tmp_path / "unrelated-data"
    unrelated_root.mkdir()

    with pytest.raises(DatasetRegistryError, match="below data_root"):
        _register(
            connection,
            published,
            data_root=unrelated_root,
            run_id="run-path",
        )

    symlink_root = tmp_path / "symlink-data"
    version_link = (
        symlink_root
        / "silver"
        / "dataset=security_master"
        / f"version={published.manifest.dataset_version}"
    )
    version_link.parent.mkdir(parents=True)
    version_link.symlink_to(published.version_directory, target_is_directory=True)
    linked = replace(
        published,
        version_directory=version_link,
        parquet_path=version_link / published.parquet_path.name,
        manifest_path=version_link / published.manifest_path.name,
    )
    with pytest.raises(DatasetRegistryError, match="symbolic links"):
        _register(
            connection,
            linked,
            data_root=symlink_root,
            run_id="run-path",
        )

    run = connection.execute(
        "SELECT status, ended_at FROM provider_runs WHERE run_id = 'run-path'"
    ).fetchone()
    assert tuple(run) == ("RUNNING", None)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0


def test_run_start_and_failure_replays_reject_conflicting_metadata(
    connection: sqlite3.Connection,
) -> None:
    run = _run("run-state", "request-state")
    start_provider_run(connection, run)
    with pytest.raises(DatasetRegistryConflictError, match="different provider-request"):
        start_provider_run(connection, replace(run, request_hash="different-request"))

    fail_provider_run(
        connection,
        run_id="run-state",
        ended_at=_ENDED_AT,
        error_category="bad_payload",
        received_rows=1,
        accepted_rows=0,
        rejected_rows=1,
    )
    with pytest.raises(DatasetRegistryConflictError, match="FAILED run replay"):
        fail_provider_run(
            connection,
            run_id="run-state",
            ended_at=_ENDED_AT,
            error_category="different_failure",
            received_rows=1,
            accepted_rows=0,
            rejected_rows=1,
        )


def test_provider_run_start_rejects_invalid_count_and_time() -> None:
    with pytest.raises(ValueError, match="nonnegative integer"):
        replace(_run("run-negative", "request-negative"), expected_rows=-1)
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(_run("run-naive", "request-naive"), started_at=datetime(2026, 9, 2, 7))
