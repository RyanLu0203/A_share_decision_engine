from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path, PurePosixPath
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
from ashare_decision_engine.data.expected_universe import UniverseCoverageStatus
from ashare_decision_engine.data.market_data import DailyBarRecord
from ashare_decision_engine.data.market_quality import validate_daily_market_completeness
from ashare_decision_engine.data.normalizers.tushare_market import (
    TUSHARE_DAILY_COLUMNS,
    TUSHARE_SUSPENSION_COLUMNS,
    TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
    QualityStatus,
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
from ashare_decision_engine.storage import market_replay as replay_storage
from ashare_decision_engine.storage.bronze import (
    PublishedBronzeResult,
    publish_bronze_result,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    canonical_market_table_content_hash,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_replay import (
    MarketDatasetReplayIntegrityError,
    verify_market_dataset_replay,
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
    SourceRunLineage,
    dataset_content_hash,
)
from ashare_decision_engine.storage.partitioned_market import (
    MarketPartitionWriteContext,
    PublishedMarketPartition,
    publish_market_partition,
)
from ashare_decision_engine.storage.quality_artifact import (
    PublishedQualityReport,
    quality_report_summary,
    write_quality_report,
)
from ashare_decision_engine.storage.reference import (
    publish_security_master_history,
    publish_trading_calendar,
)
from ashare_decision_engine.storage.silver import SilverWriteContext
from ashare_decision_engine.storage.universe import load_expected_universe_snapshot
from ashare_decision_engine.storage.universe_artifact import (
    PublishedExpectedUniverseArtifact,
    load_expected_universe_artifact,
    write_expected_universe_artifact,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
TRADE_DATE = date(2026, 9, 1)
DECISION_TIME = datetime(2026, 9, 1, 15, 10, tzinfo=SHANGHAI)
BASE_BATCH_CREATED_AT = datetime(2026, 9, 1, 8, tzinfo=UTC)
PARTITION = PartitionKey(year=2026, month=9)
NORMALIZER_VERSION = "tushare.daily.unadjusted.primary-all-in-scope.v1"


@dataclass(frozen=True, slots=True)
class ReplayFixture:
    layout: LakeLayout
    head: ManifestRef
    bronze_results: tuple[PublishedBronzeResult, ...]
    quality_reports: tuple[PublishedQualityReport, ...]
    universe: PublishedExpectedUniverseArtifact | None
    partitions: tuple[PublishedMarketPartition, ...]


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data" / "state" / "state.sqlite3",
    )


def _pit(
    event_date: date,
    event_time: time,
    *,
    provider: str,
    run_id: str,
    symbol: str | None = None,
) -> PITMetadata:
    event = datetime.combine(event_date, event_time, tzinfo=SHANGHAI)
    observed = event.astimezone(UTC) + timedelta(minutes=2)
    return PITMetadata(
        event_time=event,
        available_at=observed - timedelta(minutes=1),
        observed_at=observed,
        ingested_at=observed + timedelta(minutes=1),
        provider=provider,
        source_record_id=None if symbol is None else f"{symbol}/{event_date.isoformat()}",
        ingestion_run_id=run_id,
    )


def _security(symbol: str, exchange: Exchange) -> SecurityMasterRecord:
    return SecurityMasterRecord(
        symbol=symbol,
        provider_symbols=(ProviderSymbol(provider="fixture", symbol=symbol),),
        exchange=exchange,
        board=Board.BSE if exchange is Exchange.BSE else Board.MAIN,
        list_date=date(2020, 1, 1),
        effective_name=f"测试{symbol}",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=RiskWarningStatus.NORMAL,
        lot_size=100,
        effective_from=date(2020, 1, 1),
        pit=_pit(
            date(2020, 1, 1),
            time(),
            provider="security",
            run_id="run-security",
        ),
    )


def _reference_context(provider: str) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=(f"run-{provider}",),
        providers=(provider,),
        request_fingerprints=(f"request-{provider}",),
        source_schema_fingerprints=(f"schema-{provider}",),
        code_commit="commit-fixture",
        config_hash="config-fixture",
        created_at=datetime(2026, 9, 2, tzinfo=UTC),
    )


def _publish_universe(
    layout: LakeLayout,
    *,
    decision_time: datetime,
) -> PublishedExpectedUniverseArtifact:
    security = publish_security_master_history(
        layout=layout,
        records=(
            _security("430001.BJ", Exchange.BSE),
            _security("600000.SH", Exchange.SSE),
        ),
        context=_reference_context("security"),
    )
    calendar_records = derive_open_session_links(
        tuple(
            TradingSessionRecord(
                exchange=exchange,
                session_date=TRADE_DATE,
                is_open=True,
                open_time=time(9, 30),
                close_time=time(15),
                rule_version="cn-cash-v1",
                pit=_pit(
                    TRADE_DATE,
                    time(),
                    provider="calendar",
                    run_id="run-calendar",
                ),
            )
            for exchange in (Exchange.SSE, Exchange.SZSE)
        )
    )
    calendar = publish_trading_calendar(
        layout=layout,
        records=calendar_records,
        quality_report=validate_calendar_coverage(
            calendar_records,
            start_date=TRADE_DATE,
            end_date=TRADE_DATE,
            exchanges=(Exchange.SSE, Exchange.SZSE),
        ),
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        exchanges=(Exchange.SSE, Exchange.SZSE),
        context=_reference_context("calendar"),
    )
    security_ref = ManifestRef(
        path=security.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=security.manifest_sha256,
    )
    calendar_ref = ManifestRef(
        path=calendar.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=calendar.manifest_sha256,
    )
    snapshot = load_expected_universe_snapshot(
        security_master_manifest_path=security.manifest_path,
        security_master_manifest_sha256=security.manifest_sha256,
        calendar_manifest_path=calendar.manifest_path,
        calendar_manifest_sha256=calendar.manifest_sha256,
        decision_time=decision_time,
        trade_date=TRADE_DATE,
        exchanges=(Exchange.BSE, Exchange.SSE, Exchange.SZSE),
    )
    return write_expected_universe_artifact(
        layout.silver,
        snapshot,
        security_master_manifest=security_ref,
        calendar_manifest=calendar_ref,
    )


def _quality(
    layout: LakeLayout,
    *,
    owner: str,
    row_count: int = 1,
    dataset: DatasetName = DatasetName.DAILY_BAR,
) -> tuple[QualityEvidence, PublishedQualityReport]:
    report = QualityReport(
        dataset=dataset,
        row_count=row_count,
        issues=(
            QualityIssue(
                code=f"fixture.{owner}",
                severity=QualitySeverity.WARNING,
                message=f"deterministic {owner} evidence",
            ),
        ),
    )
    published = write_quality_report(layout.silver, report)
    return (
        QualityEvidence(
            summary=quality_report_summary(published.report),
            report=published.ref,
            expected_rows=row_count,
            observed_rows=row_count,
            accepted_rows=row_count,
            rejected_rows=0,
        ),
        published,
    )


def _daily_completeness_quality(
    layout: LakeLayout,
    *,
    universe_ref: ManifestRef,
    bars: tuple[DailyBarRecord, ...],
) -> tuple[QualityEvidence, PublishedQualityReport]:
    snapshot = load_expected_universe_artifact(layout.silver, universe_ref)
    report = validate_daily_market_completeness(
        expected_universe=snapshot,
        bars=bars,
        suspensions=(),
        primary_provider="tushare",
    )
    published = write_quality_report(layout.silver, report)
    return (
        QualityEvidence(
            summary=quality_report_summary(published.report),
            report=published.ref,
            expected_rows=snapshot.universe_count,
            observed_rows=len(bars),
            accepted_rows=len(bars),
            rejected_rows=0,
        ),
        published,
    )


def _bar(
    symbol: str = "600000.SH",
    *,
    trade_date: date = TRADE_DATE,
    provider: str = "tushare",
    run_id: str,
    observed_at: datetime,
    ingested_at: datetime | None = None,
) -> DailyBarRecord:
    exchange = Exchange.SSE if symbol.endswith(".SH") else Exchange.SZSE
    event = datetime.combine(trade_date, time(15), tzinfo=SHANGHAI)
    return DailyBarRecord(
        symbol=symbol,
        exchange=exchange,
        trade_date=trade_date,
        open=Decimal("10.00"),
        high=Decimal("11.00"),
        low=Decimal("9.90"),
        close=Decimal("10.50"),
        pre_close=Decimal("9.95"),
        volume_shares=100_000,
        amount_cny=Decimal("1050000.00"),
        pit=PITMetadata(
            event_time=event,
            available_at=observed_at,
            observed_at=observed_at,
            ingested_at=ingested_at or observed_at,
            provider=provider,
            source_record_id=f"{symbol}/{trade_date.isoformat()}",
            ingestion_run_id=run_id,
        ),
    )


def _publish_bronze(
    layout: LakeLayout,
    *,
    run_id: str,
    observed_at: datetime,
    scope_start: date,
    scope_end: date,
    full_expected_universe: bool,
    symbols: tuple[str, ...],
    source_close: str = "10.50",
) -> PublishedBronzeResult:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=scope_start,
        end_date=scope_end,
        symbols=() if full_expected_universe else symbols,
    )
    result = ProviderResult(
        provider="tushare",
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=tuple(sorted(TUSHARE_DAILY_COLUMNS)),
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=tuple(
            {
                "ts_code": symbol,
                "trade_date": scope_start.strftime("%Y%m%d"),
                "open": "10.00",
                "high": "11.00",
                "low": "9.90",
                "close": source_close,
                "pre_close": "9.95",
                "vol": "1000",
                "amount": "1050",
            }
            for symbol in symbols
        ),
        request_id=run_id,
        source_schema_version="tushare.daily.unadjusted.source.v1",
    )
    return publish_bronze_result(layout=layout, result=result)


def _write_suspension_batch(
    layout: LakeLayout,
    *,
    bar_run_id: str,
    bar_created_at: datetime,
    universe_ref: ManifestRef,
    scope_start: date,
    scope_end: date,
) -> ManifestRef:
    run_id = f"{bar_run_id}-suspension"
    observed_at = datetime.combine(TRADE_DATE, time(15), tzinfo=SHANGHAI).astimezone(
        UTC
    ) + timedelta(minutes=2)
    request = DataRequest(
        dataset=DatasetName.SUSPENSION,
        request_id=run_id,
        start_date=scope_start,
        end_date=scope_end,
        symbols=(),
    )
    bronze = publish_bronze_result(
        layout=layout,
        result=ProviderResult(
            provider="tushare",
            dataset=DatasetName.SUSPENSION,
            request=request,
            request_fingerprint=request_fingerprint(request),
            observed_at=observed_at,
            source_columns=tuple(sorted(TUSHARE_SUSPENSION_COLUMNS)),
            source_header_evidence=SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION,
            rows=(),
            request_id=run_id,
            source_schema_version="tushare.suspend_d.source.v1",
        ),
    )
    quality, _ = _quality(
        layout,
        owner=f"{run_id}.batch",
        row_count=0,
        dataset=DatasetName.SUSPENSION,
    )
    manifest = BatchManifest(
        format_version="partitioned-batch-manifest.v2",
        dataset=DatasetName.SUSPENSION,
        table=SUSPENSION_SPEC.table,
        schema_version=SUSPENSION_SPEC.schema_version,
        normalizer_version=TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
        canonical_schema_fingerprint=SUSPENSION_SPEC.schema_fingerprint,
        created_at=bar_created_at - timedelta(minutes=1),
        source_runs=(bronze.source_lineage,),
        parent_dataset_version=None,
        scope=BatchScope(
            start_date=scope_start,
            end_date=scope_end,
            affected_partitions=(PARTITION,),
            expected_universe_snapshot=universe_ref,
            symbols=(),
            full_expected_universe=True,
        ),
        quality=quality,
        daily_completeness=None,
        accepted_content_hash=canonical_market_table_content_hash(
            pa.Table.from_pylist([], schema=SUSPENSION_SPEC.arrow_schema),
            spec=SUSPENSION_SPEC,
        ),
        code_commit="commit-fixture",
        config_hash="config-fixture",
    )
    reference = ManifestRef(
        path=f"_metadata/dataset=suspension/batches/run_id={run_id}/manifest.json",
        sha256=manifest.batch_version,
    )
    target = layout.silver.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    assert write_partitioned_manifest(target, manifest) == reference.sha256
    return reference


def _write_batch(
    layout: LakeLayout,
    *,
    run_id: str,
    created_at: datetime,
    quality: QualityEvidence,
    universe_ref: ManifestRef | None,
    scope_start: date,
    scope_end: date,
    parent_dataset_version: str | None,
    accepted_records: tuple[DailyBarRecord, ...],
    source_close: str = "10.50",
    normalizer_version: str = NORMALIZER_VERSION,
    daily_completeness: DailyCompletenessEvidence | None = None,
    bronze_observed_at: datetime | None = None,
) -> tuple[BatchManifest, ManifestRef, PublishedBronzeResult]:
    full_expected_universe = universe_ref is not None
    symbols = tuple(sorted({record.symbol for record in accepted_records}))
    bronze = _publish_bronze(
        layout,
        run_id=run_id,
        observed_at=(
            accepted_records[0].pit.observed_at
            if bronze_observed_at is None
            else bronze_observed_at
        ),
        scope_start=scope_start,
        scope_end=scope_end,
        full_expected_universe=full_expected_universe,
        symbols=symbols,
        source_close=source_close,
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
            start_date=scope_start,
            end_date=scope_end,
            affected_partitions=(PARTITION,),
            expected_universe_snapshot=universe_ref,
            symbols=() if full_expected_universe else symbols,
            full_expected_universe=full_expected_universe,
        ),
        quality=quality,
        daily_completeness=daily_completeness,
        accepted_content_hash=canonical_market_table_content_hash(
            market_records_to_arrow_table(accepted_records, spec=DAILY_BAR_SPEC),
            spec=DAILY_BAR_SPEC,
        ),
        code_commit="commit-fixture",
        config_hash="config-fixture",
    )
    reference = ManifestRef(
        path=f"_metadata/dataset=daily_bar/batches/run_id={run_id}/manifest.json",
        sha256=batch.batch_version,
    )
    target = layout.silver.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    assert write_partitioned_manifest(target, batch) == reference.sha256
    return batch, reference, bronze


def _write_commit(
    layout: LakeLayout,
    *,
    partition: PublishedMarketPartition,
    batch_ref: ManifestRef,
    quality: QualityEvidence,
    operation: DatasetOperation,
    created_at: datetime,
    parent: ManifestRef | None,
    normalizer_version: str = NORMALIZER_VERSION,
) -> ManifestRef:
    partition_refs = (partition.reference,)
    commit = DatasetCommitManifest(
        format_version="dataset-commit-manifest.v1",
        partition_map_kind="FULL",
        dataset=DAILY_BAR_SPEC.dataset,
        table=DAILY_BAR_SPEC.table,
        schema_version=DAILY_BAR_SPEC.schema_version,
        normalizer_version=normalizer_version,
        canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
        operation=operation,
        parent_commit=parent,
        created_at=created_at,
        trigger_batches=(batch_ref,),
        changed_partitions=(PARTITION,),
        removed_partitions=(),
        partitions=partition_refs,
        dataset_content_hash=dataset_content_hash(
            dataset=DAILY_BAR_SPEC.dataset,
            canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
            partitions=partition_refs,
        ),
        total_row_count=partition.manifest.row_count,
        min_date=partition.manifest.min_date,
        max_date=partition.manifest.max_date,
        quality=quality,
        code_commit="commit-fixture",
        config_hash="config-fixture",
    )
    reference = ManifestRef(
        path=(
            "_metadata/dataset=daily_bar/commits/"
            f"dataset_version={commit.dataset_version}/manifest.json"
        ),
        sha256=commit.dataset_version,
    )
    target = layout.silver.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    assert write_partitioned_manifest(target, commit) == reference.sha256
    return reference


def _build_fixture(
    tmp_path: Path,
    *,
    full_expected_universe: bool = True,
    scope_start: date = TRADE_DATE,
    scope_end: date = TRADE_DATE,
    decision_time: datetime = DECISION_TIME,
    batch_created_at: datetime = BASE_BATCH_CREATED_AT,
    child_operation: DatasetOperation | None = None,
    child_symbol: str = "600000.SH",
    child_scope_start: date | None = None,
    child_scope_end: date | None = None,
    shared_quality: bool = False,
    parent_row_provider: str = "tushare",
    parent_row_run_id: str = "run-market",
    parent_row_observed_at: datetime | None = None,
    parent_bronze_observed_at: datetime | None = None,
    parent_row_ingested_at: datetime | None = None,
    parent_source_close: str = "10.50",
    normalizer_version: str = NORMALIZER_VERSION,
) -> ReplayFixture:
    layout = _layout(tmp_path)
    layout.ensure()
    universe = (
        _publish_universe(layout, decision_time=decision_time) if full_expected_universe else None
    )
    parent_record = _bar(
        trade_date=TRADE_DATE,
        provider=parent_row_provider,
        run_id=parent_row_run_id,
        observed_at=parent_row_observed_at
        or datetime.combine(TRADE_DATE, time(15), tzinfo=SHANGHAI).astimezone(UTC)
        + timedelta(minutes=2),
        ingested_at=parent_row_ingested_at,
    )
    if universe is None:
        batch_quality, batch_report = _quality(
            layout,
            owner="batch",
            row_count=1,
        )
        parent_daily_completeness = None
    else:
        parent_suspension_ref = _write_suspension_batch(
            layout,
            bar_run_id="run-market",
            bar_created_at=batch_created_at,
            universe_ref=universe.ref,
            scope_start=scope_start,
            scope_end=scope_end,
        )
        batch_quality, batch_report = _daily_completeness_quality(
            layout,
            universe_ref=universe.ref,
            bars=(parent_record,),
        )
        parent_daily_completeness = DailyCompletenessEvidence(
            format_version="daily-completeness-evidence.v1",
            policy_version="daily-market-completeness.v1",
            suspension_batch=parent_suspension_ref,
        )
    if shared_quality:
        partition_quality = commit_quality = batch_quality
        partition_report = commit_report = batch_report
    else:
        partition_quality, partition_report = _quality(layout, owner="partition")
        commit_quality, commit_report = _quality(layout, owner="commit")
    _, batch_ref, parent_bronze = _write_batch(
        layout,
        run_id="run-market",
        created_at=batch_created_at,
        quality=batch_quality,
        universe_ref=None if universe is None else universe.ref,
        scope_start=scope_start,
        scope_end=scope_end,
        parent_dataset_version=None,
        accepted_records=(parent_record,),
        source_close=parent_source_close,
        normalizer_version=normalizer_version,
        daily_completeness=parent_daily_completeness,
        bronze_observed_at=parent_bronze_observed_at,
    )
    parent_partition = publish_market_partition(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        partition=PARTITION,
        table=market_records_to_arrow_table((parent_record,), spec=DAILY_BAR_SPEC),
        context=MarketPartitionWriteContext(
            normalizer_version=normalizer_version,
            parent_partition_version=None,
            created_at=max(batch_created_at, datetime(2026, 9, 1, 8, 30, tzinfo=UTC)),
            applied_batches=(batch_ref,),
            quality=partition_quality,
            code_commit="commit-fixture",
            config_hash="config-fixture",
        ),
    )
    parent_head = _write_commit(
        layout,
        partition=parent_partition,
        batch_ref=batch_ref,
        quality=commit_quality,
        operation=DatasetOperation.APPEND,
        created_at=max(batch_created_at, datetime(2026, 9, 1, 9, tzinfo=UTC)),
        parent=None,
        normalizer_version=normalizer_version,
    )
    if child_operation is None:
        return ReplayFixture(
            layout=layout,
            head=parent_head,
            bronze_results=(parent_bronze,),
            quality_reports=(batch_report, partition_report, commit_report),
            universe=universe,
            partitions=(parent_partition,),
        )

    child_batch_created_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    child_record = _bar(
        child_symbol,
        trade_date=TRADE_DATE,
        run_id="run-upsert",
        observed_at=datetime.combine(
            TRADE_DATE,
            time(15),
            tzinfo=SHANGHAI,
        ).astimezone(UTC)
        + timedelta(minutes=2),
    )
    child_scope_start_value = child_scope_start or scope_start
    child_scope_end_value = child_scope_end or scope_end
    if universe is None:
        child_batch_quality, child_batch_report = _quality(
            layout,
            owner="child_batch",
            row_count=1,
        )
        child_daily_completeness = None
    else:
        child_suspension_ref = _write_suspension_batch(
            layout,
            bar_run_id="run-upsert",
            bar_created_at=child_batch_created_at,
            universe_ref=universe.ref,
            scope_start=child_scope_start_value,
            scope_end=child_scope_end_value,
        )
        child_batch_quality, child_batch_report = _daily_completeness_quality(
            layout,
            universe_ref=universe.ref,
            bars=(child_record,),
        )
        child_daily_completeness = DailyCompletenessEvidence(
            format_version="daily-completeness-evidence.v1",
            policy_version="daily-market-completeness.v1",
            suspension_batch=child_suspension_ref,
        )

    if shared_quality:
        child_batch_quality = child_partition_quality = child_commit_quality = batch_quality
        child_batch_report = child_partition_report = child_commit_report = batch_report
    else:
        child_partition_quality, child_partition_report = _quality(layout, owner="child_partition")
        child_commit_quality, child_commit_report = _quality(layout, owner="child_commit")
    _, child_batch_ref, child_bronze = _write_batch(
        layout,
        run_id="run-upsert",
        created_at=child_batch_created_at,
        quality=child_batch_quality,
        universe_ref=None if universe is None else universe.ref,
        scope_start=child_scope_start_value,
        scope_end=child_scope_end_value,
        parent_dataset_version=parent_head.sha256,
        accepted_records=(child_record,),
        normalizer_version=normalizer_version,
        daily_completeness=child_daily_completeness,
    )
    applied_batches = tuple(sorted((batch_ref, child_batch_ref), key=lambda ref: ref.path))
    child_partition = publish_market_partition(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        partition=PARTITION,
        table=market_records_to_arrow_table((child_record,), spec=DAILY_BAR_SPEC),
        context=MarketPartitionWriteContext(
            normalizer_version=normalizer_version,
            parent_partition_version=parent_partition.reference.partition_version,
            created_at=datetime(2026, 9, 1, 10, 30, tzinfo=UTC),
            applied_batches=applied_batches,
            quality=child_partition_quality,
            code_commit="commit-fixture",
            config_hash="config-fixture",
        ),
    )
    child_head = _write_commit(
        layout,
        partition=child_partition,
        batch_ref=child_batch_ref,
        quality=child_commit_quality,
        operation=child_operation,
        created_at=datetime(2026, 9, 1, 11, tzinfo=UTC),
        parent=parent_head,
        normalizer_version=normalizer_version,
    )
    return ReplayFixture(
        layout=layout,
        head=child_head,
        bronze_results=(parent_bronze, child_bronze),
        quality_reports=(
            batch_report,
            partition_report,
            commit_report,
            child_batch_report,
            child_partition_report,
            child_commit_report,
        ),
        universe=universe,
        partitions=(parent_partition, child_partition),
    )


def test_complete_replay_verifies_degraded_universe_and_bronze_result(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)

    verified = verify_market_dataset_replay(
        fixture.layout.root,
        fixture.head,
        spec=DAILY_BAR_SPEC,
    )

    assert len(verified.history.generations) == 1
    assert len(verified.partitions) == 1
    assert len(verified.quality_reports) == 3
    assert len(verified.expected_universe_snapshots) == 1
    snapshot = verified.expected_universe_snapshots[0].snapshot
    snapshot.require_manifest_attestation()
    assert snapshot.coverage_status is UniverseCoverageStatus.DEGRADED
    assert snapshot.unsupported_exchanges == (Exchange.BSE,)
    assert tuple(result.reference for result in verified.bronze_results) == (
        fixture.bronze_results[0].reference,
    )
    assert verified.bronze_results[0].result == fixture.bronze_results[0].result
    assert len(verified.normalization_attestations) == 1
    normalization = verified.normalization_attestations[0]
    assert normalization.attestation.primary_run_id == "run-market"
    assert normalization.attestation.primary_source.reference == (
        fixture.bronze_results[0].reference
    )
    assert normalization.attestation.accepted_content_hash == (
        fixture.partitions[0].reference.partition_content_hash
    )
    assert len(verified.daily_completeness_attestations) == 1
    completeness = verified.daily_completeness_attestations[0]
    assert completeness.reference == normalization.reference
    assert completeness.attestation.bar_batch_reference == normalization.reference
    assert completeness.attestation.bar_manifest.daily_completeness is not None
    assert completeness.attestation.suspension_batch_reference == (
        completeness.attestation.bar_manifest.daily_completeness.suspension_batch
    )
    assert completeness.attestation.recomputed_report.status is not QualityStatus.RED


def test_replay_rejects_unknown_immutable_normalizer_version(tmp_path: Path) -> None:
    fixture = _build_fixture(
        tmp_path,
        full_expected_universe=False,
        normalizer_version="tushare.daily.unadjusted.unknown.v999",
    )

    with pytest.raises(
        MarketDatasetReplayIntegrityError,
        match="unknown immutable market normalizer version",
    ):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_replay_rejects_self_consistent_bronze_whose_rows_differ_from_batch(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(
        tmp_path,
        full_expected_universe=False,
        parent_source_close="10.60",
    )

    with pytest.raises(
        MarketDatasetReplayIntegrityError,
        match="accepted_content_hash differs from deterministic normalization",
    ):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


@pytest.mark.parametrize("target", ["quality", "parquet", "universe"])
def test_replay_rejects_tampered_non_bronze_artifact(tmp_path: Path, target: str) -> None:
    fixture = _build_fixture(tmp_path)
    if target == "quality":
        path = fixture.quality_reports[0].path
    elif target == "parquet":
        path = fixture.partitions[0].parquet_paths[0]
    else:
        assert fixture.universe is not None
        path = fixture.universe.path
    path.write_bytes(b"tampered")

    with pytest.raises(MarketDatasetReplayIntegrityError):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_replay_rejects_tampered_exact_suspension_bronze(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    verified = verify_market_dataset_replay(
        fixture.layout.root,
        fixture.head,
        spec=DAILY_BAR_SPEC,
    )
    proof = verified.daily_completeness_attestations[0].attestation
    proof.suspension_bronze_results[0].payload_path.write_bytes(
        b"tampered suspension provider result"
    )

    with pytest.raises(MarketDatasetReplayIntegrityError, match="daily completeness"):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


@pytest.mark.parametrize("damage", ["delete", "tamper"])
def test_replay_rejects_missing_or_tampered_ancestor_bronze(
    tmp_path: Path,
    damage: str,
) -> None:
    fixture = _build_fixture(tmp_path, child_operation=DatasetOperation.CORRECTION)
    ancestor = fixture.bronze_results[0]
    if damage == "delete":
        ancestor.payload_path.unlink()
    else:
        ancestor.payload_path.write_bytes(b"tampered ancestor provider result")

    with pytest.raises(MarketDatasetReplayIntegrityError, match="Bronze"):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_replay_rejects_a_silver_root_supplied_as_the_data_root(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)

    with pytest.raises(MarketDatasetReplayIntegrityError):
        verify_market_dataset_replay(
            fixture.layout.silver,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_replay_accepts_the_same_data_root_as_a_relative_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_fixture(tmp_path)
    monkeypatch.chdir(tmp_path)

    verified = verify_market_dataset_replay(
        fixture.layout.root.relative_to(tmp_path),
        fixture.head,
        spec=DAILY_BAR_SPEC,
    )

    assert verified.history.generations[0].commit.manifest.dataset_version == (fixture.head.sha256)


def test_replay_rejects_wrong_registered_and_unregistered_specs(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)

    with pytest.raises(MarketDatasetReplayIntegrityError, match="registered market spec"):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=SUSPENSION_SPEC,
        )
    cloned_spec: MarketDatasetSpec = replace(DAILY_BAR_SPEC)
    with pytest.raises(ValueError, match="identity-registered"):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=cloned_spec,
        )


@pytest.mark.parametrize(
    ("scope_start", "scope_end", "batch_created_at", "message"),
    [
        (
            TRADE_DATE,
            TRADE_DATE + timedelta(days=1),
            BASE_BATCH_CREATED_AT,
            "exactly the snapshot trade_date",
        ),
        (
            TRADE_DATE + timedelta(days=1),
            TRADE_DATE + timedelta(days=1),
            BASE_BATCH_CREATED_AT,
            "exactly the snapshot trade_date",
        ),
        (
            TRADE_DATE,
            TRADE_DATE,
            DECISION_TIME.astimezone(UTC) - timedelta(minutes=1),
            "decision_time cannot be later",
        ),
    ],
)
def test_full_universe_scope_must_match_one_session_and_precede_batch(
    tmp_path: Path,
    scope_start: date,
    scope_end: date,
    batch_created_at: datetime,
    message: str,
) -> None:
    fixture = _build_fixture(
        tmp_path,
        scope_start=scope_start,
        scope_end=scope_end,
        batch_created_at=batch_created_at,
    )

    with pytest.raises(MarketDatasetReplayIntegrityError, match=message):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_bounded_symbol_batch_needs_no_universe_artifact(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path, full_expected_universe=False)

    verified = verify_market_dataset_replay(
        fixture.layout.root,
        fixture.head,
        spec=DAILY_BAR_SPEC,
    )

    assert verified.expected_universe_snapshots == ()
    assert tuple(result.reference for result in verified.bronze_results) == (
        fixture.bronze_results[0].reference,
    )
    assert verified.daily_completeness_attestations == ()


def test_public_replay_rejects_orphaned_physical_row_lineage(tmp_path: Path) -> None:
    fixture = _build_fixture(
        tmp_path,
        parent_row_run_id="run-not-applied",
    )

    with pytest.raises(MarketDatasetReplayIntegrityError, match="lineage is orphaned"):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_public_replay_rejects_row_observed_before_owning_bronze(tmp_path: Path) -> None:
    market_observed_at = datetime.combine(
        TRADE_DATE,
        time(15),
        tzinfo=SHANGHAI,
    ).astimezone(UTC) + timedelta(minutes=2)
    fixture = _build_fixture(
        tmp_path,
        parent_row_observed_at=market_observed_at,
        parent_bronze_observed_at=market_observed_at + timedelta(minutes=1),
    )

    with pytest.raises(
        MarketDatasetReplayIntegrityError,
        match="observed_at does not equal its owning Bronze",
    ):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_public_replay_rejects_row_ingested_after_owning_batch(tmp_path: Path) -> None:
    fixture = _build_fixture(
        tmp_path,
        parent_row_ingested_at=BASE_BATCH_CREATED_AT + timedelta(minutes=1),
    )

    with pytest.raises(
        MarketDatasetReplayIntegrityError,
        match="ingested_at is later than its owning batch",
    ):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_upsert_rejects_equal_row_count_with_replaced_primary_key(tmp_path: Path) -> None:
    fixture = _build_fixture(
        tmp_path,
        full_expected_universe=False,
        child_operation=DatasetOperation.UPSERT,
        child_symbol="000001.SZ",
    )

    with pytest.raises(MarketDatasetReplayIntegrityError, match="deleted a parent primary key"):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_upsert_accepts_rewritten_partition_when_parent_primary_keys_survive(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(
        tmp_path,
        child_operation=DatasetOperation.UPSERT,
        child_symbol="600000.SH",
    )

    verified = verify_market_dataset_replay(
        fixture.layout.root,
        fixture.head,
        spec=DAILY_BAR_SPEC,
    )

    assert len(verified.history.generations) == 2
    assert len(verified.partitions) == 2
    assert len(verified.normalization_attestations) == 2
    references = tuple(item.reference for item in verified.normalization_attestations)
    assert references == tuple(sorted(references, key=lambda item: (item.path, item.sha256)))
    assert {item.attestation.primary_run_id for item in verified.normalization_attestations} == {
        "run-market",
        "run-upsert",
    }
    assert len(verified.daily_completeness_attestations) == 2
    completeness_references = tuple(
        item.reference for item in verified.daily_completeness_attestations
    )
    assert completeness_references == tuple(
        sorted(completeness_references, key=lambda item: (item.path, item.sha256))
    )


def test_correction_rejects_a_deleted_parent_primary_key(tmp_path: Path) -> None:
    fixture = _build_fixture(
        tmp_path,
        full_expected_universe=False,
        child_operation=DatasetOperation.CORRECTION,
        child_symbol="000001.SZ",
    )

    with pytest.raises(MarketDatasetReplayIntegrityError, match="deleted a parent primary key"):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )


def test_shared_report_and_universe_refs_are_rechecked_for_every_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_fixture(
        tmp_path,
        child_operation=DatasetOperation.CORRECTION,
        shared_quality=True,
    )
    quality_calls: list[tuple[str, str]] = []
    universe_calls: list[tuple[str, str]] = []
    bronze_owner_calls: list[tuple[tuple[str, str], ...]] = []
    real_quality_verifier = replay_storage.verify_quality_evidence
    real_universe_loader = replay_storage.load_expected_universe_artifact
    real_bronze_verifier = replay_storage.verify_market_bronze_lineage

    def verify_quality(root: Path, evidence: QualityEvidence):  # type: ignore[no-untyped-def]
        quality_calls.append((evidence.report.path, evidence.report.sha256))
        return real_quality_verifier(root, evidence)

    def load_universe(root: Path, reference: ManifestRef):  # type: ignore[no-untyped-def]
        universe_calls.append((reference.path, reference.sha256))
        return real_universe_loader(root, reference)

    def verify_bronze(
        root: Path,
        *,
        dataset: DatasetName,
        owner_created_at: datetime,
        source_runs: tuple[SourceRunLineage, ...],
    ):  # type: ignore[no-untyped-def]
        bronze_owner_calls.append(
            tuple(
                (owner.source_manifest.path, owner.source_manifest.sha256) for owner in source_runs
            )
        )
        return real_bronze_verifier(
            root,
            dataset=dataset,
            owner_created_at=owner_created_at,
            source_runs=source_runs,
        )

    monkeypatch.setattr(replay_storage, "verify_quality_evidence", verify_quality)
    monkeypatch.setattr(replay_storage, "load_expected_universe_artifact", load_universe)
    monkeypatch.setattr(replay_storage, "verify_market_bronze_lineage", verify_bronze)

    verified = replay_storage.verify_market_dataset_replay(
        fixture.layout.root,
        fixture.head,
        spec=DAILY_BAR_SPEC,
    )

    # The child graph contains both applied batches, and the parent graph
    # replays the parent batch again. Evidence is checked per owner/occurrence,
    # while returned artifacts are de-duplicated by (path, sha256).
    assert len(quality_calls) == 9
    assert len(set(quality_calls)) == 1
    assert len(universe_calls) == 3
    assert len(set(universe_calls)) == 1
    assert len(bronze_owner_calls) == 3
    assert len(set(bronze_owner_calls)) == 2
    assert len(verified.quality_reports) == 1
    assert len(verified.expected_universe_snapshots) == 1
    assert len(verified.bronze_results) == 2
    assert len(verified.daily_completeness_attestations) == 2


def test_reused_universe_ref_checks_each_batch_scope(tmp_path: Path) -> None:
    fixture = _build_fixture(
        tmp_path,
        child_operation=DatasetOperation.CORRECTION,
        child_scope_end=TRADE_DATE + timedelta(days=1),
    )

    with pytest.raises(
        MarketDatasetReplayIntegrityError,
        match="exactly the snapshot trade_date",
    ):
        verify_market_dataset_replay(
            fixture.layout.root,
            fixture.head,
            spec=DAILY_BAR_SPEC,
        )
