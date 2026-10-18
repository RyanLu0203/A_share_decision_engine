from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.normalizers import (
    BAOSTOCK_DAILY_COLUMNS,
    BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
    TUSHARE_DAILY_COLUMNS,
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
    QualityStatus,
)
from ashare_decision_engine.storage.bronze import (
    LoadedBronzeResult,
    load_bronze_result,
    publish_bronze_result,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import DAILY_BAR_SPEC
from ashare_decision_engine.storage.market_batch import (
    MarketBatchIntegrityError,
    MarketBatchStorageError,
    MarketBatchWriteContext,
    PublishedMarketBatch,
    publish_market_batch,
)
from ashare_decision_engine.storage.market_normalization import (
    ReplayedReconciledDailyBarNormalization,
    derive_daily_bar_reconciliation,
)
from ashare_decision_engine.storage.market_replay import (
    MarketDatasetReplayIntegrityError,
    verify_market_batch_reconciliation,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    PartitionKey,
    ReconciledBatchManifest,
    SourceRunLineage,
)

TRADE_DATE = date(2026, 9, 1)
OBSERVED_AT = datetime(2026, 9, 1, 7, 10, tzinfo=UTC)
CREATED_AT = datetime(2026, 9, 1, 8, tzinfo=UTC)
SYMBOLS = ("000001.SZ", "600000.SH")

PRIMARY_ROWS: tuple[dict[str, object], ...] = (
    {
        "ts_code": "600000.SH",
        "trade_date": "20260901",
        "open": "10.10",
        "high": "10.80",
        "low": "9.90",
        "close": "10.50",
        "pre_close": "10.00",
        "vol": "1000",
        "amount": "1040",
    },
    {
        "ts_code": "000001.SZ",
        "trade_date": "20260901",
        "open": "12.00",
        "high": "12.50",
        "low": "11.80",
        "close": "12.20",
        "pre_close": "12.00",
        "vol": "2000",
        "amount": "2440",
    },
)

SECONDARY_ROWS: tuple[dict[str, object], ...] = (
    {
        "date": "2026-09-01",
        "code": "sh.600000",
        "open": "10.10",
        "high": "10.80",
        "low": "9.90",
        "close": "10.50",
        "preclose": "10.00",
        "volume": "100000",
        "amount": "1040000",
        "adjustflag": "3",
        "tradestatus": "1",
    },
    {
        "date": "2026-09-01",
        "code": "sz.000001",
        "open": "12.00",
        "high": "12.50",
        "low": "11.80",
        "close": "12.20",
        "preclose": "12.00",
        "volume": "200000",
        "amount": "2440000",
        "adjustflag": "3",
        "tradestatus": "1",
    },
)


@dataclass(frozen=True, slots=True)
class _Inputs:
    layout: LakeLayout
    primary_run_id: str
    secondary_run_id: str
    source_runs: tuple[SourceRunLineage, ...]
    bronze_results: tuple[LoadedBronzeResult, ...]
    replayed: ReplayedReconciledDailyBarNormalization
    scope: BatchScope


def _layout(root: Path) -> LakeLayout:
    return LakeLayout(
        root=root / "data",
        artifacts_root=root / "artifacts",
        state_db=root / "data/state/state.sqlite3",
    )


def _provider_result(
    *,
    provider: Literal["tushare", "baostock"],
    run_id: str,
    rows: tuple[dict[str, object], ...],
) -> ProviderResult:
    options = {} if provider == "tushare" else {"frequency": "d", "adjustflag": "3"}
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=SYMBOLS,
        options=options,
    )
    return ProviderResult(
        provider=provider,
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=OBSERVED_AT,
        source_columns=(
            tuple(TUSHARE_DAILY_COLUMNS) if provider == "tushare" else tuple(BAOSTOCK_DAILY_COLUMNS)
        ),
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=rows,
        request_id=run_id,
        source_schema_version=(
            "tushare.daily.unadjusted.source.v1"
            if provider == "tushare"
            else BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION
        ),
    )


def _inputs(
    root: Path,
    *,
    outcome: Literal["green", "amber", "red"] = "green",
) -> _Inputs:
    layout = _layout(root)
    primary_run_id = "primary-run"
    secondary_run_id = "secondary-run"
    secondary_rows = SECONDARY_ROWS
    if outcome == "amber":
        secondary_rows = SECONDARY_ROWS[:1]
    elif outcome == "red":
        secondary_rows = (
            {**SECONDARY_ROWS[0], "close": "10.70"},
            SECONDARY_ROWS[1],
        )
    published = (
        publish_bronze_result(
            layout=layout,
            result=_provider_result(
                provider="tushare",
                run_id=primary_run_id,
                rows=PRIMARY_ROWS,
            ),
        ),
        publish_bronze_result(
            layout=layout,
            result=_provider_result(
                provider="baostock",
                run_id=secondary_run_id,
                rows=secondary_rows,
            ),
        ),
    )
    loaded_by_run_id = {
        item.source_lineage.run_id: load_bronze_result(layout.root, item.reference)
        for item in published
    }
    source_runs = tuple(
        sorted(
            (item.source_lineage for item in published),
            key=lambda source: source.sort_key,
        )
    )
    bronze_results = tuple(loaded_by_run_id[source.run_id] for source in source_runs)
    scope = BatchScope(
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        affected_partitions=(PartitionKey(year=2026, month=9),),
        expected_universe_snapshot=None,
        symbols=SYMBOLS,
        full_expected_universe=False,
    )
    replayed = derive_daily_bar_reconciliation(
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=None,
        created_at=CREATED_AT,
    )
    return _Inputs(
        layout=layout,
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        replayed=replayed,
        scope=scope,
    )


def _quality(*, amber: bool = False) -> QualityReport:
    issues: tuple[QualityIssue, ...] = ()
    if amber:
        issues = (
            QualityIssue(
                code="reconciliation.secondary_missing",
                severity=QualitySeverity.WARNING,
                message="secondary corroboration is incomplete",
            ),
        )
    return QualityReport(
        dataset=DatasetName.DAILY_BAR,
        row_count=len(PRIMARY_ROWS),
        issues=issues,
    )


def _context(inputs: _Inputs, *, reconciled: bool = True) -> MarketBatchWriteContext:
    return MarketBatchWriteContext(
        normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
        created_at=CREATED_AT,
        source_runs=inputs.source_runs,
        primary_run_id=inputs.primary_run_id,
        parent_dataset_version=None,
        scope=inputs.scope,
        daily_completeness=None,
        expected_rows=len(PRIMARY_ROWS),
        code_commit="commit-fixture",
        config_hash="config-fixture",
        reconciliation_secondary_run_id=(inputs.secondary_run_id if reconciled else None),
    )


def _publish(inputs: _Inputs, *, amber_quality: bool = False) -> PublishedMarketBatch:
    return publish_market_batch(
        layout=inputs.layout,
        spec=DAILY_BAR_SPEC,
        table=inputs.replayed.primary.table,
        quality_report=_quality(amber=amber_quality),
        context=_context(inputs),
    )


def _silver_files(layout: LakeLayout) -> tuple[Path, ...]:
    return tuple(path for path in layout.silver.rglob("*") if path.is_file())


def test_green_v3_batch_is_primary_only_exact_and_idempotent(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)

    first = _publish(inputs)
    second = _publish(inputs)

    assert first.created is True
    assert second.created is False
    assert isinstance(first.manifest, ReconciledBatchManifest)
    assert first.manifest.format_version == "partitioned-batch-manifest.v3"
    assert first.manifest == second.manifest
    assert first.reference == second.reference
    assert first.reconciliation is not None
    assert second.reconciliation is not None
    assert first.reconciliation.created is True
    assert second.reconciliation.created is False
    assert first.manifest.reconciliation.artifact == first.reconciliation.reference
    assert first.manifest.reconciliation.status is QualityStatus.GREEN
    assert first.manifest.accepted_content_hash == (
        first.reconciliation.artifact.accepted_content_hash
    )
    assert all(
        record.pit.provider == "tushare"
        for record in first.reconciliation.derived.result.accepted_records
    )
    assert all(
        row["provider"] == "tushare"
        for row in first.reconciliation.derived.primary.table.to_pylist()
    )


def test_amber_reconciliation_cannot_hide_under_green_quality(tmp_path: Path) -> None:
    rejected = _inputs(tmp_path / "rejected", outcome="amber")
    assert rejected.replayed.report.status is QualityStatus.AMBER

    with pytest.raises(MarketBatchIntegrityError, match="AMBER reconciliation"):
        _publish(rejected)

    assert not _silver_files(rejected.layout)

    accepted = _inputs(tmp_path / "accepted", outcome="amber")
    published = _publish(accepted, amber_quality=True)
    assert isinstance(published.manifest, ReconciledBatchManifest)
    assert published.manifest.reconciliation.status is QualityStatus.AMBER
    assert published.manifest.quality.summary.status is QualityStatus.AMBER


def test_red_reconciliation_has_no_silver_side_effect(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path, outcome="red")
    assert inputs.replayed.report.status is QualityStatus.RED

    with pytest.raises(MarketBatchIntegrityError, match="RED daily-bar reconciliation"):
        _publish(inputs)

    assert not _silver_files(inputs.layout)


def test_no_opt_in_retains_v2_and_has_no_reconciliation(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)

    published = publish_market_batch(
        layout=inputs.layout,
        spec=DAILY_BAR_SPEC,
        table=inputs.replayed.primary.table,
        quality_report=_quality(),
        context=_context(inputs, reconciled=False),
    )

    assert type(published.manifest) is not ReconciledBatchManifest
    assert published.manifest.format_version == "partitioned-batch-manifest.v2"
    assert published.reconciliation is None
    assert not (inputs.layout.silver / "_metadata/dataset=daily_bar/reconciliations").exists()


@pytest.mark.parametrize("attack", ("missing", "swapped"))
def test_reconciliation_role_splices_fail_before_silver_write(
    tmp_path: Path,
    attack: str,
) -> None:
    inputs = _inputs(tmp_path)
    context = _context(inputs)
    if attack == "missing":
        context = replace(context, reconciliation_secondary_run_id="missing-run")
        message = "exactly cover source_runs"
    else:
        context = replace(
            context,
            primary_run_id=inputs.secondary_run_id,
            reconciliation_secondary_run_id=inputs.primary_run_id,
        )
        message = "primary run must be provided by tushare"

    with pytest.raises(MarketBatchStorageError, match=message):
        publish_market_batch(
            layout=inputs.layout,
            spec=DAILY_BAR_SPEC,
            table=inputs.replayed.primary.table,
            quality_report=_quality(),
            context=context,
        )

    assert not _silver_files(inputs.layout)


def test_tampered_reconciliation_artifact_breaks_trusted_readback(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    published = _publish(inputs)
    assert published.reconciliation is not None
    published.reconciliation.path.write_bytes(
        published.reconciliation.path.read_bytes() + b"tamper"
    )

    with pytest.raises(MarketDatasetReplayIntegrityError, match=r"reconciliation|checksum"):
        verify_market_batch_reconciliation(
            inputs.layout.root,
            spec=DAILY_BAR_SPEC,
            batch_reference=published.reference,
            manifest=published.manifest,
            bronze_results=published.bronze_results,
            expected_universe=published.expected_universe,
            supplied_table=inputs.replayed.primary.table,
        )
