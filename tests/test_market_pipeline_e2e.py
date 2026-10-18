from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.market_data import DailyBarRecord
from ashare_decision_engine.data.normalizers import (
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    normalize_tushare_daily_bars,
)
from ashare_decision_engine.data.quality import QualityReport
from ashare_decision_engine.storage.bronze import (
    PublishedBronzeResult,
    publish_bronze_result,
)
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_batch import (
    MarketBatchWriteContext,
    PublishedMarketBatch,
    publish_market_batch,
)
from ashare_decision_engine.storage.market_materializer import (
    MaterializedMarketBatchCommit,
    materialize_market_batch_commit,
)
from ashare_decision_engine.storage.market_replay import (
    MarketDatasetReplayIntegrityError,
    verify_market_dataset_replay,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    DatasetOperation,
    PartitionKey,
)
from ashare_decision_engine.storage.registry import (
    DatasetRegistryError,
    ProviderRunStart,
    register_market_dataset_commit,
    start_provider_run,
)

TRADE_DATE = date(2026, 9, 1)
PARTITION = PartitionKey(year=2026, month=9)
NORMALIZER_VERSION = TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _table(rows: tuple[DailyBarRecord, ...]) -> pa.Table:
    return market_records_to_arrow_table(rows, spec=DAILY_BAR_SPEC)


def _provider_result(
    *,
    run_id: str,
    rows: tuple[tuple[str, str], ...],
    observed_at: datetime,
) -> ProviderResult:
    symbols = tuple(sorted({symbol for symbol, _ in rows}))
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=symbols,
        options={},
    )
    source_rows = tuple(
        {
            "ts_code": symbol,
            "trade_date": TRADE_DATE.strftime("%Y%m%d"),
            "open": "10.00",
            "high": "12.00",
            "low": "9.00",
            "close": close,
            "pre_close": "9.90",
            "vol": "1000",
            "amount": "1040",
        }
        for symbol, close in rows
    )
    return ProviderResult(
        provider="tushare",
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=(
            "ts_code",
            "trade_date",
            "open",
            "high",
            "low",
            "close",
            "pre_close",
            "vol",
            "amount",
        ),
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=source_rows,
        request_id=run_id,
        source_schema_version="tushare.daily.unadjusted.source.v1",
    )


def _publish_batch(
    layout: LakeLayout,
    *,
    run_id: str,
    rows: tuple[DailyBarRecord, ...],
    bronze: PublishedBronzeResult,
    parent_version: str | None,
    created_at: datetime,
    code_commit: str,
    config_hash: str,
) -> tuple[PublishedMarketBatch, pa.Table]:
    table = _table(rows)
    assert bronze.source_lineage.run_id == run_id
    batch = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=table.num_rows,
        ),
        context=MarketBatchWriteContext(
            normalizer_version=NORMALIZER_VERSION,
            created_at=created_at,
            source_runs=(bronze.source_lineage,),
            primary_run_id=run_id,
            parent_dataset_version=parent_version,
            scope=BatchScope(
                start_date=TRADE_DATE,
                end_date=TRADE_DATE,
                affected_partitions=(PARTITION,),
                expected_universe_snapshot=None,
                symbols=tuple(sorted({row.symbol for row in rows})),
                full_expected_universe=False,
            ),
            daily_completeness=None,
            expected_rows=table.num_rows,
            code_commit=code_commit,
            config_hash=config_hash,
        ),
    )
    return batch, table


def _materialize(
    layout: LakeLayout,
    *,
    batch: PublishedMarketBatch,
    table: pa.Table,
    operation: DatasetOperation,
    partition_rows: int,
    batch_created_at: datetime,
) -> MaterializedMarketBatchCommit:
    return materialize_market_batch_commit(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        batch=batch,
        accepted_table=table,
        operation=operation,
        partition_quality_reports={
            PARTITION: QualityReport(
                dataset=DatasetName.DAILY_BAR,
                row_count=partition_rows,
            )
        },
        commit_quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=partition_rows,
        ),
        partition_created_at=batch_created_at + timedelta(minutes=10),
        commit_created_at=batch_created_at + timedelta(minutes=20),
    )


def _start_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    started_at: datetime,
    expected_rows: int,
    request_hash: str,
    code_commit: str,
    config_hash: str,
) -> None:
    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=run_id,
            provider="tushare",
            dataset=DatasetName.DAILY_BAR,
            request_hash=request_hash,
            started_at=started_at,
            expected_rows=expected_rows,
            code_commit=code_commit,
            config_hash=config_hash,
        ),
    )


def _register(
    connection: sqlite3.Connection,
    layout: LakeLayout,
    materialized: MaterializedMarketBatchCommit,
    *,
    run_id: str,
    ended_at: datetime,
    accepted_rows: int,
    source_schema_fingerprint: str,
):
    return register_market_dataset_commit(
        connection,
        materialized.commit,
        data_root=layout.root,
        spec=DAILY_BAR_SPEC,
        primary_run_id=run_id,
        ended_at=ended_at,
        received_rows=accepted_rows,
        accepted_rows=accepted_rows,
        rejected_rows=0,
        primary_source_schema_fingerprint=source_schema_fingerprint,
        last_successful_event_date=TRADE_DATE,
    )


def _database_snapshot(connection: sqlite3.Connection) -> tuple[tuple[object, ...], ...]:
    statements = (
        "SELECT * FROM provider_runs ORDER BY run_id",
        "SELECT * FROM dataset_versions ORDER BY created_at, dataset_version",
        "SELECT * FROM watermarks ORDER BY dataset",
    )
    return tuple(
        tuple(tuple(row) for row in connection.execute(statement).fetchall())
        for statement in statements
    )


def test_offline_initial_and_cross_build_upsert_register_and_replay_e2e(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    connection = connect_legacy_state_database(tmp_path / "state/registry.sqlite3")
    initialize_state_database(connection)
    try:
        initial_run_id = "run-initial"
        initial_code = "commit-initial"
        initial_config = "config-initial"
        initial_started_at = datetime(2026, 9, 2, 5, 50, tzinfo=UTC)
        initial_batch_at = datetime(2026, 9, 2, 6, tzinfo=UTC)
        initial_observed_at = initial_started_at + timedelta(minutes=5)
        initial_provider_result = _provider_result(
            run_id=initial_run_id,
            rows=(("600000.SH", "10.50"), ("600001.SH", "11.50")),
            observed_at=initial_observed_at,
        )
        initial_rows = normalize_tushare_daily_bars(initial_provider_result).records
        _start_run(
            connection,
            run_id=initial_run_id,
            started_at=initial_started_at,
            expected_rows=2,
            request_hash=initial_provider_result.request_fingerprint,
            code_commit=initial_code,
            config_hash=initial_config,
        )
        initial_bronze = publish_bronze_result(
            layout=layout,
            result=initial_provider_result,
        )
        initial_batch, initial_table = _publish_batch(
            layout,
            run_id=initial_run_id,
            rows=initial_rows,
            bronze=initial_bronze,
            parent_version=None,
            created_at=initial_batch_at,
            code_commit=initial_code,
            config_hash=initial_config,
        )
        initial = _materialize(
            layout,
            batch=initial_batch,
            table=initial_table,
            operation=DatasetOperation.APPEND,
            partition_rows=2,
            batch_created_at=initial_batch_at,
        )
        initial_ended_at = initial_batch_at + timedelta(minutes=30)
        initial_registration = _register(
            connection,
            layout,
            initial,
            run_id=initial_run_id,
            ended_at=initial_ended_at,
            accepted_rows=2,
            source_schema_fingerprint=initial_bronze.source_lineage.source_schema_fingerprint,
        )
        assert initial_registration.created_version is True
        assert initial_registration.run_already_complete is False

        child_run_id = "run-child-upsert"
        child_code = "commit-child"
        child_config = "config-child"
        child_started_at = datetime(2026, 9, 2, 6, 50, tzinfo=UTC)
        child_batch_at = datetime(2026, 9, 2, 7, tzinfo=UTC)
        child_observed_at = child_started_at + timedelta(minutes=5)
        child_provider_result = _provider_result(
            run_id=child_run_id,
            rows=(("600000.SH", "10.90"),),
            observed_at=child_observed_at,
        )
        child_rows = normalize_tushare_daily_bars(child_provider_result).records
        _start_run(
            connection,
            run_id=child_run_id,
            started_at=child_started_at,
            expected_rows=1,
            request_hash=child_provider_result.request_fingerprint,
            code_commit=child_code,
            config_hash=child_config,
        )
        child_bronze = publish_bronze_result(
            layout=layout,
            result=child_provider_result,
        )
        child_batch, child_table = _publish_batch(
            layout,
            run_id=child_run_id,
            rows=child_rows,
            bronze=child_bronze,
            parent_version=initial.commit.ref.sha256,
            created_at=child_batch_at,
            code_commit=child_code,
            config_hash=child_config,
        )
        child = _materialize(
            layout,
            batch=child_batch,
            table=child_table,
            operation=DatasetOperation.UPSERT,
            partition_rows=2,
            batch_created_at=child_batch_at,
        )
        child_ended_at = child_batch_at + timedelta(minutes=30)
        child_registration = _register(
            connection,
            layout,
            child,
            run_id=child_run_id,
            ended_at=child_ended_at,
            accepted_rows=1,
            source_schema_fingerprint=child_bronze.source_lineage.source_schema_fingerprint,
        )

        assert child_registration.created_version is True
        assert child_registration.run_already_complete is False
        assert child.commit.manifest.parent_commit == initial.commit.ref
        assert child.commit.manifest.code_commit == child_code
        assert child.commit.manifest.config_hash == child_config
        assert initial.commit.manifest.code_commit == initial_code
        assert initial.commit.manifest.config_hash == initial_config

        replay = verify_market_dataset_replay(
            layout.root,
            child.commit.ref,
            spec=DAILY_BAR_SPEC,
        )
        assert [
            generation.commit.manifest.dataset_version for generation in replay.history.generations
        ] == [
            child.commit.manifest.dataset_version,
            initial.commit.manifest.dataset_version,
        ]
        assert replay.history.generations[0].commit.manifest.parent_commit == initial.commit.ref
        assert len(replay.partitions) == 2
        partitions_by_version = {
            partition.reference.partition_version: partition for partition in replay.partitions
        }
        replayed_initial = partitions_by_version[
            initial.changed_partitions[0].reference.partition_version
        ].table.to_pylist()
        replayed_child = partitions_by_version[
            child.changed_partitions[0].reference.partition_version
        ].table.to_pylist()
        assert {(row["symbol"], row["close"]) for row in replayed_initial} == {
            ("600000.SH", Decimal("10.500000")),
            ("600001.SH", Decimal("11.500000")),
        }
        assert {(row["symbol"], row["close"]) for row in replayed_child} == {
            ("600000.SH", Decimal("10.900000")),
            ("600001.SH", Decimal("11.500000")),
        }
        retained = next(row for row in replayed_child if row["symbol"] == "600001.SH")
        assert retained["pit"]["ingestion_run_id"] == initial_run_id
        assert tuple(result.reference for result in replay.bronze_results) == tuple(
            sorted(
                (initial_bronze.reference, child_bronze.reference),
                key=lambda reference: (reference.path, reference.sha256),
            )
        )
        assert {
            (result.result.request_id, result.result.rows[0]["close"])
            for result in replay.bronze_results
        } == {
            (initial_run_id, "10.50"),
            (child_run_id, "10.90"),
        }

        provider_rows = connection.execute(
            """
            SELECT run_id, status, received_rows, accepted_rows, code_commit, config_hash
            FROM provider_runs ORDER BY run_id
            """
        ).fetchall()
        assert [tuple(row) for row in provider_rows] == [
            (child_run_id, "SUCCESS", 1, 1, child_code, child_config),
            (initial_run_id, "SUCCESS", 2, 2, initial_code, initial_config),
        ]
        version_rows = connection.execute(
            """
            SELECT dataset_version, row_count, manifest_hash
            FROM dataset_versions ORDER BY created_at, dataset_version
            """
        ).fetchall()
        assert [tuple(row) for row in version_rows] == [
            (initial.commit.ref.sha256, 2, initial.commit.ref.sha256),
            (child.commit.ref.sha256, 2, child.commit.ref.sha256),
        ]
        watermark = connection.execute(
            """
            SELECT last_successful_event_date, last_dataset_version, last_run_id, updated_at
            FROM watermarks WHERE dataset = ?
            """,
            (DatasetName.DAILY_BAR.value,),
        ).fetchone()
        assert tuple(watermark) == (
            TRADE_DATE.isoformat(),
            child.commit.ref.sha256,
            child_run_id,
            "2026-09-02T07:30:00.000000Z",
        )

        database_before_replay = _database_snapshot(connection)
        replayed_registration = _register(
            connection,
            layout,
            child,
            run_id=child_run_id,
            ended_at=child_ended_at,
            accepted_rows=1,
            source_schema_fingerprint=child_bronze.source_lineage.source_schema_fingerprint,
        )
        assert replayed_registration.dataset_version == child.commit.ref.sha256
        assert replayed_registration.created_version is False
        assert replayed_registration.run_already_complete is True
        assert _database_snapshot(connection) == database_before_replay

        child_bronze.payload_path.write_bytes(child_bronze.payload_path.read_bytes() + b"tamper")
        with pytest.raises(MarketDatasetReplayIntegrityError, match="Bronze"):
            verify_market_dataset_replay(
                layout.root,
                child.commit.ref,
                spec=DAILY_BAR_SPEC,
            )
        with pytest.raises(DatasetRegistryError, match="complete replay"):
            _register(
                connection,
                layout,
                child,
                run_id=child_run_id,
                ended_at=child_ended_at,
                accepted_rows=1,
                source_schema_fingerprint=(child_bronze.source_lineage.source_schema_fingerprint),
            )
        assert _database_snapshot(connection) == database_before_replay
    finally:
        connection.close()
