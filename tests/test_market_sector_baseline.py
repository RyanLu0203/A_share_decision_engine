from __future__ import annotations

import copy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import ashare_decision_engine.decision._market_regime_contracts as regime_contracts
import ashare_decision_engine.decision.market_sector_baseline as market_baseline_module
import ashare_decision_engine.decision.stock_discovery_baseline as stock_baseline_module
from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.industry_membership import IndustryMembershipRecord
from ashare_decision_engine.data.industry_taxonomy import IndustryTaxonomyNode
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.decision._stock_discovery_contracts import _content_hash
from ashare_decision_engine.decision.market_regime import (
    EXPOSURE_BAND_SEMANTICS,
    RegimeComponent,
    RegimeReadiness,
    RegimeWarning,
    market_regime_policy_from_config,
)
from ashare_decision_engine.decision.market_sector_baseline import (
    MARKET_SECTOR_BASELINE_SEMANTICS,
    MarketSectorBaselineError,
    MarketSectorBaselineReadiness,
    build_market_sector_baseline,
)
from ashare_decision_engine.decision.sector_rotation import (
    SectorRotationReadiness,
)
from ashare_decision_engine.decision.stock_discovery import (
    StockComponentName,
    StockDiscoveryReadiness,
    StockDiscoveryResult,
    stock_discovery_policy_from_config,
)
from ashare_decision_engine.decision.stock_discovery_baseline import (
    STOCK_DISCOVERY_BASELINE_SEMANTICS,
    StockDiscoveryBaselineError,
    StockDiscoveryBaselineResult,
    build_stock_discovery_baseline,
)
from ashare_decision_engine.storage.decision_snapshot import (
    load_decision_input_snapshot,
    write_decision_input_snapshot,
)
from test_decision_snapshot_storage import (
    _build_snapshot,
    _layout,
    _pit,
    _publish_real_input_closure,
)
from test_industry_membership_storage import _pit as membership_pit
from test_industry_membership_storage import _record as membership_record
from test_sector_rotation import _policy as sector_policy_fixture

ROOT = Path(__file__).resolve().parents[1]
MARKET_END = date(2026, 9, 1)
MARKET_START = MARKET_END - timedelta(days=120)
SYMBOLS = (
    "000001.SZ",
    "000002.SZ",
    "600000.SH",
    "600001.SH",
)


def _exchange(symbol: str) -> Exchange:
    return Exchange.SSE if symbol.endswith(".SH") else Exchange.SZSE


def _security_records() -> tuple[SecurityMasterRecord, ...]:
    effective_date = date(2020, 1, 1)
    return tuple(
        SecurityMasterRecord(
            symbol=symbol,
            provider_symbols=(ProviderSymbol(provider="fixture", symbol=symbol),),
            exchange=_exchange(symbol),
            board=Board.MAIN,
            list_date=effective_date,
            effective_name=f"集成测试-{symbol}",
            listing_status=ListingStatus.LISTED,
            risk_warning_status=RiskWarningStatus.NORMAL,
            lot_size=100,
            effective_from=effective_date,
            pit=_pit(effective_date),
        )
        for symbol in SYMBOLS
    )


def _taxonomy_nodes() -> tuple[IndustryTaxonomyNode, ...]:
    return tuple(
        IndustryTaxonomyNode(
            taxonomy="citic",
            taxonomy_version="2024",
            level=1,
            industry_code=code,
            industry_name=name,
            effective_from=date(2024, 1, 1),
            pit=_pit(date(2024, 1, 1)),
        )
        for code, name in (("10", "银行"), ("20", "科技"))
    )


def _membership_records() -> tuple[IndustryMembershipRecord, ...]:
    records: list[IndustryMembershipRecord] = []
    for index, symbol in enumerate(SYMBOLS):
        code, name = (("10", "银行") if symbol.endswith(".SH") else ("20", "科技"))
        effective_to = date(2026, 9, 2) if symbol == "600000.SH" else None
        records.append(
            membership_record(
                symbol=symbol,
                taxonomy="citic",
                taxonomy_version="2024",
                industry_code=code,
                industry_name=name,
                effective_to=effective_to,
                source_document_reference=f"licensed://citic/2024/{symbol}",
                pit=membership_pit(
                    date(2024, 1, 1),
                    source_record_id=f"integration-membership-{index}",
                    revision_id=f"integration-revision-{index}",
                ),
            )
        )
    # The decision cutoff is 2026-09-03 while MARKET_END is 2026-09-01.
    # The P3 current projection therefore sees this new classification, but
    # both P4 and P5 must resolve the prior interval for the scored market date.
    records.append(
        membership_record(
            symbol="600000.SH",
            taxonomy="citic",
            taxonomy_version="2024",
            industry_code="20",
            industry_name="科技",
            effective_from=date(2026, 9, 2),
            source_document_reference="licensed://citic/2024/600000-transition",
            pit=membership_pit(
                date(2026, 9, 2),
                source_record_id="integration-membership-transition",
                revision_id="integration-revision-transition",
            ),
        )
    )
    return tuple(records)


def _market_rows() -> dict[DatasetName, tuple[dict[str, object], ...]]:
    dates = tuple(
        MARKET_START + timedelta(days=offset)
        for offset in range((MARKET_END - MARKET_START).days + 1)
    )
    rates = {
        "000001.SZ": Decimal("-0.0006"),
        "000002.SZ": Decimal("-0.0004"),
        "600000.SH": Decimal("0.0008"),
        "600001.SH": Decimal("0.0010"),
    }
    bars: list[dict[str, object]] = []
    factors: list[dict[str, object]] = []
    indicators: list[dict[str, object]] = []
    for symbol_index, symbol in enumerate(SYMBOLS):
        previous = Decimal("10.000000")
        for day_index, trade_date in enumerate(dates):
            close = (previous * (Decimal(1) + rates[symbol])).quantize(
                Decimal("0.000001")
            )
            raw_volume = Decimal(2000 if day_index >= len(dates) - 20 else 1000)
            bars.append(
                {
                    "ts_code": symbol,
                    "trade_date": trade_date.strftime("%Y%m%d"),
                    "open": str(close),
                    "high": str(close),
                    "low": str(close),
                    "close": str(close),
                    "pre_close": str(previous),
                    "vol": str(raw_volume),
                    "amount": str(close * raw_volume / Decimal(10)),
                }
            )
            factors.append(
                {
                    "ts_code": symbol,
                    "trade_date": trade_date.strftime("%Y%m%d"),
                    "adj_factor": "1",
                }
            )
            indicators.append(
                {
                    "ts_code": symbol,
                    "trade_date": trade_date.strftime("%Y%m%d"),
                    "turnover_rate": "2" if day_index >= len(dates) - 20 else "1",
                    "turnover_rate_f": "2.2",
                    "volume_ratio": "1",
                    "pe_ttm": "12",
                    "pb": "1.2",
                    "ps_ttm": "2",
                    "dv_ttm": "0.5",
                    "total_share": "10000",
                    "float_share": "8000",
                    "free_share": "6000",
                    "total_mv": str(100000 + symbol_index * 10000),
                    "circ_mv": str(80000 + symbol_index * 8000),
                }
            )
            previous = close
    suspension = (
        {
            "ts_code": "600000.SH",
            "trade_date": MARKET_START.strftime("%Y%m%d"),
            "suspend_timing": None,
            "suspend_type": "R",
        },
    )
    return {
        DatasetName.DAILY_BAR: tuple(bars),
        DatasetName.ADJUSTMENT_FACTOR: tuple(factors),
        DatasetName.DAILY_INDICATOR: tuple(indicators),
        DatasetName.SUSPENSION: suspension,
    }


def test_real_eleven_source_snapshot_runs_full_market_sector_baseline(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    sources, universe_ref = _publish_real_input_closure(
        layout,
        security_records=_security_records(),
        taxonomy_nodes=_taxonomy_nodes(),
        membership_records=_membership_records(),
        market_rows=_market_rows(),
        market_start_date=MARKET_START,
        market_end_date=MARKET_END,
    )
    snapshot = _build_snapshot(
        layout,
        sources,
        universe_ref,
        market_start_date=MARKET_START,
        market_end_date=MARKET_END,
    )
    published = write_decision_input_snapshot(layout, snapshot)
    loaded = load_decision_input_snapshot(layout, published.reference)
    settings = load_settings(ROOT / "configs/default.yaml")
    regime_policy = market_regime_policy_from_config(settings.market_regime)
    sector_policy = sector_policy_fixture(
        horizons=(20, 60, 120),
        horizon_weights=(Decimal("0.20"), Decimal("0.30"), Decimal("0.50")),
    ).model_copy(update={"maximum_stale_calendar_days": 7})

    first = build_market_sector_baseline(
        layout=layout,
        decision_inputs=loaded,
        regime_policy=regime_policy,
        sector_policy=sector_policy,
        code_version="git.integration-test",
    )
    second = build_market_sector_baseline(
        layout=layout,
        decision_inputs=loaded,
        regime_policy=regime_policy,
        sector_policy=sector_policy,
        code_version="git.integration-test",
    )

    assert len(sources) == 11
    assert loaded.snapshot.snapshot_id == snapshot.snapshot_id
    assert first == second
    assert first.baseline_id == second.baseline_id
    assert first.decision_snapshot_reference == published.reference
    assert first.decision_snapshot_id == snapshot.snapshot_id
    assert first.readiness is MarketSectorBaselineReadiness.DEGRADED
    assert first.historical_universe_coverage_attested is False
    assert first.execution_authorized is False
    assert first.semantics == MARKET_SECTOR_BASELINE_SEMANTICS
    assert "HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED" in first.warnings
    assert "RESEARCH_ONLY_NON_EXECUTIONAL" in first.warnings
    assert first.regime.readiness is RegimeReadiness.DEGRADED
    assert first.regime.exposure_band.semantics == EXPOSURE_BAND_SEMANTICS
    assert RegimeWarning.HISTORICAL_SESSION_CALENDAR_UNATTESTED in first.regime.warnings
    trend = next(
        item for item in first.regime.components if item.component is RegimeComponent.TREND
    )
    trend_metrics = {item.name: item.value for item in trend.metrics}
    assert trend_metrics["short_window_complete"] == Decimal(1)
    assert trend_metrics["medium_window_complete"] == Decimal(1)
    assert trend_metrics["long_window_complete"] == Decimal(1)
    assert trend_metrics["eligible_symbol_count_120_sessions"] == Decimal(len(SYMBOLS))
    assert trend_metrics["observed_start_date_120_sessions_yyyymmdd"] == Decimal(
        (MARKET_START + timedelta(days=1)).strftime("%Y%m%d")
    )
    assert trend_metrics["observed_end_date_120_sessions_yyyymmdd"] == Decimal(
        MARKET_END.strftime("%Y%m%d")
    )
    assert first.sector_rotation.readiness_status is SectorRotationReadiness.DEGRADED
    assert first.sector_rotation.usage_semantics == (
        "diagnostic_only_not_order_or_execution_authority"
    )
    assert len(first.sector_rotation.sectors) == 2
    assert all(
        tuple(item.sessions for item in sector.horizons) == (20, 60, 120)
        for sector in first.sector_rotation.sectors
    )

    research_universe = settings.universe.model_copy(
        update={"minimum_median_amount_cny_20_observations": 0}
    )
    stock_policy = stock_discovery_policy_from_config(
        settings.stock_discovery,
        research_universe,
    )
    p5_first = build_stock_discovery_baseline(
        layout=layout,
        decision_inputs=loaded,
        market_sector_baseline=first,
        policy=stock_policy,
        code_version="git.integration-test",
    )
    p5_second = build_stock_discovery_baseline(
        layout=layout,
        decision_inputs=loaded,
        market_sector_baseline=first,
        policy=stock_policy,
        code_version="git.integration-test",
    )
    current_memberships = next(
        item
        for item in loaded.replay.projections
        if item.dataset is DatasetName.INDUSTRY_MEMBERSHIP
    ).rows
    assert isinstance(current_memberships, tuple)
    assert next(
        item for item in current_memberships if item.symbol == "600000.SH"
    ).industry_code == "20"

    assert p5_first == p5_second
    assert p5_first.baseline_id == p5_second.baseline_id
    assert p5_first.decision_snapshot_reference == published.reference
    assert p5_first.decision_snapshot_id == snapshot.snapshot_id
    assert p5_first.market_sector_baseline_id == first.baseline_id
    assert p5_first.readiness is StockDiscoveryReadiness.DEGRADED
    assert p5_first.execution_authorized is False
    assert p5_first.historical_universe_coverage_attested is False
    assert p5_first.historical_calendar_coverage_attested is False
    assert p5_first.semantics == STOCK_DISCOVERY_BASELINE_SEMANTICS
    assert "CODE_VERSION_SELF_DECLARED" in p5_first.warnings
    assert "EXECUTION_SESSION_TRADABILITY_UNATTESTED" in p5_first.warnings
    assert "LATEST_OBSERVED_SUSPENSION_CLEARANCE_UNATTESTED" in p5_first.warnings
    assert tuple(item.symbol for item in p5_first.discovery.candidates) == SYMBOLS
    ranked_candidates = tuple(
        item.symbol
        for item in sorted(
            (item for item in p5_first.discovery.candidates if item.rank is not None),
            key=lambda item: item.rank or 0,
        )
    )
    assert p5_first.discovery.full_ranking == ranked_candidates
    assert ranked_candidates
    assert p5_first.discovery.deep_diagnosis_pool == p5_first.discovery.full_ranking
    assert p5_first.discovery.daily_report_pool == p5_first.discovery.full_ranking
    transitioned = next(
        item for item in p5_first.discovery.candidates if item.symbol == "600000.SH"
    )
    assert transitioned.industry_code == "10"
    for candidate in p5_first.discovery.candidates:
        assert tuple(item.component for item in candidate.components) == tuple(
            StockComponentName
        )
        assert all(item.available for item in candidate.components[:4])
        assert all(not item.available for item in candidate.components[4:])
    assert all(
        item.effective_weight == 0
        for candidate in p5_first.discovery.candidates
        for item in candidate.components[4:]
    )
    p5_first.require_integrity()
    assert p5_first.input_quality_status is first.input_quality_status

    def rehash_discovery_in_place(value: StockDiscoveryResult) -> None:
        object.__setattr__(
            value,
            "discovery_id",
            _content_hash(
                "stock-discovery-result.v1",
                value.model_dump(mode="json", exclude={"discovery_id"}),
            ),
        )

    def rehash_baseline_in_place(value: StockDiscoveryBaselineResult) -> None:
        object.__setattr__(
            value,
            "baseline_id",
            stock_baseline_module._baseline_hash(
                stock_baseline_module._semantic_payload(value)
            ),
        )

    def discovery_with_lineage_updates(
        **lineage_updates: object,
    ) -> StockDiscoveryResult:
        lineage = p5_first.discovery.lineage.model_copy(update=lineage_updates)
        discovery_updates: dict[str, object] = {"lineage": lineage}
        if "input_snapshot_id" in lineage_updates:
            discovery_updates["input_snapshot_id"] = lineage_updates[
                "input_snapshot_id"
            ]
        provisional = p5_first.discovery.model_copy(update=discovery_updates)
        discovery_id = _content_hash(
            "stock-discovery-result.v1",
            provisional.model_dump(mode="json", exclude={"discovery_id"}),
        )
        return StockDiscoveryResult.model_validate(
            provisional.model_copy(
                update={"discovery_id": discovery_id}
            ).model_dump(mode="python"),
            strict=True,
        )

    def discovery_with_candidate_update(
        *,
        candidate_index: int,
        candidate_updates: dict[str, object],
        result_updates: dict[str, object] | None = None,
    ) -> StockDiscoveryResult:
        candidates = list(p5_first.discovery.candidates)
        candidates[candidate_index] = candidates[candidate_index].model_copy(
            update=candidate_updates
        )
        updates: dict[str, object] = {"candidates": tuple(candidates)}
        if result_updates is not None:
            updates.update(result_updates)
        provisional = p5_first.discovery.model_copy(
            update=updates
        )
        discovery_id = _content_hash(
            "stock-discovery-result.v1",
            provisional.model_dump(mode="json", exclude={"discovery_id"}),
        )
        return StockDiscoveryResult.model_validate(
            provisional.model_copy(
                update={"discovery_id": discovery_id}
            ).model_dump(mode="python"),
            strict=True,
        )

    lineage_tamper_cases = (
        (
            {"decision_snapshot_reference_path": "snapshots/forged.json"},
            "P3 snapshot reference",
        ),
        ({"decision_snapshot_reference_sha256": "0" * 64}, "P3 snapshot reference"),
        ({"input_snapshot_id": "1" * 64}, "differs from its envelope"),
        ({"expected_universe_hash": "2" * 64}, "universe lineage"),
        ({"sector_leaderboard_id": "3" * 64}, "sector lineage"),
        ({"sector_policy_sha256": "4" * 64}, "sector lineage"),
        ({"sector_lineage_sha256": "5" * 64}, "sector lineage"),
        ({"optional_evidence_sha256": "6" * 64}, "optional lineage"),
    )
    for lineage_updates, expected_message in lineage_tamper_cases:
        forged = copy.deepcopy(p5_first)
        object.__setattr__(
            forged,
            "discovery",
            discovery_with_lineage_updates(**lineage_updates),
        )
        with pytest.raises(StockDiscoveryBaselineError, match=expected_message):
            forged.require_integrity()

    forged_reference = discovery_with_lineage_updates(
        decision_snapshot_reference_sha256="6" * 64,
    )
    with pytest.raises(StockDiscoveryBaselineError, match="P3 snapshot reference"):
        replace(
            p5_first,
            discovery=forged_reference,
            _factory_token=stock_baseline_module._FACTORY_TOKEN,
        )

    candidate_index = next(
        index
        for index, candidate in enumerate(p5_first.discovery.candidates)
        if candidate.horizons
    )
    candidate = p5_first.discovery.candidates[candidate_index]
    forged_industry = copy.deepcopy(p5_first)
    object.__setattr__(
        forged_industry,
        "discovery",
        discovery_with_candidate_update(
            candidate_index=candidate_index,
            candidate_updates={"industry_name": "forged industry"},
        ),
    )
    with pytest.raises(StockDiscoveryBaselineError, match="industry identity"):
        forged_industry.require_integrity()

    forged_horizons = list(candidate.horizons)
    forged_horizons[0] = forged_horizons[0].model_copy(
        update={
            "observed_start_date": forged_horizons[0].observed_start_date
            + timedelta(days=1)
        }
    )
    forged_horizon_context = copy.deepcopy(p5_first)
    object.__setattr__(
        forged_horizon_context,
        "discovery",
        discovery_with_candidate_update(
            candidate_index=candidate_index,
            candidate_updates={"horizons": tuple(forged_horizons)},
        ),
    )
    with pytest.raises(StockDiscoveryBaselineError, match="horizon context"):
        forged_horizon_context.require_integrity()

    forged_quality = copy.deepcopy(p5_first)
    object.__setattr__(
        forged_quality,
        "input_quality_status",
        (
            QualityStatus.AMBER
            if p5_first.input_quality_status is QualityStatus.GREEN
            else QualityStatus.GREEN
        ),
    )
    rehash_baseline_in_place(forged_quality)
    with pytest.raises(StockDiscoveryBaselineError, match="input quality"):
        forged_quality.require_integrity()

    forged_warnings = copy.deepcopy(p5_first)
    object.__setattr__(
        forged_warnings,
        "warnings",
        tuple(sorted({*p5_first.warnings, "FORGED_WARNING"})),
    )
    rehash_baseline_in_place(forged_warnings)
    with pytest.raises(StockDiscoveryBaselineError, match="warning union"):
        forged_warnings.require_integrity()

    optional_warning = "FORGED_OPTIONAL_EVIDENCE_UNAVAILABLE"
    optional_candidate = p5_first.discovery.candidates[0]
    optional_components = list(optional_candidate.components)
    optional_components[4] = optional_components[4].model_copy(
        update={"warning": optional_warning}
    )
    forged_optional_warning = copy.deepcopy(p5_first)
    object.__setattr__(
        forged_optional_warning,
        "discovery",
        discovery_with_candidate_update(
            candidate_index=0,
            candidate_updates={
                "components": tuple(optional_components),
                "warnings": tuple(
                    sorted({*optional_candidate.warnings, optional_warning})
                ),
            },
            result_updates={
                "warnings": tuple(
                    sorted({*p5_first.discovery.warnings, optional_warning})
                )
            },
        ),
    )
    rehash_baseline_in_place(forged_optional_warning)
    with pytest.raises(StockDiscoveryBaselineError, match="optional components"):
        forged_optional_warning.require_integrity()

    promoted_optional_discovery = copy.deepcopy(p5_first.discovery)
    promoted_optional = promoted_optional_discovery.candidates[0].components[4]
    object.__setattr__(promoted_optional, "available", True)
    object.__setattr__(promoted_optional, "raw_value", Decimal(0))
    object.__setattr__(promoted_optional, "normalized_value", Decimal("0.5"))
    object.__setattr__(promoted_optional, "evidence_quality_status", QualityStatus.GREEN)
    object.__setattr__(promoted_optional, "warning", None)
    rehash_discovery_in_place(promoted_optional_discovery)
    promoted_optional_envelope = copy.deepcopy(p5_first)
    object.__setattr__(
        promoted_optional_envelope,
        "discovery",
        promoted_optional_discovery,
    )
    rehash_baseline_in_place(promoted_optional_envelope)
    with pytest.raises(StockDiscoveryBaselineError, match="failed integrity validation"):
        promoted_optional_envelope.require_integrity()

    upgraded_quality_discovery = copy.deepcopy(p5_first.discovery)
    upgraded_candidate = upgraded_quality_discovery.candidates[0]
    assert upgraded_candidate.quality_status is not QualityStatus.RED
    object.__setattr__(
        upgraded_candidate.hard_filter,
        "eligibility_quality_status",
        (
            QualityStatus.AMBER
            if upgraded_candidate.quality_status is QualityStatus.GREEN
            else QualityStatus.RED
        ),
    )
    rehash_discovery_in_place(upgraded_quality_discovery)
    upgraded_quality_envelope = copy.deepcopy(p5_first)
    object.__setattr__(
        upgraded_quality_envelope,
        "discovery",
        upgraded_quality_discovery,
    )
    rehash_baseline_in_place(upgraded_quality_envelope)
    with pytest.raises(StockDiscoveryBaselineError, match="failed integrity validation"):
        upgraded_quality_envelope.require_integrity()

    boundary_tamper_cases = (
        ("format_version", "stock-discovery-baseline.forged", "unknown.*format"),
        ("historical_calendar_coverage_attested", True, "cannot attest history"),
        ("execution_authorized", True, "cannot attest history"),
        ("semantics", "forged semantics", "semantics are invalid"),
        ("p3_config_sha256", "invalid", "p3_config_sha256"),
        ("market_sector_baseline_id", "7" * 64, "differs from its P4"),
    )
    for field_name, forged_value, expected_message in boundary_tamper_cases:
        forged_boundary = copy.deepcopy(p5_first)
        object.__setattr__(forged_boundary, field_name, forged_value)
        rehash_baseline_in_place(forged_boundary)
        with pytest.raises(StockDiscoveryBaselineError, match=expected_message):
            forged_boundary.require_integrity()

    invalid_nested = copy.deepcopy(p5_first.discovery)
    object.__setattr__(
        invalid_nested.candidates[0].components[0],
        "normalized_value",
        Decimal("0.123456789"),
    )
    invalid_envelope = copy.deepcopy(p5_first)
    object.__setattr__(invalid_envelope, "discovery", invalid_nested)
    rehash_baseline_in_place(invalid_envelope)
    with pytest.raises(StockDiscoveryBaselineError, match="failed integrity validation"):
        invalid_envelope.require_integrity()
    with pytest.raises(StockDiscoveryBaselineError, match="failed integrity validation"):
        replace(
            p5_first,
            discovery=invalid_nested,
            _factory_token=stock_baseline_module._FACTORY_TOKEN,
        )

    with pytest.raises(StockDiscoveryBaselineError, match="P4 baseline does not bind"):
        build_stock_discovery_baseline(
            layout=layout,
            decision_inputs=loaded,
            market_sector_baseline=first,
            policy=stock_policy,
            code_version="git.other-version",
        )

    wrong_taxonomy = sector_policy.model_copy(update={"taxonomy_version": "2025"})
    with pytest.raises(MarketSectorBaselineError, match="taxonomy differs"):
        build_market_sector_baseline(
            layout=layout,
            decision_inputs=loaded,
            regime_policy=regime_policy,
            sector_policy=wrong_taxonomy,
            code_version="git.integration-test",
        )

    with pytest.raises(TypeError, match="previous_baseline"):
        build_market_sector_baseline(
            layout=layout,
            decision_inputs=loaded,
            regime_policy=regime_policy,
            sector_policy=sector_policy,
            code_version="git.integration-test",
            previous_baseline=object(),  # type: ignore[arg-type]
        )
    with pytest.raises(MarketSectorBaselineError, match="strictly earlier"):
        build_market_sector_baseline(
            layout=layout,
            decision_inputs=loaded,
            regime_policy=regime_policy,
            sector_policy=sector_policy,
            code_version="git.integration-test",
            previous_baseline=first,
        )

    def rehash_market_sector_baseline_in_place(value: object) -> None:
        object.__setattr__(
            value,
            "baseline_id",
            market_baseline_module._baseline_hash(
                market_baseline_module._semantic_payload(value)
            ),
        )

    forged_execution_authority = copy.deepcopy(first)
    object.__setattr__(forged_execution_authority, "execution_authorized", True)
    rehash_market_sector_baseline_in_place(forged_execution_authority)
    with pytest.raises(MarketSectorBaselineError, match="cannot authorize execution"):
        forged_execution_authority.require_integrity()

    forged_regime = copy.deepcopy(first)
    object.__setattr__(
        forged_regime.regime.components[0],
        "normalized",
        Decimal("2"),
    )
    object.__setattr__(
        forged_regime.regime,
        "regime_id",
        regime_contracts._regime_hash(
            regime_contracts._result_payload(forged_regime.regime)
        ),
    )
    rehash_market_sector_baseline_in_place(forged_regime)
    with pytest.raises(MarketSectorBaselineError, match="regime result failed integrity"):
        forged_regime.require_integrity()
    with pytest.raises(MarketSectorBaselineError, match="previous baseline failed integrity"):
        build_market_sector_baseline(
            layout=layout,
            decision_inputs=loaded,
            regime_policy=regime_policy,
            sector_policy=sector_policy,
            code_version="git.integration-test",
            previous_baseline=forged_regime,
        )

    forged_sector = copy.deepcopy(first)
    object.__setattr__(
        forged_sector.sector_rotation.sectors[0].components[0],
        "normalized_value",
        Decimal("2"),
    )
    object.__setattr__(
        forged_sector.sector_rotation,
        "leaderboard_id",
        _content_hash(
            "sector-rotation-leaderboard.v1",
            forged_sector.sector_rotation.model_dump(
                mode="json",
                exclude={"leaderboard_id"},
            ),
        ),
    )
    rehash_market_sector_baseline_in_place(forged_sector)
    with pytest.raises(MarketSectorBaselineError, match="sector result failed integrity"):
        forged_sector.require_integrity()

    forged_universe_lineage = copy.deepcopy(first)
    object.__setattr__(
        forged_universe_lineage.sector_rotation.lineage,
        "expected_universe_hash",
        "f" * 64,
    )
    object.__setattr__(
        forged_universe_lineage.sector_rotation,
        "leaderboard_id",
        _content_hash(
            "sector-rotation-leaderboard.v1",
            forged_universe_lineage.sector_rotation.model_dump(
                mode="json",
                exclude={"leaderboard_id"},
            ),
        ),
    )
    rehash_market_sector_baseline_in_place(forged_universe_lineage)
    with pytest.raises(MarketSectorBaselineError, match="sector result failed integrity"):
        forged_universe_lineage.require_integrity()

    published.path.write_bytes(published.path.read_bytes() + b"tamper")
    with pytest.raises(MarketSectorBaselineError, match="exact storage replay"):
        build_market_sector_baseline(
            layout=layout,
            decision_inputs=loaded,
            regime_policy=regime_policy,
            sector_policy=sector_policy,
            code_version="git.integration-test",
        )
    with pytest.raises(StockDiscoveryBaselineError, match="exact integrity attestation"):
        build_stock_discovery_baseline(
            layout=layout,
            decision_inputs=loaded,
            market_sector_baseline=first,
            policy=stock_policy,
            code_version="git.integration-test",
        )
