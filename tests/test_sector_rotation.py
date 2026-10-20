from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

import ashare_decision_engine.decision.sector_rotation as sector_module
from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.industry_membership import IndustryMembershipRecord
from ashare_decision_engine.data.industry_taxonomy import IndustryTaxonomyNode
from ashare_decision_engine.data.market_data import (
    AdjustmentFactorRecord,
    DailyBarRecord,
    DailyIndicatorRecord,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.decision.sector_rotation import (
    EvidenceProvenanceKind,
    MarketHeadLineage,
    OptionalEvidenceStatus,
    OptionalSectorEvidence,
    SectorComponentName,
    SectorComponentWeights,
    SectorEvidenceValue,
    SectorRotationError,
    SectorRotationLineage,
    SectorRotationPolicy,
    SectorRotationReadiness,
    SectorStage,
    build_sector_rotation_leaderboard,
    sector_rotation_policy_from_config,
)
from ashare_decision_engine.features.adjusted_returns import (
    AdjustedDailyReturnBatch,
    derive_factor_adjusted_daily_returns,
)
from ashare_decision_engine.features.market_inputs import (
    MarketFeatureInput,
    load_market_feature_input,
)
from ashare_decision_engine.storage.analytics_catalog import MarketCatalogAttestation
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

SHANGHAI = ZoneInfo("Asia/Shanghai")
DECISION_TIME = datetime(2026, 1, 8, 1, tzinfo=UTC)
END_DATE = date(2026, 1, 7)
SYMBOLS = ("000001.SZ", "000002.SZ", "600001.SH", "600002.SH")
SNAPSHOT_ID = "9" * 64


@dataclass(frozen=True, slots=True)
class _Catalog:
    decision_time: datetime
    tables: Mapping[DatasetName, pa.Table]
    attestations: Mapping[DatasetName, MarketCatalogAttestation]

    def attestation(self, dataset: DatasetName) -> MarketCatalogAttestation:
        return self.attestations[dataset]

    def table_arrow(self, dataset: DatasetName) -> pa.Table:
        return self.tables[dataset]

    def view_name(self, dataset: DatasetName) -> str:
        return {
            DatasetName.ADJUSTMENT_FACTOR: "market_adjustment_factor",
            DatasetName.DAILY_BAR: "market_daily_bar",
            DatasetName.DAILY_INDICATOR: "market_daily_indicator",
        }[dataset]


@dataclass(frozen=True, slots=True)
class _Inputs:
    layout: LakeLayout
    adjusted_returns: AdjustedDailyReturnBatch
    daily_bars: MarketFeatureInput
    daily_indicators: MarketFeatureInput
    closure: sector_module._TrustedDecisionClosure


def _sha(character: str) -> str:
    return character * 64


def _exchange(symbol: str) -> Exchange:
    return Exchange.SSE if symbol.endswith(".SH") else Exchange.SZSE


def _market_pit(trade_date: date, dataset: DatasetName) -> PITMetadata:
    local_time = time() if dataset is DatasetName.ADJUSTMENT_FACTOR else time(15)
    event_time = datetime.combine(trade_date, local_time, tzinfo=SHANGHAI).astimezone(UTC)
    return PITMetadata(
        event_time=event_time,
        available_at=event_time + timedelta(minutes=1),
        observed_at=event_time + timedelta(minutes=2),
        ingested_at=event_time + timedelta(minutes=3),
        provider="tushare",
        source_record_id=f"{dataset.value}-{trade_date.isoformat()}",
        source_updated_at=None,
        revision_id=None,
        ingestion_run_id=f"run-{dataset.value}",
    )


def _reference(dataset: DatasetName, character: str) -> ManifestRef:
    digest = _sha(character)
    return ManifestRef(
        path=(f"_metadata/dataset={dataset.value}/commits/dataset_version={digest}/manifest.json"),
        sha256=digest,
    )


def _schema_fingerprint(dataset: DatasetName) -> str:
    return {
        DatasetName.ADJUSTMENT_FACTOR: ADJUSTMENT_FACTOR_SPEC.schema_fingerprint,
        DatasetName.DAILY_BAR: DAILY_BAR_SPEC.schema_fingerprint,
        DatasetName.DAILY_INDICATOR: DAILY_INDICATOR_SPEC.schema_fingerprint,
        DatasetName.SUSPENSION: SUSPENSION_SPEC.schema_fingerprint,
    }[dataset]


def _schema_version(dataset: DatasetName) -> str:
    return {
        DatasetName.ADJUSTMENT_FACTOR: ADJUSTMENT_FACTOR_SPEC.schema_version,
        DatasetName.DAILY_BAR: DAILY_BAR_SPEC.schema_version,
        DatasetName.DAILY_INDICATOR: DAILY_INDICATOR_SPEC.schema_version,
        DatasetName.SUSPENSION: SUSPENSION_SPEC.schema_version,
    }[dataset]


def _attestation(
    dataset: DatasetName,
    table: pa.Table,
    *,
    character: str,
    quality: QualityStatus = QualityStatus.GREEN,
) -> MarketCatalogAttestation:
    reference = _reference(dataset, character)
    return MarketCatalogAttestation(
        dataset=dataset,
        reference=reference,
        dataset_version=reference.sha256,
        dataset_content_hash=_sha(character.upper().lower()),
        canonical_schema_fingerprint=_schema_fingerprint(dataset),
        commit_created_at=DECISION_TIME - timedelta(days=1),
        decision_time=DECISION_TIME,
        head_row_count=table.num_rows,
        projected_row_count=table.num_rows,
        commit_status=quality,
        partition_status=quality,
        batch_status=quality,
        reconciliation_status=None,
        effective_status=quality,
    )


def _build_market_inputs(
    tmp_path: Path,
    *,
    history_sessions: int = 6,
    shortest_horizon: int = 2,
) -> _Inputs:
    start_date = END_DATE - timedelta(days=history_sessions)
    extra_date = start_date - timedelta(days=1)
    dates = (
        extra_date,
        *(start_date + timedelta(days=index) for index in range(history_sessions + 1)),
    )
    rates = {
        "600001.SH": Decimal("0.10"),
        "600002.SH": Decimal("0.08"),
        "000001.SZ": Decimal("-0.04"),
        "000002.SZ": Decimal("-0.03"),
    }
    bars: list[DailyBarRecord] = []
    factors: list[AdjustmentFactorRecord] = []
    indicators: list[DailyIndicatorRecord] = []
    for symbol in SYMBOLS:
        prior = Decimal("10.000000")
        for index, trade_date in enumerate(dates):
            close = (
                prior
                if index == 0
                else (prior * (Decimal(1) + rates[symbol])).quantize(Decimal("0.000001"))
            )
            recent_start = END_DATE - timedelta(days=shortest_horizon - 1)
            volume = 2_000 if trade_date >= recent_start else 1_000
            bars.append(
                DailyBarRecord(
                    symbol=symbol,
                    exchange=_exchange(symbol),
                    trade_date=trade_date,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    pre_close=prior,
                    volume_shares=volume,
                    amount_cny=close * volume,
                    pit=_market_pit(trade_date, DatasetName.DAILY_BAR),
                )
            )
            factors.append(
                AdjustmentFactorRecord(
                    symbol=symbol,
                    exchange=_exchange(symbol),
                    trade_date=trade_date,
                    adjustment_factor=Decimal(1),
                    pit=_market_pit(trade_date, DatasetName.ADJUSTMENT_FACTOR),
                )
            )
            indicators.append(
                DailyIndicatorRecord(
                    symbol=symbol,
                    exchange=_exchange(symbol),
                    trade_date=trade_date,
                    turnover_rate_pct=Decimal(2 if volume == 2_000 else 1),
                    pit=_market_pit(trade_date, DatasetName.DAILY_INDICATOR),
                )
            )
            prior = close

    tables = {
        DatasetName.DAILY_BAR: market_records_to_arrow_table(bars, spec=DAILY_BAR_SPEC),
        DatasetName.ADJUSTMENT_FACTOR: market_records_to_arrow_table(
            factors,
            spec=ADJUSTMENT_FACTOR_SPEC,
        ),
        DatasetName.DAILY_INDICATOR: market_records_to_arrow_table(
            indicators,
            spec=DAILY_INDICATOR_SPEC,
        ),
    }
    characters = {
        DatasetName.ADJUSTMENT_FACTOR: "a",
        DatasetName.DAILY_BAR: "b",
        DatasetName.DAILY_INDICATOR: "c",
    }
    attestations = {
        dataset: _attestation(dataset, table, character=characters[dataset])
        for dataset, table in tables.items()
    }
    catalog = _Catalog(
        decision_time=DECISION_TIME,
        tables=tables,
        attestations=attestations,
    )
    adjusted = derive_factor_adjusted_daily_returns(
        catalog,
        history_start_date=start_date,
        output_start_date=start_date,
        end_date=END_DATE,
        symbols=SYMBOLS,
    )
    daily_bars = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_BAR,
        start_date=start_date,
        end_date=END_DATE,
        symbols=SYMBOLS,
    )
    daily_indicators = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_INDICATOR,
        start_date=start_date,
        end_date=END_DATE,
        symbols=SYMBOLS,
    )
    factors_scoped = load_market_feature_input(
        catalog,
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        start_date=start_date,
        end_date=END_DATE,
        symbols=SYMBOLS,
    )
    market_lineages = tuple(
        _lineage(
            dataset,
            attestations.get(dataset),
            projected_count=(
                {
                    DatasetName.ADJUSTMENT_FACTOR: factors_scoped.row_count,
                    DatasetName.DAILY_BAR: daily_bars.row_count,
                    DatasetName.DAILY_INDICATOR: daily_indicators.row_count,
                    DatasetName.SUSPENSION: 0,
                }[dataset]
            ),
        )
        for dataset in (
            DatasetName.ADJUSTMENT_FACTOR,
            DatasetName.DAILY_BAR,
            DatasetName.DAILY_INDICATOR,
            DatasetName.SUSPENSION,
        )
    )
    memberships = tuple(_membership(symbol) for symbol in SYMBOLS)
    nodes = (_node("BANK", "银行"), _node("TECH", "科技"))
    fake_universe = SimpleNamespace(symbols=SYMBOLS, warning_codes=())
    lineage = SectorRotationLineage(
        decision_snapshot_reference_path="snapshots/test/manifest.json",
        decision_snapshot_reference_sha256=_sha("d"),
        decision_snapshot_id=SNAPSHOT_ID,
        expected_universe_artifact_path="_metadata/expected-universe/test.json",
        expected_universe_artifact_sha256=_sha("e"),
        expected_universe_hash=_sha("f"),
        expected_universe_count=len(SYMBOLS),
        expected_universe_symbols=SYMBOLS,
        industry_sources=(
            sector_module.DatasetProjectionLineage(
                dataset=DatasetName.INDUSTRY_MEMBERSHIP,
                manifest_path="dataset=industry_membership/version=x/manifest.json",
                manifest_sha256=_sha("1"),
                dataset_version=_sha("1"),
                schema_version="industry_membership_history.v1",
                effective_quality=QualityStatus.GREEN,
                projected_row_count=len(SYMBOLS),
                projected_content_sha256=_sha("2"),
            ),
            sector_module.DatasetProjectionLineage(
                dataset=DatasetName.INDUSTRY_TAXONOMY,
                manifest_path="dataset=industry_taxonomy/version=x/manifest.json",
                manifest_sha256=_sha("3"),
                dataset_version=_sha("3"),
                schema_version="industry_taxonomy.v1",
                effective_quality=QualityStatus.GREEN,
                projected_row_count=2,
                projected_content_sha256=_sha("4"),
            ),
        ),
        market_heads=cast(
            tuple[MarketHeadLineage, MarketHeadLineage, MarketHeadLineage, MarketHeadLineage],
            market_lineages,
        ),
    )
    closure = sector_module._TrustedDecisionClosure(
        snapshot_id=SNAPSHOT_ID,
        expected_universe=cast(ExpectedUniverseSnapshot, fake_universe),
        memberships=memberships,
        taxonomy_nodes=nodes,
        market_tables={
            DatasetName.ADJUSTMENT_FACTOR: factors_scoped.table,
            DatasetName.DAILY_BAR: daily_bars.table,
            DatasetName.DAILY_INDICATOR: daily_indicators.table,
            DatasetName.SUSPENSION: pa.table({}),
        },
        reference_quality=QualityStatus.GREEN,
        lineage=lineage,
    )
    layout = LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state.sqlite3",
    )
    return _Inputs(layout, adjusted, daily_bars, daily_indicators, closure)


def _lineage(
    dataset: DatasetName,
    attestation: MarketCatalogAttestation | None,
    *,
    projected_count: int,
) -> MarketHeadLineage:
    if attestation is None:
        reference = _reference(dataset, "8")
        return MarketHeadLineage(
            dataset=dataset,  # type: ignore[arg-type]
            manifest_path=reference.path,
            manifest_sha256=reference.sha256,
            dataset_version=reference.sha256,
            dataset_content_hash=_sha("7"),
            schema_version=_schema_version(dataset),
            canonical_schema_fingerprint=_schema_fingerprint(dataset),
            commit_created_at=DECISION_TIME - timedelta(days=1),
            decision_time=DECISION_TIME,
            effective_quality=QualityStatus.GREEN,
            projected_row_count=projected_count,
            projected_content_sha256=_sha("6"),
        )
    return MarketHeadLineage(
        dataset=dataset,  # type: ignore[arg-type]
        manifest_path=attestation.reference.path,
        manifest_sha256=attestation.reference.sha256,
        dataset_version=attestation.dataset_version,
        dataset_content_hash=attestation.dataset_content_hash,
        schema_version=_schema_version(dataset),
        canonical_schema_fingerprint=attestation.canonical_schema_fingerprint,
        commit_created_at=attestation.commit_created_at,
        decision_time=attestation.decision_time,
        effective_quality=attestation.effective_quality_status,
        projected_row_count=projected_count,
        projected_content_sha256=_sha("5"),
    )


def _reference_pit() -> PITMetadata:
    event = datetime(2024, 12, 31, 16, tzinfo=UTC)
    return PITMetadata(
        event_time=event,
        available_at=event + timedelta(hours=1),
        observed_at=event + timedelta(hours=2),
        ingested_at=event + timedelta(hours=3),
        provider="licensed_taxonomy",
        source_record_id="source-record",
        source_updated_at=event + timedelta(minutes=30),
        revision_id="revision-1",
        ingestion_run_id="run-taxonomy",
    )


def _membership(symbol: str) -> IndustryMembershipRecord:
    code, name = ("BANK", "银行") if symbol.endswith(".SH") else ("TECH", "科技")
    pit = _reference_pit()
    return IndustryMembershipRecord(
        symbol=symbol,
        taxonomy="citic",
        taxonomy_version="2024",
        level=1,
        industry_code=code,
        industry_name=name,
        effective_from=date(2025, 1, 1),
        effective_to=None,
        published_at=pit.event_time + timedelta(minutes=30),
        source_document_reference=f"licensed://citic/{symbol}",
        evidence_kind="historical_effective_interval",
        pit=pit,
    )


def _node(code: str, name: str) -> IndustryTaxonomyNode:
    return IndustryTaxonomyNode(
        taxonomy="citic",
        taxonomy_version="2024",
        level=1,
        industry_code=code,
        industry_name=name,
        parent_industry_code=None,
        effective_from=date(2025, 1, 1),
        effective_to=None,
        pit=_reference_pit(),
    )


def _policy(
    *,
    relative_strength_weight: str = "0.30",
    horizons: tuple[int, ...] = (2, 4, 6),
    horizon_weights: tuple[Decimal, ...] = (
        Decimal("0.20"),
        Decimal("0.30"),
        Decimal("0.50"),
    ),
) -> SectorRotationPolicy:
    relative = Decimal(relative_strength_weight)
    breadth = Decimal("0.35") if relative == 0 else Decimal("0.20")
    trend = Decimal("0.30") if relative == 0 else Decimal("0.15")
    return SectorRotationPolicy(
        policy_version="sector-test.v1",
        taxonomy="citic",
        taxonomy_version="2024",
        industry_level=1,
        horizons=horizons,
        horizon_weights=horizon_weights,
        component_weights=SectorComponentWeights(
            relative_strength=relative,
            breadth=breadth,
            volume_and_turnover=Decimal("0.15"),
            trend_quality=trend,
            earnings_momentum=Decimal("0.10"),
            valuation=Decimal("0.05"),
            catalyst_evidence=Decimal("0.05"),
        ),
        minimum_sector_constituents=2,
        minimum_sector_coverage=Decimal("1"),
        minimum_daily_benchmark_coverage=Decimal("1"),
        maximum_stale_calendar_days=1,
        overextension_return_floor=Decimal("0.15"),
        overextension_volatility_ratio_floor=Decimal("1.50"),
        emerging_short_rs_floor=Decimal("0.01"),
        emerging_acceleration_floor=Decimal("0.01"),
        advancing_score_floor=Decimal("0.20"),
        advancing_breadth_floor=Decimal("0.60"),
        weakening_acceleration_ceiling=Decimal("-0.01"),
        weakening_breadth_ceiling=Decimal("0.45"),
        declining_score_ceiling=Decimal("-0.20"),
        declining_long_rs_ceiling=Decimal("-0.01"),
        quality_amber_confidence_multiplier=Decimal("0.80"),
        numeric_quantum=Decimal("0.000000000001"),
    )


def _unavailable_evidence() -> tuple[OptionalSectorEvidence, ...]:
    return tuple(
        OptionalSectorEvidence(
            component=component,  # type: ignore[arg-type]
            status=OptionalEvidenceStatus.UNAVAILABLE,
            evidence_version="unavailable.v1",
            provenance_kind=None,
            source_content_sha256=None,
            available_at=None,
            quality_status=None,
            values=(),
            unavailable_reason=f"{component.value.upper()}_UNAVAILABLE",
        )
        for component in (
            SectorComponentName.EARNINGS_MOMENTUM,
            SectorComponentName.VALUATION,
            SectorComponentName.CATALYST_EVIDENCE,
        )
    )


def _build(
    inputs: _Inputs,
    monkeypatch: pytest.MonkeyPatch,
    *,
    policy: SectorRotationPolicy | None = None,
    closure: sector_module._TrustedDecisionClosure | None = None,
) -> sector_module.SectorRotationLeaderboard:
    selected_closure = closure or inputs.closure
    monkeypatch.setattr(
        sector_module,
        "_validate_decision_closure",
        lambda **_: selected_closure,
    )
    return build_sector_rotation_leaderboard(
        decision_time=DECISION_TIME,
        layout=inputs.layout,
        decision_inputs=cast(Any, object()),
        expected_universe=cast(Any, object()),
        adjusted_returns=inputs.adjusted_returns,
        daily_bars=inputs.daily_bars,
        daily_indicators=inputs.daily_indicators,
        optional_evidence=_unavailable_evidence(),
        policy=policy or _policy(),
    )


def test_sector_leaderboard_is_reproducible_explainable_and_forced_degraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(tmp_path)

    first = _build(inputs, monkeypatch)
    second = _build(inputs, monkeypatch)

    assert first == second
    assert first.leaderboard_id == second.leaderboard_id
    assert first.readiness_status is SectorRotationReadiness.DEGRADED
    assert first.usage_semantics == "diagnostic_only_not_order_or_execution_authority"
    assert "HISTORICAL_SESSION_CALENDAR_UNATTESTED" in first.warnings
    assert "HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED" in first.warnings
    assert tuple(row.rank for row in first.sectors) == (1, 2)
    assert all(row.readiness_status is SectorRotationReadiness.DEGRADED for row in first.sectors)
    assert all("HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED" in row.warnings for row in first.sectors)
    assert all("HISTORICAL_SESSION_CALENDAR_UNATTESTED" in row.warnings for row in first.sectors)
    assert first.sectors[0].score >= first.sectors[1].score
    assert first.sectors[0].stage is SectorStage.EXTENDED
    assert first.sectors[0].stage_evidence.fresh_opportunity_eligible is False


def test_full_20_60_120_horizons_are_deterministic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(
        tmp_path,
        history_sessions=120,
        shortest_horizon=20,
    )
    policy = _policy(
        horizons=(20, 60, 120),
        horizon_weights=(Decimal("0.20"), Decimal("0.30"), Decimal("0.50")),
    )

    first = _build(inputs, monkeypatch, policy=policy)
    second = _build(inputs, monkeypatch, policy=policy)

    assert first == second
    assert first.leaderboard_id == second.leaderboard_id
    assert tuple(item.industry_code for item in first.sectors) == ("BANK", "TECH")
    assert tuple(item.rank for item in first.sectors) == (1, 2)
    assert all(
        tuple(horizon.sessions for horizon in item.horizons) == (20, 60, 120)
        for item in first.sectors
    )
    assert all(
        all(
            horizon.horizon_semantics
            == "last_n_observed_market_dates_unverified_against_calendar.v1"
            and horizon.observed_start_date <= horizon.observed_end_date
            for horizon in item.horizons
        )
        for item in first.sectors
    )


def test_historical_sector_constituent_minimum_is_enforced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(tmp_path)
    transition_date = END_DATE - timedelta(days=3)
    changing = next(
        item for item in inputs.closure.memberships if item.symbol == "600002.SH"
    )
    old_membership = changing.model_copy(
        update={
            "industry_code": "OTHER",
            "industry_name": "其他",
            "effective_to": transition_date,
            "source_document_reference": "licensed://citic/600002.SH/old",
        }
    )
    current_membership = changing.model_copy(
        update={
            "effective_from": transition_date,
            "source_document_reference": "licensed://citic/600002.SH/current",
        }
    )
    closure = replace(
        inputs.closure,
        memberships=(
            *tuple(
                old_membership if item is changing else item
                for item in inputs.closure.memberships
            ),
            current_membership,
        ),
        taxonomy_nodes=(*inputs.closure.taxonomy_nodes, _node("OTHER", "其他")),
    )

    with pytest.raises(SectorRotationError, match="fewer historical constituents"):
        _build(inputs, monkeypatch, closure=closure)


def test_optional_unavailable_is_not_zero_and_weights_are_renormalized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _build(_build_market_inputs(tmp_path), monkeypatch)

    for row in result.sectors:
        assert sum(component.effective_weight for component in row.components) == Decimal(1)
        unavailable = tuple(component for component in row.components if not component.available)
        assert len(unavailable) == 3
        assert all(component.raw_value is None for component in unavailable)
        assert all(component.normalized_value is None for component in unavailable)
        assert all(component.effective_weight == 0 for component in unavailable)
        assert row.confidence == Decimal("0.800000000000")


def test_amber_reference_inputs_degrade_sector_quality_and_confidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(tmp_path)
    green = _build(inputs, monkeypatch)
    amber = _build(
        inputs,
        monkeypatch,
        closure=replace(inputs.closure, reference_quality=QualityStatus.AMBER),
    )

    assert amber.quality_status is QualityStatus.AMBER
    assert "UPSTREAM_OR_OPTIONAL_QUALITY_AMBER" in amber.warnings
    assert all(row.quality_status is QualityStatus.AMBER for row in amber.sectors)
    assert all(
        amber_row.confidence < green_row.confidence
        for amber_row, green_row in zip(amber.sectors, green.sectors, strict=True)
    )


def test_raw_component_evidence_reconstructs_scores_and_contributions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _build(_build_market_inputs(tmp_path), monkeypatch)

    for row in result.sectors:
        evidence = row.raw_component_evidence
        concentration_score = max(
            Decimal("-1"),
            min(Decimal("1"), Decimal(1) - Decimal(2) * evidence.leadership_concentration),
        )
        expected_volume = (
            evidence.amount_symmetric_expansion
            + evidence.turnover_symmetric_expansion
            + concentration_score
        ) / Decimal(3)
        expected_trend = (
            Decimal(2) * evidence.positive_session_share
            - Decimal(1)
            + max(
                Decimal("-1"),
                min(Decimal("1"), Decimal(1) + Decimal(2) * evidence.terminal_drawdown),
            )
        ) / Decimal(2)
        expected_volume = expected_volume.quantize(_policy().numeric_quantum)
        expected_trend = expected_trend.quantize(_policy().numeric_quantum)
        by_name = {component.component: component for component in row.components}
        assert by_name[SectorComponentName.VOLUME_AND_TURNOVER].raw_value == expected_volume
        assert by_name[SectorComponentName.TREND_QUALITY].raw_value == expected_trend
        assert all(
            component.contribution
            == (component.normalized_value * component.effective_weight).quantize(
                _policy().numeric_quantum
            )
            for component in row.components
            if component.available and component.normalized_value is not None
        )
        assert row.score == sum(component.contribution for component in row.components)


def test_required_component_may_have_explicit_zero_weight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _build(
        _build_market_inputs(tmp_path),
        monkeypatch,
        policy=_policy(relative_strength_weight="0"),
    )

    relative = next(
        component
        for component in result.sectors[0].components
        if component.component is SectorComponentName.RELATIVE_STRENGTH
    )
    assert relative.available is True
    assert relative.effective_weight == 0
    assert relative.contribution == 0


def test_rounding_residual_never_revives_a_zero_weight_component(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _policy()
    policy = base.model_copy(
        update={
            "component_weights": SectorComponentWeights(
                relative_strength=Decimal("0.31"),
                breadth=Decimal("0.19"),
                volume_and_turnover=Decimal("0.11"),
                trend_quality=Decimal("0"),
                earnings_momentum=Decimal("0.10"),
                valuation=Decimal("0.14"),
                catalyst_evidence=Decimal("0.15"),
            )
        }
    )
    result = _build(_build_market_inputs(tmp_path), monkeypatch, policy=policy)

    for row in result.sectors:
        trend = next(
            component
            for component in row.components
            if component.component is SectorComponentName.TREND_QUALITY
        )
        assert trend.available is True
        assert trend.configured_weight == 0
        assert trend.effective_weight == 0
        assert trend.contribution == 0
        assert sum(component.effective_weight for component in row.components) == Decimal(1)


def test_exact_universe_symbol_scope_is_required(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(tmp_path)
    wrong_universe = SimpleNamespace(
        symbols=(*SYMBOLS, "600003.SH"),
        warning_codes=(),
    )
    closure = replace(
        inputs.closure,
        expected_universe=cast(ExpectedUniverseSnapshot, wrong_universe),
    )

    with pytest.raises(SectorRotationError, match="exactly equal"):
        _build(inputs, monkeypatch, closure=closure)


def test_market_feature_rows_must_equal_snapshot_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(tmp_path)
    altered = inputs.daily_bars.table.slice(0, inputs.daily_bars.row_count - 1)
    closure = replace(
        inputs.closure,
        market_tables={**inputs.closure.market_tables, DatasetName.DAILY_BAR: altered},
    )

    with pytest.raises(SectorRotationError, match="exactly equal"):
        _build(inputs, monkeypatch, closure=closure)


def test_broad_head_can_include_out_of_scope_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(tmp_path)
    assert (
        inputs.daily_bars.attestation.projected_row_count
        > inputs.closure.lineage.market_heads[1].projected_row_count
    )

    result = _build(inputs, monkeypatch)

    assert len(result.sectors) == 2


def test_future_membership_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(tmp_path)
    original = inputs.closure.memberships[0]
    future_pit = original.pit.model_copy(
        update={
            "available_at": DECISION_TIME + timedelta(minutes=1),
            "observed_at": DECISION_TIME + timedelta(minutes=2),
            "ingested_at": DECISION_TIME + timedelta(minutes=3),
        }
    )
    future = original.model_copy(update={"pit": future_pit})
    closure = replace(
        inputs.closure,
        memberships=(future, *inputs.closure.memberships[1:]),
    )

    with pytest.raises(SectorRotationError, match="decision-unavailable"):
        _build(inputs, monkeypatch, closure=closure)


def test_unattested_decision_closure_is_rejected_before_calculation(tmp_path: Path) -> None:
    inputs = _build_market_inputs(tmp_path)

    with pytest.raises(TypeError, match="storage-loaded"):
        build_sector_rotation_leaderboard(
            decision_time=DECISION_TIME,
            layout=inputs.layout,
            decision_inputs=cast(Any, object()),
            expected_universe=cast(Any, object()),
            adjusted_returns=inputs.adjusted_returns,
            daily_bars=inputs.daily_bars,
            daily_indicators=inputs.daily_indicators,
            optional_evidence=_unavailable_evidence(),
            policy=_policy(),
        )


def test_real_storage_loaded_eleven_source_closure_and_tampered_ref_rejection(
    tmp_path: Path,
) -> None:
    from ashare_decision_engine.storage.decision_snapshot import (
        load_decision_input_snapshot,
        write_decision_input_snapshot,
    )
    from test_decision_snapshot_storage import (
        _build_snapshot,
        _publish_real_input_closure,
    )

    layout = LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )
    sources, universe_ref = _publish_real_input_closure(layout)
    snapshot = _build_snapshot(layout, sources, universe_ref)
    published = write_decision_input_snapshot(layout, snapshot)
    loaded = load_decision_input_snapshot(layout, published.reference)

    closure = sector_module._validate_decision_closure(
        layout=layout,
        decision_inputs=loaded,
        expected_universe=loaded.replay.expected_universe,
        decision_time=snapshot.decision_time,
        policy=_policy(),
    )

    assert closure.snapshot_id == snapshot.snapshot_id
    assert closure.expected_universe.symbols == ("000001.SZ", "600000.SH")
    assert tuple(item.dataset for item in closure.lineage.market_heads) == (
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.DAILY_BAR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.SUSPENSION,
    )

    forged = replace(
        loaded,
        reference=ManifestRef(
            path=loaded.reference.path,
            sha256="f" * 64,
        ),
    )
    with pytest.raises(SectorRotationError, match="storage- and manifest-attested"):
        sector_module._validate_decision_closure(
            layout=layout,
            decision_inputs=forged,
            expected_universe=loaded.replay.expected_universe,
            decision_time=snapshot.decision_time,
            policy=_policy(),
        )


def test_optional_evidence_list_is_closed_and_canonical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(tmp_path)
    monkeypatch.setattr(
        sector_module,
        "_validate_decision_closure",
        lambda **_: inputs.closure,
    )

    with pytest.raises(SectorRotationError, match="explicitly contain"):
        build_sector_rotation_leaderboard(
            decision_time=DECISION_TIME,
            layout=inputs.layout,
            decision_inputs=cast(Any, object()),
            expected_universe=cast(Any, object()),
            adjusted_returns=inputs.adjusted_returns,
            daily_bars=inputs.daily_bars,
            daily_indicators=inputs.daily_indicators,
            optional_evidence=_unavailable_evidence()[:2],
            policy=_policy(),
        )


def test_available_optional_evidence_is_rejected_without_derived_storage_attestation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _build_market_inputs(tmp_path)
    monkeypatch.setattr(
        sector_module,
        "_validate_decision_closure",
        lambda **_: inputs.closure,
    )
    earnings = OptionalSectorEvidence(
        component=SectorComponentName.EARNINGS_MOMENTUM,
        status=OptionalEvidenceStatus.AVAILABLE,
        evidence_version="earnings-test.v1",
        provenance_kind=EvidenceProvenanceKind.PIT_CANONICAL_METRIC,
        source_content_sha256="a" * 64,
        available_at=DECISION_TIME - timedelta(minutes=1),
        quality_status=QualityStatus.GREEN,
        values=(
            SectorEvidenceValue(
                industry_code="BANK",
                industry_name="银行",
                score=Decimal("0.20"),
            ),
            SectorEvidenceValue(
                industry_code="TECH",
                industry_name="科技",
                score=Decimal("0.10"),
            ),
        ),
        unavailable_reason=None,
    )

    with pytest.raises(SectorRotationError, match="storage-attested"):
        build_sector_rotation_leaderboard(
            decision_time=DECISION_TIME,
            layout=inputs.layout,
            decision_inputs=cast(Any, object()),
            expected_universe=cast(Any, object()),
            adjusted_returns=inputs.adjusted_returns,
            daily_bars=inputs.daily_bars,
            daily_indicators=inputs.daily_indicators,
            optional_evidence=(earnings, *_unavailable_evidence()[1:]),
            policy=_policy(),
        )


def test_policy_adapter_preserves_every_configured_threshold() -> None:
    from ashare_decision_engine.config import SectorRotationConfig

    config = SectorRotationConfig()
    policy = sector_rotation_policy_from_config(config)

    assert policy.policy_version == config.version
    assert policy.taxonomy == config.taxonomy
    assert policy.taxonomy_version == config.taxonomy_version
    assert policy.industry_level == config.industry_level
    assert policy.horizons == config.horizons.sessions
    assert policy.horizon_weights == tuple(Decimal(str(value)) for value in config.horizons.weights)
    assert policy.component_weights.as_mapping() == {
        SectorComponentName.RELATIVE_STRENGTH: Decimal(str(config.weights.relative_strength)),
        SectorComponentName.BREADTH: Decimal(str(config.weights.breadth)),
        SectorComponentName.VOLUME_AND_TURNOVER: Decimal(str(config.weights.volume_and_turnover)),
        SectorComponentName.TREND_QUALITY: Decimal(str(config.weights.trend_quality)),
        SectorComponentName.EARNINGS_MOMENTUM: Decimal(str(config.weights.earnings_momentum)),
        SectorComponentName.VALUATION: Decimal(str(config.weights.valuation)),
        SectorComponentName.CATALYST_EVIDENCE: Decimal(str(config.weights.catalyst_evidence)),
    }
    assert policy.minimum_sector_constituents == config.minimums.sector_constituents
    assert policy.minimum_sector_coverage == Decimal(str(config.minimums.sector_coverage))
    assert policy.minimum_daily_benchmark_coverage == Decimal(
        str(config.minimums.daily_benchmark_coverage)
    )
    assert policy.maximum_stale_calendar_days == config.minimums.maximum_stale_calendar_days
    for field_name in (
        "overextension_return_floor",
        "overextension_volatility_ratio_floor",
        "emerging_short_rs_floor",
        "emerging_acceleration_floor",
        "advancing_score_floor",
        "advancing_breadth_floor",
        "weakening_acceleration_ceiling",
        "weakening_breadth_ceiling",
        "declining_score_ceiling",
        "declining_long_rs_ceiling",
    ):
        assert getattr(policy, field_name) == Decimal(
            str(getattr(config.stage_thresholds, field_name))
        )
    assert policy.quality_amber_confidence_multiplier == Decimal(
        str(config.quality_amber_confidence_multiplier)
    )
    assert policy.numeric_quantum == Decimal(str(config.numeric_quantum))
