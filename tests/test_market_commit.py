from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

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
from ashare_decision_engine.data.normalizers.tushare_market import TUSHARE_DAILY_COLUMNS
from ashare_decision_engine.data.quality import QualityReport
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.storage.bronze import publish_bronze_result
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    canonical_market_table_content_hash,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_commit import (
    MarketDatasetCommitConflictError,
    MarketDatasetCommitIntegrityError,
    MarketDatasetCommitStorageError,
    MarketDatasetCommitWriteContext,
    PublishedMarketDatasetCommit,
    publish_market_dataset_commit,
)
from ashare_decision_engine.storage.partitioned_io import write_partitioned_manifest
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    BatchScope,
    DailyCompletenessEvidence,
    DatasetCommitManifest,
    DatasetOperation,
    ManifestRef,
    PartitionKey,
    QualityEvidence,
    dataset_content_hash,
)
from ashare_decision_engine.storage.partitioned_market import (
    MarketPartitionWriteContext,
    PublishedMarketPartition,
    publish_market_partition,
)
from ashare_decision_engine.storage.quality_artifact import (
    quality_report_summary,
    write_quality_report,
)

NORMALIZER = "tushare.daily.unadjusted.primary-all-in-scope.v1"
CODE_COMMIT = "commit-abc"
CONFIG_HASH = "config-abc"
T0 = datetime(2026, 11, 1, 6, tzinfo=UTC)
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _layout(tmp_path: Path) -> LakeLayout:
    layout = LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data" / "state" / "state.sqlite3",
    )
    layout.ensure()
    return layout


def _commit_manifest_paths(layout: LakeLayout) -> set[Path]:
    commits = layout.silver / "_metadata/dataset=daily_bar/commits"
    if not commits.exists():
        return set()
    return set(commits.rglob("manifest.json"))


def _evidence(
    layout: LakeLayout,
    row_count: int,
    *,
    expected_rows: int | None = None,
) -> QualityEvidence:
    published = write_quality_report(
        layout.silver,
        QualityReport(dataset=DAILY_BAR_SPEC.dataset, row_count=row_count),
    )
    return QualityEvidence(
        summary=quality_report_summary(published.report),
        report=published.ref,
        expected_rows=row_count if expected_rows is None else expected_rows,
        observed_rows=row_count,
        accepted_rows=row_count,
        rejected_rows=0,
    )


def _batch(
    layout: LakeLayout,
    *,
    run_id: str,
    month: int,
    row_count: int,
    accepted_records: tuple[DailyBarRecord, ...] = (),
    parent_dataset_version: str | None,
    created_at: datetime,
    full_expected_universe: bool = False,
    universe_ref: ManifestRef | None = None,
    code_commit: str = CODE_COMMIT,
    config_hash: str = CONFIG_HASH,
    normalizer_version: str = NORMALIZER,
    daily_completeness: DailyCompletenessEvidence | None = None,
) -> tuple[BatchManifest, ManifestRef]:
    if len(accepted_records) != row_count:
        raise ValueError("accepted_records must exactly match row_count")
    trade_day = min(
        (record.trade_date for record in accepted_records),
        default=date(2026, month, 2),
    )
    end_day = max(
        (record.trade_date for record in accepted_records),
        default=trade_day,
    )
    symbols = tuple(sorted({record.symbol for record in accepted_records})) or ("600000.SH",)
    observed_at = created_at - timedelta(minutes=1)
    if any(
        record.pit.provider != "tushare"
        or record.pit.ingestion_run_id != run_id
        or record.pit.observed_at != observed_at
        or record.pit.ingested_at > created_at
        for record in accepted_records
    ):
        raise ValueError("accepted_records must carry the exact batch/Bronze lineage")
    request = DataRequest(
        dataset=DAILY_BAR_SPEC.dataset,
        request_id=run_id,
        start_date=trade_day,
        end_date=end_day,
        symbols=() if full_expected_universe else symbols,
    )
    bronze = publish_bronze_result(
        layout=layout,
        result=ProviderResult(
            provider="tushare",
            dataset=DAILY_BAR_SPEC.dataset,
            request=request,
            request_fingerprint=request_fingerprint(request),
            observed_at=observed_at,
            source_columns=tuple(sorted(TUSHARE_DAILY_COLUMNS)),
            source_header_evidence=SourceHeaderEvidence.OBSERVED,
            rows=tuple(
                {
                    "ts_code": accepted_records[index].symbol,
                    "trade_date": accepted_records[index].trade_date.strftime("%Y%m%d"),
                    "open": str(accepted_records[index].open),
                    "high": str(accepted_records[index].high),
                    "low": str(accepted_records[index].low),
                    "close": str(accepted_records[index].close),
                    "pre_close": str(accepted_records[index].pre_close),
                    "vol": str(accepted_records[index].volume_shares / 100),
                    "amount": str(accepted_records[index].amount_cny / Decimal("1000")),
                }
                for index in range(row_count)
            ),
            request_id=run_id,
            source_schema_version="tushare.daily.unadjusted.source.v1",
        ),
    )
    if full_expected_universe and daily_completeness is None:
        daily_completeness = DailyCompletenessEvidence(
            format_version="daily-completeness-evidence.v1",
            policy_version="daily-market-completeness.v1",
            suspension_batch=ManifestRef(
                path=(
                    f"_metadata/dataset=suspension/batches/run_id={run_id}-suspension/manifest.json"
                ),
                sha256="7" * 64,
            ),
        )
    batch = BatchManifest(
        format_version="partitioned-batch-manifest.v2",
        dataset=DAILY_BAR_SPEC.dataset,
        table=DAILY_BAR_SPEC.table,
        schema_version=DAILY_BAR_SPEC.schema_version,
        normalizer_version=normalizer_version,
        canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
        created_at=created_at,
        source_runs=(bronze.source_lineage,),
        parent_dataset_version=parent_dataset_version,
        scope=BatchScope(
            start_date=trade_day,
            end_date=end_day,
            affected_partitions=tuple(
                PartitionKey(year=year, month=selected_month)
                for year in range(trade_day.year, end_day.year + 1)
                for selected_month in range(1, 13)
                if (year, selected_month) >= (trade_day.year, trade_day.month)
                and (year, selected_month) <= (end_day.year, end_day.month)
            ),
            expected_universe_snapshot=universe_ref,
            symbols=() if full_expected_universe else symbols,
            full_expected_universe=full_expected_universe,
        ),
        quality=_evidence(layout, row_count),
        daily_completeness=daily_completeness,
        accepted_content_hash=canonical_market_table_content_hash(
            market_records_to_arrow_table(accepted_records, spec=DAILY_BAR_SPEC),
            spec=DAILY_BAR_SPEC,
        ),
        code_commit=code_commit,
        config_hash=config_hash,
    )
    path = f"_metadata/dataset=daily_bar/batches/run_id={run_id}/manifest.json"
    target = layout.silver / path
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = write_partitioned_manifest(target, batch)
    return batch, ManifestRef(path=path, sha256=digest)


def _bar(
    symbol: str,
    trade_date: date,
    *,
    run_id: str,
    observed_at: datetime,
    ingested_at: datetime | None = None,
    close: str = "10.50",
) -> DailyBarRecord:
    exchange = Exchange.SZSE if symbol.endswith(".SZ") else Exchange.SSE
    event = datetime.combine(trade_date, time(15), tzinfo=SHANGHAI)
    return DailyBarRecord(
        symbol=symbol,
        exchange=exchange,
        trade_date=trade_date,
        open=Decimal("10.00"),
        high=Decimal("11.00"),
        low=Decimal("9.00"),
        close=Decimal(close),
        pre_close=Decimal("10.00"),
        volume_shares=1_000,
        amount_cny=Decimal("10000.00"),
        pit=PITMetadata(
            event_time=event,
            available_at=observed_at,
            observed_at=observed_at,
            ingested_at=observed_at if ingested_at is None else ingested_at,
            provider="tushare",
            source_record_id=f"{symbol}/{trade_date.isoformat()}",
            ingestion_run_id=run_id,
        ),
    )


def _owned_bar(
    run_id: str,
    symbol: str,
    trade_date: date,
    batch_created_at: datetime,
    *,
    close: str = "10.50",
) -> DailyBarRecord:
    return _bar(
        symbol,
        trade_date,
        run_id=run_id,
        observed_at=batch_created_at - timedelta(minutes=1),
        close=close,
    )


def _partition(
    layout: LakeLayout,
    *,
    month: int,
    records: tuple[DailyBarRecord, ...],
    applied_batches: tuple[ManifestRef, ...],
    parent_partition_version: str | None,
    created_at: datetime,
    code_commit: str = CODE_COMMIT,
    config_hash: str = CONFIG_HASH,
    normalizer_version: str = NORMALIZER,
) -> PublishedMarketPartition:
    return publish_market_partition(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        partition=PartitionKey(year=2026, month=month),
        table=market_records_to_arrow_table(records, spec=DAILY_BAR_SPEC),
        context=MarketPartitionWriteContext(
            normalizer_version=normalizer_version,
            parent_partition_version=parent_partition_version,
            created_at=created_at,
            applied_batches=applied_batches,
            quality=_evidence(layout, len(records)),
            code_commit=code_commit,
            config_hash=config_hash,
        ),
    )


def _context(
    *,
    operation: DatasetOperation,
    parent: PublishedMarketDatasetCommit | None,
    trigger_batches: tuple[ManifestRef, ...],
    created_at: datetime,
    removed_partitions: tuple[PartitionKey, ...] = (),
    code_commit: str = CODE_COMMIT,
    config_hash: str = CONFIG_HASH,
    normalizer_version: str = NORMALIZER,
) -> MarketDatasetCommitWriteContext:
    return MarketDatasetCommitWriteContext(
        operation=operation,
        parent_commit=None if parent is None else parent.ref,
        trigger_batches=trigger_batches,
        created_at=created_at,
        normalizer_version=normalizer_version,
        code_commit=code_commit,
        config_hash=config_hash,
        removed_partitions=removed_partitions,
    )


def _publish_commit(
    layout: LakeLayout,
    *,
    operation: DatasetOperation,
    parent: PublishedMarketDatasetCommit | None,
    triggers: tuple[ManifestRef, ...],
    changed: tuple[PublishedMarketPartition, ...],
    row_count: int,
    created_at: datetime,
    code_commit: str = CODE_COMMIT,
    config_hash: str = CONFIG_HASH,
    normalizer_version: str = NORMALIZER,
) -> PublishedMarketDatasetCommit:
    return publish_market_dataset_commit(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        changed_partitions=changed,
        quality_report=QualityReport(
            dataset=DAILY_BAR_SPEC.dataset,
            row_count=row_count,
        ),
        context=_context(
            operation=operation,
            parent=parent,
            trigger_batches=triggers,
            created_at=created_at,
            code_commit=code_commit,
            config_hash=config_hash,
            normalizer_version=normalizer_version,
        ),
    )


def _initial(
    layout: LakeLayout,
) -> tuple[PublishedMarketDatasetCommit, BatchManifest, ManifestRef, PublishedMarketPartition]:
    record = _owned_bar("run-initial", "600000.SH", date(2026, 9, 2), T0)
    batch, batch_ref = _batch(
        layout,
        run_id="run-initial",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=T0,
    )
    partition = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )
    commit = _publish_commit(
        layout,
        operation=DatasetOperation.APPEND,
        parent=None,
        triggers=(batch_ref,),
        changed=(partition,),
        row_count=1,
        created_at=T0 + timedelta(hours=2),
    )
    return commit, batch, batch_ref, partition


def test_initial_append_publishes_commit_last_and_returns_verified_bronze(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    commit, _, _, partition = _initial(layout)

    assert commit.created
    assert commit.path == layout.silver / commit.ref.path
    assert commit.manifest.partitions == (partition.reference,)
    assert commit.manifest.total_row_count == 1
    assert commit.quality_report_path == layout.silver / commit.manifest.quality.report.path
    assert tuple(result.reference.path for result in commit.bronze_results) == (
        "bronze/provider=tushare/dataset=daily_bar/run_id=run-initial/manifest.json",
    )
    assert commit.bronze_results[0].manifest_path == (
        layout.root / commit.bronze_results[0].reference.path
    )
    assert commit.bronze_results[0].result.request_id == "run-initial"


def test_daily_profile_rejects_zero_row_trigger_before_commit(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _, batch_ref = _batch(
        layout,
        run_id="run-empty",
        month=9,
        row_count=0,
        parent_dataset_version=None,
        created_at=T0,
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="provider batch"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(),
            row_count=0,
            created_at=T0 + timedelta(hours=1),
        )

    assert _commit_manifest_paths(layout) == set()


def test_commit_rejects_unknown_normalizer_version_before_write(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    unknown = "tushare.daily.unadjusted.unknown.v999"
    record = _owned_bar("run-unknown", "600000.SH", date(2026, 9, 2), T0)
    _, batch_ref = _batch(
        layout,
        run_id="run-unknown",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=T0,
        normalizer_version=unknown,
    )
    partition = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(minutes=30),
        normalizer_version=unknown,
    )

    with pytest.raises(
        MarketDatasetCommitIntegrityError,
        match="unknown immutable market normalizer version",
    ):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(partition,),
            row_count=1,
            created_at=T0 + timedelta(hours=1),
            normalizer_version=unknown,
        )

    assert _commit_manifest_paths(layout) == set()


def test_commit_rejects_batch_partition_content_substitution_before_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = _layout(tmp_path)
    accepted = _owned_bar("run-binding", "600000.SH", date(2026, 9, 2), T0)
    _, batch_ref = _batch(
        layout,
        run_id="run-binding",
        month=9,
        row_count=1,
        accepted_records=(accepted,),
        parent_dataset_version=None,
        created_at=T0,
    )
    substituted = _owned_bar("run-binding", "600000.SH", date(2026, 9, 2), T0, close="10.80")
    partition = _partition(
        layout,
        month=9,
        records=(substituted,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )
    quality_writes = 0
    real_write = write_quality_report

    def count_write(root: Path, report: QualityReport):  # type: ignore[no-untyped-def]
        nonlocal quality_writes
        quality_writes += 1
        return real_write(root, report)

    monkeypatch.setattr(
        "ashare_decision_engine.storage.market_commit.write_quality_report",
        count_write,
    )
    with pytest.raises(MarketDatasetCommitIntegrityError, match="accepted_content_hash"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(partition,),
            row_count=1,
            created_at=T0 + timedelta(hours=2),
        )
    assert quality_writes == 0
    assert not _commit_manifest_paths(layout)


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("orphan", "orphaned"),
        ("observed", "observed_at"),
        ("future_ingested", "ingested_at"),
    ],
)
def test_commit_rejects_unowned_or_causally_invalid_row_lineage(
    tmp_path: Path,
    damage: str,
    message: str,
) -> None:
    layout = _layout(tmp_path)
    accepted = _owned_bar("run-lineage", "600000.SH", date(2026, 9, 2), T0)
    _, batch_ref = _batch(
        layout,
        run_id="run-lineage",
        month=9,
        row_count=1,
        accepted_records=(accepted,),
        parent_dataset_version=None,
        created_at=T0,
    )
    if damage == "orphan":
        physical = _bar(
            "600000.SH",
            date(2026, 9, 2),
            run_id="run-orphan",
            observed_at=T0 - timedelta(minutes=1),
        )
    elif damage == "observed":
        physical = _bar(
            "600000.SH",
            date(2026, 9, 2),
            run_id="run-lineage",
            observed_at=T0 - timedelta(minutes=2),
        )
    else:
        physical = _bar(
            "600000.SH",
            date(2026, 9, 2),
            run_id="run-lineage",
            observed_at=T0 - timedelta(minutes=1),
            ingested_at=T0 + timedelta(seconds=1),
        )
    partition = _partition(
        layout,
        month=9,
        records=(physical,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match=message):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(partition,),
            row_count=1,
            created_at=T0 + timedelta(hours=2),
        )


def test_commit_rejects_provider_run_pair_duplicated_across_batches(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    record = _owned_bar("run-duplicate", "600000.SH", date(2026, 9, 2), T0)
    first_batch, first_ref = _batch(
        layout,
        run_id="run-duplicate",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=T0,
    )
    second_batch = first_batch.model_copy(update={"created_at": T0 + timedelta(minutes=1)})
    second_path = "_metadata/dataset=daily_bar/batches/run_id=run-duplicate-copy/manifest.json"
    second_target = layout.silver / second_path
    second_target.parent.mkdir(parents=True, exist_ok=True)
    second_ref = ManifestRef(
        path=second_path,
        sha256=write_partitioned_manifest(second_target, second_batch),
    )
    triggers = tuple(sorted((first_ref, second_ref), key=lambda item: item.path))
    partition = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=triggers,
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="ambiguous"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=triggers,
            changed=(partition,),
            row_count=1,
            created_at=T0 + timedelta(hours=2),
        )


def test_root_partition_rejects_extra_non_trigger_applied_batch(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    record = _owned_bar("run-root-trigger", "600000.SH", date(2026, 9, 2), T0)
    _, trigger_ref = _batch(
        layout,
        run_id="run-root-trigger",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=T0,
    )
    _, extra_ref = _batch(
        layout,
        run_id="run-root-extra",
        month=9,
        row_count=0,
        parent_dataset_version=None,
        created_at=T0,
    )
    applied = tuple(sorted((trigger_ref, extra_ref), key=lambda item: item.path))
    partition = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=applied,
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="applied_batches"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(trigger_ref,),
            changed=(partition,),
            row_count=1,
            created_at=T0 + timedelta(hours=2),
        )


@pytest.mark.parametrize("tamper_october", [False, True])
def test_multi_month_trigger_hash_is_aggregated_across_changed_partitions(
    tmp_path: Path,
    tamper_october: bool,
) -> None:
    layout = _layout(tmp_path)
    september = _owned_bar("run-multi-month", "600000.SH", date(2026, 9, 2), T0)
    october = _owned_bar("run-multi-month", "000001.SZ", date(2026, 10, 2), T0)
    _, batch_ref = _batch(
        layout,
        run_id="run-multi-month",
        month=9,
        row_count=2,
        accepted_records=(september, october),
        parent_dataset_version=None,
        created_at=T0,
    )
    physical_october = (
        _owned_bar(
            "run-multi-month",
            "000001.SZ",
            date(2026, 10, 2),
            T0,
            close="10.80",
        )
        if tamper_october
        else october
    )
    september_partition = _partition(
        layout,
        month=9,
        records=(september,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )
    october_partition = _partition(
        layout,
        month=10,
        records=(physical_october,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )

    if tamper_october:
        with pytest.raises(MarketDatasetCommitIntegrityError, match="accepted_content_hash"):
            _publish_commit(
                layout,
                operation=DatasetOperation.APPEND,
                parent=None,
                triggers=(batch_ref,),
                changed=(september_partition, october_partition),
                row_count=2,
                created_at=T0 + timedelta(hours=2),
            )
    else:
        commit = _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(september_partition, october_partition),
            row_count=2,
            created_at=T0 + timedelta(hours=2),
        )
        assert commit.manifest.total_row_count == 2


def test_non_initial_empty_change_set_is_rejected_as_noop(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent, _, _, _ = _initial(layout)
    _, batch_ref = _batch(
        layout,
        run_id="run-child-noop",
        month=9,
        row_count=0,
        parent_dataset_version=parent.ref.sha256,
        created_at=T0 + timedelta(hours=3),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="no-op"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=parent,
            triggers=(batch_ref,),
            changed=(),
            row_count=1,
            created_at=T0 + timedelta(hours=4),
        )


def test_child_append_retains_parent_full_map_and_adds_new_month(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent, _, _, parent_partition = _initial(layout)
    batch_created_at = T0 + timedelta(hours=3)
    record = _owned_bar("run-october", "000001.SZ", date(2026, 10, 2), batch_created_at)
    _, batch_ref = _batch(
        layout,
        run_id="run-october",
        month=10,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=parent.ref.sha256,
        created_at=batch_created_at,
    )
    october = _partition(
        layout,
        month=10,
        records=(record,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=4),
    )

    child = _publish_commit(
        layout,
        operation=DatasetOperation.APPEND,
        parent=parent,
        triggers=(batch_ref,),
        changed=(october,),
        row_count=2,
        created_at=T0 + timedelta(hours=5),
    )

    assert child.manifest.parent_commit == parent.ref
    assert child.manifest.partitions == (parent_partition.reference, october.reference)
    assert child.manifest.changed_partitions == (PartitionKey(year=2026, month=10),)
    assert tuple(result.result.request_id for result in child.bronze_results) == (
        "run-initial",
        "run-october",
    )


def test_child_may_record_new_code_and_config_identity(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent, _, _, _ = _initial(layout)
    new_code = "commit-def"
    new_config = "config-def"
    batch_created_at = T0 + timedelta(hours=3)
    record = _owned_bar("run-new-build", "000001.SZ", date(2026, 10, 2), batch_created_at)
    _, batch_ref = _batch(
        layout,
        run_id="run-new-build",
        month=10,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=parent.ref.sha256,
        created_at=batch_created_at,
        code_commit=new_code,
        config_hash=new_config,
    )
    partition = _partition(
        layout,
        month=10,
        records=(record,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=4),
        code_commit=new_code,
        config_hash=new_config,
    )

    child = _publish_commit(
        layout,
        operation=DatasetOperation.APPEND,
        parent=parent,
        triggers=(batch_ref,),
        changed=(partition,),
        row_count=2,
        created_at=T0 + timedelta(hours=5),
        code_commit=new_code,
        config_hash=new_config,
    )

    assert child.manifest.code_commit == new_code
    assert child.manifest.config_hash == new_config


def test_compaction_can_rewrite_subset_while_preserving_logical_full_map(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    initial, _, initial_batch_ref, september = _initial(layout)
    october_batch_created_at = T0 + timedelta(hours=3)
    october_record = _owned_bar(
        "run-before-compaction",
        "000001.SZ",
        date(2026, 10, 2),
        october_batch_created_at,
    )
    _, october_batch_ref = _batch(
        layout,
        run_id="run-before-compaction",
        month=10,
        row_count=1,
        accepted_records=(october_record,),
        parent_dataset_version=initial.ref.sha256,
        created_at=october_batch_created_at,
    )
    october = _partition(
        layout,
        month=10,
        records=(october_record,),
        applied_batches=(october_batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=4),
    )
    parent = _publish_commit(
        layout,
        operation=DatasetOperation.APPEND,
        parent=initial,
        triggers=(october_batch_ref,),
        changed=(october,),
        row_count=2,
        created_at=T0 + timedelta(hours=5),
    )
    compacted_september = _partition(
        layout,
        month=9,
        records=(_owned_bar("run-initial", "600000.SH", date(2026, 9, 2), T0),),
        applied_batches=(initial_batch_ref,),
        parent_partition_version=september.reference.partition_version,
        created_at=T0 + timedelta(hours=6),
    )

    compacted = _publish_commit(
        layout,
        operation=DatasetOperation.COMPACTION,
        parent=parent,
        triggers=(),
        changed=(compacted_september,),
        row_count=2,
        created_at=T0 + timedelta(hours=7),
    )

    assert compacted.manifest.dataset_content_hash == parent.manifest.dataset_content_hash
    assert compacted.manifest.changed_partitions == (PartitionKey(year=2026, month=9),)
    assert compacted.manifest.partitions == (compacted_september.reference, october.reference)


def test_upsert_verifies_physical_parent_primary_key_subset(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent, _, parent_batch_ref, parent_partition = _initial(layout)
    batch_created_at = T0 + timedelta(hours=3)
    new_record = _owned_bar("run-upsert", "600001.SH", date(2026, 9, 3), batch_created_at)
    _, trigger_ref = _batch(
        layout,
        run_id="run-upsert",
        month=9,
        row_count=1,
        accepted_records=(new_record,),
        parent_dataset_version=parent.ref.sha256,
        created_at=batch_created_at,
    )
    child_partition = _partition(
        layout,
        month=9,
        records=(
            _owned_bar("run-initial", "600000.SH", date(2026, 9, 2), T0),
            new_record,
        ),
        applied_batches=tuple(sorted((parent_batch_ref, trigger_ref), key=lambda item: item.path)),
        parent_partition_version=parent_partition.reference.partition_version,
        created_at=T0 + timedelta(hours=4),
    )

    child = _publish_commit(
        layout,
        operation=DatasetOperation.UPSERT,
        parent=parent,
        triggers=(trigger_ref,),
        changed=(child_partition,),
        row_count=2,
        created_at=T0 + timedelta(hours=5),
    )

    assert child.manifest.total_row_count == 2
    assert child.manifest.operation is DatasetOperation.UPSERT


def test_upsert_rejects_mutated_inherited_row_even_when_trigger_hash_is_exact(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    parent, _, parent_batch_ref, parent_partition = _initial(layout)
    batch_created_at = T0 + timedelta(hours=3)
    trigger_record = _owned_bar(
        "run-inherited-mutation",
        "600001.SH",
        date(2026, 9, 3),
        batch_created_at,
    )
    _, trigger_ref = _batch(
        layout,
        run_id="run-inherited-mutation",
        month=9,
        row_count=1,
        accepted_records=(trigger_record,),
        parent_dataset_version=parent.ref.sha256,
        created_at=batch_created_at,
    )
    mutated_parent_row = _owned_bar("run-initial", "600000.SH", date(2026, 9, 2), T0, close="10.80")
    child_partition = _partition(
        layout,
        month=9,
        records=(mutated_parent_row, trigger_record),
        applied_batches=tuple(sorted((parent_batch_ref, trigger_ref), key=lambda item: item.path)),
        parent_partition_version=parent_partition.reference.partition_version,
        created_at=T0 + timedelta(hours=4),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="inherited row"):
        _publish_commit(
            layout,
            operation=DatasetOperation.UPSERT,
            parent=parent,
            triggers=(trigger_ref,),
            changed=(child_partition,),
            row_count=2,
            created_at=T0 + timedelta(hours=5),
        )


def test_upsert_rejects_same_row_count_with_replaced_primary_key(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent, _, parent_batch_ref, parent_partition = _initial(layout)
    batch_created_at = T0 + timedelta(hours=3)
    replacement_record = _owned_bar("run-key-swap", "600001.SH", date(2026, 9, 2), batch_created_at)
    _, trigger_ref = _batch(
        layout,
        run_id="run-key-swap",
        month=9,
        row_count=1,
        accepted_records=(replacement_record,),
        parent_dataset_version=parent.ref.sha256,
        created_at=batch_created_at,
    )
    replacement = _partition(
        layout,
        month=9,
        records=(replacement_record,),
        applied_batches=(parent_batch_ref, trigger_ref),
        parent_partition_version=parent_partition.reference.partition_version,
        created_at=T0 + timedelta(hours=4),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="primary key"):
        _publish_commit(
            layout,
            operation=DatasetOperation.UPSERT,
            parent=parent,
            triggers=(trigger_ref,),
            changed=(replacement,),
            row_count=1,
            created_at=T0 + timedelta(hours=5),
        )


def test_parent_replay_rechecks_every_historical_upsert_primary_key_subset(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    root, _, parent_batch_ref, parent_partition = _initial(layout)
    batch_created_at = T0 + timedelta(hours=3)
    replacement_record = _owned_bar(
        "run-malicious-history",
        "600001.SH",
        date(2026, 9, 2),
        batch_created_at,
    )
    _, trigger_ref = _batch(
        layout,
        run_id="run-malicious-history",
        month=9,
        row_count=1,
        accepted_records=(replacement_record,),
        parent_dataset_version=root.ref.sha256,
        created_at=batch_created_at,
    )
    replacement = _partition(
        layout,
        month=9,
        records=(replacement_record,),
        applied_batches=(parent_batch_ref, trigger_ref),
        parent_partition_version=parent_partition.reference.partition_version,
        created_at=T0 + timedelta(hours=4),
    )
    commit_report = write_quality_report(
        layout.silver,
        QualityReport(dataset=DAILY_BAR_SPEC.dataset, row_count=1),
    )
    commit_quality = QualityEvidence(
        summary=quality_report_summary(commit_report.report),
        report=commit_report.ref,
        expected_rows=1,
        observed_rows=1,
        accepted_rows=1,
        rejected_rows=0,
    )
    malicious = DatasetCommitManifest(
        format_version="dataset-commit-manifest.v1",
        partition_map_kind="FULL",
        dataset=DAILY_BAR_SPEC.dataset,
        table=DAILY_BAR_SPEC.table,
        schema_version=DAILY_BAR_SPEC.schema_version,
        normalizer_version=NORMALIZER,
        canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
        operation=DatasetOperation.UPSERT,
        parent_commit=root.ref,
        created_at=T0 + timedelta(hours=5),
        trigger_batches=(trigger_ref,),
        changed_partitions=(PartitionKey(year=2026, month=9),),
        removed_partitions=(),
        partitions=(replacement.reference,),
        dataset_content_hash=dataset_content_hash(
            dataset=DAILY_BAR_SPEC.dataset,
            canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
            partitions=(replacement.reference,),
        ),
        total_row_count=1,
        min_date=date(2026, 9, 2),
        max_date=date(2026, 9, 2),
        quality=commit_quality,
        code_commit=CODE_COMMIT,
        config_hash=CONFIG_HASH,
    )
    malicious_path = (
        layout.silver
        / "_metadata/dataset=daily_bar/commits"
        / f"dataset_version={malicious.dataset_version}"
        / "manifest.json"
    )
    malicious_path.parent.mkdir(parents=True)
    write_partitioned_manifest(malicious_path, malicious)
    malicious_ref = ManifestRef(
        path=(
            "_metadata/dataset=daily_bar/commits/"
            f"dataset_version={malicious.dataset_version}/manifest.json"
        ),
        sha256=malicious.dataset_version,
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="primary key"):
        publish_market_dataset_commit(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            changed_partitions=(),
            quality_report=QualityReport(dataset=DAILY_BAR_SPEC.dataset, row_count=1),
            context=MarketDatasetCommitWriteContext(
                operation=DatasetOperation.APPEND,
                parent_commit=malicious_ref,
                trigger_batches=(),
                created_at=T0 + timedelta(hours=6),
                normalizer_version=NORMALIZER,
                code_commit=CODE_COMMIT,
                config_hash=CONFIG_HASH,
            ),
        )


def test_wrong_parent_partition_link_is_rejected_before_commit(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent, _, parent_batch_ref, _ = _initial(layout)
    batch_created_at = T0 + timedelta(hours=3)
    record = _owned_bar(
        "run-wrong-link",
        "600000.SH",
        date(2026, 9, 2),
        batch_created_at,
        close="10.70",
    )
    _, trigger_ref = _batch(
        layout,
        run_id="run-wrong-link",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=parent.ref.sha256,
        created_at=batch_created_at,
    )
    wrong = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=(parent_batch_ref, trigger_ref),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=4),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="exact parent"):
        _publish_commit(
            layout,
            operation=DatasetOperation.UPSERT,
            parent=parent,
            triggers=(trigger_ref,),
            changed=(wrong,),
            row_count=1,
            created_at=T0 + timedelta(hours=5),
        )


def test_trigger_batch_must_bind_exact_parent_dataset_version(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent, _, _, _ = _initial(layout)
    batch_created_at = T0 + timedelta(hours=3)
    record = _owned_bar("run-wrong-parent", "000001.SZ", date(2026, 10, 2), batch_created_at)
    _, wrong_batch_ref = _batch(
        layout,
        run_id="run-wrong-parent",
        month=10,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=batch_created_at,
    )
    partition = _partition(
        layout,
        month=10,
        records=(record,),
        applied_batches=(wrong_batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=4),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="parent_dataset_version"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=parent,
            triggers=(wrong_batch_ref,),
            changed=(partition,),
            row_count=2,
            created_at=T0 + timedelta(hours=5),
        )


def test_missing_parent_exact_ref_is_rejected(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    digest = "f" * 64
    parent_ref = ManifestRef(
        path=(f"_metadata/dataset=daily_bar/commits/dataset_version={digest}/manifest.json"),
        sha256=digest,
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="does not exist"):
        publish_market_dataset_commit(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            changed_partitions=(),
            quality_report=QualityReport(dataset=DAILY_BAR_SPEC.dataset, row_count=0),
            context=MarketDatasetCommitWriteContext(
                operation=DatasetOperation.APPEND,
                parent_commit=parent_ref,
                trigger_batches=(),
                created_at=T0,
                normalizer_version=NORMALIZER,
                code_commit=CODE_COMMIT,
                config_hash=CONFIG_HASH,
            ),
        )


def test_commit_quality_dataset_and_full_map_row_count_are_exact(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    record = _owned_bar("run-quality", "600000.SH", date(2026, 9, 2), T0)
    _, batch_ref = _batch(
        layout,
        run_id="run-quality",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=T0,
    )
    partition = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )
    context = _context(
        operation=DatasetOperation.APPEND,
        parent=None,
        trigger_batches=(batch_ref,),
        created_at=T0 + timedelta(hours=2),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="row_count"):
        publish_market_dataset_commit(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            changed_partitions=(partition,),
            quality_report=QualityReport(dataset=DAILY_BAR_SPEC.dataset, row_count=2),
            context=context,
        )
    with pytest.raises(MarketDatasetCommitIntegrityError, match="dataset"):
        publish_market_dataset_commit(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            changed_partitions=(partition,),
            quality_report=QualityReport(
                dataset=DatasetName.DAILY_INDICATOR,
                row_count=1,
            ),
            context=context,
        )


def test_batch_partition_and_parent_time_causality_are_enforced(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent, _, _, _ = _initial(layout)
    batch_created_at = T0 + timedelta(hours=1)
    record = _owned_bar("run-too-early", "000001.SZ", date(2026, 10, 2), batch_created_at)
    _, early_batch_ref = _batch(
        layout,
        run_id="run-too-early",
        month=10,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=parent.ref.sha256,
        created_at=batch_created_at,
    )
    partition = _partition(
        layout,
        month=10,
        records=(record,),
        applied_batches=(early_batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=3),
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match="before its parent"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=parent,
            triggers=(early_batch_ref,),
            changed=(partition,),
            row_count=2,
            created_at=T0 + timedelta(hours=4),
        )


def test_removed_partition_request_is_fail_closed(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _, batch_ref = _batch(
        layout,
        run_id="run-remove",
        month=9,
        row_count=0,
        parent_dataset_version=None,
        created_at=T0,
    )

    with pytest.raises(MarketDatasetCommitStorageError, match="removal is unsupported"):
        publish_market_dataset_commit(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            changed_partitions=(),
            quality_report=QualityReport(dataset=DAILY_BAR_SPEC.dataset, row_count=0),
            context=_context(
                operation=DatasetOperation.APPEND,
                parent=None,
                trigger_batches=(batch_ref,),
                created_at=T0 + timedelta(hours=1),
                removed_partitions=(PartitionKey(year=2026, month=9),),
            ),
        )


def test_parent_parquet_and_quality_tamper_fail_before_child_commit(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent, _, _, parent_partition = _initial(layout)
    batch_created_at = T0 + timedelta(hours=3)
    record = _owned_bar("run-after-tamper", "000001.SZ", date(2026, 10, 2), batch_created_at)
    _, trigger_ref = _batch(
        layout,
        run_id="run-after-tamper",
        month=10,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=parent.ref.sha256,
        created_at=batch_created_at,
    )
    october = _partition(
        layout,
        month=10,
        records=(record,),
        applied_batches=(trigger_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=4),
    )
    parent_partition.parquet_paths[0].write_bytes(
        parent_partition.parquet_paths[0].read_bytes() + b"tamper"
    )

    with pytest.raises(MarketDatasetCommitIntegrityError, match=r"checksum|size"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=parent,
            triggers=(trigger_ref,),
            changed=(october,),
            row_count=2,
            created_at=T0 + timedelta(hours=5),
        )


def test_missing_current_bronze_fails_before_commit_or_current_side_effect(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    record = _owned_bar("run-missing-bronze", "600000.SH", date(2026, 9, 2), T0)
    batch, batch_ref = _batch(
        layout,
        run_id="run-missing-bronze",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=T0,
    )
    partition = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )
    bronze_manifest = layout.root / batch.source_runs[0].source_manifest.path
    bronze_manifest.unlink()
    commits_before = _commit_manifest_paths(layout)
    state_existed_before = layout.state_db.exists()

    with pytest.raises(MarketDatasetCommitIntegrityError, match="Bronze"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(partition,),
            row_count=1,
            created_at=T0 + timedelta(hours=2),
        )

    assert _commit_manifest_paths(layout) == commits_before
    assert layout.state_db.exists() is state_existed_before


def test_tampered_ancestor_bronze_fails_before_child_commit_or_current_side_effect(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    parent, parent_batch, _, _ = _initial(layout)
    batch_created_at = T0 + timedelta(hours=3)
    record = _owned_bar(
        "run-after-bronze-tamper",
        "000001.SZ",
        date(2026, 10, 2),
        batch_created_at,
    )
    _, trigger_ref = _batch(
        layout,
        run_id="run-after-bronze-tamper",
        month=10,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=parent.ref.sha256,
        created_at=batch_created_at,
    )
    october = _partition(
        layout,
        month=10,
        records=(record,),
        applied_batches=(trigger_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=4),
    )
    ancestor_manifest = layout.root / parent_batch.source_runs[0].source_manifest.path
    ancestor_payload = ancestor_manifest.parent / "payload.json"
    ancestor_payload.write_bytes(ancestor_payload.read_bytes() + b"tamper")
    commits_before = _commit_manifest_paths(layout)
    state_existed_before = layout.state_db.exists()

    with pytest.raises(MarketDatasetCommitIntegrityError, match="Bronze"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=parent,
            triggers=(trigger_ref,),
            changed=(october,),
            row_count=2,
            created_at=T0 + timedelta(hours=5),
        )

    assert _commit_manifest_paths(layout) == commits_before
    assert layout.state_db.exists() is state_existed_before


def test_quality_artifact_tamper_fails_before_initial_commit(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    record = _owned_bar("run-quality-tamper", "600000.SH", date(2026, 9, 2), T0)
    batch, batch_ref = _batch(
        layout,
        run_id="run-quality-tamper",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=T0,
    )
    partition = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )
    quality_path = layout.silver / batch.quality.report.path
    quality_path.write_bytes(b"{}")

    with pytest.raises(MarketDatasetCommitIntegrityError, match="checksum"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(partition,),
            row_count=1,
            created_at=T0 + timedelta(hours=2),
        )


def test_exact_republication_is_idempotent_and_conflicting_bytes_fail(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    commit, _, batch_ref, partition = _initial(layout)
    inode = commit.path.stat().st_ino
    repeated = _publish_commit(
        layout,
        operation=DatasetOperation.APPEND,
        parent=None,
        triggers=(batch_ref,),
        changed=(partition,),
        row_count=1,
        created_at=T0 + timedelta(hours=2),
    )

    assert not repeated.created
    assert repeated.ref == commit.ref
    assert repeated.path.stat().st_ino == inode

    commit.path.write_bytes(b"{}")
    with pytest.raises(MarketDatasetCommitConflictError):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(partition,),
            row_count=1,
            created_at=T0 + timedelta(hours=2),
        )


def test_commit_directory_symlink_is_rejected(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    record = _owned_bar("run-symlink", "600000.SH", date(2026, 9, 2), T0)
    _, batch_ref = _batch(
        layout,
        run_id="run-symlink",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=T0,
    )
    partition = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )
    commits = layout.silver / "_metadata/dataset=daily_bar/commits"
    external = tmp_path / "outside"
    external.mkdir()
    commits.parent.mkdir(parents=True, exist_ok=True)
    commits.symlink_to(external, target_is_directory=True)

    with pytest.raises(MarketDatasetCommitIntegrityError, match=r"real directory|symbolic"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(partition,),
            row_count=1,
            created_at=T0 + timedelta(hours=2),
        )
    assert not tuple(external.iterdir())


def test_full_universe_trigger_rejects_noncanonical_loader_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = _layout(tmp_path)
    digest = "6" * 64
    universe_ref = ManifestRef(
        path=(f"_metadata/expected-universe/snapshots/snapshot_sha256={digest}/snapshot.json"),
        sha256=digest,
    )
    _, batch_ref = _batch(
        layout,
        run_id="run-universe",
        month=9,
        row_count=0,
        parent_dataset_version=None,
        created_at=T0,
        full_expected_universe=True,
        universe_ref=universe_ref,
    )
    calls: list[ManifestRef] = []

    def fake_load(root: Path, reference: ManifestRef) -> SimpleNamespace:
        assert root == layout.silver
        calls.append(reference)
        return SimpleNamespace(
            trade_date=date(2026, 9, 2),
            decision_time=T0 - timedelta(minutes=1),
            require_manifest_attestation=lambda: None,
        )

    monkeypatch.setattr(
        "ashare_decision_engine.storage.market_commit.load_expected_universe_artifact",
        fake_load,
    )
    with pytest.raises(TypeError, match="expected_universe"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(),
            row_count=0,
            created_at=T0 + timedelta(hours=1),
        )

    assert calls == [universe_ref]
    assert _commit_manifest_paths(layout) == set()


def test_forged_published_partition_wrapper_is_rejected(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    record = _owned_bar("run-forged-wrapper", "600000.SH", date(2026, 9, 2), T0)
    _, batch_ref = _batch(
        layout,
        run_id="run-forged-wrapper",
        month=9,
        row_count=1,
        accepted_records=(record,),
        parent_dataset_version=None,
        created_at=T0,
    )
    partition = _partition(
        layout,
        month=9,
        records=(record,),
        applied_batches=(batch_ref,),
        parent_partition_version=None,
        created_at=T0 + timedelta(hours=1),
    )
    forged = replace(partition, manifest_path=partition.parquet_paths[0])

    with pytest.raises(MarketDatasetCommitIntegrityError, match="does not match"):
        _publish_commit(
            layout,
            operation=DatasetOperation.APPEND,
            parent=None,
            triggers=(batch_ref,),
            changed=(forged,),
            row_count=1,
            created_at=T0 + timedelta(hours=2),
        )
