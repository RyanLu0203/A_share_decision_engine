from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final, cast
from zoneinfo import ZoneInfo

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    PITMetadata,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.market_data import DailyBarRecord
from ashare_decision_engine.data.normalizers import (
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    normalize_tushare_daily_bars,
)
from ashare_decision_engine.data.quality import QualityReport, QualityStatus
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.storage import analytics_catalog as catalog_module
from ashare_decision_engine.storage.analytics_catalog import (
    AnalyticsCatalogClosedError,
    AnalyticsCatalogIntegrityError,
    AnalyticsCatalogQueryError,
    MarketHeadBinding,
    VerifiedMarketCatalog,
    open_verified_market_catalog,
)
from ashare_decision_engine.storage.bronze import publish_bronze_result
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestQualitySummary
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    canonical_market_table_content_hash,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_batch import (
    MarketBatchWriteContext,
    publish_market_batch,
)
from ashare_decision_engine.storage.market_materializer import materialize_market_batch_commit
from ashare_decision_engine.storage.market_replay import (
    MarketDatasetReplayIntegrityError,
    VerifiedMarketDatasetReplay,
)
from ashare_decision_engine.storage.partitioned_io import (
    LoadedPartitionedManifest,
    VerifiedDatasetCommitHistory,
    VerifiedDatasetCommitManifests,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    BatchScope,
    DatasetCommitManifest,
    DatasetOperation,
    ManifestRef,
    MarketReconciliationEvidence,
    ParquetFileRef,
    PartitionKey,
    PartitionManifest,
    PartitionRef,
    QualityEvidence,
    ReconciledBatchManifest,
    SourceRunLineage,
    dataset_content_hash,
)
from ashare_decision_engine.storage.partitioned_market import LoadedMarketPartition

_SHA_A: Final[str] = "a" * 64
_SHA_B: Final[str] = "b" * 64
_SHA_C: Final[str] = "c" * 64
_PARTITION: Final[PartitionKey] = PartitionKey(year=2026, month=9)
_SHANGHAI: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")
_CUTOFF: Final[datetime] = datetime(2026, 9, 1, 8, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class _CatalogFixture:
    binding: MarketHeadBinding
    replay: VerifiedMarketDatasetReplay
    current_table: pa.Table


def _quality(
    *,
    rows: int,
    status: QualityStatus = QualityStatus.GREEN,
    report_sha: str = _SHA_A,
) -> QualityEvidence:
    warning_count = 1 if status is QualityStatus.AMBER else 0
    error_count = 1 if status is QualityStatus.RED else 0
    return QualityEvidence(
        summary=ManifestQualitySummary(
            status=status,
            warning_count=warning_count,
            error_count=error_count,
            issue_codes=("fixture_issue",) if warning_count or error_count else (),
        ),
        report=ManifestRef(
            path=(f"_metadata/dataset=daily_bar/quality/report_sha256={report_sha}/report.json"),
            sha256=report_sha,
        ),
        expected_rows=rows,
        observed_rows=rows,
        accepted_rows=rows,
        rejected_rows=0,
    )


def _pit(
    *,
    symbol: str,
    trade_date: date = date(2026, 9, 1),
    available_at: datetime | None = _CUTOFF,
    observed_at: datetime = _CUTOFF,
    ingested_at: datetime = _CUTOFF,
    source_updated_at: datetime | None = _CUTOFF,
) -> PITMetadata:
    return PITMetadata(
        event_time=datetime.combine(trade_date, time(15), tzinfo=_SHANGHAI),
        available_at=available_at,
        observed_at=observed_at,
        ingested_at=ingested_at,
        provider="fixture",
        source_record_id=symbol,
        source_updated_at=source_updated_at,
        revision_id="revision-1",
        ingestion_run_id="run-1",
    )


def _bar(symbol: str, pit: PITMetadata) -> DailyBarRecord:
    return DailyBarRecord(
        symbol=symbol,
        exchange=Exchange.SSE,
        trade_date=pit.event_time.astimezone(_SHANGHAI).date(),
        open=Decimal("10"),
        high=Decimal("11"),
        low=Decimal("9"),
        close=Decimal("10.5"),
        pre_close=Decimal("10"),
        volume_shares=100,
        amount_cny=Decimal("1000"),
        pit=pit,
    )


def _table(*records: DailyBarRecord) -> pa.Table:
    return market_records_to_arrow_table(records, spec=DAILY_BAR_SPEC)


def _batch(*, rows: int, status: QualityStatus) -> tuple[BatchManifest, ManifestRef]:
    symbols = tuple(f"{600000 + index:06d}.SH" for index in range(rows)) or ("600000.SH",)
    batch = BatchManifest(
        format_version="partitioned-batch-manifest.v2",
        dataset=DatasetName.DAILY_BAR,
        table=DAILY_BAR_SPEC.table,
        schema_version=DAILY_BAR_SPEC.schema_version,
        normalizer_version="fixture.daily-bar.v1",
        canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
        created_at=_CUTOFF - timedelta(minutes=1),
        source_runs=(
            SourceRunLineage(
                run_id="run-1",
                provider="fixture",
                request_fingerprint=_SHA_A,
                source_schema_fingerprint=_SHA_B,
                source_manifest=ManifestRef(
                    path=("bronze/provider=fixture/dataset=daily_bar/run_id=run-1/manifest.json"),
                    sha256=_SHA_C,
                ),
            ),
        ),
        parent_dataset_version=None,
        scope=BatchScope(
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 30),
            affected_partitions=(_PARTITION,),
            expected_universe_snapshot=None,
            symbols=symbols,
            full_expected_universe=False,
        ),
        quality=_quality(rows=rows, status=status, report_sha=_SHA_B),
        daily_completeness=None,
        accepted_content_hash=_SHA_A,
        code_commit="fixture-commit",
        config_hash="fixture-config",
    )
    return batch, ManifestRef(
        path="_metadata/dataset=daily_bar/batches/run_id=run-1/manifest.json",
        sha256=batch.batch_version,
    )


def _partition(
    table: pa.Table,
    *,
    batch_ref: ManifestRef,
    marker: str,
) -> tuple[PartitionManifest, PartitionRef]:
    dates = tuple(table.column("trade_date").to_pylist())
    manifest = PartitionManifest(
        format_version="partition-manifest.v1",
        dataset=DatasetName.DAILY_BAR,
        table=DAILY_BAR_SPEC.table,
        schema_version=DAILY_BAR_SPEC.schema_version,
        normalizer_version="fixture.daily-bar.v1",
        writer_version="market-parquet.v1",
        canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
        partition=_PARTITION,
        partition_content_hash=canonical_market_table_content_hash(
            table,
            spec=DAILY_BAR_SPEC,
        ),
        parent_partition_version=None,
        created_at=_CUTOFF - timedelta(minutes=1),
        primary_key=DAILY_BAR_SPEC.primary_key,
        sort_key=DAILY_BAR_SPEC.sort_key,
        event_date_column=DAILY_BAR_SPEC.date_column,
        row_count=table.num_rows,
        min_date=min(dates),
        max_date=max(dates),
        files=(
            ParquetFileRef(
                path=f"fixture/{marker}.parquet",
                size_bytes=1,
                row_count=table.num_rows,
                sha256=_SHA_C,
            ),
        ),
        applied_batches=(batch_ref,),
        quality=_quality(rows=table.num_rows, report_sha=_SHA_C),
        code_commit=f"fixture-{marker}",
        config_hash="fixture-config",
    )
    version = manifest.partition_version
    reference = PartitionRef(
        partition=_PARTITION,
        partition_version=version,
        partition_content_hash=manifest.partition_content_hash,
        manifest=ManifestRef(
            path=(
                "dataset=daily_bar/year=2026/month=09/"
                f"partition_version={version}/partition-manifest.json"
            ),
            sha256=version,
        ),
        row_count=table.num_rows,
        min_date=manifest.min_date,
        max_date=manifest.max_date,
    )
    return manifest, reference


def _fixture(
    table: pa.Table,
    *,
    batch_status: QualityStatus = QualityStatus.GREEN,
    historical_table: pa.Table | None = None,
    commit_created_at: datetime | None = None,
) -> _CatalogFixture:
    batch, batch_ref = _batch(rows=table.num_rows, status=batch_status)
    partition, partition_ref = _partition(table, batch_ref=batch_ref, marker="current")
    created_at = commit_created_at or (_CUTOFF - timedelta(seconds=1))
    commit = DatasetCommitManifest(
        format_version="dataset-commit-manifest.v1",
        partition_map_kind="FULL",
        dataset=DatasetName.DAILY_BAR,
        table=DAILY_BAR_SPEC.table,
        schema_version=DAILY_BAR_SPEC.schema_version,
        normalizer_version="fixture.daily-bar.v1",
        canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
        operation=DatasetOperation.APPEND,
        parent_commit=None,
        created_at=created_at,
        trigger_batches=(batch_ref,),
        changed_partitions=(_PARTITION,),
        removed_partitions=(),
        partitions=(partition_ref,),
        dataset_content_hash=dataset_content_hash(
            dataset=DatasetName.DAILY_BAR,
            canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
            partitions=(partition_ref,),
        ),
        total_row_count=table.num_rows,
        min_date=partition.min_date,
        max_date=partition.max_date,
        quality=_quality(rows=table.num_rows),
        code_commit="fixture-head",
        config_hash="fixture-config",
    )
    head_ref = ManifestRef(
        path=(
            "_metadata/dataset=daily_bar/commits/"
            f"dataset_version={commit.dataset_version}/manifest.json"
        ),
        sha256=commit.dataset_version,
    )
    generation = VerifiedDatasetCommitManifests(
        commit=LoadedPartitionedManifest(
            manifest=commit,
            path=Path(head_ref.path),
            sha256=head_ref.sha256,
        ),
        partitions=(
            LoadedPartitionedManifest(
                manifest=partition,
                path=Path(partition_ref.manifest.path),
                sha256=partition_ref.manifest.sha256,
            ),
        ),
        batches=(
            LoadedPartitionedManifest(
                manifest=batch,
                path=Path(batch_ref.path),
                sha256=batch_ref.sha256,
            ),
        ),
        unverified_bronze_source_manifests=(),
        unverified_expected_universe_snapshots=(),
        unverified_daily_completeness_batches=(),
        unverified_market_reconciliation_artifacts=(),
        unverified_quality_report_manifests=(),
        unverified_parquet_files=(),
    )
    loaded_partitions: list[LoadedMarketPartition] = []
    if historical_table is not None:
        historical, historical_ref = _partition(
            historical_table,
            batch_ref=batch_ref,
            marker="historical",
        )
        loaded_partitions.append(
            LoadedMarketPartition(
                table=historical_table,
                manifest_path=Path(historical_ref.manifest.path),
                manifest=historical,
                reference=historical_ref,
            )
        )
    loaded_partitions.append(
        LoadedMarketPartition(
            table=table,
            manifest_path=Path(partition_ref.manifest.path),
            manifest=partition,
            reference=partition_ref,
        )
    )
    replay = VerifiedMarketDatasetReplay(
        history=VerifiedDatasetCommitHistory(generations=(generation,)),
        partitions=tuple(loaded_partitions),
        quality_reports=(),
        expected_universe_snapshots=(),
        bronze_results=(),
        normalization_attestations=(),
        reconciliation_attestations=(),
        daily_completeness_attestations=(),
    )
    return _CatalogFixture(
        binding=MarketHeadBinding(dataset=DatasetName.DAILY_BAR, reference=head_ref),
        replay=replay,
        current_table=table,
    )


def _install_replay(monkeypatch: pytest.MonkeyPatch, fixture: _CatalogFixture) -> None:
    def replay(
        data_root: Path,
        head_reference: ManifestRef,
        *,
        spec: object,
    ) -> VerifiedMarketDatasetReplay:
        assert isinstance(data_root, Path)
        assert head_reference == fixture.binding.reference
        assert spec is DAILY_BAR_SPEC
        return fixture.replay

    monkeypatch.setattr(catalog_module, "verify_market_dataset_replay", replay)


def test_catalog_projects_exact_pit_boundary_and_preserves_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = (
        _bar("600000.SH", _pit(symbol="600000.SH")),
        _bar("600001.SH", _pit(symbol="600001.SH", available_at=None)),
        _bar(
            "600002.SH",
            _pit(
                symbol="600002.SH",
                observed_at=_CUTOFF + timedelta(microseconds=1),
                ingested_at=_CUTOFF + timedelta(microseconds=1),
            ),
        ),
        _bar(
            "600003.SH",
            _pit(
                symbol="600003.SH",
                ingested_at=_CUTOFF + timedelta(microseconds=1),
            ),
        ),
        _bar(
            "600004.SH",
            _pit(
                symbol="600004.SH",
                source_updated_at=_CUTOFF + timedelta(microseconds=1),
            ),
        ),
        _bar(
            "600005.SH",
            _pit(
                symbol="600005.SH",
                trade_date=date(2026, 9, 2),
                available_at=_CUTOFF + timedelta(days=1),
                observed_at=_CUTOFF + timedelta(days=1),
                ingested_at=_CUTOFF + timedelta(days=1),
                source_updated_at=_CUTOFF + timedelta(days=1),
            ),
        ),
        _bar(
            "600006.SH",
            _pit(symbol="600006.SH", source_updated_at=None),
        ),
    )
    fixture = _fixture(_table(*records), batch_status=QualityStatus.AMBER)
    _install_replay(monkeypatch, fixture)

    with open_verified_market_catalog(
        tmp_path,
        (fixture.binding,),
        decision_time=_CUTOFF,
    ) as catalog:
        projected = catalog.table_arrow(DatasetName.DAILY_BAR)
        assert projected.schema.equals(DAILY_BAR_SPEC.arrow_schema, check_metadata=True)
        assert projected.column("symbol").to_pylist() == ["600000.SH", "600006.SH"]
        attestation = catalog.attestation(DatasetName.DAILY_BAR)
        assert attestation.head_row_count == 7
        assert attestation.projected_row_count == 2
        assert attestation.commit_status is QualityStatus.GREEN
        assert attestation.batch_status is QualityStatus.AMBER
        assert attestation.effective_status is QualityStatus.AMBER
        assert attestation.effective_quality_status is QualityStatus.AMBER
        assert attestation.worst_status is QualityStatus.AMBER


def test_reconciliation_amber_is_explicit_in_effective_head_quality(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _fixture(
        _table(_bar("600000.SH", _pit(symbol="600000.SH"))),
        batch_status=QualityStatus.AMBER,
    )
    generation = fixture.replay.history.generations[0]
    loaded_batch = generation.batches[0]
    base_batch = loaded_batch.manifest
    assert isinstance(base_batch, BatchManifest)
    reconciled = ReconciledBatchManifest.model_construct(
        normalizer_version=base_batch.normalizer_version,
        quality=base_batch.quality,
        reconciliation=MarketReconciliationEvidence.model_construct(
            status=QualityStatus.AMBER,
        ),
    )
    reconciled_generation = replace(
        generation,
        batches=(replace(loaded_batch, manifest=reconciled),),
    )
    reconciled_replay = replace(
        fixture.replay,
        history=replace(
            fixture.replay.history,
            generations=(reconciled_generation,),
        ),
    )
    reconciled_fixture = replace(fixture, replay=reconciled_replay)
    _install_replay(monkeypatch, reconciled_fixture)

    with open_verified_market_catalog(
        tmp_path,
        (reconciled_fixture.binding,),
        decision_time=_CUTOFF,
    ) as catalog:
        attestation = catalog.attestation(DatasetName.DAILY_BAR)
        assert attestation.commit_status is QualityStatus.GREEN
        assert attestation.reconciliation_status is QualityStatus.AMBER
        assert attestation.effective_quality_status is QualityStatus.AMBER


def test_catalog_uses_only_current_head_partition_map_and_ignores_rogue_parquet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = _table(_bar("600000.SH", _pit(symbol="600000.SH")))
    historical = _table(_bar("600001.SH", _pit(symbol="600001.SH")))
    fixture = _fixture(current, historical_table=historical)
    _install_replay(monkeypatch, fixture)
    rogue = tmp_path / "rogue.parquet"
    pq.write_table(historical, rogue)
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}

    with open_verified_market_catalog(
        tmp_path,
        (fixture.binding,),
        decision_time=_CUTOFF,
    ) as catalog:
        assert catalog.table_arrow(DatasetName.DAILY_BAR).column("symbol").to_pylist() == [
            "600000.SH"
        ]
        assert catalog.select_arrow(
            DatasetName.DAILY_BAR,
            columns=("symbol",),
        ).to_pylist() == [{"symbol": "600000.SH"}]

    after = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    assert after == before
    assert rogue.exists()


def test_catalog_typed_selection_restricts_external_access_and_uses_utc_arrow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _fixture(_table(_bar("600000.SH", _pit(symbol="600000.SH"))))
    _install_replay(monkeypatch, fixture)
    paths_before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}

    with open_verified_market_catalog(
        tmp_path,
        (fixture.binding,),
        decision_time=_CUTOFF,
    ) as catalog:
        result = catalog.select_arrow(
            DatasetName.DAILY_BAR,
            columns=("symbol", "pit"),
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 1),
            symbols=("600000.SH",),
        )
        assert result.column("symbol").to_pylist() == ["600000.SH"]
        pit_type = result.schema.field("pit").type
        assert isinstance(pit_type, pa.StructType)
        assert pit_type.field("event_time").type == pa.timestamp("us", tz="UTC")
        for attack in (
            "SELECT * FROM enable_profiling()",
            "SELECT * FROM enable_logging()",
            "SELECT * FROM disable_logging()",
            "SELECT * FROM truncate_duckdb_logs()",
            "SELECT setseed(0.5)",
            "SELECT 1; SELECT 2",
            "PRAGMA version",
            "COPY market_daily_bar TO '/tmp/leak'",
        ):
            with pytest.raises(ValueError):
                catalog.select_arrow(cast(DatasetName, attack))
            assert catalog.select_arrow(
                DatasetName.DAILY_BAR,
                columns=("symbol",),
            ).column("symbol").to_pylist() == ["600000.SH"]
        with pytest.raises(AnalyticsCatalogQueryError, match="registered schema"):
            catalog.select_arrow(
                DatasetName.DAILY_BAR,
                columns=("symbol FROM market_daily_bar",),
            )
        with pytest.raises(AnalyticsCatalogQueryError, match="decision_time"):
            catalog.select_arrow(
                DatasetName.DAILY_BAR,
                end_date=date(2026, 9, 2),
            )
        with pytest.raises(AnalyticsCatalogQueryError, match="sorted and unique"):
            catalog.select_arrow(
                DatasetName.DAILY_BAR,
                symbols=("600001.SH", "600000.SH"),
            )

    connection = catalog_module._open_restricted_connection()
    try:
        settings = dict(
            connection.execute(
                "SELECT name, value FROM duckdb_settings() WHERE name IN "
                "('TimeZone','temp_directory','max_temp_directory_size','memory_limit',"
                "'threads','enable_external_access','autoinstall_known_extensions',"
                "'autoload_known_extensions','allow_unsigned_extensions','lock_configuration',"
                "'enable_logging','enable_http_logging','enable_profiling','profiling_output')"
            ).fetchall()
        )
        assert settings["TimeZone"] == "UTC"
        assert settings["temp_directory"] == ""
        assert settings["max_temp_directory_size"] == "0 bytes"
        assert settings["memory_limit"] == "488.2 MiB"
        assert settings["threads"] == "1"
        assert settings["enable_external_access"] == "false"
        assert settings["autoinstall_known_extensions"] == "false"
        assert settings["autoload_known_extensions"] == "false"
        assert settings["allow_unsigned_extensions"] == "false"
        assert settings["lock_configuration"] == "true"
        assert settings["enable_logging"] == "0"
        assert settings["enable_http_logging"] == "false"
        assert settings["enable_profiling"] == "no_output"
        assert settings["profiling_output"] == ""
        for external_sql in (
            f"SELECT * FROM read_parquet('{tmp_path / 'x.parquet'}')",
            f"SELECT * FROM read_csv_auto('{tmp_path / 'x.csv'}')",
            f"SELECT * FROM glob('{tmp_path / '*'}')",
            f"ATTACH '{tmp_path / 'attached.duckdb'}' AS attached",
            f"COPY (SELECT 1 AS value) TO '{tmp_path / 'copied.csv'}'",
            "LOAD httpfs",
        ):
            with pytest.raises(duckdb.Error):
                connection.execute(external_sql)
    finally:
        connection.close()
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == paths_before


def test_catalog_constructor_is_factory_only() -> None:
    with pytest.raises(TypeError, match="verified factory"):
        VerifiedMarketCatalog(
            _construction_token=object(),
            decision_time=_CUTOFF,
            attestations=(),
            tables={},
            normalizers={},
        )


def test_catalog_reports_normalization_epochs_from_the_complete_verified_history(tmp_path, monkeypatch):
    fixture = _fixture(_table(_bar("600000.SH", _pit(symbol="600000.SH"))))
    head = fixture.replay.history.generations[0]
    earlier = replace(head, commit=replace(head.commit,
        manifest=head.commit.manifest.model_copy(update={"normalizer_version": "legacy-source.v1"})))
    replay = replace(fixture.replay, history=replace(fixture.replay.history, generations=(head, earlier)))
    _install_replay(monkeypatch, replace(fixture, replay=replay))
    with open_verified_market_catalog(tmp_path, (fixture.binding,), decision_time=_CUTOFF) as catalog:
        assert catalog.normalizer_versions(DatasetName.DAILY_BAR) == ("fixture.daily-bar.v1", "legacy-source.v1")
    with pytest.raises(AnalyticsCatalogClosedError):
        catalog.normalizer_versions(DatasetName.DAILY_BAR)


def test_catalog_closes_and_reopens_deterministically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _fixture(_table(_bar("600000.SH", _pit(symbol="600000.SH"))))
    _install_replay(monkeypatch, fixture)
    outputs: list[pa.Table] = []
    closed_catalogs = []
    for _ in range(2):
        with open_verified_market_catalog(
            tmp_path,
            (fixture.binding,),
            decision_time=_CUTOFF,
        ) as catalog:
            outputs.append(catalog.select_arrow(DatasetName.DAILY_BAR))
            closed_catalogs.append(catalog)
    assert outputs[0].equals(outputs[1], check_metadata=True)
    for catalog in closed_catalogs:
        with pytest.raises(AnalyticsCatalogClosedError):
            catalog.table_arrow(DatasetName.DAILY_BAR)
        with pytest.raises(AnalyticsCatalogClosedError):
            catalog.select_arrow(DatasetName.DAILY_BAR)


def test_future_head_and_naive_decision_time_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    future = _fixture(
        _table(_bar("600000.SH", _pit(symbol="600000.SH"))),
        commit_created_at=_CUTOFF + timedelta(microseconds=1),
    )
    _install_replay(monkeypatch, future)
    with (
        pytest.raises(
            AnalyticsCatalogIntegrityError,
            match="created after",
        ),
        open_verified_market_catalog(
            tmp_path,
            (future.binding,),
            decision_time=_CUTOFF,
        ),
    ):
        pytest.fail("future head must not open")
    with (
        pytest.raises(ValueError, match="timezone-aware"),
        open_verified_market_catalog(
            tmp_path,
            (future.binding,),
            decision_time=datetime(2026, 9, 1, 8),
        ),
    ):
        pytest.fail("naive decision time must not open")


def test_head_order_duplicate_and_dataset_splice_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _fixture(_table(_bar("600000.SH", _pit(symbol="600000.SH"))))
    _install_replay(monkeypatch, fixture)
    with (
        pytest.raises(ValueError, match="unique datasets"),
        open_verified_market_catalog(
            tmp_path,
            (fixture.binding, fixture.binding),
            decision_time=_CUTOFF,
        ),
    ):
        pytest.fail("duplicate head must not open")
    adjustment = MarketHeadBinding(
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        reference=ManifestRef(
            path="_metadata/dataset=adjustment_factor/commits/manifest.json",
            sha256=_SHA_A,
        ),
    )
    with (
        pytest.raises(ValueError, match="canonical dataset order"),
        open_verified_market_catalog(
            tmp_path,
            (fixture.binding, adjustment),
            decision_time=_CUTOFF,
        ),
    ):
        pytest.fail("non-canonical head order must not open")
    with (
        pytest.raises(ValueError, match="non-empty tuple"),
        open_verified_market_catalog(
            tmp_path,
            (),
            decision_time=_CUTOFF,
        ),
    ):
        pytest.fail("empty heads must not open")

    spliced = MarketHeadBinding(
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        reference=fixture.binding.reference,
    )

    def replay_splice(
        data_root: Path,
        head_reference: ManifestRef,
        *,
        spec: object,
    ) -> VerifiedMarketDatasetReplay:
        return fixture.replay

    monkeypatch.setattr(catalog_module, "verify_market_dataset_replay", replay_splice)
    with (
        pytest.raises(
            AnalyticsCatalogIntegrityError,
            match="dataset differs",
        ),
        open_verified_market_catalog(
            tmp_path,
            (spliced,),
            decision_time=_CUTOFF,
        ),
    ):
        pytest.fail("spec splice must not open")


def test_empty_projection_retains_exact_schema_and_verification_precedes_duckdb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    future_pit = _pit(
        symbol="600000.SH",
        available_at=_CUTOFF + timedelta(seconds=1),
        observed_at=_CUTOFF + timedelta(seconds=1),
        ingested_at=_CUTOFF + timedelta(seconds=1),
        source_updated_at=_CUTOFF + timedelta(seconds=1),
    )
    fixture = _fixture(_table(_bar("600000.SH", future_pit)))
    _install_replay(monkeypatch, fixture)
    with open_verified_market_catalog(
        tmp_path,
        (fixture.binding,),
        decision_time=_CUTOFF,
    ) as catalog:
        empty = catalog.table_arrow(DatasetName.DAILY_BAR)
        assert empty.num_rows == 0
        assert empty.schema.equals(DAILY_BAR_SPEC.arrow_schema, check_metadata=True)

    opened = False

    def fail_replay(*args: object, **kwargs: object) -> VerifiedMarketDatasetReplay:
        raise MarketDatasetReplayIntegrityError("tampered dependency")

    def track_open() -> object:
        nonlocal opened
        opened = True
        raise AssertionError("DuckDB must not open before replay succeeds")

    monkeypatch.setattr(catalog_module, "verify_market_dataset_replay", fail_replay)
    monkeypatch.setattr(catalog_module, "_open_restricted_connection", track_open)
    with (
        pytest.raises(
            AnalyticsCatalogIntegrityError,
            match="tampered dependency",
        ),
        open_verified_market_catalog(
            tmp_path,
            (fixture.binding,),
            decision_time=_CUTOFF,
        ),
    ):
        pytest.fail("tampered replay must not open")
    assert not opened


def test_real_v2_head_replays_without_discovery_and_tamper_fails(
    tmp_path: Path,
) -> None:
    layout = LakeLayout(
        root=tmp_path / "lake",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "lake/state/state.sqlite3",
    )
    observed_at = datetime(2026, 9, 1, 8, tzinfo=UTC)
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id="run-real-v2",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 1),
        symbols=("600000.SH",),
        options={},
    )
    source_columns = (
        "ts_code",
        "trade_date",
        "open",
        "high",
        "low",
        "close",
        "pre_close",
        "vol",
        "amount",
    )
    provider_result = ProviderResult(
        provider="tushare",
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=source_columns,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=(
            {
                "ts_code": "600000.SH",
                "trade_date": "20260901",
                "open": "10.00",
                "high": "11.00",
                "low": "9.00",
                "close": "10.50",
                "pre_close": "10.00",
                "vol": "1",
                "amount": "1",
            },
        ),
        request_id="run-real-v2",
        source_schema_version="tushare.daily.unadjusted.source.v1",
    )
    records = normalize_tushare_daily_bars(provider_result).records
    table = market_records_to_arrow_table(records, spec=DAILY_BAR_SPEC)
    bronze = publish_bronze_result(layout=layout, result=provider_result)
    batch_created_at = observed_at + timedelta(minutes=5)
    batch = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=table.num_rows,
        ),
        context=MarketBatchWriteContext(
            normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
            created_at=batch_created_at,
            source_runs=(bronze.source_lineage,),
            primary_run_id="run-real-v2",
            parent_dataset_version=None,
            scope=BatchScope(
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 1),
                affected_partitions=(_PARTITION,),
                expected_universe_snapshot=None,
                symbols=("600000.SH",),
                full_expected_universe=False,
            ),
            daily_completeness=None,
            expected_rows=1,
            code_commit="real-v2",
            config_hash="real-v2-config",
        ),
    )
    materialized = materialize_market_batch_commit(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        batch=batch,
        accepted_table=table,
        operation=DatasetOperation.APPEND,
        partition_quality_reports={
            _PARTITION: QualityReport(dataset=DatasetName.DAILY_BAR, row_count=1)
        },
        commit_quality_report=QualityReport(dataset=DatasetName.DAILY_BAR, row_count=1),
        partition_created_at=batch_created_at + timedelta(minutes=5),
        commit_created_at=batch_created_at + timedelta(minutes=10),
    )
    rogue = layout.silver / "rogue.parquet"
    pq.write_table(_table(_bar("600001.SH", _pit(symbol="600001.SH"))), rogue)
    paths_before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    binding = MarketHeadBinding(
        dataset=DatasetName.DAILY_BAR,
        reference=materialized.commit.ref,
    )

    with open_verified_market_catalog(
        layout.root,
        (binding,),
        decision_time=batch_created_at + timedelta(minutes=20),
    ) as catalog:
        assert catalog.table_arrow(DatasetName.DAILY_BAR).to_pylist() == table.to_pylist()
        assert catalog.attestation(DatasetName.DAILY_BAR).dataset_version == (
            materialized.commit.manifest.dataset_version
        )
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == paths_before

    bronze.payload_path.write_bytes(b"{}")
    with (
        pytest.raises(AnalyticsCatalogIntegrityError, match="failed to verify"),
        open_verified_market_catalog(
            layout.root,
            (binding,),
            decision_time=batch_created_at + timedelta(minutes=20),
        ),
    ):
        pytest.fail("tampered Bronze dependency must prevent catalog opening")
