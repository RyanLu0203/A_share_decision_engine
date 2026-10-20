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
from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.market_data import DailyBarRecord
from ashare_decision_engine.data.market_quality import validate_daily_market_completeness
from ashare_decision_engine.data.normalizers import (
    TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.data.providers import (
    TUSHARE_ADJUSTMENT_FACTOR_FIELDS,
    TUSHARE_DAILY_FIELDS,
    TUSHARE_DAILY_INDICATOR_FIELDS,
    TUSHARE_SUSPENSION_FIELDS,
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
from ashare_decision_engine.storage.bronze import (
    PublishedBronzeResult,
    publish_bronze_result,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    canonical_market_table_content_hash,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_batch import (
    MarketBatchConflictError,
    MarketBatchIntegrityError,
    MarketBatchStorageError,
    MarketBatchWriteContext,
    PublishedMarketBatch,
    publish_market_batch,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    DailyCompletenessEvidence,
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
from ashare_decision_engine.storage.universe_artifact import (
    write_expected_universe_artifact,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
TRADE_DATE = date(2026, 9, 1)
CREATED_AT = datetime(2026, 9, 2, 8, tzinfo=UTC)
SOURCE_OBSERVED_AT = datetime.combine(TRADE_DATE, time(15), tzinfo=SHANGHAI).astimezone(
    UTC
) + timedelta(minutes=2)
NORMALIZER_VERSIONS = {
    DatasetName.DAILY_BAR: TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    DatasetName.DAILY_INDICATOR: TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
    DatasetName.ADJUSTMENT_FACTOR: TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
    DatasetName.SUSPENSION: TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
}
SOURCE_COLUMNS = {
    DatasetName.DAILY_BAR: tuple(TUSHARE_DAILY_FIELDS.split(",")),
    DatasetName.DAILY_INDICATOR: tuple(TUSHARE_DAILY_INDICATOR_FIELDS.split(",")),
    DatasetName.ADJUSTMENT_FACTOR: tuple(TUSHARE_ADJUSTMENT_FACTOR_FIELDS.split(",")),
    DatasetName.SUSPENSION: tuple(TUSHARE_SUSPENSION_FIELDS.split(",")),
}
SOURCE_SCHEMA_VERSIONS = {
    DatasetName.DAILY_BAR: "tushare.daily.unadjusted.source.v1",
    DatasetName.DAILY_INDICATOR: "tushare.daily_basic.source.v1",
    DatasetName.ADJUSTMENT_FACTOR: "tushare.adj_factor.source.v1",
    DatasetName.SUSPENSION: "tushare.suspend_d.source.v1",
}


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _pit(
    *,
    provider: str = "tushare",
    run_id: str = "run-001",
    trade_date: date = TRADE_DATE,
    observed_at: datetime | None = None,
    ingested_at: datetime | None = None,
) -> PITMetadata:
    event = datetime.combine(trade_date, time(15), tzinfo=SHANGHAI)
    observed = event.astimezone(UTC) + timedelta(minutes=2) if observed_at is None else observed_at
    ingested = observed if ingested_at is None else ingested_at
    return PITMetadata(
        event_time=event,
        available_at=observed,
        observed_at=observed,
        ingested_at=ingested,
        provider=provider,
        source_record_id=f"600000.SH/{trade_date.isoformat()}",
        ingestion_run_id=run_id,
    )


def _bar(
    *,
    symbol: str = "600000.SH",
    provider: str = "tushare",
    run_id: str = "run-001",
    trade_date: date = TRADE_DATE,
    close: str = "10.50",
    observed_at: datetime | None = None,
    ingested_at: datetime | None = None,
) -> DailyBarRecord:
    return DailyBarRecord(
        symbol=symbol,
        exchange=Exchange.SSE if symbol.endswith(".SH") else Exchange.SZSE,
        trade_date=trade_date,
        open=Decimal("10.00"),
        high=Decimal("10.80"),
        low=Decimal("9.90"),
        close=Decimal(close),
        pre_close=Decimal("9.95"),
        volume_shares=100_000,
        amount_cny=Decimal("1040000.00"),
        pit=_pit(
            provider=provider,
            run_id=run_id,
            trade_date=trade_date,
            observed_at=observed_at,
            ingested_at=ingested_at,
        ).model_copy(update={"source_record_id": f"{symbol}/{trade_date.isoformat()}"}),
    )


def _source_run(
    spec_dataset: DatasetName = DatasetName.DAILY_BAR,
    *,
    provider: str = "tushare",
    run_id: str = "run-001",
) -> SourceRunLineage:
    return SourceRunLineage(
        run_id=run_id,
        provider=provider,
        request_fingerprint="1" * 64,
        source_schema_fingerprint="2" * 64,
        source_manifest=ManifestRef(
            path=(
                f"bronze/provider={provider}/dataset={spec_dataset.value}/"
                f"run_id={run_id}/manifest.json"
            ),
            sha256="3" * 64,
        ),
    )


def _daily_source_row(
    *,
    symbol: str = "600000.SH",
    trade_date: date = TRADE_DATE,
    close: str = "10.50",
) -> dict[str, object]:
    return {
        "ts_code": symbol,
        "trade_date": trade_date.strftime("%Y%m%d"),
        "open": "10.00",
        "high": "10.80",
        "low": "9.90",
        "close": close,
        "pre_close": "9.95",
        "vol": "1000",
        "amount": "1040",
    }


def _provider_result(
    dataset: DatasetName = DatasetName.DAILY_BAR,
    *,
    provider: str = "tushare",
    run_id: str = "run-001",
    observed_at: datetime = SOURCE_OBSERVED_AT,
    symbols: tuple[str, ...] = ("600000.SH",),
    rows: tuple[dict[str, object], ...] | None = None,
    empty: bool = False,
) -> ProviderResult:
    request = DataRequest(
        dataset=dataset,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=symbols,
        options={},
    )
    source_columns = SOURCE_COLUMNS[dataset]
    if rows is not None and empty:
        raise ValueError("rows and empty cannot both be supplied")
    if rows is not None:
        actual_rows = rows
    elif empty:
        actual_rows: tuple[dict[str, object], ...] = ()
    elif dataset is DatasetName.DAILY_BAR:
        actual_rows = (_daily_source_row(),)
    else:
        raise ValueError("non-empty fixture is implemented only for daily_bar")
    return ProviderResult(
        provider=provider,
        dataset=dataset,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=source_columns,
        source_header_evidence=(
            SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
            if not actual_rows
            else SourceHeaderEvidence.OBSERVED
        ),
        rows=actual_rows,
        request_id=run_id,
        source_schema_version=SOURCE_SCHEMA_VERSIONS[dataset],
    )


def _publish_source_run(
    layout: LakeLayout,
    dataset: DatasetName = DatasetName.DAILY_BAR,
    *,
    provider: str = "tushare",
    run_id: str = "run-001",
    observed_at: datetime = SOURCE_OBSERVED_AT,
    symbols: tuple[str, ...] = ("600000.SH",),
    rows: tuple[dict[str, object], ...] | None = None,
    empty: bool = False,
) -> PublishedBronzeResult:
    return publish_bronze_result(
        layout=layout,
        result=_provider_result(
            dataset,
            provider=provider,
            run_id=run_id,
            observed_at=observed_at,
            symbols=symbols,
            rows=rows,
            empty=empty,
        ),
    )


def _assert_no_silver_artifact_side_effect(layout: LakeLayout) -> None:
    assert not any(path.is_file() for path in layout.silver.rglob("*"))


def _scope(
    *,
    start_date: date = TRADE_DATE,
    end_date: date = TRADE_DATE,
    symbols: tuple[str, ...] = ("600000.SH",),
) -> BatchScope:
    partitions = tuple(
        PartitionKey(year=year, month=month) for year, month in _months(start_date, end_date)
    )
    return BatchScope(
        start_date=start_date,
        end_date=end_date,
        affected_partitions=partitions,
        expected_universe_snapshot=None,
        symbols=symbols,
        full_expected_universe=False,
    )


def _months(start_date: date, end_date: date) -> tuple[tuple[int, int], ...]:
    year, month = start_date.year, start_date.month
    values: list[tuple[int, int]] = []
    while (year, month) <= (end_date.year, end_date.month):
        values.append((year, month))
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    return tuple(values)


def _context(
    *,
    dataset: DatasetName = DatasetName.DAILY_BAR,
    scope: BatchScope | None = None,
    source_runs: tuple[SourceRunLineage, ...] | None = None,
    primary_run_id: str = "run-001",
    created_at: datetime = CREATED_AT,
    code_commit: str = "commit-abc",
    expected_rows: int | None = 1,
    daily_completeness: DailyCompletenessEvidence | None = None,
) -> MarketBatchWriteContext:
    return MarketBatchWriteContext(
        normalizer_version=NORMALIZER_VERSIONS[dataset],
        created_at=created_at,
        source_runs=source_runs or (_source_run(dataset),),
        primary_run_id=primary_run_id,
        parent_dataset_version=None,
        scope=_scope() if scope is None else scope,
        daily_completeness=daily_completeness,
        expected_rows=expected_rows,
        code_commit=code_commit,
        config_hash="config-abc",
    )


def _report(
    *,
    dataset: DatasetName = DatasetName.DAILY_BAR,
    row_count: int = 1,
    severity: QualitySeverity | None = None,
) -> QualityReport:
    issues: tuple[QualityIssue, ...] = ()
    if severity is not None:
        issues = (
            QualityIssue(
                code="fixture.issue",
                severity=severity,
                message="fixture quality evidence",
            ),
        )
    return QualityReport(dataset=dataset, row_count=row_count, issues=issues)


def test_bounded_batch_roundtrip_is_exact_and_idempotent(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    table = market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC)
    bronze = _publish_source_run(layout)
    context = _context(source_runs=(bronze.source_lineage,))

    first = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=_report(),
        context=context,
    )
    second = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=_report(),
        context=context,
    )

    assert first.created is True
    assert second.created is False
    assert second.manifest == first.manifest
    assert second.reference == first.reference
    assert first.manifest_path == (
        layout.silver / "_metadata/dataset=daily_bar/batches/run_id=run-001/manifest.json"
    )
    assert first.manifest_path.read_bytes() == canonical_json_bytes(first.manifest)
    assert first.manifest.quality.expected_rows == 1
    assert first.manifest.quality.observed_rows == 1
    assert first.manifest.quality.accepted_rows == 1
    assert first.manifest.quality.rejected_rows == 0
    assert first.manifest.accepted_content_hash == canonical_market_table_content_hash(
        table,
        spec=DAILY_BAR_SPEC,
    )
    assert first.quality_report.report.status is QualityStatus.GREEN
    assert first.expected_universe is None
    assert first.bronze_results == second.bronze_results
    assert first.bronze_results[0].result == bronze.result
    assert first.bronze_results[0].source_lineage == bronze.source_lineage


@pytest.mark.parametrize(
    ("spec", "supports_empty"),
    (
        (DAILY_BAR_SPEC, False),
        (DAILY_INDICATOR_SPEC, False),
        (ADJUSTMENT_FACTOR_SPEC, False),
        (SUSPENSION_SPEC, True),
    ),
)
def test_empty_publication_follows_the_exact_normalizer_contract(
    tmp_path: Path,
    spec: MarketDatasetSpec,
    supports_empty: bool,
) -> None:
    layout = _layout(tmp_path)
    empty = market_records_to_arrow_table((), spec=spec)
    bronze = _publish_source_run(layout, spec.dataset, empty=True)
    context = _context(
        dataset=spec.dataset,
        scope=_scope(),
        source_runs=(bronze.source_lineage,),
        expected_rows=0,
    )

    if not supports_empty:
        with pytest.raises(MarketBatchIntegrityError, match="must contain at least one row"):
            publish_market_batch(
                layout=layout,
                spec=spec,
                table=empty,
                quality_report=_report(dataset=spec.dataset, row_count=0),
                context=context,
            )
        _assert_no_silver_artifact_side_effect(layout)
        return

    result = publish_market_batch(
        layout=layout,
        spec=spec,
        table=empty,
        quality_report=_report(dataset=spec.dataset, row_count=0),
        context=context,
    )
    assert result.manifest.quality.accepted_rows == 0
    assert result.manifest.quality.rejected_rows == 0
    assert result.manifest.accepted_content_hash == canonical_market_table_content_hash(
        empty,
        spec=spec,
    )


def test_red_batch_with_exact_successful_normalization_is_durable(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    table = market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC)
    bronze = _publish_source_run(layout)

    result = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=_report(row_count=1, severity=QualitySeverity.ERROR),
        context=_context(source_runs=(bronze.source_lineage,), expected_rows=1),
    )

    assert result.manifest.quality.summary.status is QualityStatus.RED
    assert result.manifest.quality.observed_rows == 1
    assert result.manifest.quality.accepted_rows == 1
    assert result.manifest.quality.rejected_rows == 0


def test_quality_dataset_and_row_accounting_must_match(tmp_path: Path) -> None:
    table = market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC)
    layout = _layout(tmp_path)

    with pytest.raises(MarketBatchStorageError, match="dataset"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=table,
            quality_report=_report(dataset=DatasetName.DAILY_INDICATOR),
            context=_context(),
        )
    with pytest.raises(MarketBatchStorageError, match="less than accepted"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=table,
            quality_report=_report(row_count=0),
            context=_context(),
        )


@pytest.mark.parametrize(
    ("table", "context", "message"),
    [
        (
            market_records_to_arrow_table(
                (_bar(trade_date=date(2026, 10, 1)),),
                spec=DAILY_BAR_SPEC,
            ),
            _context(),
            "date lies outside",
        ),
        (
            market_records_to_arrow_table(
                (_bar(symbol="000001.SZ"),),
                spec=DAILY_BAR_SPEC,
            ),
            _context(),
            "symbol lies outside",
        ),
        (
            market_records_to_arrow_table(
                (_bar(provider="other", run_id="run-other"),),
                spec=DAILY_BAR_SPEC,
            ),
            _context(),
            "no declared source lineage",
        ),
    ],
)
def test_rows_cannot_escape_date_symbol_or_source_lineage_scope(
    tmp_path: Path,
    table: pa.Table,
    context: MarketBatchWriteContext,
    message: str,
) -> None:
    with pytest.raises(MarketBatchStorageError, match=message):
        publish_market_batch(
            layout=_layout(tmp_path),
            spec=DAILY_BAR_SPEC,
            table=table,
            quality_report=_report(),
            context=context,
        )


def test_primary_run_must_uniquely_exist(tmp_path: Path) -> None:
    table = market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC)

    with pytest.raises(MarketBatchStorageError, match="primary_run_id"):
        publish_market_batch(
            layout=_layout(tmp_path),
            spec=DAILY_BAR_SPEC,
            table=table,
            quality_report=_report(),
            context=_context(primary_run_id="missing-run"),
        )


def test_noncanonical_source_runs_fail_before_quality_artifact_side_effect(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    table = market_records_to_arrow_table(
        (_bar(run_id="run-z"),),
        spec=DAILY_BAR_SPEC,
    )
    context = _context(
        source_runs=(
            _source_run(run_id="run-z"),
            _source_run(run_id="run-a"),
        ),
        primary_run_id="run-z",
    )

    with pytest.raises(MarketBatchStorageError, match="canonical unique order"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=table,
            quality_report=_report(),
            context=context,
        )
    assert not layout.root.exists()


def test_missing_bronze_fails_before_quality_or_batch_publication(tmp_path: Path) -> None:
    layout = _layout(tmp_path)

    with pytest.raises(MarketBatchIntegrityError, match=r"Bronze|exist|missing"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC),
            quality_report=_report(),
            context=_context(),
        )

    _assert_no_silver_artifact_side_effect(layout)


def test_tampered_bronze_fails_before_quality_or_batch_publication(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    bronze = _publish_source_run(layout)
    bronze.payload_path.write_bytes(bronze.payload_path.read_bytes() + b"tamper")

    with pytest.raises(MarketBatchIntegrityError, match=r"Bronze|payload|size|checksum"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC),
            quality_report=_report(),
            context=_context(source_runs=(bronze.source_lineage,)),
        )

    _assert_no_silver_artifact_side_effect(layout)


def test_cross_spliced_bronze_lineage_fails_before_quality_or_batch_publication(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    bronze = _publish_source_run(layout)
    cross_spliced = bronze.source_lineage.model_copy(update={"request_fingerprint": "f" * 64})

    with pytest.raises(MarketBatchIntegrityError, match=r"lineage|request_fingerprint|disagrees"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC),
            quality_report=_report(),
            context=_context(source_runs=(cross_spliced,)),
        )

    _assert_no_silver_artifact_side_effect(layout)


def test_future_observed_bronze_fails_before_quality_or_batch_publication(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    bronze = _publish_source_run(
        layout,
        observed_at=CREATED_AT + timedelta(microseconds=1),
    )

    with pytest.raises(MarketBatchIntegrityError, match=r"observed_at|later|future"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC),
            quality_report=_report(),
            context=_context(source_runs=(bronze.source_lineage,)),
        )

    _assert_no_silver_artifact_side_effect(layout)


def test_row_observation_must_match_exact_bronze_before_publication(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    bronze = _publish_source_run(
        layout,
        observed_at=SOURCE_OBSERVED_AT + timedelta(seconds=1),
    )

    with pytest.raises(MarketBatchIntegrityError, match=r"PIT observed_at differs"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC),
            quality_report=_report(),
            context=_context(source_runs=(bronze.source_lineage,)),
        )

    _assert_no_silver_artifact_side_effect(layout)


def test_row_ingestion_cannot_postdate_batch_before_publication(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    bronze = _publish_source_run(layout)
    table = market_records_to_arrow_table(
        (_bar(ingested_at=CREATED_AT + timedelta(microseconds=1)),),
        spec=DAILY_BAR_SPEC,
    )

    with pytest.raises(MarketBatchIntegrityError, match=r"ingested_at is later"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=table,
            quality_report=_report(),
            context=_context(source_runs=(bronze.source_lineage,)),
        )

    _assert_no_silver_artifact_side_effect(layout)


def test_publication_derives_exact_rows_from_primary_bronze_before_any_silver_write(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    bronze = _publish_source_run(
        layout,
        symbols=("600000.SH", "600001.SH"),
        rows=(
            _daily_source_row(),
            _daily_source_row(symbol="600001.SH", close="10.60"),
        ),
    )
    dropped = market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC)

    with pytest.raises(MarketBatchIntegrityError, match=r"normaliz|derived|row count|exact"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=dropped,
            quality_report=_report(row_count=1),
            context=_context(
                scope=_scope(symbols=("600000.SH", "600001.SH")),
                source_runs=(bronze.source_lineage,),
            ),
        )

    _assert_no_silver_artifact_side_effect(layout)


def test_publication_rejects_modified_value_and_normalization_clock_drift(
    tmp_path: Path,
) -> None:
    for name, table in (
        (
            "value",
            market_records_to_arrow_table((_bar(close="10.60"),), spec=DAILY_BAR_SPEC),
        ),
        (
            "clock",
            market_records_to_arrow_table(
                (_bar(ingested_at=SOURCE_OBSERVED_AT + timedelta(seconds=1)),),
                spec=DAILY_BAR_SPEC,
            ),
        ),
    ):
        layout = _layout(tmp_path / name)
        bronze = _publish_source_run(layout)
        with pytest.raises(MarketBatchIntegrityError, match=r"normaliz|derived|exact"):
            publish_market_batch(
                layout=layout,
                spec=DAILY_BAR_SPEC,
                table=table,
                quality_report=_report(),
                context=_context(source_runs=(bronze.source_lineage,)),
            )
        _assert_no_silver_artifact_side_effect(layout)


def test_unknown_or_legacy_normalizer_version_fails_before_any_silver_write(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    bronze = _publish_source_run(layout)

    with pytest.raises(MarketBatchIntegrityError, match=r"normalizer|version|registered"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC),
            quality_report=_report(),
            context=replace(
                _context(source_runs=(bronze.source_lineage,)),
                normalizer_version="daily_bar.normalizer.v1",
            ),
        )

    _assert_no_silver_artifact_side_effect(layout)


def _full_universe_reference(
    layout: LakeLayout,
    *,
    symbols: tuple[str, ...] = ("600000.SH",),
) -> tuple[ManifestRef, ExpectedUniverseSnapshot]:
    securities = tuple(
        SecurityMasterRecord(
            symbol=symbol,
            provider_symbols=(ProviderSymbol(provider="fixture", symbol=symbol),),
            exchange=Exchange.SSE,
            board=Board.MAIN,
            list_date=date(2020, 1, 1),
            effective_name=f"fixture {symbol}",
            listing_status=ListingStatus.LISTED,
            risk_warning_status=RiskWarningStatus.NORMAL,
            lot_size=100,
            effective_from=date(2020, 1, 1),
            pit=_pit(
                provider="security",
                run_id="run-security",
                trade_date=date(2020, 1, 1),
            ).model_copy(update={"source_record_id": symbol}),
        )
        for symbol in symbols
    )
    reference_context = SilverWriteContext(
        run_ids=("run-security",),
        providers=("security",),
        request_fingerprints=("request-security",),
        source_schema_fingerprints=("schema-security",),
        code_commit="commit-fixture",
        config_hash="config-fixture",
        created_at=CREATED_AT,
    )
    security_dataset = publish_security_master_history(
        layout=layout,
        records=securities,
        context=reference_context,
    )
    calendar_records = derive_open_session_links(
        (
            TradingSessionRecord(
                exchange=Exchange.SSE,
                session_date=TRADE_DATE,
                is_open=True,
                open_time=time(9, 30),
                close_time=time(15),
                rule_version="cn-cash-v1",
                pit=_pit(provider="calendar", run_id="run-calendar"),
            ),
        )
    )
    calendar_dataset = publish_trading_calendar(
        layout=layout,
        records=calendar_records,
        quality_report=validate_calendar_coverage(
            calendar_records,
            start_date=TRADE_DATE,
            end_date=TRADE_DATE,
            exchanges=(Exchange.SSE,),
        ),
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        exchanges=(Exchange.SSE,),
        context=SilverWriteContext(
            run_ids=("run-calendar",),
            providers=("calendar",),
            request_fingerprints=("request-calendar",),
            source_schema_fingerprints=("schema-calendar",),
            code_commit="commit-fixture",
            config_hash="config-fixture",
            created_at=CREATED_AT,
        ),
    )
    security_ref = ManifestRef(
        path=security_dataset.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=security_dataset.manifest_sha256,
    )
    calendar_ref = ManifestRef(
        path=calendar_dataset.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=calendar_dataset.manifest_sha256,
    )
    snapshot = load_expected_universe_snapshot(
        security_master_manifest_path=security_dataset.manifest_path,
        security_master_manifest_sha256=security_dataset.manifest_sha256,
        calendar_manifest_path=calendar_dataset.manifest_path,
        calendar_manifest_sha256=calendar_dataset.manifest_sha256,
        decision_time=datetime(2026, 9, 1, 15, 10, tzinfo=SHANGHAI),
        trade_date=TRADE_DATE,
        exchanges=(Exchange.SSE,),
    )
    published = write_expected_universe_artifact(
        layout.silver,
        snapshot,
        security_master_manifest=security_ref,
        calendar_manifest=calendar_ref,
    )
    return published.ref, snapshot


def _full_scope(reference: ManifestRef) -> BatchScope:
    return BatchScope(
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        affected_partitions=(PartitionKey(year=2026, month=9),),
        expected_universe_snapshot=reference,
        symbols=(),
        full_expected_universe=True,
    )


def _publish_empty_full_universe_suspension(
    layout: LakeLayout,
    *,
    universe_ref: ManifestRef,
    run_id: str = "run-suspension",
) -> PublishedMarketBatch:
    bronze = _publish_source_run(
        layout,
        DatasetName.SUSPENSION,
        run_id=run_id,
        symbols=(),
        empty=True,
    )
    return publish_market_batch(
        layout=layout,
        spec=SUSPENSION_SPEC,
        table=market_records_to_arrow_table((), spec=SUSPENSION_SPEC),
        quality_report=_report(dataset=DatasetName.SUSPENSION, row_count=0),
        context=_context(
            dataset=DatasetName.SUSPENSION,
            scope=_full_scope(universe_ref),
            source_runs=(bronze.source_lineage,),
            primary_run_id=run_id,
            expected_rows=0,
        ),
    )


def test_full_universe_batch_replays_snapshot_and_enforces_time_and_symbols(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    universe_ref, universe = _full_universe_reference(layout)
    suspension = _publish_empty_full_universe_suspension(
        layout,
        universe_ref=universe_ref,
    )
    observed_at = SOURCE_OBSERVED_AT
    bar = _bar(observed_at=observed_at)
    table = market_records_to_arrow_table((bar,), spec=DAILY_BAR_SPEC)
    bronze = _publish_source_run(
        layout,
        observed_at=observed_at,
        symbols=(),
    )
    quality_report = validate_daily_market_completeness(
        expected_universe=universe,
        bars=(bar,),
        suspensions=(),
        primary_provider="tushare",
    )
    completeness = DailyCompletenessEvidence(
        format_version="daily-completeness-evidence.v1",
        policy_version="daily-market-completeness.v1",
        suspension_batch=suspension.reference,
    )

    result = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=quality_report,
        context=_context(
            scope=_full_scope(universe_ref),
            source_runs=(bronze.source_lineage,),
            daily_completeness=completeness,
            expected_rows=universe.universe_count,
        ),
    )

    assert result.expected_universe is not None
    assert result.expected_universe.symbols == ("600000.SH",)
    result.expected_universe.require_manifest_attestation()
    assert result.manifest.quality.expected_rows == result.expected_universe.universe_count
    assert result.manifest.daily_completeness is not None
    assert result.manifest.daily_completeness.suspension_batch == suspension.reference

    with pytest.raises(MarketBatchIntegrityError, match="later than batch"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=table,
            quality_report=quality_report,
            context=_context(
                scope=_full_scope(universe_ref),
                created_at=datetime(2026, 9, 1, 7, 5, tzinfo=UTC),
                source_runs=(bronze.source_lineage,),
                daily_completeness=completeness,
                expected_rows=universe.universe_count,
            ),
        )

    foreign = market_records_to_arrow_table(
        (_bar(symbol="000001.SZ", observed_at=observed_at),),
        spec=DAILY_BAR_SPEC,
    )
    with pytest.raises(MarketBatchIntegrityError, match="outside the snapshot"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=foreign,
            quality_report=_report(),
            context=_context(
                scope=_full_scope(universe_ref),
                source_runs=(bronze.source_lineage,),
                daily_completeness=completeness,
                expected_rows=universe.universe_count,
            ),
        )


def test_post_decision_bar_with_forged_green_fails_before_daily_silver_write(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    universe_ref, universe = _full_universe_reference(layout)
    suspension = _publish_empty_full_universe_suspension(
        layout,
        universe_ref=universe_ref,
    )
    observed_at = universe.decision_time + timedelta(seconds=1)
    bar = _bar(observed_at=observed_at)
    bronze = _publish_source_run(
        layout,
        observed_at=observed_at,
        symbols=(),
    )

    with pytest.raises(
        MarketBatchIntegrityError,
        match=r"QualityReport differs|completeness",
    ):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=market_records_to_arrow_table((bar,), spec=DAILY_BAR_SPEC),
            quality_report=_report(),
            context=_context(
                scope=_full_scope(universe_ref),
                source_runs=(bronze.source_lineage,),
                daily_completeness=DailyCompletenessEvidence(
                    format_version="daily-completeness-evidence.v1",
                    policy_version="daily-market-completeness.v1",
                    suspension_batch=suspension.reference,
                ),
                expected_rows=universe.universe_count,
            ),
        )

    daily_metadata = layout.silver / "_metadata/dataset=daily_bar"
    assert not (daily_metadata / "quality").exists()
    assert not (daily_metadata / "batches").exists()


def test_omitted_universe_symbol_with_forged_green_fails_before_daily_silver_write(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    universe_ref, universe = _full_universe_reference(
        layout,
        symbols=("600000.SH", "600001.SH"),
    )
    suspension = _publish_empty_full_universe_suspension(
        layout,
        universe_ref=universe_ref,
    )
    bar = _bar()
    bronze = _publish_source_run(layout, symbols=())

    with pytest.raises(
        MarketBatchIntegrityError,
        match=r"QualityReport differs|completeness",
    ):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=market_records_to_arrow_table((bar,), spec=DAILY_BAR_SPEC),
            quality_report=_report(),
            context=_context(
                scope=_full_scope(universe_ref),
                source_runs=(bronze.source_lineage,),
                daily_completeness=DailyCompletenessEvidence(
                    format_version="daily-completeness-evidence.v1",
                    policy_version="daily-market-completeness.v1",
                    suspension_batch=suspension.reference,
                ),
                expected_rows=universe.universe_count,
            ),
        )

    assert universe.universe_count == 2
    daily_metadata = layout.silver / "_metadata/dataset=daily_bar"
    assert not (daily_metadata / "quality").exists()
    assert not (daily_metadata / "batches").exists()


def test_same_run_conflict_tamper_and_unregistered_spec_fail_closed(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    table = market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC)
    bronze = _publish_source_run(layout)
    context = _context(source_runs=(bronze.source_lineage,))
    first = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=_report(),
        context=context,
    )

    altered_table = market_records_to_arrow_table(
        (_bar(close="10.60"),),
        spec=DAILY_BAR_SPEC,
    )
    with pytest.raises(MarketBatchIntegrityError, match=r"normaliz|derived|exact"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=altered_table,
            quality_report=_report(),
            context=context,
        )

    with pytest.raises(MarketBatchConflictError):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=table,
            quality_report=_report(),
            context=replace(context, code_commit="different-commit"),
        )

    first.manifest_path.write_bytes(b"tampered")
    with pytest.raises(MarketBatchConflictError):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=table,
            quality_report=_report(),
            context=context,
        )

    impostor = replace(DAILY_BAR_SPEC)
    other_layout = _layout(tmp_path / "unregistered")
    with pytest.raises(MarketBatchStorageError, match="registered"):
        publish_market_batch(
            layout=other_layout,
            spec=impostor,
            table=table,
            quality_report=_report(),
            context=_context(),
        )
    assert not other_layout.root.exists()


def test_symlinked_batch_path_is_rejected_without_writing_outside(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    bronze = _publish_source_run(layout)
    dataset_metadata = layout.silver / "_metadata/dataset=daily_bar"
    dataset_metadata.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (dataset_metadata / "batches").symlink_to(outside, target_is_directory=True)

    with pytest.raises(MarketBatchIntegrityError, match=r"real directory|symbolic link"):
        publish_market_batch(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            table=market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC),
            quality_report=_report(),
            context=_context(source_runs=(bronze.source_lineage,)),
        )
    assert not tuple(outside.iterdir())
