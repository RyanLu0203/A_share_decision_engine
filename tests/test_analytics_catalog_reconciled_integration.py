from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal

import pyarrow as pa
import pyarrow.parquet as pq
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
    TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_COLUMNS,
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    normalize_tushare_adjustment_factors,
    normalize_tushare_daily_bars,
)
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
    QualityStatus,
)
from ashare_decision_engine.features.adjusted_returns import (
    AdjustedReturnStatus,
    derive_factor_adjusted_daily_returns,
)
from ashare_decision_engine.storage import analytics_catalog as catalog_module
from ashare_decision_engine.storage.analytics_catalog import (
    AnalyticsCatalogIntegrityError,
    MarketHeadBinding,
    open_verified_market_catalog,
)
from ashare_decision_engine.storage.bronze import publish_bronze_result
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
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
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    DatasetOperation,
    PartitionKey,
    ReconciledBatchManifest,
)

_START_DATE = date(2026, 8, 31)
_TRADE_DATE = date(2026, 9, 1)
_OBSERVED_AT = datetime(2026, 9, 1, 7, 10, tzinfo=UTC)
_FACTOR_OBSERVED_AT = datetime(2026, 9, 1, 7, 20, tzinfo=UTC)
_BATCH_CREATED_AT = datetime(2026, 9, 1, 8, tzinfo=UTC)
_DECISION_TIME = _BATCH_CREATED_AT + timedelta(hours=3)
_PRIOR_PARTITION = PartitionKey(year=2026, month=8)
_TRADE_PARTITION = PartitionKey(year=2026, month=9)
_PARTITIONS = (
    _PRIOR_PARTITION,
    _TRADE_PARTITION,
)
_SYMBOLS = ("000001.SZ", "600000.SH")
_PRIMARY_RUN_ID = "catalog-v3-primary"
_SECONDARY_RUN_ID = "catalog-v3-secondary"
_FACTOR_RUN_ID = "catalog-factor-primary"
_PRIOR_BAR_RUN_ID = "catalog-prior-daily-primary"

_PRIMARY_ROWS: tuple[dict[str, object], ...] = (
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

_PRIOR_BAR_ROWS: tuple[dict[str, object], ...] = (
    {
        "ts_code": "600000.SH",
        "trade_date": "20260831",
        "open": "9.80",
        "high": "10.20",
        "low": "9.70",
        "close": "10.00",
        "pre_close": "9.80",
        "vol": "900",
        "amount": "900",
    },
)

_FACTOR_ROWS: tuple[dict[str, object], ...] = (
    {
        "ts_code": "600000.SH",
        "trade_date": "20260831",
        "adj_factor": "1.000000000000",
    },
    {
        "ts_code": "600000.SH",
        "trade_date": "20260901",
        "adj_factor": "1.100000000000",
    },
    {
        "ts_code": "000001.SZ",
        "trade_date": "20260901",
        "adj_factor": "108.031000000000",
    },
)

# Deliberately omits 000001.SZ.  The cross-check is therefore AMBER, while
# both accepted canonical rows must continue to come only from Tushare.
_SECONDARY_ROWS: tuple[dict[str, object], ...] = (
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
)


@dataclass(frozen=True, slots=True)
class _ReconciledCatalogChain:
    layout: LakeLayout
    table: pa.Table
    batch: PublishedMarketBatch
    materialized: MaterializedMarketBatchCommit
    secondary_payload: Path

    @property
    def binding(self) -> MarketHeadBinding:
        return MarketHeadBinding(
            dataset=DatasetName.DAILY_BAR,
            reference=self.materialized.commit.ref,
        )


def _provider_result(
    *,
    provider: Literal["tushare", "baostock"],
    run_id: str,
) -> ProviderResult:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=_TRADE_DATE,
        end_date=_TRADE_DATE,
        symbols=_SYMBOLS,
        options=({} if provider == "tushare" else {"frequency": "d", "adjustflag": "3"}),
    )
    rows = _PRIMARY_ROWS if provider == "tushare" else _SECONDARY_ROWS
    return ProviderResult(
        provider=provider,
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=_OBSERVED_AT,
        source_columns=(
            tuple(TUSHARE_DAILY_COLUMNS) if provider == "tushare" else tuple(BAOSTOCK_DAILY_COLUMNS)
        ),
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=rows,
        request_id=run_id,
        source_schema_version=(
            "tushare.daily.unadjusted.source.v1"
            if provider == "tushare"
            else BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION
        ),
    )


def _amber_quality() -> QualityReport:
    return QualityReport(
        dataset=DatasetName.DAILY_BAR,
        row_count=len(_PRIMARY_ROWS),
        issues=(
            QualityIssue(
                code="reconciliation.secondary_missing",
                severity=QualitySeverity.WARNING,
                message="BaoStock did not cover every primary row",
            ),
        ),
    )


def _publish_chain(tmp_path: Path) -> _ReconciledCatalogChain:
    layout = LakeLayout(
        root=tmp_path / "lake",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "lake/state/state.sqlite3",
    )
    primary = publish_bronze_result(
        layout=layout,
        result=_provider_result(provider="tushare", run_id=_PRIMARY_RUN_ID),
    )
    secondary = publish_bronze_result(
        layout=layout,
        result=_provider_result(provider="baostock", run_id=_SECONDARY_RUN_ID),
    )
    source_runs = tuple(
        sorted(
            (primary.source_lineage, secondary.source_lineage),
            key=lambda source: source.sort_key,
        )
    )
    table = market_records_to_arrow_table(
        normalize_tushare_daily_bars(primary.result).records,
        spec=DAILY_BAR_SPEC,
    )
    batch = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=_amber_quality(),
        context=MarketBatchWriteContext(
            normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
            created_at=_BATCH_CREATED_AT,
            source_runs=source_runs,
            primary_run_id=_PRIMARY_RUN_ID,
            parent_dataset_version=None,
            scope=BatchScope(
                start_date=_TRADE_DATE,
                end_date=_TRADE_DATE,
                affected_partitions=(_TRADE_PARTITION,),
                expected_universe_snapshot=None,
                symbols=_SYMBOLS,
                full_expected_universe=False,
            ),
            daily_completeness=None,
            expected_rows=len(_PRIMARY_ROWS),
            code_commit="catalog-v3-integration",
            config_hash="catalog-v3-integration-config",
            reconciliation_secondary_run_id=_SECONDARY_RUN_ID,
        ),
    )
    materialized = materialize_market_batch_commit(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        batch=batch,
        accepted_table=table,
        operation=DatasetOperation.APPEND,
        partition_quality_reports={
            _TRADE_PARTITION: QualityReport(
                dataset=DatasetName.DAILY_BAR,
                row_count=len(_PRIMARY_ROWS),
            ),
        },
        commit_quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=len(_PRIMARY_ROWS),
        ),
        partition_created_at=_BATCH_CREATED_AT + timedelta(hours=1),
        commit_created_at=_BATCH_CREATED_AT + timedelta(hours=2),
    )
    return _ReconciledCatalogChain(
        layout=layout,
        table=table,
        batch=batch,
        materialized=materialized,
        secondary_payload=secondary.payload_path,
    )


def _extend_daily_chain_with_prior_bar(
    chain: _ReconciledCatalogChain,
) -> MaterializedMarketBatchCommit:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=_PRIOR_BAR_RUN_ID,
        start_date=_START_DATE,
        end_date=_START_DATE,
        symbols=("600000.SH",),
    )
    provider_result = ProviderResult(
        provider="tushare",
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=_OBSERVED_AT,
        source_columns=tuple(TUSHARE_DAILY_COLUMNS),
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=_PRIOR_BAR_ROWS,
        request_id=_PRIOR_BAR_RUN_ID,
        source_schema_version="tushare.daily.unadjusted.source.v1",
    )
    bronze = publish_bronze_result(layout=chain.layout, result=provider_result)
    table = market_records_to_arrow_table(
        normalize_tushare_daily_bars(bronze.result).records,
        spec=DAILY_BAR_SPEC,
    )
    batch = publish_market_batch(
        layout=chain.layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=len(_PRIOR_BAR_ROWS),
        ),
        context=MarketBatchWriteContext(
            normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
            created_at=_BATCH_CREATED_AT + timedelta(hours=2, minutes=10),
            source_runs=(bronze.source_lineage,),
            primary_run_id=_PRIOR_BAR_RUN_ID,
            parent_dataset_version=chain.materialized.commit.ref.sha256,
            scope=BatchScope(
                start_date=_START_DATE,
                end_date=_START_DATE,
                affected_partitions=(_PRIOR_PARTITION,),
                expected_universe_snapshot=None,
                symbols=("600000.SH",),
                full_expected_universe=False,
            ),
            daily_completeness=None,
            expected_rows=len(_PRIOR_BAR_ROWS),
            code_commit="catalog-prior-daily-integration",
            config_hash="catalog-prior-daily-integration-config",
        ),
    )
    return materialize_market_batch_commit(
        layout=chain.layout,
        spec=DAILY_BAR_SPEC,
        batch=batch,
        accepted_table=table,
        operation=DatasetOperation.APPEND,
        partition_quality_reports={
            _PRIOR_PARTITION: QualityReport(
                dataset=DatasetName.DAILY_BAR,
                row_count=len(_PRIOR_BAR_ROWS),
            ),
        },
        commit_quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=len(_PRIMARY_ROWS) + len(_PRIOR_BAR_ROWS),
        ),
        partition_created_at=_BATCH_CREATED_AT + timedelta(hours=2, minutes=20),
        commit_created_at=_BATCH_CREATED_AT + timedelta(hours=2, minutes=30),
    )


def _publish_adjustment_factor_chain(
    layout: LakeLayout,
) -> MaterializedMarketBatchCommit:
    request = DataRequest(
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        request_id=_FACTOR_RUN_ID,
        start_date=_START_DATE,
        end_date=_TRADE_DATE,
        symbols=_SYMBOLS,
    )
    provider_result = ProviderResult(
        provider="tushare",
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=_FACTOR_OBSERVED_AT,
        source_columns=tuple(_FACTOR_ROWS[0]),
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=_FACTOR_ROWS,
        request_id=_FACTOR_RUN_ID,
        source_schema_version="tushare.adj_factor.source.v1",
    )
    bronze = publish_bronze_result(layout=layout, result=provider_result)
    table = market_records_to_arrow_table(
        normalize_tushare_adjustment_factors(bronze.result).records,
        spec=ADJUSTMENT_FACTOR_SPEC,
    )
    batch = publish_market_batch(
        layout=layout,
        spec=ADJUSTMENT_FACTOR_SPEC,
        table=table,
        quality_report=QualityReport(
            dataset=DatasetName.ADJUSTMENT_FACTOR,
            row_count=len(_FACTOR_ROWS),
        ),
        context=MarketBatchWriteContext(
            normalizer_version=TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
            created_at=_BATCH_CREATED_AT + timedelta(minutes=5),
            source_runs=(bronze.source_lineage,),
            primary_run_id=_FACTOR_RUN_ID,
            parent_dataset_version=None,
            scope=BatchScope(
                start_date=_START_DATE,
                end_date=_TRADE_DATE,
                affected_partitions=_PARTITIONS,
                expected_universe_snapshot=None,
                symbols=_SYMBOLS,
                full_expected_universe=False,
            ),
            daily_completeness=None,
            expected_rows=len(_FACTOR_ROWS),
            code_commit="catalog-factor-integration",
            config_hash="catalog-factor-integration-config",
        ),
    )
    return materialize_market_batch_commit(
        layout=layout,
        spec=ADJUSTMENT_FACTOR_SPEC,
        batch=batch,
        accepted_table=table,
        operation=DatasetOperation.APPEND,
        partition_quality_reports={
            _PARTITIONS[0]: QualityReport(
                dataset=DatasetName.ADJUSTMENT_FACTOR,
                row_count=1,
            ),
            _PARTITIONS[1]: QualityReport(
                dataset=DatasetName.ADJUSTMENT_FACTOR,
                row_count=len(_FACTOR_ROWS) - 1,
            ),
        },
        commit_quality_report=QualityReport(
            dataset=DatasetName.ADJUSTMENT_FACTOR,
            row_count=len(_FACTOR_ROWS),
        ),
        partition_created_at=_BATCH_CREATED_AT + timedelta(hours=1, minutes=5),
        commit_created_at=_BATCH_CREATED_AT + timedelta(hours=2, minutes=5),
    )


def test_real_v3_amber_head_is_primary_only_and_manifest_pinned(
    tmp_path: Path,
) -> None:
    chain = _publish_chain(tmp_path)
    assert isinstance(chain.batch.manifest, ReconciledBatchManifest)
    assert chain.batch.manifest.format_version == "partitioned-batch-manifest.v3"
    assert chain.batch.manifest.reconciliation.status is QualityStatus.AMBER

    rogue = chain.layout.silver / "rogue" / "unreferenced-daily-bars.parquet"
    rogue.parent.mkdir(parents=True)
    pq.write_table(chain.table.slice(0, 1), rogue)
    paths_before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}

    with open_verified_market_catalog(
        chain.layout.root,
        (chain.binding,),
        decision_time=_DECISION_TIME,
    ) as catalog:
        table = catalog.table_arrow(DatasetName.DAILY_BAR)
        assert table.schema.equals(DAILY_BAR_SPEC.arrow_schema, check_metadata=True)
        assert table.num_rows == len(_PRIMARY_ROWS)
        assert set(table.column("symbol").to_pylist()) == set(_SYMBOLS)
        assert set(table.column("provider").to_pylist()) == {"tushare"}

        attestation = catalog.attestation(DatasetName.DAILY_BAR)
        assert attestation.reference == chain.binding.reference
        assert attestation.head_row_count == len(_PRIMARY_ROWS)
        assert attestation.projected_row_count == len(_PRIMARY_ROWS)
        assert attestation.commit_status is QualityStatus.GREEN
        assert attestation.reconciliation_status is QualityStatus.AMBER
        assert attestation.effective_status is QualityStatus.AMBER
        assert attestation.effective_quality_status is QualityStatus.AMBER

        selected = catalog.select_arrow(
            DatasetName.DAILY_BAR,
            columns=("symbol", "trade_date", "provider", "close"),
            start_date=_TRADE_DATE,
            end_date=_TRADE_DATE,
            symbols=("600000.SH",),
        )
        assert selected.to_pylist() == [
            {
                "symbol": "600000.SH",
                "trade_date": _TRADE_DATE,
                "provider": "tushare",
                "close": Decimal("10.500000"),
            }
        ]

    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == paths_before
    assert rogue.exists()


def test_real_verified_heads_derive_exact_factor_adjusted_return(
    tmp_path: Path,
) -> None:
    daily_chain = _publish_chain(tmp_path)
    daily_materialized = _extend_daily_chain_with_prior_bar(daily_chain)
    daily_binding = MarketHeadBinding(
        dataset=DatasetName.DAILY_BAR,
        reference=daily_materialized.commit.ref,
    )
    factor_materialized = _publish_adjustment_factor_chain(daily_chain.layout)
    factor_binding = MarketHeadBinding(
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        reference=factor_materialized.commit.ref,
    )

    with open_verified_market_catalog(
        daily_chain.layout.root,
        (factor_binding, daily_binding),
        decision_time=_DECISION_TIME,
    ) as catalog:
        result = derive_factor_adjusted_daily_returns(
            catalog,
            history_start_date=_START_DATE,
            output_start_date=_START_DATE,
            end_date=_TRADE_DATE,
            symbols=("600000.SH",),
        )

        assert result.row_count == 2
        assert result.quality_status is QualityStatus.AMBER
        assert result.daily_bar_attestation.reference == daily_binding.reference
        assert result.adjustment_factor_attestation.reference == factor_binding.reference
        assert result.daily_bar_attestation.dataset is DatasetName.DAILY_BAR
        assert result.daily_bar_attestation.head_row_count == 3
        assert result.daily_bar_attestation.projected_row_count == 3
        assert result.daily_bar_attestation.reconciliation_status is QualityStatus.AMBER
        assert (
            result.adjustment_factor_attestation.dataset
            is DatasetName.ADJUSTMENT_FACTOR
        )
        assert result.adjustment_factor_attestation.head_row_count == 3
        assert result.adjustment_factor_attestation.projected_row_count == 3
        assert result.adjustment_factor_attestation.reconciliation_status is None
        assert (
            result.daily_bar_attestation.effective_quality_status
            is QualityStatus.AMBER
        )
        assert (
            result.adjustment_factor_attestation.effective_quality_status
            is QualityStatus.GREEN
        )

        rows = result.table.to_pylist()
        assert [row["trade_date"] for row in rows] == [_START_DATE, _TRADE_DATE]
        assert [row["return_status"] for row in rows] == [
            AdjustedReturnStatus.NO_PREVIOUS_INPUT_BAR.value,
            AdjustedReturnStatus.OK.value,
        ]
        assert rows[0]["factor_adjusted_close_return"] is None
        assert rows[1]["previous_trade_date"] == _START_DATE
        assert rows[1]["close_cny"] == Decimal("10.500000")
        assert rows[1]["previous_close_cny"] == Decimal("10.000000")
        assert rows[1]["adjustment_factor"] == Decimal("1.100000000000")
        assert rows[1]["previous_adjustment_factor"] == Decimal("1.000000000000")
        assert rows[1]["factor_adjusted_close_return"] == Decimal("0.155000000000")
        assert rows[0]["event_time"] == datetime(2026, 8, 31, 7, tzinfo=UTC)
        assert rows[1]["event_time"] == datetime(2026, 9, 1, 7, tzinfo=UTC)
        for row in rows:
            assert row["available_at"] == _FACTOR_OBSERVED_AT
            assert row["observed_at"] == _FACTOR_OBSERVED_AT
            assert row["ingested_at"] == _FACTOR_OBSERVED_AT
        assert {row["price_provider"] for row in rows} == {"tushare"}
        assert {row["factor_provider"] for row in rows} == {"tushare"}
        assert "baostock" not in {
            provider
            for row in rows
            for provider in (row["price_provider"], row["factor_provider"])
        }


@pytest.mark.parametrize("dependency", ("secondary-bronze", "reconciliation"))
def test_v3_dependency_tamper_fails_before_duckdb_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dependency: Literal["secondary-bronze", "reconciliation"],
) -> None:
    chain = _publish_chain(tmp_path)
    assert chain.batch.reconciliation is not None
    target = (
        chain.secondary_payload
        if dependency == "secondary-bronze"
        else chain.batch.reconciliation.path
    )
    target.write_bytes(target.read_bytes() + b"tamper")

    duckdb_opened = False

    def track_duckdb_open() -> object:
        nonlocal duckdb_opened
        duckdb_opened = True
        raise AssertionError("DuckDB must not open before exact replay succeeds")

    monkeypatch.setattr(catalog_module, "_open_restricted_connection", track_duckdb_open)
    with (
        pytest.raises(AnalyticsCatalogIntegrityError, match="failed to verify"),
        open_verified_market_catalog(
            chain.layout.root,
            (chain.binding,),
            decision_time=_DECISION_TIME,
        ),
    ):
        pytest.fail("tampered v3 dependency must prevent catalog opening")
    assert duckdb_opened is False
