from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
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
from ashare_decision_engine.data.expected_universe import (
    ExpectedUniverseSnapshot,
    _create_manifest_attested_snapshot,
)
from ashare_decision_engine.data.normalizers import (
    TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.storage.bronze import (
    LoadedBronzeResult,
    load_bronze_result,
    publish_bronze_result,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestQualitySummary
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
)
from ashare_decision_engine.storage.market_normalization import (
    MarketNormalizationIntegrityError,
    ReplayedMarketNormalization,
    derive_primary_market_normalization,
    verify_market_batch_normalization,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    BatchScope,
    ManifestRef,
    PartitionKey,
    QualityEvidence,
)

TRADE_DATE = date(2026, 9, 1)
OBSERVED_AT = datetime(2026, 9, 1, 8, 30, tzinfo=UTC)
CREATED_AT = OBSERVED_AT + timedelta(minutes=30)
SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class Case:
    dataset: DatasetName
    spec: MarketDatasetSpec
    version: str
    source_schema_version: str
    row: dict[str, object]
    symbol: str


CASES = (
    Case(
        dataset=DatasetName.DAILY_BAR,
        spec=DAILY_BAR_SPEC,
        version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
        source_schema_version="tushare.daily.unadjusted.source.v1",
        row={
            "ts_code": "600000.SH",
            "trade_date": "20260901",
            "open": "10.10",
            "high": "10.80",
            "low": "9.90",
            "close": "10.50",
            "pre_close": "10.00",
            "vol": "525152.77",
            "amount": "546159.0",
        },
        symbol="600000.SH",
    ),
    Case(
        dataset=DatasetName.DAILY_INDICATOR,
        spec=DAILY_INDICATOR_SPEC,
        version=TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
        source_schema_version="tushare.daily_basic.source.v1",
        row={
            "ts_code": "600000.SH",
            "trade_date": "20260901",
            "turnover_rate": "1.25",
            "turnover_rate_f": "1.50",
            "volume_ratio": "0.80",
            "pe_ttm": "12.50",
            "pb": "1.20",
            "ps_ttm": "2.10",
            "dv_ttm": "0.55",
            "total_share": "10000",
            "float_share": "8000",
            "free_share": "6000",
            "total_mv": "123456.789",
            "circ_mv": "98765.4321",
        },
        symbol="600000.SH",
    ),
    Case(
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        spec=ADJUSTMENT_FACTOR_SPEC,
        version=TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
        source_schema_version="tushare.adj_factor.source.v1",
        row={
            "ts_code": "000001.SZ",
            "trade_date": "20260901",
            "adj_factor": "108.031",
        },
        symbol="000001.SZ",
    ),
    Case(
        dataset=DatasetName.SUSPENSION,
        spec=SUSPENSION_SPEC,
        version=TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
        source_schema_version="tushare.suspend_d.source.v1",
        row={
            "ts_code": "600000.SH",
            "trade_date": "20260901",
            "suspend_timing": None,
            "suspend_type": "S",
        },
        symbol="600000.SH",
    ),
)


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _result(
    case: Case,
    *,
    run_id: str = "run-primary",
    rows: tuple[dict[str, object], ...] | None = None,
    symbols: tuple[str, ...] | None = None,
    start_date: date = TRADE_DATE,
    end_date: date = TRADE_DATE,
    options: dict[str, object] | None = None,
) -> ProviderResult:
    actual_rows = (dict(case.row),) if rows is None else rows
    request = DataRequest(
        dataset=case.dataset,
        request_id=run_id,
        start_date=start_date,
        end_date=end_date,
        symbols=(case.symbol,) if symbols is None else symbols,
        options={} if options is None else options,
    )
    return ProviderResult(
        provider="tushare",
        dataset=case.dataset,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=OBSERVED_AT,
        source_columns=tuple(case.row),
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if actual_rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=actual_rows,
        request_id=run_id,
        source_schema_version=case.source_schema_version,
    )


def _load(layout: LakeLayout, result: ProviderResult) -> LoadedBronzeResult:
    published = publish_bronze_result(layout=layout, result=result)
    return load_bronze_result(layout.root, published.reference)


def _scope(
    symbols: tuple[str, ...],
    *,
    full: bool = False,
) -> BatchScope:
    universe_ref = (
        ManifestRef(
            path=(
                f"_metadata/expected-universe/snapshots/snapshot_sha256={'e' * 64}/snapshot.json"
            ),
            sha256="e" * 64,
        )
        if full
        else None
    )
    return BatchScope(
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        affected_partitions=(PartitionKey(year=2026, month=9),),
        expected_universe_snapshot=universe_ref,
        symbols=() if full else symbols,
        full_expected_universe=full,
    )


def _derive(
    case: Case,
    loaded: LoadedBronzeResult,
    *,
    scope: BatchScope | None = None,
    version: str | None = None,
    bronze_results: tuple[LoadedBronzeResult, ...] | None = None,
) -> ReplayedMarketNormalization:
    return derive_primary_market_normalization(
        spec=case.spec,
        normalizer_version=case.version if version is None else version,
        primary_run_id=loaded.result.request_id,
        source_runs=(loaded.source_lineage,),
        bronze_results=(loaded,) if bronze_results is None else bronze_results,
        scope=_scope((case.symbol,)) if scope is None else scope,
        expected_universe=None,
    )


def _quality(case: Case, *, observed: int, accepted: int, rejected: int = 0) -> QualityEvidence:
    digest = "a" * 64
    return QualityEvidence(
        summary=ManifestQualitySummary(
            status=QualityStatus.GREEN,
            warning_count=0,
            error_count=0,
            issue_codes=(),
        ),
        report=ManifestRef(
            path=(
                f"_metadata/dataset={case.dataset.value}/quality/report_sha256={digest}/report.json"
            ),
            sha256=digest,
        ),
        expected_rows=observed,
        observed_rows=observed,
        accepted_rows=accepted,
        rejected_rows=rejected,
    )


def _manifest(
    case: Case,
    loaded: LoadedBronzeResult,
    replayed: ReplayedMarketNormalization,
    *,
    accepted_content_hash: str | None = None,
    quality: QualityEvidence | None = None,
) -> tuple[BatchManifest, ManifestRef]:
    manifest = BatchManifest(
        format_version="partitioned-batch-manifest.v2",
        dataset=case.dataset,
        table=case.spec.table,
        schema_version=case.spec.schema_version,
        normalizer_version=case.version,
        canonical_schema_fingerprint=case.spec.schema_fingerprint,
        created_at=CREATED_AT,
        source_runs=(loaded.source_lineage,),
        parent_dataset_version=None,
        scope=_scope((case.symbol,)),
        quality=(
            _quality(
                case,
                observed=replayed.observed_rows,
                accepted=replayed.table.num_rows,
            )
            if quality is None
            else quality
        ),
        daily_completeness=None,
        accepted_content_hash=(
            replayed.accepted_content_hash
            if accepted_content_hash is None
            else accepted_content_hash
        ),
        code_commit="commit-abc",
        config_hash="config-abc",
    )
    reference = ManifestRef(
        path=(
            f"_metadata/dataset={case.dataset.value}/batches/"
            f"run_id={loaded.result.request_id}/manifest.json"
        ),
        sha256=manifest.batch_version,
    )
    return manifest, reference


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.dataset.value)
def test_all_four_immutable_profiles_replay_exact_primary_bronze(
    tmp_path: Path,
    case: Case,
) -> None:
    loaded = _load(_layout(tmp_path), _result(case))

    replayed = _derive(case, loaded)

    assert replayed.primary_run_id == "run-primary"
    assert replayed.primary_source == loaded
    assert replayed.observed_rows == 1
    assert replayed.table.num_rows == 1
    assert replayed.outcome == "success"
    pit = replayed.table.column("pit").to_pylist()[0]
    assert pit["observed_at"] == OBSERVED_AT
    assert pit["ingested_at"] == OBSERVED_AT


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.dataset.value)
def test_batch_verification_binds_path_quality_hash_and_supplied_table(
    tmp_path: Path,
    case: Case,
) -> None:
    loaded = _load(_layout(tmp_path), _result(case))
    replayed = _derive(case, loaded)
    manifest, reference = _manifest(case, loaded, replayed)

    verified = verify_market_batch_normalization(
        spec=case.spec,
        batch_reference=reference,
        manifest=manifest,
        bronze_results=(loaded,),
        expected_universe=None,
        supplied_table=replayed.table,
    )

    assert verified == replayed


def test_unknown_version_and_cross_dataset_version_fail_closed(tmp_path: Path) -> None:
    case = CASES[0]
    loaded = _load(_layout(tmp_path), _result(case))

    with pytest.raises(MarketNormalizationIntegrityError, match="unknown immutable"):
        _derive(case, loaded, version="daily_bar.normalizer.v1")
    with pytest.raises(MarketNormalizationIntegrityError, match="not registered"):
        derive_primary_market_normalization(
            spec=DAILY_INDICATOR_SPEC,
            normalizer_version=case.version,
            primary_run_id="run-primary",
            source_runs=(loaded.source_lineage,),
            bronze_results=(loaded,),
            scope=_scope((case.symbol,)),
            expected_universe=None,
        )


def test_exact_bronze_coverage_and_primary_only_selection(tmp_path: Path) -> None:
    case = CASES[0]
    layout = _layout(tmp_path)
    primary = _load(layout, _result(case))
    supporting = _load(layout, _result(case, run_id="run-supporting"))
    source_runs = tuple(
        sorted((primary.source_lineage, supporting.source_lineage), key=lambda x: x.sort_key)
    )

    replayed = derive_primary_market_normalization(
        spec=case.spec,
        normalizer_version=case.version,
        primary_run_id="run-primary",
        source_runs=source_runs,
        bronze_results=(supporting, primary),
        scope=_scope((case.symbol,)),
        expected_universe=None,
    )
    assert replayed.table.num_rows == 1
    assert replayed.primary_source == primary

    with pytest.raises(MarketNormalizationIntegrityError, match="exactly cover"):
        derive_primary_market_normalization(
            spec=case.spec,
            normalizer_version=case.version,
            primary_run_id="run-primary",
            source_runs=source_runs,
            bronze_results=(primary,),
            scope=_scope((case.symbol,)),
            expected_universe=None,
        )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"start_date": date(2026, 8, 31)}, "request dates"),
        ({"symbols": ("600001.SH",)}, "symbols"),
        ({"options": {"adjust": "qfq"}}, "empty provider options"),
    ],
)
def test_raw_request_scope_cannot_be_laundered(
    tmp_path: Path,
    change: dict[str, Any],
    message: str,
) -> None:
    case = CASES[0]
    loaded = _load(_layout(tmp_path), _result(case, **change))

    with pytest.raises(MarketNormalizationIntegrityError, match=message):
        _derive(case, loaded)


def test_duplicate_primary_rows_and_empty_daily_are_not_success(tmp_path: Path) -> None:
    case = CASES[0]
    layout = _layout(tmp_path)
    duplicate = _load(
        layout,
        _result(case, rows=(dict(case.row), dict(case.row)), run_id="run-duplicate"),
    )
    empty = _load(layout, _result(case, rows=(), run_id="run-empty"))

    with pytest.raises(MarketNormalizationIntegrityError, match="DUPLICATE_PRIMARY_KEY"):
        derive_primary_market_normalization(
            spec=case.spec,
            normalizer_version=case.version,
            primary_run_id="run-duplicate",
            source_runs=(duplicate.source_lineage,),
            bronze_results=(duplicate,),
            scope=_scope((case.symbol,)),
            expected_universe=None,
        )
    with pytest.raises(MarketNormalizationIntegrityError, match="must contain at least one row"):
        derive_primary_market_normalization(
            spec=case.spec,
            normalizer_version=case.version,
            primary_run_id="run-empty",
            source_runs=(empty.source_lineage,),
            bronze_results=(empty,),
            scope=_scope((case.symbol,)),
            expected_universe=None,
        )


def test_batch_reference_hash_content_and_quality_attestations_fail_closed(tmp_path: Path) -> None:
    case = CASES[0]
    loaded = _load(_layout(tmp_path), _result(case))
    replayed = _derive(case, loaded)
    manifest, reference = _manifest(case, loaded, replayed)

    bad_path = ManifestRef(
        path=f"_metadata/dataset={case.dataset.value}/batches/elsewhere/manifest.json",
        sha256=reference.sha256,
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="primary run_id"):
        verify_market_batch_normalization(
            spec=case.spec,
            batch_reference=bad_path,
            manifest=manifest,
            bronze_results=(loaded,),
            expected_universe=None,
        )

    bad_hash_manifest, bad_hash_ref = _manifest(
        case,
        loaded,
        replayed,
        accepted_content_hash="f" * 64,
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="accepted_content_hash"):
        verify_market_batch_normalization(
            spec=case.spec,
            batch_reference=bad_hash_ref,
            manifest=bad_hash_manifest,
            bronze_results=(loaded,),
            expected_universe=None,
        )

    bad_quality = _quality(case, observed=2, accepted=1, rejected=1)
    bad_quality_manifest, bad_quality_ref = _manifest(
        case,
        loaded,
        replayed,
        quality=bad_quality,
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="observed_rows"):
        verify_market_batch_normalization(
            spec=case.spec,
            batch_reference=bad_quality_ref,
            manifest=bad_quality_manifest,
            bronze_results=(loaded,),
            expected_universe=None,
        )


def test_red_quality_can_describe_an_exact_successful_normalization(tmp_path: Path) -> None:
    case = CASES[0]
    loaded = _load(_layout(tmp_path), _result(case))
    replayed = _derive(case, loaded)
    ordinary = _quality(case, observed=1, accepted=1)
    red_quality = QualityEvidence(
        summary=ManifestQualitySummary(
            status=QualityStatus.RED,
            warning_count=0,
            error_count=1,
            issue_codes=("fixture.error",),
        ),
        report=ordinary.report,
        expected_rows=ordinary.expected_rows,
        observed_rows=ordinary.observed_rows,
        accepted_rows=ordinary.accepted_rows,
        rejected_rows=ordinary.rejected_rows,
    )
    manifest, reference = _manifest(case, loaded, replayed, quality=red_quality)

    verified = verify_market_batch_normalization(
        spec=case.spec,
        batch_reference=reference,
        manifest=manifest,
        bronze_results=(loaded,),
        expected_universe=None,
        supplied_table=replayed.table,
    )

    assert verified.outcome == "success"


def test_supplied_table_must_equal_replayed_normalization(tmp_path: Path) -> None:
    case = CASES[0]
    layout = _layout(tmp_path)
    loaded = _load(layout, _result(case))
    replayed = _derive(case, loaded)
    manifest, reference = _manifest(case, loaded, replayed)
    changed_result = _load(
        layout,
        _result(
            case,
            run_id="run-changed",
            rows=({**case.row, "close": "10.60"},),
        ),
    )
    changed_table = derive_primary_market_normalization(
        spec=case.spec,
        normalizer_version=case.version,
        primary_run_id="run-changed",
        source_runs=(changed_result.source_lineage,),
        bronze_results=(changed_result,),
        scope=_scope((case.symbol,)),
        expected_universe=None,
    ).table

    with pytest.raises(MarketNormalizationIntegrityError, match="content hash/lineage differs"):
        verify_market_batch_normalization(
            spec=case.spec,
            batch_reference=reference,
            manifest=manifest,
            bronze_results=(loaded,),
            expected_universe=None,
            supplied_table=changed_table,
        )


def _expected_universe(symbol: str) -> ExpectedUniverseSnapshot:
    security_observed = datetime(2020, 1, 1, 1, tzinfo=UTC)
    record = SecurityMasterRecord(
        symbol=symbol,
        provider_symbols=(ProviderSymbol(provider="fixture", symbol=symbol),),
        exchange=Exchange.SSE,
        board=Board.MAIN,
        list_date=date(2020, 1, 1),
        effective_name="测试证券",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=RiskWarningStatus.NORMAL,
        lot_size=100,
        effective_from=date(2020, 1, 1),
        pit=PITMetadata(
            event_time=datetime(2020, 1, 1, tzinfo=UTC),
            available_at=security_observed,
            observed_at=security_observed,
            ingested_at=security_observed,
            provider="fixture",
            ingestion_run_id="security-run",
        ),
    )
    return _create_manifest_attested_snapshot(
        decision_time=datetime.combine(TRADE_DATE, time(15, 10), tzinfo=SHANGHAI),
        trade_date=TRADE_DATE,
        requested_exchanges=(Exchange.SSE,),
        covered_exchanges=(Exchange.SSE,),
        unsupported_exchanges=(),
        open_exchanges=(Exchange.SSE,),
        security_master_version="1" * 64,
        calendar_version="2" * 64,
        records=(record,),
        security_master_manifest_sha256="3" * 64,
        calendar_manifest_sha256="4" * 64,
    )


def test_full_universe_requires_empty_request_and_manifest_attested_membership(
    tmp_path: Path,
) -> None:
    case = CASES[0]
    scope = _scope((), full=True)
    layout = _layout(tmp_path)
    loaded = _load(layout, _result(case, symbols=()))
    snapshot = _expected_universe(case.symbol)

    replayed = derive_primary_market_normalization(
        spec=case.spec,
        normalizer_version=case.version,
        primary_run_id="run-primary",
        source_runs=(loaded.source_lineage,),
        bronze_results=(loaded,),
        scope=scope,
        expected_universe=snapshot,
    )
    assert replayed.table.num_rows == 1

    outside = _load(
        layout,
        _result(
            case,
            run_id="run-outside",
            rows=({**case.row, "ts_code": "600001.SH"},),
            symbols=(),
        ),
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="declared universe"):
        derive_primary_market_normalization(
            spec=case.spec,
            normalizer_version=case.version,
            primary_run_id="run-outside",
            source_runs=(outside.source_lineage,),
            bronze_results=(outside,),
            scope=scope,
            expected_universe=snapshot,
        )


def test_suspension_empty_is_the_only_explicit_empty_success(tmp_path: Path) -> None:
    case = CASES[-1]
    loaded = _load(_layout(tmp_path), _result(case, rows=()))

    replayed = _derive(case, loaded)

    assert replayed.observed_rows == 0
    assert replayed.table.num_rows == 0
    assert isinstance(replayed.table, pa.Table)
