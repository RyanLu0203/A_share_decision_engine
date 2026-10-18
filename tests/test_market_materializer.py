from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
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
from ashare_decision_engine.data.market_quality import validate_daily_market_completeness
from ashare_decision_engine.data.normalizers import (
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.data.providers import (
    TUSHARE_DAILY_FIELDS,
    TUSHARE_SUSPENSION_FIELDS,
)
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
    validate_calendar_coverage,
)
from ashare_decision_engine.storage.bronze import publish_bronze_result
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    SUSPENSION_SPEC,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_batch import (
    MarketBatchIntegrityError,
    MarketBatchWriteContext,
    PublishedMarketBatch,
    publish_market_batch,
)
from ashare_decision_engine.storage.market_materializer import (
    MarketMaterializationError,
    MarketMaterializationIntegrityError,
    MaterializedMarketBatchCommit,
    materialize_market_batch_commit,
)
from ashare_decision_engine.storage.market_replay import verify_market_dataset_replay
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    DailyCompletenessEvidence,
    DatasetOperation,
    ManifestRef,
    PartitionKey,
    SourceRunLineage,
    canonical_json_bytes,
)
from ashare_decision_engine.storage.reference import (
    publish_security_master_history,
    publish_trading_calendar,
)
from ashare_decision_engine.storage.silver import SilverWriteContext
from ashare_decision_engine.storage.universe import load_expected_universe_snapshot
from ashare_decision_engine.storage.universe_artifact import write_expected_universe_artifact

SHANGHAI = ZoneInfo("Asia/Shanghai")
T0 = datetime(2026, 11, 2, 6, tzinfo=UTC)
NORMALIZER = TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1
CODE_COMMIT = "commit-abc"
CONFIG_HASH = "config-abc"
BRONZE_OBSERVED_AT = T0 - timedelta(minutes=1)


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _bar(
    symbol: str,
    trade_date: date,
    *,
    run_id: str,
    close: str = "10.50",
    observed_at: datetime = BRONZE_OBSERVED_AT,
    ingested_at: datetime | None = None,
) -> DailyBarRecord:
    event = datetime.combine(trade_date, time(15), tzinfo=SHANGHAI)
    return DailyBarRecord(
        symbol=symbol,
        exchange=Exchange.SZSE if symbol.endswith(".SZ") else Exchange.SSE,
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


def _months(start: date, end: date) -> tuple[PartitionKey, ...]:
    cursor = date(start.year, start.month, 1)
    end_month = date(end.year, end.month, 1)
    result: list[PartitionKey] = []
    while cursor <= end_month:
        result.append(PartitionKey(year=cursor.year, month=cursor.month))
        cursor = (
            date(cursor.year + 1, 1, 1)
            if cursor.month == 12
            else date(cursor.year, cursor.month + 1, 1)
        )
    return tuple(result)


def _publish_bronze_source(
    layout: LakeLayout,
    *,
    run_id: str,
    start_date: date,
    end_date: date,
    symbols: tuple[str, ...],
    records: tuple[DailyBarRecord, ...],
    observed_at: datetime = BRONZE_OBSERVED_AT,
) -> SourceRunLineage:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=start_date,
        end_date=end_date,
        symbols=symbols,
        options={},
    )
    result = ProviderResult(
        provider="tushare",
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=tuple(TUSHARE_DAILY_FIELDS.split(",")),
        source_header_evidence=(
            SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
            if not records
            else SourceHeaderEvidence.OBSERVED
        ),
        rows=tuple(
            {
                "ts_code": record.symbol,
                "trade_date": record.trade_date.strftime("%Y%m%d"),
                "open": str(record.open),
                "high": str(record.high),
                "low": str(record.low),
                "close": str(record.close),
                "pre_close": str(record.pre_close),
                "vol": str(Decimal(record.volume_shares) / Decimal("100")),
                "amount": str(record.amount_cny / Decimal("1000")),
            }
            for record in records
        ),
        request_id=run_id,
        source_schema_version="tushare.daily.unadjusted.source.v1",
    )
    return publish_bronze_result(layout=layout, result=result).source_lineage


def _publish_empty_suspension_batch(
    layout: LakeLayout,
    *,
    scope: BatchScope,
    observed_at: datetime,
    created_at: datetime,
) -> PublishedMarketBatch:
    run_id = "run-full-universe-suspension"
    request = DataRequest(
        dataset=DatasetName.SUSPENSION,
        request_id=run_id,
        start_date=scope.start_date,
        end_date=scope.end_date,
        symbols=(),
        options={},
    )
    bronze = publish_bronze_result(
        layout=layout,
        result=ProviderResult(
            provider="tushare",
            dataset=DatasetName.SUSPENSION,
            request=request,
            request_fingerprint=request_fingerprint(request),
            observed_at=observed_at,
            source_columns=tuple(TUSHARE_SUSPENSION_FIELDS.split(",")),
            source_header_evidence=SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION,
            rows=(),
            request_id=run_id,
            source_schema_version="tushare.suspend_d.source.v1",
        ),
    )
    return publish_market_batch(
        layout=layout,
        spec=SUSPENSION_SPEC,
        table=market_records_to_arrow_table((), spec=SUSPENSION_SPEC),
        quality_report=QualityReport(dataset=DatasetName.SUSPENSION, row_count=0),
        context=MarketBatchWriteContext(
            normalizer_version=TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
            created_at=created_at,
            source_runs=(bronze.source_lineage,),
            primary_run_id=run_id,
            parent_dataset_version=None,
            scope=scope,
            daily_completeness=None,
            expected_rows=0,
            code_commit=CODE_COMMIT,
            config_hash=CONFIG_HASH,
        ),
    )


def _publish_batch(
    layout: LakeLayout,
    *,
    run_id: str,
    records: tuple[DailyBarRecord, ...],
    parent_version: str | None,
    created_at: datetime,
    start_date: date | None = None,
    end_date: date | None = None,
    symbols: tuple[str, ...] | None = None,
    source_run_ids: tuple[str, ...] | None = None,
    batch_quality_report: QualityReport | None = None,
    code_commit: str = CODE_COMMIT,
    config_hash: str = CONFIG_HASH,
) -> tuple[PublishedMarketBatch, pa.Table]:
    if records:
        inferred_start = min(item.trade_date for item in records)
        inferred_end = max(item.trade_date for item in records)
        inferred_symbols = tuple(sorted({item.symbol for item in records}))
    else:
        inferred_start = inferred_end = date(2026, 9, 2)
        inferred_symbols = ("600000.SH",)
    scope_start = inferred_start if start_date is None else start_date
    scope_end = inferred_end if end_date is None else end_date
    scope_symbols = inferred_symbols if symbols is None else symbols
    table = market_records_to_arrow_table(records, spec=DAILY_BAR_SPEC)
    lineage_run_ids = (run_id,) if source_run_ids is None else source_run_ids
    source_runs = tuple(
        sorted(
            (
                _publish_bronze_source(
                    layout,
                    run_id=source_run_id,
                    start_date=scope_start,
                    end_date=scope_end,
                    symbols=scope_symbols,
                    records=records if source_run_id == run_id else (),
                )
                for source_run_id in lineage_run_ids
            ),
            key=lambda item: item.sort_key,
        )
    )
    published = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=(
            QualityReport(
                dataset=DatasetName.DAILY_BAR,
                row_count=table.num_rows,
            )
            if batch_quality_report is None
            else batch_quality_report
        ),
        context=MarketBatchWriteContext(
            normalizer_version=NORMALIZER,
            created_at=created_at,
            source_runs=source_runs,
            primary_run_id=run_id,
            parent_dataset_version=parent_version,
            scope=BatchScope(
                start_date=scope_start,
                end_date=scope_end,
                affected_partitions=_months(scope_start, scope_end),
                expected_universe_snapshot=None,
                symbols=scope_symbols,
                full_expected_universe=False,
            ),
            daily_completeness=None,
            expected_rows=table.num_rows,
            code_commit=code_commit,
            config_hash=config_hash,
        ),
    )
    return published, table


def _quality(row_count: int) -> QualityReport:
    return QualityReport(dataset=DatasetName.DAILY_BAR, row_count=row_count)


def _reference_pit(event_date: date, *, provider: str) -> PITMetadata:
    event = datetime.combine(event_date, time(), tzinfo=SHANGHAI)
    return PITMetadata(
        event_time=event,
        available_at=event + timedelta(minutes=1),
        observed_at=event + timedelta(minutes=2),
        ingested_at=event + timedelta(minutes=3),
        provider=provider,
        ingestion_run_id=f"run-{provider}",
    )


def _silver_context(provider: str) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=(f"run-{provider}",),
        providers=(provider,),
        request_fingerprints=(f"request-{provider}",),
        source_schema_fingerprints=(f"schema-{provider}",),
        code_commit=CODE_COMMIT,
        config_hash=CONFIG_HASH,
        created_at=datetime(2026, 9, 3, tzinfo=UTC),
    )


def _publish_full_universe_batch(
    layout: LakeLayout,
) -> tuple[PublishedMarketBatch, pa.Table, datetime]:
    trade_date = date(2026, 9, 2)
    securities = (
        SecurityMasterRecord(
            symbol="000001.SZ",
            provider_symbols=(ProviderSymbol(provider="fixture", symbol="000001.SZ"),),
            exchange=Exchange.SZSE,
            board=Board.MAIN,
            list_date=date(2020, 1, 1),
            effective_name="平安银行",
            listing_status=ListingStatus.LISTED,
            risk_warning_status=RiskWarningStatus.NORMAL,
            lot_size=100,
            effective_from=date(2020, 1, 1),
            pit=_reference_pit(date(2020, 1, 1), provider="security"),
        ),
        SecurityMasterRecord(
            symbol="600000.SH",
            provider_symbols=(ProviderSymbol(provider="fixture", symbol="600000.SH"),),
            exchange=Exchange.SSE,
            board=Board.MAIN,
            list_date=date(2020, 1, 1),
            effective_name="浦发银行",
            listing_status=ListingStatus.LISTED,
            risk_warning_status=RiskWarningStatus.NORMAL,
            lot_size=100,
            effective_from=date(2020, 1, 1),
            pit=_reference_pit(date(2020, 1, 1), provider="security"),
        ),
    )
    security = publish_security_master_history(
        layout=layout,
        records=securities,
        context=_silver_context("security"),
    )
    sessions = derive_open_session_links(
        tuple(
            TradingSessionRecord(
                exchange=exchange,
                session_date=trade_date,
                is_open=True,
                open_time=time(9, 30),
                close_time=time(15),
                rule_version="cn-cash-v1",
                pit=_reference_pit(trade_date, provider="calendar"),
            )
            for exchange in (Exchange.SSE, Exchange.SZSE)
        )
    )
    calendar = publish_trading_calendar(
        layout=layout,
        records=sessions,
        quality_report=validate_calendar_coverage(
            sessions,
            start_date=trade_date,
            end_date=trade_date,
            exchanges=(Exchange.SSE, Exchange.SZSE),
        ),
        start_date=trade_date,
        end_date=trade_date,
        exchanges=(Exchange.SSE, Exchange.SZSE),
        context=_silver_context("calendar"),
    )
    security_ref = ManifestRef(
        path=security.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=security.manifest_sha256,
    )
    calendar_ref = ManifestRef(
        path=calendar.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=calendar.manifest_sha256,
    )
    decision_time = datetime(2026, 9, 2, 15, 10, tzinfo=SHANGHAI)
    snapshot = load_expected_universe_snapshot(
        security_master_manifest_path=security.manifest_path,
        security_master_manifest_sha256=security.manifest_sha256,
        calendar_manifest_path=calendar.manifest_path,
        calendar_manifest_sha256=calendar.manifest_sha256,
        decision_time=decision_time,
        trade_date=trade_date,
        exchanges=(Exchange.SSE, Exchange.SZSE),
    )
    universe = write_expected_universe_artifact(
        layout.silver,
        snapshot,
        security_master_manifest=security_ref,
        calendar_manifest=calendar_ref,
    )
    run_id = "run-full-universe"
    batch_created_at = T0
    market_observed_at = decision_time - timedelta(minutes=1)
    bars = (
        _bar(
            "000001.SZ",
            trade_date,
            run_id=run_id,
            observed_at=market_observed_at,
        ),
        _bar(
            "600000.SH",
            trade_date,
            run_id=run_id,
            observed_at=market_observed_at,
        ),
    )
    table = market_records_to_arrow_table(bars, spec=DAILY_BAR_SPEC)
    scope = BatchScope(
        start_date=trade_date,
        end_date=trade_date,
        affected_partitions=(PartitionKey(year=2026, month=9),),
        expected_universe_snapshot=universe.ref,
        symbols=(),
        full_expected_universe=True,
    )
    suspension = _publish_empty_suspension_batch(
        layout,
        scope=scope,
        observed_at=market_observed_at,
        created_at=batch_created_at - timedelta(minutes=1),
    )
    quality_report = validate_daily_market_completeness(
        expected_universe=snapshot,
        bars=bars,
        suspensions=(),
        primary_provider="tushare",
    )
    batch = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=quality_report,
        context=MarketBatchWriteContext(
            normalizer_version=NORMALIZER,
            created_at=batch_created_at,
            source_runs=(
                _publish_bronze_source(
                    layout,
                    run_id=run_id,
                    start_date=trade_date,
                    end_date=trade_date,
                    symbols=(),
                    records=bars,
                    observed_at=market_observed_at,
                ),
            ),
            primary_run_id=run_id,
            parent_dataset_version=None,
            scope=scope,
            daily_completeness=DailyCompletenessEvidence(
                format_version="daily-completeness-evidence.v1",
                policy_version="daily-market-completeness.v1",
                suspension_batch=suspension.reference,
            ),
            expected_rows=snapshot.universe_count,
            code_commit=CODE_COMMIT,
            config_hash=CONFIG_HASH,
        ),
    )
    return batch, table, batch_created_at


def _materialize(
    layout: LakeLayout,
    *,
    batch: PublishedMarketBatch,
    table: pa.Table,
    operation: DatasetOperation,
    partition_counts: dict[PartitionKey, int],
    total_rows: int,
    partition_created_at: datetime,
    commit_created_at: datetime,
) -> MaterializedMarketBatchCommit:
    return materialize_market_batch_commit(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        batch=batch,
        accepted_table=table,
        operation=operation,
        partition_quality_reports={
            key: _quality(row_count) for key, row_count in partition_counts.items()
        },
        commit_quality_report=_quality(total_rows),
        partition_created_at=partition_created_at,
        commit_created_at=commit_created_at,
    )


def _initial(layout: LakeLayout) -> MaterializedMarketBatchCommit:
    batch, table = _publish_batch(
        layout,
        run_id="run-initial",
        records=(_bar("600000.SH", date(2026, 9, 2), run_id="run-initial"),),
        parent_version=None,
        created_at=T0,
    )
    return _materialize(
        layout,
        batch=batch,
        table=table,
        operation=DatasetOperation.APPEND,
        partition_counts={PartitionKey(year=2026, month=9): 1},
        total_rows=1,
        partition_created_at=T0 + timedelta(hours=1),
        commit_created_at=T0 + timedelta(hours=2),
    )


def test_initial_nonempty_materialization_replays_every_trusted_layer(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    batch, table = _publish_batch(
        layout,
        run_id="run-initial",
        records=(_bar("600000.SH", date(2026, 9, 2), run_id="run-initial"),),
        parent_version=None,
        created_at=T0,
    )

    result = materialize_market_batch_commit(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        batch=batch,
        accepted_table=table,
        operation=DatasetOperation.APPEND,
        partition_quality_reports={
            PartitionKey(year=2026, month=9): _quality(2),
        },
        commit_quality_report=_quality(1),
        partition_created_at=T0 + timedelta(hours=1),
        commit_created_at=T0 + timedelta(hours=2),
    )

    assert result.batch.manifest == batch.manifest
    assert len(result.changed_partitions) == 1
    partition = result.changed_partitions[0]
    assert partition.manifest.quality.observed_rows == 2
    assert partition.manifest.quality.accepted_rows == 1
    assert partition.manifest.quality.rejected_rows == 1
    assert result.commit.manifest.partitions == (partition.reference,)
    replay = verify_market_dataset_replay(
        layout.root,
        result.commit.ref,
        spec=DAILY_BAR_SPEC,
    )
    assert replay.history.generations[0].commit.manifest == result.commit.manifest
    assert replay.partitions[0].table.equals(table, check_metadata=True)


def test_daily_bar_empty_normalization_fails_before_materialization(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    with pytest.raises(MarketBatchIntegrityError, match="must contain at least one row"):
        _publish_batch(
            layout,
            run_id="run-empty",
            records=(),
            parent_version=None,
            created_at=T0,
        )
    assert not any(path.is_file() for path in layout.silver.rglob("*"))


def test_full_universe_artifact_is_replayed_and_supplied_snapshot_is_exact(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    batch, table, batch_created_at = _publish_full_universe_batch(layout)
    assert batch.expected_universe is not None
    forged = replace(batch, expected_universe=None)

    with pytest.raises(MarketMaterializationIntegrityError, match="expected universe differs"):
        _materialize(
            layout,
            batch=forged,
            table=table,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=9): 2},
            total_rows=2,
            partition_created_at=batch_created_at + timedelta(hours=1),
            commit_created_at=batch_created_at + timedelta(hours=2),
        )

    result = _materialize(
        layout,
        batch=batch,
        table=table,
        operation=DatasetOperation.APPEND,
        partition_counts={PartitionKey(year=2026, month=9): 2},
        total_rows=2,
        partition_created_at=batch_created_at + timedelta(hours=1),
        commit_created_at=batch_created_at + timedelta(hours=2),
    )
    replay = verify_market_dataset_replay(
        layout.root,
        result.commit.ref,
        spec=DAILY_BAR_SPEC,
    )
    assert len(replay.expected_universe_snapshots) == 1
    assert replay.expected_universe_snapshots[0].snapshot == batch.expected_universe


@pytest.mark.parametrize("attack", ("missing", "forged"))
def test_materialization_rejects_missing_or_forged_daily_completeness_before_partition(
    tmp_path: Path,
    attack: str,
) -> None:
    layout = _layout(tmp_path)
    batch, table, batch_created_at = _publish_full_universe_batch(layout)
    evidence = batch.manifest.daily_completeness
    assert evidence is not None
    if attack == "missing":
        attacked_manifest = batch.manifest.model_copy(update={"daily_completeness": None})
    else:
        attacked_manifest = batch.manifest.model_copy(
            update={
                "daily_completeness": evidence.model_copy(
                    update={
                        "suspension_batch": ManifestRef(
                            path=(
                                "_metadata/dataset=suspension/batches/run_id=forged/manifest.json"
                            ),
                            sha256="f" * 64,
                        )
                    }
                )
            }
        )
    attacked_reference = ManifestRef(
        path=batch.reference.path,
        sha256=attacked_manifest.batch_version,
    )
    batch.manifest_path.write_bytes(canonical_json_bytes(attacked_manifest))
    attacked_batch = replace(
        batch,
        manifest=attacked_manifest,
        reference=attacked_reference,
    )

    with pytest.raises(
        MarketMaterializationIntegrityError,
        match=r"completeness|referenced manifest|contract validation|missing",
    ):
        _materialize(
            layout,
            batch=attacked_batch,
            table=table,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=9): 2},
            total_rows=2,
            partition_created_at=batch_created_at + timedelta(hours=1),
            commit_created_at=batch_created_at + timedelta(hours=2),
        )

    assert not (layout.silver / "dataset=daily_bar").exists()


def test_materialization_replays_bronze_before_any_partition_write(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    batch, table = _publish_batch(
        layout,
        run_id="run-bronze-guard",
        records=(
            _bar(
                "600000.SH",
                date(2026, 9, 2),
                run_id="run-bronze-guard",
            ),
        ),
        parent_version=None,
        created_at=T0,
    )
    forged = replace(batch, bronze_results=())

    with pytest.raises(MarketMaterializationIntegrityError, match="Bronze results differ"):
        _materialize(
            layout,
            batch=forged,
            table=table,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=9): 1},
            total_rows=1,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )
    assert not (layout.silver / "dataset=daily_bar").exists()

    bronze_payload = batch.bronze_results[0].payload_path
    bronze_payload.write_bytes(bronze_payload.read_bytes() + b"tamper")
    with pytest.raises(MarketMaterializationIntegrityError, match="Bronze source artifact"):
        _materialize(
            layout,
            batch=batch,
            table=table,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=9): 1},
            total_rows=1,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )
    assert not (layout.silver / "dataset=daily_bar").exists()


def test_red_batch_remains_durable_but_cannot_materialize(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    run_id = "run-red"
    batch, table = _publish_batch(
        layout,
        run_id=run_id,
        records=(_bar("600000.SH", date(2026, 9, 2), run_id=run_id),),
        parent_version=None,
        created_at=T0,
        batch_quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=1,
            issues=(
                QualityIssue(
                    code="fixture.red",
                    severity=QualitySeverity.ERROR,
                    message="deterministic RED evidence",
                ),
            ),
        ),
    )

    with pytest.raises(MarketMaterializationIntegrityError, match="RED-quality"):
        _materialize(
            layout,
            batch=batch,
            table=table,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=9): 1},
            total_rows=1,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )

    assert batch.manifest_path.is_file()
    assert not (layout.silver / "dataset=daily_bar").exists()


def test_child_append_uses_batch_pinned_parent_and_retains_full_map(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    parent = _initial(layout)
    batch, table = _publish_batch(
        layout,
        run_id="run-october",
        records=(_bar("000001.SZ", date(2026, 10, 2), run_id="run-october"),),
        parent_version=parent.commit.ref.sha256,
        created_at=T0 + timedelta(hours=3),
    )

    child = _materialize(
        layout,
        batch=batch,
        table=table,
        operation=DatasetOperation.APPEND,
        partition_counts={PartitionKey(year=2026, month=10): 1},
        total_rows=2,
        partition_created_at=T0 + timedelta(hours=4),
        commit_created_at=T0 + timedelta(hours=5),
    )

    assert child.commit.manifest.parent_commit == parent.commit.ref
    assert tuple(item.partition for item in child.commit.manifest.partitions) == (
        PartitionKey(year=2026, month=9),
        PartitionKey(year=2026, month=10),
    )
    assert child.commit.manifest.total_row_count == 2


def test_upsert_replaces_matching_key_adds_new_key_and_preserves_parent_keys(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    parent = _initial(layout)
    batch, table = _publish_batch(
        layout,
        run_id="run-upsert",
        records=(
            _bar(
                "600000.SH",
                date(2026, 9, 2),
                run_id="run-upsert",
                close="10.80",
            ),
            _bar("600001.SH", date(2026, 9, 3), run_id="run-upsert"),
        ),
        parent_version=parent.commit.ref.sha256,
        created_at=T0 + timedelta(hours=3),
    )

    child = _materialize(
        layout,
        batch=batch,
        table=table,
        operation=DatasetOperation.UPSERT,
        partition_counts={PartitionKey(year=2026, month=9): 2},
        total_rows=2,
        partition_created_at=T0 + timedelta(hours=4),
        commit_created_at=T0 + timedelta(hours=5),
    )

    changed = child.changed_partitions[0]
    replay = verify_market_dataset_replay(
        layout.root,
        child.commit.ref,
        spec=DAILY_BAR_SPEC,
    )
    head_partition = child.commit.manifest.partitions[0]
    rows = next(
        item.table.to_pylist() for item in replay.partitions if item.reference == head_partition
    )
    assert {(row["symbol"], row["close"]) for row in rows} == {
        ("600000.SH", Decimal("10.800000")),
        ("600001.SH", Decimal("10.500000")),
    }
    assert changed.manifest.parent_partition_version == (
        parent.changed_partitions[0].reference.partition_version
    )
    assert changed.manifest.applied_batches == (
        parent.batch.reference,
        batch.reference,
    )


def test_upsert_retains_parent_primary_keys_absent_from_incoming_batch(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    initial_batch, initial_table = _publish_batch(
        layout,
        run_id="run-two-parent-rows",
        records=(
            _bar("600000.SH", date(2026, 9, 2), run_id="run-two-parent-rows"),
            _bar("600001.SH", date(2026, 9, 3), run_id="run-two-parent-rows"),
        ),
        parent_version=None,
        created_at=T0,
    )
    parent = _materialize(
        layout,
        batch=initial_batch,
        table=initial_table,
        operation=DatasetOperation.APPEND,
        partition_counts={PartitionKey(year=2026, month=9): 2},
        total_rows=2,
        partition_created_at=T0 + timedelta(hours=1),
        commit_created_at=T0 + timedelta(hours=2),
    )
    batch, table = _publish_batch(
        layout,
        run_id="run-one-replacement",
        records=(
            _bar(
                "600000.SH",
                date(2026, 9, 2),
                run_id="run-one-replacement",
                close="10.90",
            ),
        ),
        parent_version=parent.commit.ref.sha256,
        created_at=T0 + timedelta(hours=3),
    )

    child = _materialize(
        layout,
        batch=batch,
        table=table,
        operation=DatasetOperation.UPSERT,
        partition_counts={PartitionKey(year=2026, month=9): 2},
        total_rows=2,
        partition_created_at=T0 + timedelta(hours=4),
        commit_created_at=T0 + timedelta(hours=5),
    )

    replay = verify_market_dataset_replay(
        layout.root,
        child.commit.ref,
        spec=DAILY_BAR_SPEC,
    )
    head_partition = child.commit.manifest.partitions[0]
    rows = next(
        item.table.to_pylist() for item in replay.partitions if item.reference == head_partition
    )
    assert {row["symbol"] for row in rows} == {"600000.SH", "600001.SH"}
    retained = next(row for row in rows if row["symbol"] == "600001.SH")
    assert retained["pit"]["ingestion_run_id"] == "run-two-parent-rows"


def test_upsert_allows_child_code_and_config_to_differ_from_parent(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent = _initial(layout)
    batch, table = _publish_batch(
        layout,
        run_id="run-new-build",
        records=(
            _bar(
                "600000.SH",
                date(2026, 9, 2),
                run_id="run-new-build",
                close="10.70",
            ),
        ),
        parent_version=parent.commit.ref.sha256,
        created_at=T0 + timedelta(hours=3),
        code_commit="commit-new",
        config_hash="config-new",
    )

    child = _materialize(
        layout,
        batch=batch,
        table=table,
        operation=DatasetOperation.UPSERT,
        partition_counts={PartitionKey(year=2026, month=9): 1},
        total_rows=1,
        partition_created_at=T0 + timedelta(hours=4),
        commit_created_at=T0 + timedelta(hours=5),
    )

    assert child.commit.manifest.code_commit == "commit-new"
    assert child.commit.manifest.config_hash == "config-new"
    assert parent.commit.manifest.code_commit == CODE_COMMIT


def test_empty_daily_bar_child_cannot_bypass_strict_normalization(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    initial_batch, initial_table = _publish_batch(
        layout,
        run_id="run-shared",
        records=(_bar("600000.SH", date(2026, 9, 2), run_id="run-shared"),),
        parent_version=None,
        created_at=T0,
    )
    parent = _materialize(
        layout,
        batch=initial_batch,
        table=initial_table,
        operation=DatasetOperation.APPEND,
        partition_counts={PartitionKey(year=2026, month=9): 1},
        total_rows=1,
        partition_created_at=T0 + timedelta(hours=1),
        commit_created_at=T0 + timedelta(hours=2),
    )
    with pytest.raises(MarketBatchIntegrityError, match="must contain at least one row"):
        _publish_batch(
            layout,
            run_id="run-noop",
            records=(),
            parent_version=parent.commit.ref.sha256,
            created_at=T0 + timedelta(hours=3),
            start_date=date(2026, 9, 2),
            end_date=date(2026, 9, 2),
            symbols=("600000.SH",),
        )
    assert parent.commit.manifest.total_row_count == 1


def test_one_batch_is_partitioned_across_months_in_canonical_order(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    batch, table = _publish_batch(
        layout,
        run_id="run-cross-month",
        records=(
            _bar("600000.SH", date(2026, 9, 30), run_id="run-cross-month"),
            _bar("000001.SZ", date(2026, 10, 1), run_id="run-cross-month"),
        ),
        parent_version=None,
        created_at=T0,
    )

    result = _materialize(
        layout,
        batch=batch,
        table=table,
        operation=DatasetOperation.APPEND,
        partition_counts={
            PartitionKey(year=2026, month=9): 1,
            PartitionKey(year=2026, month=10): 1,
        },
        total_rows=2,
        partition_created_at=T0 + timedelta(hours=1),
        commit_created_at=T0 + timedelta(hours=2),
    )

    assert tuple(item.reference.partition for item in result.changed_partitions) == (
        PartitionKey(year=2026, month=9),
        PartitionKey(year=2026, month=10),
    )


@pytest.mark.parametrize("failure", ["missing-key", "extra-key", "partition-count", "commit-count"])
def test_quality_keys_and_counts_are_validated_before_partition_publication(
    tmp_path: Path,
    failure: str,
) -> None:
    layout = _layout(tmp_path)
    batch, table = _publish_batch(
        layout,
        run_id=f"run-quality-{failure}",
        records=(
            _bar(
                "600000.SH",
                date(2026, 9, 2),
                run_id=f"run-quality-{failure}",
            ),
        ),
        parent_version=None,
        created_at=T0,
    )
    reports: dict[PartitionKey, QualityReport] = {
        PartitionKey(year=2026, month=9): _quality(1),
    }
    commit_report = _quality(1)
    if failure == "missing-key":
        reports = {}
    elif failure == "extra-key":
        reports[PartitionKey(year=2026, month=10)] = _quality(1)
    elif failure == "partition-count":
        reports[PartitionKey(year=2026, month=9)] = _quality(0)
    else:
        commit_report = _quality(2)

    with pytest.raises(MarketMaterializationError, match=r"quality|row_count|changed"):
        materialize_market_batch_commit(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            batch=batch,
            accepted_table=table,
            operation=DatasetOperation.APPEND,
            partition_quality_reports=reports,
            commit_quality_report=commit_report,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )

    assert not (layout.silver / "dataset=daily_bar").exists()


def test_forged_batch_wrapper_and_wrong_table_lineage_or_scope_fail_closed(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    batch, table = _publish_batch(
        layout,
        run_id="run-trusted",
        records=(_bar("600000.SH", date(2026, 9, 2), run_id="run-trusted"),),
        parent_version=None,
        created_at=T0,
    )
    forged_manifest = batch.manifest.model_copy(update={"code_commit": "forged"})
    forged_batch = replace(batch, manifest=forged_manifest)

    with pytest.raises(MarketMaterializationIntegrityError, match="differs"):
        _materialize(
            layout,
            batch=forged_batch,
            table=table,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=9): 1},
            total_rows=1,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )

    wrong_lineage = market_records_to_arrow_table(
        (_bar("600000.SH", date(2026, 9, 2), run_id="other-run"),),
        spec=DAILY_BAR_SPEC,
    )
    with pytest.raises(MarketMaterializationIntegrityError, match=r"lineage|table hash"):
        _materialize(
            layout,
            batch=batch,
            table=wrong_lineage,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=9): 1},
            total_rows=1,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )

    wrong_scope = market_records_to_arrow_table(
        (_bar("600000.SH", date(2026, 10, 2), run_id="run-trusted"),),
        spec=DAILY_BAR_SPEC,
    )
    with pytest.raises(
        MarketMaterializationIntegrityError,
        match=r"scope|content hash|lineage",
    ):
        _materialize(
            layout,
            batch=batch,
            table=wrong_scope,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=10): 1},
            total_rows=1,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )


def test_same_count_scope_and_lineage_cannot_substitute_different_rows(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    batch, _ = _publish_batch(
        layout,
        run_id="run-content-bound",
        records=(
            _bar(
                "600000.SH",
                date(2026, 9, 2),
                run_id="run-content-bound",
                close="10.50",
            ),
        ),
        parent_version=None,
        created_at=T0,
    )
    substituted = market_records_to_arrow_table(
        (
            _bar(
                "600000.SH",
                date(2026, 9, 2),
                run_id="run-content-bound",
                close="10.60",
            ),
        ),
        spec=DAILY_BAR_SPEC,
    )

    with pytest.raises(MarketMaterializationIntegrityError, match=r"content hash|table hash"):
        _materialize(
            layout,
            batch=batch,
            table=substituted,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=9): 1},
            total_rows=1,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )

    assert not (layout.silver / "dataset=daily_bar").exists()


def test_materialization_rederives_batch_and_rejects_dropped_or_clock_shifted_rows(
    tmp_path: Path,
) -> None:
    run_id = "run-normalization-replay"
    for name, transform in (
        ("dropped", "drop"),
        ("clock", "clock"),
    ):
        layout = _layout(tmp_path / name)
        records = (
            _bar("600000.SH", date(2026, 9, 2), run_id=run_id),
            _bar("600001.SH", date(2026, 9, 3), run_id=run_id),
        )
        batch, table = _publish_batch(
            layout,
            run_id=run_id,
            records=records,
            parent_version=None,
            created_at=T0,
        )
        if transform == "drop":
            supplied = table.slice(0, 1)
        else:
            supplied = market_records_to_arrow_table(
                (
                    _bar(
                        "600000.SH",
                        date(2026, 9, 2),
                        run_id=run_id,
                        ingested_at=BRONZE_OBSERVED_AT + timedelta(seconds=1),
                    ),
                    records[1],
                ),
                spec=DAILY_BAR_SPEC,
            )

        with pytest.raises(
            MarketMaterializationIntegrityError,
            match=r"normaliz|accepted|row count|hash|exact",
        ):
            _materialize(
                layout,
                batch=batch,
                table=supplied,
                operation=DatasetOperation.APPEND,
                partition_counts={PartitionKey(year=2026, month=9): 2},
                total_rows=2,
                partition_created_at=T0 + timedelta(hours=1),
                commit_created_at=T0 + timedelta(hours=2),
            )

        assert not (layout.silver / "dataset=daily_bar").exists()


def test_materialization_rejects_legacy_manifest_version_before_partition_write(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    run_id = "run-legacy-version"
    batch, table = _publish_batch(
        layout,
        run_id=run_id,
        records=(_bar("600000.SH", date(2026, 9, 2), run_id=run_id),),
        parent_version=None,
        created_at=T0,
    )
    legacy_manifest = batch.manifest.model_copy(
        update={"normalizer_version": "daily_bar.normalizer.v1"}
    )
    legacy_reference = ManifestRef(
        path=batch.reference.path,
        sha256=legacy_manifest.batch_version,
    )
    batch.manifest_path.write_bytes(canonical_json_bytes(legacy_manifest))
    legacy_batch = replace(
        batch,
        manifest=legacy_manifest,
        reference=legacy_reference,
    )

    with pytest.raises(
        MarketMaterializationIntegrityError,
        match=r"normalizer|version|registered",
    ):
        _materialize(
            layout,
            batch=legacy_batch,
            table=table,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=9): 1},
            total_rows=1,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )

    assert not (layout.silver / "dataset=daily_bar").exists()


def test_parent_tamper_is_detected_before_child_partition_is_written(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    parent = _initial(layout)
    parent.changed_partitions[0].parquet_paths[0].write_bytes(
        parent.changed_partitions[0].parquet_paths[0].read_bytes() + b"tamper"
    )
    batch, table = _publish_batch(
        layout,
        run_id="run-after-tamper",
        records=(_bar("000001.SZ", date(2026, 10, 2), run_id="run-after-tamper"),),
        parent_version=parent.commit.ref.sha256,
        created_at=T0 + timedelta(hours=3),
    )

    with pytest.raises(MarketMaterializationIntegrityError, match=r"size|checksum"):
        _materialize(
            layout,
            batch=batch,
            table=table,
            operation=DatasetOperation.APPEND,
            partition_counts={PartitionKey(year=2026, month=10): 1},
            total_rows=2,
            partition_created_at=T0 + timedelta(hours=4),
            commit_created_at=T0 + timedelta(hours=5),
        )

    assert not (layout.silver / "dataset=daily_bar/year=2026/month=10").exists()


@pytest.mark.parametrize(
    "operation",
    (DatasetOperation.CORRECTION, DatasetOperation.COMPACTION),
)
def test_correction_and_compaction_fail_closed_before_writes(
    tmp_path: Path,
    operation: DatasetOperation,
) -> None:
    layout = _layout(tmp_path)
    batch, table = _publish_batch(
        layout,
        run_id=f"run-{operation.value.lower()}",
        records=(
            _bar(
                "600000.SH",
                date(2026, 9, 2),
                run_id=f"run-{operation.value.lower()}",
            ),
        ),
        parent_version=None,
        created_at=T0,
    )

    with pytest.raises(MarketMaterializationError, match="only APPEND and UPSERT"):
        _materialize(
            layout,
            batch=batch,
            table=table,
            operation=operation,
            partition_counts={PartitionKey(year=2026, month=9): 1},
            total_rows=1,
            partition_created_at=T0 + timedelta(hours=1),
            commit_created_at=T0 + timedelta(hours=2),
        )
    assert not (layout.silver / "dataset=daily_bar").exists()
