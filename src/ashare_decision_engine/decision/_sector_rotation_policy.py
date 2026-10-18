"""Explicit configuration adapter for the sector-rotation policy."""

from __future__ import annotations

from decimal import Decimal

from ashare_decision_engine.config import SectorRotationConfig
from ashare_decision_engine.decision._sector_rotation_contracts import (
    SectorComponentWeights,
    SectorRotationPolicy,
)


def sector_rotation_policy_from_config(
    config: SectorRotationConfig,
) -> SectorRotationPolicy:
    """Convert strict YAML config to exact Decimal policy values."""

    if not isinstance(config, SectorRotationConfig):
        raise TypeError("config must be a SectorRotationConfig")

    def decimal(value: float) -> Decimal:
        return Decimal(str(value))

    return SectorRotationPolicy(
        policy_version=config.version,
        taxonomy=config.taxonomy,
        taxonomy_version=config.taxonomy_version,
        industry_level=config.industry_level,
        horizons=config.horizons.sessions,
        horizon_weights=tuple(decimal(value) for value in config.horizons.weights),
        component_weights=SectorComponentWeights(
            relative_strength=decimal(config.weights.relative_strength),
            breadth=decimal(config.weights.breadth),
            volume_and_turnover=decimal(config.weights.volume_and_turnover),
            trend_quality=decimal(config.weights.trend_quality),
            earnings_momentum=decimal(config.weights.earnings_momentum),
            valuation=decimal(config.weights.valuation),
            catalyst_evidence=decimal(config.weights.catalyst_evidence),
        ),
        minimum_sector_constituents=config.minimums.sector_constituents,
        minimum_sector_coverage=decimal(config.minimums.sector_coverage),
        minimum_daily_benchmark_coverage=decimal(config.minimums.daily_benchmark_coverage),
        maximum_stale_calendar_days=config.minimums.maximum_stale_calendar_days,
        overextension_return_floor=decimal(config.stage_thresholds.overextension_return_floor),
        overextension_volatility_ratio_floor=decimal(
            config.stage_thresholds.overextension_volatility_ratio_floor
        ),
        emerging_short_rs_floor=decimal(config.stage_thresholds.emerging_short_rs_floor),
        emerging_acceleration_floor=decimal(config.stage_thresholds.emerging_acceleration_floor),
        advancing_score_floor=decimal(config.stage_thresholds.advancing_score_floor),
        advancing_breadth_floor=decimal(config.stage_thresholds.advancing_breadth_floor),
        weakening_acceleration_ceiling=decimal(
            config.stage_thresholds.weakening_acceleration_ceiling
        ),
        weakening_breadth_ceiling=decimal(config.stage_thresholds.weakening_breadth_ceiling),
        declining_score_ceiling=decimal(config.stage_thresholds.declining_score_ceiling),
        declining_long_rs_ceiling=decimal(config.stage_thresholds.declining_long_rs_ceiling),
        quality_amber_confidence_multiplier=decimal(config.quality_amber_confidence_multiplier),
        numeric_quantum=decimal(config.numeric_quantum),
    )
