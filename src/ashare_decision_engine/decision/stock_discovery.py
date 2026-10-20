"""Public facade for the deterministic research-only stock-discovery baseline."""

from __future__ import annotations

from decimal import Decimal

from ashare_decision_engine.config import StockDiscoveryConfig, UniverseConfig
from ashare_decision_engine.data.security_master import Board, Exchange
from ashare_decision_engine.decision._stock_discovery_calculation import (
    calculate_stock_discovery,
)
from ashare_decision_engine.decision._stock_discovery_contracts import (
    STOCK_DISCOVERY_POLICY_FORMAT_VERSION,
    STOCK_DISCOVERY_RESULT_FORMAT_VERSION,
    STOCK_DISCOVERY_USAGE_SEMANTICS,
    ClearanceState,
    EvidenceAvailability,
    FallingKnifePolicy,
    FallingKnifeTrigger,
    OptionalStockEvidence,
    PriceLimitState,
    StockCandidate,
    StockCandidateConfidence,
    StockComponentDiagnostic,
    StockComponentName,
    StockComponentWeights,
    StockConfidencePolicy,
    StockDiscoveryError,
    StockDiscoveryIntegrityError,
    StockDiscoveryLineage,
    StockDiscoveryPolicy,
    StockDiscoveryReadiness,
    StockDiscoveryResult,
    StockEligibilityEvidence,
    StockEvidenceValue,
    StockExclusionReason,
    StockFallingKnifeDiagnostic,
    StockFormulaPolicy,
    StockHardFilterDiagnostic,
    StockHardFilterPolicy,
    StockHorizonDiagnostic,
    StockMetric,
    StockNormalizationPolicy,
)


def stock_discovery_policy_from_config(
    config: StockDiscoveryConfig,
    universe: UniverseConfig,
) -> StockDiscoveryPolicy:
    """Map every typed config field into one content-addressed decision policy.

    Universe-wide eligibility values have one owner in ``UniverseConfig``;
    stock-specific filters remain owned by ``StockDiscoveryConfig``.  Floats
    cross into the deterministic layer only through ``Decimal(str(value))``.
    """

    if type(config) is not StockDiscoveryConfig:
        raise TypeError("config must be a StockDiscoveryConfig")
    if type(universe) is not UniverseConfig:
        raise TypeError("universe must be a UniverseConfig")
    if not universe.exclude_delisted_before_decision_day:
        raise ValueError(
            "stock-discovery-policy.v1 requires delisted securities to be excluded"
        )
    if config.hard_filters.liquidity_window_sessions != 20:
        raise ValueError(
            "the universe liquidity threshold is defined for exactly 20 observations"
        )

    def decimal(value: object) -> Decimal:
        return Decimal(str(value))
    weights = config.weights
    hard = config.hard_filters
    normalization = config.normalization
    formula = config.formula
    falling = config.falling_knife
    confidence = config.confidence
    return StockDiscoveryPolicy(
        version=config.version,
        formula_version=config.formula_version,
        horizons=config.horizons.sessions,
        horizon_weights=tuple(decimal(value) for value in config.horizons.weights),
        weights=StockComponentWeights(
            relative_strength=decimal(weights.relative_strength),
            trend_and_structure=decimal(weights.trend_and_structure),
            structural_low=decimal(weights.structural_low),
            volume_quality=decimal(weights.volume_quality),
            fundamental_quality=decimal(weights.fundamental_quality),
            valuation=decimal(weights.valuation),
            catalyst_evidence=decimal(weights.catalyst_evidence),
        ),
        hard_filters=StockHardFilterPolicy(
            allowed_exchanges=tuple(Exchange(value) for value in universe.markets),
            allowed_boards=tuple(Board(value) for value in hard.allowed_boards),
            minimum_listing_age_days=universe.exclude_listing_age_days_below,
            minimum_history_sessions=hard.minimum_history_sessions,
            liquidity_window_sessions=hard.liquidity_window_sessions,
            minimum_median_amount_cny=Decimal(
                universe.minimum_median_amount_cny_20_observations
            ),
            allow_risk_warning=not universe.exclude_st_for_candidate_ranking,
            require_industry_membership=hard.require_industry_membership,
            exclude_latest_observed_suspension=(
                hard.exclude_latest_observed_suspension
            ),
            require_corporate_action_clearance=(
                hard.require_corporate_action_clearance
            ),
            require_price_limit_clearance=hard.require_price_limit_clearance,
            recent_activity_window_observed_dates=60,
            minimum_recent_observations=(
                universe.minimum_bar_observations_in_60_market_dates
            ),
            minimum_latest_data_coverage=decimal(
                hard.minimum_latest_data_coverage
            ),
        ),
        normalization=StockNormalizationPolicy(
            relative_strength_scale=decimal(normalization.relative_strength_scale),
            trend_slope_scale=decimal(normalization.trend_slope_scale),
            volume_expansion_scale=decimal(normalization.volume_expansion_scale),
            structural_low_location_target=decimal(
                normalization.structural_low_location_target
            ),
            structural_low_location_width=decimal(
                normalization.structural_low_location_width
            ),
            volatility_ratio_scale=decimal(normalization.volatility_ratio_scale),
        ),
        formula=StockFormulaPolicy(
            relative_strength_market_weight=decimal(
                formula.relative_strength.market_weight
            ),
            relative_strength_sector_weight=decimal(
                formula.relative_strength.sector_weight
            ),
            trend_short_slope_weight=decimal(formula.trend.short_slope_weight),
            trend_medium_slope_weight=decimal(formula.trend.medium_slope_weight),
            trend_reclaim_weight=decimal(formula.trend.reclaim_weight),
            trend_higher_low_weight=decimal(formula.trend.higher_low_weight),
            volume_up_down_weight=decimal(formula.volume.up_down_weight),
            volume_turnover_weight=decimal(formula.volume.turnover_weight),
            structural_location_weight=decimal(
                formula.structural_low.location_weight
            ),
            structural_base_weight=decimal(formula.structural_low.base_weight),
            structural_stabilization_weight=decimal(
                formula.structural_low.stabilization_weight
            ),
        ),
        falling_knife=FallingKnifePolicy(
            long_return_ceiling=decimal(falling.long_return_ceiling),
            acceleration_ceiling=decimal(falling.acceleration_ceiling),
            down_volume_ratio_floor=decimal(falling.down_volume_ratio_floor),
            sector_declining_stock_rs_ceiling=decimal(
                falling.sector_declining_stock_rs_ceiling
            ),
            veto_trigger_count=falling.veto_trigger_count,
            score_cap=decimal(falling.score_cap),
        ),
        confidence=StockConfidencePolicy(
            coverage_weight=decimal(confidence.coverage_weight),
            component_availability_weight=decimal(
                confidence.component_availability_weight
            ),
            quality_weight=decimal(confidence.quality_weight),
            quality_amber_multiplier=decimal(confidence.quality_amber_multiplier),
        ),
        top_k_for_deep_diagnosis=config.top_k_for_deep_diagnosis,
        top_k_for_daily_report=config.top_k_for_daily_report,
        numeric_quantum=decimal(config.numeric_quantum),
    )


__all__ = [
    "STOCK_DISCOVERY_POLICY_FORMAT_VERSION",
    "STOCK_DISCOVERY_RESULT_FORMAT_VERSION",
    "STOCK_DISCOVERY_USAGE_SEMANTICS",
    "ClearanceState",
    "EvidenceAvailability",
    "FallingKnifePolicy",
    "FallingKnifeTrigger",
    "OptionalStockEvidence",
    "PriceLimitState",
    "StockCandidate",
    "StockCandidateConfidence",
    "StockComponentDiagnostic",
    "StockComponentName",
    "StockComponentWeights",
    "StockConfidencePolicy",
    "StockDiscoveryError",
    "StockDiscoveryIntegrityError",
    "StockDiscoveryLineage",
    "StockDiscoveryPolicy",
    "StockDiscoveryReadiness",
    "StockDiscoveryResult",
    "StockEligibilityEvidence",
    "StockEvidenceValue",
    "StockExclusionReason",
    "StockFallingKnifeDiagnostic",
    "StockFormulaPolicy",
    "StockHardFilterDiagnostic",
    "StockHardFilterPolicy",
    "StockHorizonDiagnostic",
    "StockMetric",
    "StockNormalizationPolicy",
    "calculate_stock_discovery",
    "stock_discovery_policy_from_config",
]
