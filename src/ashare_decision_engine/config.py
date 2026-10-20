from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode

from ashare_decision_engine.orchestration.stages import (
    OPERATION_STAGE_ORDER,
    OperationStageName,
)


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """Safe YAML loader that refuses silent last-key-wins overrides."""


def _construct_unique_mapping(
    loader: _UniqueKeySafeLoader,
    node: MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found an unhashable mapping key",
                key_node.start_mark,
            ) from exc
        if duplicate:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)

Ratio = Annotated[
    StrictFloat,
    Field(ge=0.0, le=1.0, allow_inf_nan=False),
]
NonNegativeFloat = Annotated[
    StrictFloat,
    Field(ge=0.0, allow_inf_nan=False),
]
PositiveFloat = Annotated[
    StrictFloat,
    Field(gt=0.0, allow_inf_nan=False),
]
UnitScore = Annotated[
    StrictFloat,
    Field(ge=-1.0, le=1.0, allow_inf_nan=False),
]
PositiveInt = Annotated[StrictInt, Field(gt=0)]
NonNegativeInt = Annotated[StrictInt, Field(ge=0)]
ProviderName = Annotated[
    str,
    Field(min_length=1, pattern=r"^[a-z][a-z0-9_]*$"),
]
VersionName = Annotated[
    str,
    Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$"),
]
Market = Literal["SSE", "SZSE", "BSE"]
BoardName = Literal["MAIN", "SME", "STAR", "CHINEXT", "BSE"]
ReportingFormat = Literal["json", "markdown", "html"]
_HH_MM_PATTERN = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


class StrictConfigModel(BaseModel):
    """Base for configuration objects that reject misspelled or unknown keys."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        validate_default=True,
    )


def _require_unit_weight_sum(name: str, values: tuple[float, ...]) -> None:
    total = math.fsum(values)
    if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-9):
        raise ValueError(f"{name} weights must sum to 1.0; got {total:.12g}")


def _missing_config_paths(expected: Any, actual: Any, *, prefix: str = "") -> tuple[str, ...]:
    missing: list[str] = []
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        for key, expected_value in expected.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in actual:
                missing.append(path)
                continue
            missing.extend(_missing_config_paths(expected_value, actual[key], prefix=path))
    elif isinstance(expected, list) and isinstance(actual, list):
        for index, (expected_value, actual_value) in enumerate(zip(expected, actual, strict=False)):
            path = f"{prefix}[{index}]"
            missing.extend(_missing_config_paths(expected_value, actual_value, prefix=path))
    return tuple(missing)


class AppConfig(StrictConfigModel):
    """Runtime settings that apply to every pipeline stage."""

    timezone: str = "Asia/Shanghai"
    decision_time: str = "08:30"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("timezone")
    @classmethod
    def validate_iana_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(f"timezone must be a valid IANA timezone: {value!r}") from exc
        return value

    @field_validator("decision_time")
    @classmethod
    def validate_decision_time(cls, value: str) -> str:
        if _HH_MM_PATTERN.fullmatch(value) is None:
            raise ValueError("decision_time must use zero-padded 24-hour HH:MM format")
        return value


class StorageConfig(StrictConfigModel):
    """Local paths are resolved relative to the repository root."""

    data_root: Path = Path("data")
    artifacts_root: Path = Path("artifacts")
    state_db: Path = Path("data/state/decision_engine.sqlite3")


class PrimaryProviderConfig(StrictConfigModel):
    primary: ProviderName


class PrimaryFallbackProviderConfig(PrimaryProviderConfig):
    fallback: ProviderName

    @model_validator(mode="after")
    def validate_distinct_fallback(self) -> Self:
        if self.fallback == self.primary:
            raise ValueError("provider fallback must differ from primary")
        return self


class PrimaryFallbackCrossCheckProviderConfig(PrimaryFallbackProviderConfig):
    cross_check: ProviderName

    @model_validator(mode="after")
    def validate_distinct_cross_check(self) -> Self:
        if self.cross_check in {self.primary, self.fallback}:
            raise ValueError("provider cross_check must differ from primary and fallback")
        return self


class IfindProviderConfig(StrictConfigModel):
    enabled: StrictBool = False
    required_for_mvp: StrictBool = False

    @model_validator(mode="after")
    def validate_required_provider_is_enabled(self) -> Self:
        if self.required_for_mvp and not self.enabled:
            raise ValueError("iFinD must be enabled when required_for_mvp is true")
        return self


class OptionalPaidProvidersConfig(StrictConfigModel):
    ifind: IfindProviderConfig = Field(default_factory=IfindProviderConfig)


class ProvidersConfig(StrictConfigModel):
    security_master: PrimaryFallbackProviderConfig = Field(
        default_factory=lambda: PrimaryFallbackProviderConfig(
            primary="tushare",
            fallback="akshare",
        )
    )
    trading_calendar: PrimaryFallbackProviderConfig = Field(
        default_factory=lambda: PrimaryFallbackProviderConfig(
            primary="tushare",
            fallback="baostock",
        )
    )
    daily_bar: PrimaryFallbackCrossCheckProviderConfig = Field(
        default_factory=lambda: PrimaryFallbackCrossCheckProviderConfig(
            primary="tushare",
            fallback="akshare",
            cross_check="baostock",
        )
    )
    daily_indicator: PrimaryFallbackProviderConfig = Field(
        default_factory=lambda: PrimaryFallbackProviderConfig(
            primary="tushare",
            fallback="akshare",
        )
    )
    adjustment_factor: PrimaryProviderConfig = Field(
        default_factory=lambda: PrimaryProviderConfig(primary="tushare")
    )
    announcements: PrimaryProviderConfig = Field(
        default_factory=lambda: PrimaryProviderConfig(primary="exchange_and_cninfo")
    )
    global_market: PrimaryProviderConfig = Field(
        default_factory=lambda: PrimaryProviderConfig(primary="public_global_adapter")
    )
    optional_paid: OptionalPaidProvidersConfig = Field(default_factory=OptionalPaidProvidersConfig)


class UniverseConfig(StrictConfigModel):
    markets: Annotated[tuple[Market, ...], Field(min_length=1)] = (
        "SSE",
        "SZSE",
        "BSE",
    )
    exclude_suspended_on_decision_day: StrictBool = True
    exclude_delisted_before_decision_day: StrictBool = True
    exclude_listing_age_days_below: NonNegativeInt = 120
    exclude_st_for_candidate_ranking: StrictBool = True
    minimum_median_amount_cny_20_observations: NonNegativeInt = 30_000_000
    minimum_bar_observations_in_60_market_dates: Annotated[
        StrictInt,
        Field(ge=0, le=60),
    ] = 45

    @field_validator("markets")
    @classmethod
    def validate_unique_markets(cls, value: tuple[Market, ...]) -> tuple[Market, ...]:
        if len(value) != len(set(value)):
            raise ValueError("universe.markets must not contain duplicates")
        return value


class FeaturePolicyConfig(StrictConfigModel):
    winsorize_quantiles: tuple[Ratio, Ratio] = (0.01, 0.99)
    standardization: Literal["robust_cross_sectional_zscore"] = "robust_cross_sectional_zscore"
    sector_neutralize_stock_scores: StrictBool = True
    missing_value_policy: Literal["unavailable_not_zero"] = "unavailable_not_zero"

    @model_validator(mode="after")
    def validate_winsorize_quantiles(self) -> Self:
        lower, upper = self.winsorize_quantiles
        if lower >= upper:
            raise ValueError("winsorize_quantiles must be ordered from lower to upper")
        return self


class MarketRegimeWeightsConfig(StrictConfigModel):
    trend: Ratio = 0.25
    breadth: Ratio = 0.25
    liquidity: Ratio = 0.15
    volatility_stress: Ratio = 0.20
    style_relative_strength: Ratio = 0.10
    external_risk: Ratio = 0.05

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "market_regime",
            (
                self.trend,
                self.breadth,
                self.liquidity,
                self.volatility_stress,
                self.style_relative_strength,
                self.external_risk,
            ),
        )
        return self


class MarketRegimeTrendFormulaWeightsConfig(StrictConfigModel):
    short: Ratio = 0.20
    medium: Ratio = 0.30
    long: Ratio = 0.50

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "market_regime.formula.trend_weights",
            (self.short, self.medium, self.long),
        )
        return self


class MarketRegimeBreadthFormulaWeightsConfig(StrictConfigModel):
    latest: Ratio = 0.50
    trailing: Ratio = 0.50

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "market_regime.formula.breadth_weights",
            (self.latest, self.trailing),
        )
        return self


class MarketRegimeLiquidityFormulaWeightsConfig(StrictConfigModel):
    amount: Ratio = 0.50
    turnover: Ratio = 0.50

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "market_regime.formula.liquidity_weights",
            (self.amount, self.turnover),
        )
        return self


class MarketRegimeStressFormulaWeightsConfig(StrictConfigModel):
    volatility: Ratio = 0.50
    drawdown: Ratio = 0.35
    down_fraction: Ratio = 0.15

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "market_regime.formula.stress_weights",
            (self.volatility, self.drawdown, self.down_fraction),
        )
        return self


class MarketRegimeFormulaConfig(StrictConfigModel):
    version: VersionName = "market-regime-formula.v1"
    trend_weights: MarketRegimeTrendFormulaWeightsConfig = Field(
        default_factory=MarketRegimeTrendFormulaWeightsConfig
    )
    breadth_weights: MarketRegimeBreadthFormulaWeightsConfig = Field(
        default_factory=MarketRegimeBreadthFormulaWeightsConfig
    )
    liquidity_weights: MarketRegimeLiquidityFormulaWeightsConfig = Field(
        default_factory=MarketRegimeLiquidityFormulaWeightsConfig
    )
    stress_weights: MarketRegimeStressFormulaWeightsConfig = Field(
        default_factory=MarketRegimeStressFormulaWeightsConfig
    )


class MarketRegimeExposureBandsConfig(StrictConfigModel):
    risk_on: tuple[Ratio, Ratio] = Field(default=(0.70, 0.90), alias="RISK_ON")
    selective_risk_on: tuple[Ratio, Ratio] = Field(
        default=(0.50, 0.75),
        alias="SELECTIVE_RISK_ON",
    )
    neutral: tuple[Ratio, Ratio] = Field(default=(0.30, 0.55), alias="NEUTRAL")
    risk_off: tuple[Ratio, Ratio] = Field(default=(0.10, 0.35), alias="RISK_OFF")
    stress: tuple[Ratio, Ratio] = Field(default=(0.00, 0.15), alias="STRESS")

    @model_validator(mode="after")
    def validate_band_order(self) -> Self:
        bands = (
            ("RISK_ON", self.risk_on),
            ("SELECTIVE_RISK_ON", self.selective_risk_on),
            ("NEUTRAL", self.neutral),
            ("RISK_OFF", self.risk_off),
            ("STRESS", self.stress),
        )
        for name, (lower, upper) in bands:
            if lower > upper:
                raise ValueError(f"{name} exposure band lower bound exceeds upper bound")
        for (safer_name, safer_band), (riskier_name, riskier_band) in pairwise(bands):
            if riskier_band[0] >= safer_band[0] or riskier_band[1] >= safer_band[1]:
                raise ValueError(f"{riskier_name} exposure band must be below {safer_name}")
        return self


class MarketRegimeWindowsConfig(StrictConfigModel):
    trend_short_sessions: PositiveInt = 20
    trend_medium_sessions: PositiveInt = 60
    trend_long_sessions: PositiveInt = 120
    liquidity_short_sessions: PositiveInt = 5
    liquidity_baseline_sessions: PositiveInt = 20
    minimum_history_sessions: PositiveInt = 20

    @model_validator(mode="after")
    def validate_windows(self) -> Self:
        if not (
            self.trend_short_sessions
            < self.trend_medium_sessions
            < self.trend_long_sessions
        ):
            raise ValueError("market-regime trend windows must be strictly increasing")
        if self.liquidity_short_sessions > self.liquidity_baseline_sessions:
            raise ValueError(
                "market-regime liquidity short window cannot exceed its baseline"
            )
        if self.minimum_history_sessions > self.trend_short_sessions:
            raise ValueError(
                "market-regime minimum history cannot exceed the short window"
            )
        return self


class MarketRegimeMinimumsConfig(StrictConfigModel):
    cross_section_size: PositiveInt = 3
    style_cohort_size: PositiveInt = 1
    minimum_latest_return_coverage: Ratio = 0.60
    minimum_indicator_coverage: Ratio = 0.60
    minimum_horizon_symbol_coverage: Ratio = 0.60
    minimum_historical_daily_coverage: Ratio = 0.60


class MarketRegimeNormalizationConfig(StrictConfigModel):
    trend_return_scale: PositiveFloat = 0.08
    liquidity_change_scale: PositiveFloat = 0.30
    style_spread_scale: PositiveFloat = 0.10
    normal_annualized_volatility: PositiveFloat = 0.25
    normal_drawdown: PositiveFloat = 0.10
    normal_down_fraction: Ratio = 0.50


class MarketRegimeThresholdsConfig(StrictConfigModel):
    risk_on_min: UnitScore = 0.45
    selective_risk_on_min: UnitScore = 0.15
    neutral_min: UnitScore = -0.20
    risk_off_min: UnitScore = -0.50
    style_agreement_for_broad_risk_on: UnitScore = 0.20

    @model_validator(mode="after")
    def validate_label_order(self) -> Self:
        if not (
            self.risk_on_min
            > self.selective_risk_on_min
            > self.neutral_min
            > self.risk_off_min
        ):
            raise ValueError("market-regime label thresholds must be strictly descending")
        return self


class MarketRegimeHysteresisConfig(StrictConfigModel):
    margin: Ratio = 0.05
    stress_exit_score: UnitScore = -0.25
    maximum_prior_gap_days: PositiveInt = 7


class MarketRegimeStressConfig(StrictConfigModel):
    hard_annualized_volatility: PositiveFloat = 0.60
    hard_drawdown: Annotated[
        StrictFloat,
        Field(ge=-1.0, lt=0.0, allow_inf_nan=False),
    ] = -0.20
    hard_down_fraction: Ratio = 0.85


class MarketRegimeConfidenceConfig(StrictConfigModel):
    coverage_weight: Ratio = 0.40
    agreement_weight: Ratio = 0.35
    boundary_distance_weight: Ratio = 0.25
    boundary_full_distance: PositiveFloat = 0.25
    transition_penalty: Ratio = 0.10
    quality_amber_multiplier: Annotated[
        StrictFloat,
        Field(gt=0.0, le=1.0, allow_inf_nan=False),
    ] = 0.80

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "market_regime.confidence",
            (
                self.coverage_weight,
                self.agreement_weight,
                self.boundary_distance_weight,
            ),
        )
        return self


class MarketRegimeConfig(StrictConfigModel):
    version: VersionName = "regime_baseline.v1"
    windows: MarketRegimeWindowsConfig = Field(default_factory=MarketRegimeWindowsConfig)
    minimums: MarketRegimeMinimumsConfig = Field(default_factory=MarketRegimeMinimumsConfig)
    weights: MarketRegimeWeightsConfig = Field(default_factory=MarketRegimeWeightsConfig)
    formula: MarketRegimeFormulaConfig = Field(default_factory=MarketRegimeFormulaConfig)
    normalization: MarketRegimeNormalizationConfig = Field(
        default_factory=MarketRegimeNormalizationConfig
    )
    thresholds: MarketRegimeThresholdsConfig = Field(
        default_factory=MarketRegimeThresholdsConfig
    )
    hysteresis: MarketRegimeHysteresisConfig = Field(
        default_factory=MarketRegimeHysteresisConfig
    )
    stress: MarketRegimeStressConfig = Field(default_factory=MarketRegimeStressConfig)
    confidence: MarketRegimeConfidenceConfig = Field(
        default_factory=MarketRegimeConfidenceConfig
    )
    exposure_bands: MarketRegimeExposureBandsConfig = Field(
        default_factory=MarketRegimeExposureBandsConfig
    )
    numeric_quantum: PositiveFloat = 1e-12


class SectorRotationWeightsConfig(StrictConfigModel):
    relative_strength: Ratio = 0.30
    breadth: Ratio = 0.20
    volume_and_turnover: Ratio = 0.15
    trend_quality: Ratio = 0.15
    earnings_momentum: Ratio = 0.10
    valuation: Ratio = 0.05
    catalyst_evidence: Ratio = 0.05

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "sector_rotation",
            (
                self.relative_strength,
                self.breadth,
                self.volume_and_turnover,
                self.trend_quality,
                self.earnings_momentum,
                self.valuation,
                self.catalyst_evidence,
            ),
        )
        return self


class SectorRotationHorizonConfig(StrictConfigModel):
    sessions: Annotated[tuple[PositiveInt, ...], Field(min_length=1)] = (20, 60, 120)
    weights: Annotated[tuple[Ratio, ...], Field(min_length=1)] = (0.20, 0.30, 0.50)

    @model_validator(mode="after")
    def validate_horizons(self) -> Self:
        if self.sessions != tuple(sorted(set(self.sessions))):
            raise ValueError("sector horizons must be strictly increasing and unique")
        if len(self.sessions) != len(self.weights):
            raise ValueError("sector horizon sessions and weights must have equal length")
        if self.sessions[-1] < 2 * self.sessions[0]:
            raise ValueError(
                "sector longest horizon must be at least twice the shortest horizon"
            )
        _require_unit_weight_sum("sector_rotation.horizons", self.weights)
        return self


class SectorRotationMinimumsConfig(StrictConfigModel):
    sector_constituents: PositiveInt = 3
    sector_coverage: Ratio = 0.60
    daily_benchmark_coverage: Ratio = 0.60
    maximum_stale_calendar_days: NonNegativeInt = 7


class SectorStageThresholdsConfig(StrictConfigModel):
    overextension_return_floor: UnitScore = 0.25
    overextension_volatility_ratio_floor: PositiveFloat = 1.50
    emerging_short_rs_floor: UnitScore = 0.02
    emerging_acceleration_floor: UnitScore = 0.02
    advancing_score_floor: UnitScore = 0.25
    advancing_breadth_floor: Ratio = 0.60
    weakening_acceleration_ceiling: UnitScore = -0.02
    weakening_breadth_ceiling: Ratio = 0.45
    declining_score_ceiling: UnitScore = -0.25
    declining_long_rs_ceiling: UnitScore = -0.05


class SectorRotationConfig(StrictConfigModel):
    version: VersionName = "sector_baseline.v1"
    taxonomy: VersionName = "citic"
    taxonomy_version: VersionName = "2024"
    industry_level: PositiveInt = 1
    horizons: SectorRotationHorizonConfig = Field(default_factory=SectorRotationHorizonConfig)
    weights: SectorRotationWeightsConfig = Field(default_factory=SectorRotationWeightsConfig)
    minimums: SectorRotationMinimumsConfig = Field(
        default_factory=SectorRotationMinimumsConfig
    )
    stage_thresholds: SectorStageThresholdsConfig = Field(
        default_factory=SectorStageThresholdsConfig
    )
    quality_amber_confidence_multiplier: Ratio = 0.80
    numeric_quantum: PositiveFloat = 1e-12


class StockDiscoveryWeightsConfig(StrictConfigModel):
    relative_strength: Ratio = 0.22
    trend_and_structure: Ratio = 0.22
    structural_low: Ratio = 0.18
    volume_quality: Ratio = 0.12
    fundamental_quality: Ratio = 0.14
    valuation: Ratio = 0.06
    catalyst_evidence: Ratio = 0.06

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "stock_discovery",
            (
                self.relative_strength,
                self.trend_and_structure,
                self.structural_low,
                self.volume_quality,
                self.fundamental_quality,
                self.valuation,
                self.catalyst_evidence,
            ),
        )
        return self


class StockDiscoveryHorizonConfig(StrictConfigModel):
    sessions: Annotated[tuple[PositiveInt, ...], Field(min_length=2)] = (20, 60, 120)
    weights: Annotated[tuple[Ratio, ...], Field(min_length=2)] = (0.20, 0.30, 0.50)

    @model_validator(mode="after")
    def validate_horizons(self) -> Self:
        if self.sessions != tuple(sorted(set(self.sessions))):
            raise ValueError("stock-discovery horizons must be strictly increasing and unique")
        if len(self.sessions) != len(self.weights):
            raise ValueError(
                "stock-discovery horizon sessions and weights must have equal length"
            )
        _require_unit_weight_sum("stock_discovery.horizons", self.weights)
        return self


class StockDiscoveryHardFiltersConfig(StrictConfigModel):
    allowed_boards: Annotated[tuple[BoardName, ...], Field(min_length=1)] = (
        "MAIN",
        "SME",
        "STAR",
        "CHINEXT",
        "BSE",
    )
    minimum_history_sessions: PositiveInt = 120
    liquidity_window_sessions: PositiveInt = 20
    require_industry_membership: StrictBool = True
    exclude_latest_observed_suspension: StrictBool = True
    require_corporate_action_clearance: StrictBool = False
    require_price_limit_clearance: StrictBool = False
    minimum_latest_data_coverage: Ratio = 0.60

    @field_validator("allowed_boards")
    @classmethod
    def validate_unique_values(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("stock-discovery allowed values must not contain duplicates")
        return value

    @model_validator(mode="after")
    def validate_windows(self) -> Self:
        if self.liquidity_window_sessions > self.minimum_history_sessions:
            raise ValueError(
                "stock-discovery liquidity window cannot exceed minimum history"
            )
        return self


class StockDiscoveryNormalizationConfig(StrictConfigModel):
    relative_strength_scale: PositiveFloat = 0.20
    trend_slope_scale: PositiveFloat = 0.05
    volume_expansion_scale: PositiveFloat = 1.00
    structural_low_location_target: Ratio = 0.25
    structural_low_location_width: PositiveFloat = 0.25
    volatility_ratio_scale: PositiveFloat = 2.00

    @model_validator(mode="after")
    def validate_location_band(self) -> Self:
        if self.structural_low_location_width > 1.0:
            raise ValueError("structural-low location width cannot exceed 1")
        return self


class StockDiscoveryRelativeStrengthFormulaConfig(StrictConfigModel):
    market_weight: Ratio = 0.60
    sector_weight: Ratio = 0.40

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "stock_discovery.formula.relative_strength",
            (self.market_weight, self.sector_weight),
        )
        return self


class StockDiscoveryTrendFormulaConfig(StrictConfigModel):
    short_slope_weight: Ratio = 0.30
    medium_slope_weight: Ratio = 0.30
    reclaim_weight: Ratio = 0.20
    higher_low_weight: Ratio = 0.20

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "stock_discovery.formula.trend",
            (
                self.short_slope_weight,
                self.medium_slope_weight,
                self.reclaim_weight,
                self.higher_low_weight,
            ),
        )
        return self


class StockDiscoveryVolumeFormulaConfig(StrictConfigModel):
    up_down_weight: Ratio = 0.50
    turnover_weight: Ratio = 0.50

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "stock_discovery.formula.volume",
            (self.up_down_weight, self.turnover_weight),
        )
        return self


class StockDiscoveryStructuralLowFormulaConfig(StrictConfigModel):
    location_weight: Ratio = 0.40
    base_weight: Ratio = 0.30
    stabilization_weight: Ratio = 0.30

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "stock_discovery.formula.structural_low",
            (self.location_weight, self.base_weight, self.stabilization_weight),
        )
        return self


class StockDiscoveryFormulaConfig(StrictConfigModel):
    relative_strength: StockDiscoveryRelativeStrengthFormulaConfig = Field(
        default_factory=StockDiscoveryRelativeStrengthFormulaConfig
    )
    trend: StockDiscoveryTrendFormulaConfig = Field(
        default_factory=StockDiscoveryTrendFormulaConfig
    )
    volume: StockDiscoveryVolumeFormulaConfig = Field(
        default_factory=StockDiscoveryVolumeFormulaConfig
    )
    structural_low: StockDiscoveryStructuralLowFormulaConfig = Field(
        default_factory=StockDiscoveryStructuralLowFormulaConfig
    )


class StockDiscoveryFallingKnifeConfig(StrictConfigModel):
    long_return_ceiling: UnitScore = -0.20
    acceleration_ceiling: UnitScore = -0.05
    down_volume_ratio_floor: PositiveFloat = 1.30
    sector_declining_stock_rs_ceiling: UnitScore = 0.00
    veto_trigger_count: PositiveInt = 2
    score_cap: Ratio = 0.25


class StockDiscoveryConfidenceConfig(StrictConfigModel):
    coverage_weight: Ratio = 0.40
    component_availability_weight: Ratio = 0.30
    quality_weight: Ratio = 0.30
    quality_amber_multiplier: Annotated[
        StrictFloat,
        Field(gt=0.0, le=1.0, allow_inf_nan=False),
    ] = 0.80

    @model_validator(mode="after")
    def validate_total_weight(self) -> Self:
        _require_unit_weight_sum(
            "stock_discovery.confidence",
            (
                self.coverage_weight,
                self.component_availability_weight,
                self.quality_weight,
            ),
        )
        return self


class StockDiscoveryConfig(StrictConfigModel):
    version: VersionName = "stock_discovery.v1"
    formula_version: VersionName = "stock-opportunity-score.v1"
    horizons: StockDiscoveryHorizonConfig = Field(
        default_factory=StockDiscoveryHorizonConfig
    )
    weights: StockDiscoveryWeightsConfig = Field(default_factory=StockDiscoveryWeightsConfig)
    hard_filters: StockDiscoveryHardFiltersConfig = Field(
        default_factory=StockDiscoveryHardFiltersConfig
    )
    normalization: StockDiscoveryNormalizationConfig = Field(
        default_factory=StockDiscoveryNormalizationConfig
    )
    formula: StockDiscoveryFormulaConfig = Field(
        default_factory=StockDiscoveryFormulaConfig
    )
    falling_knife: StockDiscoveryFallingKnifeConfig = Field(
        default_factory=StockDiscoveryFallingKnifeConfig
    )
    confidence: StockDiscoveryConfidenceConfig = Field(
        default_factory=StockDiscoveryConfidenceConfig
    )
    top_k_for_deep_diagnosis: PositiveInt = 30
    top_k_for_daily_report: PositiveInt = 10
    numeric_quantum: PositiveFloat = 1e-12

    @field_validator("numeric_quantum")
    @classmethod
    def validate_numeric_quantum(cls, value: float) -> float:
        normalized = Decimal(str(value)).normalize()
        exponent = normalized.as_tuple().exponent
        if (
            normalized.as_tuple().digits != (1,)
            or not isinstance(exponent, int)
            or not -18 <= exponent <= 0
        ):
            raise ValueError(
                "stock-discovery numeric_quantum must be a power of ten "
                "from 1e-18 through 1"
            )
        return value

    @model_validator(mode="after")
    def validate_candidate_funnel_sizes(self) -> Self:
        if self.top_k_for_daily_report > self.top_k_for_deep_diagnosis:
            raise ValueError("top_k_for_daily_report must not exceed top_k_for_deep_diagnosis")
        if self.hard_filters.minimum_history_sessions < self.horizons.sessions[-1]:
            raise ValueError(
                "stock-discovery minimum history must cover the longest score horizon"
            )
        return self


class BacktestSlippageCapacityConfig(StrictConfigModel):
    """Versioned liquidity-capacity and adverse-price research assumptions."""

    capacity_lookback_sessions: PositiveInt = 20
    maximum_participation_rate: Annotated[
        StrictFloat,
        Field(gt=0.0, le=1.0, allow_inf_nan=False),
    ] = 0.05
    base_slippage_rate: Ratio = 0.0005
    volatility_coefficient: NonNegativeFloat = 0.005
    participation_coefficient: NonNegativeFloat = 0.01
    maximum_slippage_rate: Annotated[
        StrictFloat,
        Field(gt=0.0, lt=1.0, allow_inf_nan=False),
    ] = 0.02

    @model_validator(mode="after")
    def validate_slippage_bounds(self) -> Self:
        if self.base_slippage_rate > self.maximum_slippage_rate:
            raise ValueError(
                "backtest base_slippage_rate cannot exceed maximum_slippage_rate"
            )
        return self


class BacktestConfig(StrictConfigModel):
    """Configuration owned by the deterministic daily A-share simulator."""

    policy_version: VersionName = "a-share-backtest-policy.v1"
    cash_quantum_cny: PositiveFloat = 0.01
    slippage_capacity: BacktestSlippageCapacityConfig = Field(
        default_factory=BacktestSlippageCapacityConfig
    )


DrawdownThreshold = Annotated[
    StrictFloat,
    Field(ge=-1.0, lt=0.0, allow_inf_nan=False),
]

NegativeReturnThreshold = Annotated[
    StrictFloat,
    Field(ge=-1.0, lt=0.0, allow_inf_nan=False),
]

OpenRatio = Annotated[
    StrictFloat,
    Field(gt=0.0, lt=1.0, allow_inf_nan=False),
]


class DrawdownDeRiskLevelConfig(StrictConfigModel):
    threshold: DrawdownThreshold
    exposure_multiplier: Ratio


class PortfolioPolicyConfig(StrictConfigModel):
    version: VersionName = "portfolio-policy.v1"
    action_policy_version: VersionName = "action-policy.v1"
    formula_version: VersionName = "constrained-inverse-risk.v1"
    max_single_stock_weight: Annotated[
        StrictFloat, Field(gt=0.0, le=1.0, allow_inf_nan=False)
    ] = 0.15
    max_issuer_weight: Annotated[
        StrictFloat, Field(gt=0.0, le=1.0, allow_inf_nan=False)
    ] = 0.15
    max_sector_weight: Annotated[
        StrictFloat, Field(gt=0.0, le=1.0, allow_inf_nan=False)
    ] = 0.35
    max_correlated_cluster_weight: Annotated[
        StrictFloat, Field(gt=0.0, le=1.0, allow_inf_nan=False)
    ] = 0.45
    max_daily_turnover: Ratio = 0.20
    minimum_cash_buffer: Ratio = 0.10
    target_annualized_volatility: PositiveFloat = 0.18
    risk_lookback_sessions: Annotated[StrictInt, Field(ge=2, le=10_000)] = 60
    minimum_risk_observations: Annotated[StrictInt, Field(ge=2, le=10_000)] = 40
    annualization_sessions: Annotated[StrictInt, Field(gt=0, le=10_000)] = 252
    volatility_floor: PositiveFloat = 0.10
    correlation_threshold: Annotated[
        StrictFloat, Field(gt=0.0, le=1.0, allow_inf_nan=False)
    ] = 0.70
    minimum_correlation_overlap: Annotated[StrictInt, Field(ge=2, le=10_000)] = 40
    maximum_adv_participation_rate: OpenRatio = 0.05
    maximum_exit_days: PositiveInt = 5
    minimum_position_weight: Ratio = 0.005
    new_position_multiplier: Ratio = 0.75
    minimum_candidate_score: Ratio = 0.50
    minimum_candidate_confidence: Ratio = 0.50
    quality_amber_multiplier: Ratio = 0.80
    conviction_multiplier_floor: PositiveFloat = 0.50
    conviction_multiplier_ceiling: PositiveFloat = 1.50
    sector_score_floor_multiplier: Ratio = 0.50
    target_envelope_half_width: Ratio = 0.005
    entry_trade_threshold: Ratio = 0.010
    exit_trade_threshold: Ratio = 0.005
    action_retention_band: Ratio = 0.0025
    maximum_prior_action_age_days: PositiveInt = 7
    maximum_portfolio_age_days: PositiveInt = 7
    maximum_risk_evidence_age_days: PositiveInt = 7
    minimum_nav_history_observations: Annotated[
        StrictInt,
        Field(ge=2, le=10_000),
    ] = 60
    minimum_nav_history_span_days: Annotated[
        StrictInt,
        Field(gt=0, le=10_000),
    ] = 90
    maximum_nav_history_gap_days: Annotated[
        StrictInt,
        Field(gt=0, le=366),
    ] = 14
    incomplete_nav_history_exposure_multiplier: Ratio = 0.35
    risk_metric_quantum: Annotated[
        StrictFloat,
        Field(gt=0.0, le=0.001, allow_inf_nan=False),
    ] = 0.000000000001
    weight_quantum: Annotated[
        StrictFloat,
        Field(gt=0.0, le=0.001, allow_inf_nan=False),
    ] = 0.00000001
    drawdown_de_risk_levels: Annotated[
        tuple[DrawdownDeRiskLevelConfig, ...],
        Field(min_length=1),
    ] = Field(
        default_factory=lambda: (
            DrawdownDeRiskLevelConfig(threshold=-0.08, exposure_multiplier=0.80),
            DrawdownDeRiskLevelConfig(threshold=-0.12, exposure_multiplier=0.60),
            DrawdownDeRiskLevelConfig(threshold=-0.18, exposure_multiplier=0.35),
        )
    )

    @model_validator(mode="after")
    def validate_portfolio_policy(self) -> Self:
        for field_name, raw_quantum in (
            ("risk_metric_quantum", self.risk_metric_quantum),
            ("weight_quantum", self.weight_quantum),
        ):
            quantum = Decimal(str(raw_quantum)).normalize()
            exponent = quantum.as_tuple().exponent
            if (
                quantum.as_tuple().digits != (1,)
                or not isinstance(exponent, int)
                or not -18 <= exponent <= 0
            ):
                raise ValueError(
                    f"{field_name} must be a power of ten from 1e-18 through 1"
                )
        if self.max_single_stock_weight > self.max_issuer_weight:
            raise ValueError("single-stock cap must not exceed issuer cap")
        if self.max_issuer_weight > self.max_sector_weight:
            raise ValueError("issuer cap must not exceed sector cap")
        if self.max_single_stock_weight > self.max_correlated_cluster_weight:
            raise ValueError("single-stock cap must not exceed correlation-cluster cap")
        if self.minimum_cash_buffer >= 1.0:
            raise ValueError("minimum cash buffer must leave room for equity exposure")
        if self.minimum_position_weight > self.max_single_stock_weight:
            raise ValueError("minimum position weight must not exceed the single-stock cap")
        if self.minimum_risk_observations > self.risk_lookback_sessions:
            raise ValueError("minimum risk observations must not exceed the risk lookback")
        if self.minimum_correlation_overlap > self.risk_lookback_sessions:
            raise ValueError("minimum correlation overlap must not exceed the risk lookback")
        if self.conviction_multiplier_floor > 1.0:
            raise ValueError("conviction multiplier floor must not exceed one")
        if self.conviction_multiplier_ceiling < 1.0:
            raise ValueError("conviction multiplier ceiling must be at least one")
        if self.conviction_multiplier_floor > self.conviction_multiplier_ceiling:
            raise ValueError("conviction multiplier bounds are reversed")
        if self.action_retention_band > min(
            self.entry_trade_threshold,
            self.exit_trade_threshold,
        ):
            raise ValueError("action retention band must fit inside both trade thresholds")
        if self.weight_quantum > min(
            self.minimum_position_weight,
            self.target_envelope_half_width,
            self.entry_trade_threshold,
            self.exit_trade_threshold,
        ):
            raise ValueError("weight quantum is too coarse for configured portfolio thresholds")
        levels = self.drawdown_de_risk_levels
        for previous, current in pairwise(levels):
            if current.threshold >= previous.threshold:
                raise ValueError("drawdown thresholds must become progressively more severe")
            if current.exposure_multiplier > previous.exposure_multiplier:
                raise ValueError(
                    "exposure multipliers must not rise at more severe drawdown levels"
                )
        if self.incomplete_nav_history_exposure_multiplier > min(
            item.exposure_multiplier for item in levels
        ):
            raise ValueError(
                "incomplete NAV-history multiplier must be no greater than the "
                "most severe drawdown multiplier"
            )
        return self


class ForecastLabelConfig(StrictConfigModel):
    """Versioned event thresholds for each configured forecast horizon."""

    upside_excess_return_thresholds: Annotated[
        tuple[PositiveFloat, ...],
        Field(min_length=1),
    ] = (0.010, 0.015, 0.025, 0.040)
    downside_excess_return_thresholds: Annotated[
        tuple[NegativeReturnThreshold, ...],
        Field(min_length=1),
    ] = (-0.010, -0.015, -0.025, -0.040)
    return_quantum: Annotated[
        StrictFloat,
        Field(gt=0.0, le=1.0, allow_inf_nan=False),
    ] = 1e-12

    @model_validator(mode="after")
    def validate_threshold_ladders(self) -> Self:
        if any(
            current < previous
            for previous, current in pairwise(self.upside_excess_return_thresholds)
        ):
            raise ValueError(
                "forecast upside thresholds must be nondecreasing by horizon"
            )
        if any(
            current > previous
            for previous, current in pairwise(self.downside_excess_return_thresholds)
        ):
            raise ValueError(
                "forecast downside thresholds must be nonincreasing by horizon"
            )
        quantum = Decimal(str(self.return_quantum)).normalize()
        exponent = quantum.as_tuple().exponent
        if (
            quantum.as_tuple().digits != (1,)
            or not isinstance(exponent, int)
            or not -18 <= exponent <= 0
        ):
            raise ValueError(
                "forecast return_quantum must be a power of ten from 1e-18 through 1"
            )
        return self


class ForecastWalkForwardConfig(StrictConfigModel):
    """Chronological research windows and minimum sample requirements."""

    minimum_train_sessions: PositiveInt = 960
    calibration_sessions: PositiveInt = 120
    test_sessions: PositiveInt = 60
    step_sessions: PositiveInt = 60
    embargo_sessions: PositiveInt = 20
    minimum_train_rows: PositiveInt = 2_000
    minimum_calibration_rows: PositiveInt = 400
    minimum_test_rows: PositiveInt = 400
    minimum_class_rows: PositiveInt = 50

    @model_validator(mode="after")
    def validate_windows_and_samples(self) -> Self:
        if self.step_sessions < self.test_sessions:
            raise ValueError(
                "forecast step_sessions must not be shorter than test_sessions"
            )
        for name, rows in (
            ("minimum_train_rows", self.minimum_train_rows),
            ("minimum_calibration_rows", self.minimum_calibration_rows),
            ("minimum_test_rows", self.minimum_test_rows),
        ):
            if rows < 2 * self.minimum_class_rows:
                raise ValueError(
                    f"forecast {name} must accommodate both minimum class counts"
                )
        return self


class ForecastLightGBMConfig(StrictConfigModel):
    """Closed deterministic LightGBM challenger parameters."""

    enabled: StrictBool = True
    boosting_type: Literal["gbdt"] = "gbdt"
    num_leaves: Annotated[StrictInt, Field(ge=2, le=1_024)] = 31
    max_depth: Annotated[StrictInt, Field(ge=-1, le=64)] = -1
    learning_rate: Annotated[
        StrictFloat,
        Field(gt=0.0, le=1.0, allow_inf_nan=False),
    ] = 0.05
    n_estimators: PositiveInt = 300
    min_child_samples: PositiveInt = 20
    min_split_gain: NonNegativeFloat = 0.0
    feature_fraction: Annotated[
        StrictFloat,
        Field(gt=0.0, le=1.0, allow_inf_nan=False),
    ] = 1.0
    bagging_fraction: Annotated[
        StrictFloat,
        Field(gt=0.0, le=1.0, allow_inf_nan=False),
    ] = 1.0
    bagging_freq: Literal[0] = 0
    lambda_l1: NonNegativeFloat = 0.0
    lambda_l2: NonNegativeFloat = 1.0
    deterministic: Literal[True] = True
    force_col_wise: Literal[True] = True
    num_threads: Literal[1] = 1
    seed_policy: Literal["all_lightgbm_seeds_equal_model_seed"] = (
        "all_lightgbm_seeds_equal_model_seed"
    )

    @model_validator(mode="after")
    def validate_deterministic_tree_shape(self) -> Self:
        if self.max_depth == 0:
            raise ValueError("forecast LightGBM max_depth must be -1 or positive")
        if self.max_depth > 0 and self.num_leaves > 2**self.max_depth:
            raise ValueError(
                "forecast LightGBM num_leaves cannot exceed 2**max_depth"
            )
        if self.feature_fraction != 1.0 or self.bagging_fraction != 1.0:
            raise ValueError(
                "forecast LightGBM v1 disables stochastic feature and row sampling"
            )
        return self


class ForecastModelConfig(StrictConfigModel):
    """Deterministic linear baselines and optional nonlinear challenger."""

    seed: Annotated[StrictInt, Field(ge=0, le=2_147_483_647)] = 1_729
    standardization: Literal["train_only_standard_scaler"] = (
        "train_only_standard_scaler"
    )
    missing_value_policy: Literal["abstain_not_impute"] = "abstain_not_impute"
    logistic_c: PositiveFloat = 1.0
    logistic_max_iterations: PositiveInt = 2_000
    ridge_alpha: PositiveFloat = 1.0
    lightgbm: ForecastLightGBMConfig = Field(default_factory=ForecastLightGBMConfig)


class ForecastCalibrationConfig(StrictConfigModel):
    """Validation-only probability calibration and diagnostic binning."""

    method_selection: Literal["validation_only_platt_or_isotonic"] = (
        "validation_only_platt_or_isotonic"
    )
    fit_fraction: OpenRatio = 0.50
    minimum_samples_per_partition: PositiveInt = 100
    reliability_bins: Annotated[StrictInt, Field(ge=2, le=100)] = 10
    log_loss_epsilon: Annotated[
        StrictFloat,
        Field(gt=0.0, lt=0.5, allow_inf_nan=False),
    ] = 1e-12
    tie_breaker: Literal["platt"] = "platt"


class ForecastPromotionConfig(StrictConfigModel):
    """Evidence thresholds; satisfying them never bypasses source readiness."""

    minimum_folds: Annotated[StrictInt, Field(ge=2)] = 4
    minimum_oos_rows: PositiveInt = 1_600
    minimum_label_coverage: Annotated[
        StrictFloat,
        Field(gt=0.0, le=1.0, allow_inf_nan=False),
    ] = 0.90
    minimum_brier_improvement: PositiveFloat = 0.001
    minimum_log_loss_improvement: PositiveFloat = 0.001
    maximum_expected_calibration_error: Annotated[
        StrictFloat,
        Field(gt=0.0, le=1.0, allow_inf_nan=False),
    ] = 0.08
    minimum_winning_fold_fraction: Annotated[
        StrictFloat,
        Field(gt=0.5, le=1.0, allow_inf_nan=False),
    ] = 0.75
    maximum_single_fold_improvement_share: OpenRatio = 0.50
    precision_at_k: PositiveInt = 30
    assumed_round_trip_cost_rate: OpenRatio = 0.002
    minimum_top_k_cost_adjusted_excess_return: NonNegativeFloat = 0.0
    require_cost_aware_backtest: Literal[True] = True


class ForecastConfig(StrictConfigModel):
    """Complete, versioned P7 research and model-promotion policy."""

    policy_version: VersionName = "forecast-policy.v1"
    feature_set_version: VersionName = "forecast-p5-core-feature-set.v1"
    label_version: VersionName = "forecast-excess-return-labels.v1"
    feature_decision_time_local: Literal["08:30"] = "08:30"
    regular_session_close_time_local: Literal["15:00"] = "15:00"
    horizons_trading_days: Annotated[tuple[PositiveInt, ...], Field(min_length=1)] = (
        3,
        5,
        10,
        20,
    )
    benchmark: Literal["equal_weight_effective_universe_daily.v1"] = (
        "equal_weight_effective_universe_daily.v1"
    )
    primary_baseline: Literal["regularized_logistic_regression"] = "regularized_logistic_regression"
    regression_baseline: Literal["ridge_regression"] = "ridge_regression"
    challenger: Literal["lightgbm"] = "lightgbm"
    labels: ForecastLabelConfig = Field(default_factory=ForecastLabelConfig)
    walk_forward: ForecastWalkForwardConfig = Field(
        default_factory=ForecastWalkForwardConfig
    )
    models: ForecastModelConfig = Field(default_factory=ForecastModelConfig)
    calibration: ForecastCalibrationConfig = Field(
        default_factory=ForecastCalibrationConfig
    )
    promotion: ForecastPromotionConfig = Field(
        default_factory=ForecastPromotionConfig
    )

    @field_validator("horizons_trading_days")
    @classmethod
    def validate_horizons(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if value != (3, 5, 10, 20):
            raise ValueError(
                "Forecast V1 horizons are fixed to the canonical (3, 5, 10, 20) "
                "official-session sequence"
            )
        return value

    @model_validator(mode="after")
    def validate_forecast_policy(self) -> Self:
        horizon_count = len(self.horizons_trading_days)
        if len(self.labels.upside_excess_return_thresholds) != horizon_count or len(
            self.labels.downside_excess_return_thresholds
        ) != horizon_count:
            raise ValueError(
                "forecast upside/downside threshold counts must match horizons"
            )

        longest_horizon = self.horizons_trading_days[-1]
        windows = self.walk_forward
        if windows.embargo_sessions < longest_horizon:
            raise ValueError(
                "forecast embargo must cover the longest forecast horizon"
            )
        if windows.minimum_train_sessions <= longest_horizon + windows.embargo_sessions:
            raise ValueError(
                "forecast minimum training window must exceed horizon plus embargo"
            )
        if windows.calibration_sessions < 2 * longest_horizon + windows.embargo_sessions:
            raise ValueError(
                "forecast calibration window must cover two horizon blocks plus embargo"
            )
        if windows.test_sessions < longest_horizon:
            raise ValueError(
                "forecast test window must cover the longest forecast horizon"
            )

        fit_sessions = math.floor(
            windows.calibration_sessions * self.calibration.fit_fraction
        )
        selection_sessions = windows.calibration_sessions - fit_sessions
        minimum_partition_sessions = longest_horizon + windows.embargo_sessions
        if min(fit_sessions, selection_sessions) < minimum_partition_sessions:
            raise ValueError(
                "forecast calibration fit fraction cannot satisfy horizon and embargo "
                "inside both calibration partitions"
            )

        fit_rows = math.floor(
            windows.minimum_calibration_rows * self.calibration.fit_fraction
        )
        selection_rows = windows.minimum_calibration_rows - fit_rows
        minimum_partition_rows = max(
            self.calibration.minimum_samples_per_partition,
            2 * windows.minimum_class_rows,
        )
        if min(fit_rows, selection_rows) < minimum_partition_rows:
            raise ValueError(
                "forecast calibration row minimum and fit fraction cannot satisfy "
                "both calibration partitions"
            )
        if self.calibration.reliability_bins > windows.minimum_test_rows:
            raise ValueError(
                "forecast reliability bins cannot exceed minimum test rows"
            )

        promotion = self.promotion
        required_oos_rows = promotion.minimum_folds * windows.minimum_test_rows
        if promotion.minimum_oos_rows < required_oos_rows:
            raise ValueError(
                "forecast minimum OOS rows must cover every required fold"
            )
        if promotion.precision_at_k > windows.minimum_test_rows:
            raise ValueError(
                "forecast precision_at_k cannot exceed minimum test rows"
            )
        if promotion.maximum_single_fold_improvement_share < (
            1.0 / promotion.minimum_folds
        ):
            raise ValueError(
                "forecast single-fold dominance cap is impossible for minimum_folds"
            )

        cost_floor = promotion.assumed_round_trip_cost_rate
        if any(
            threshold < cost_floor
            for threshold in self.labels.upside_excess_return_thresholds
        ) or any(
            abs(threshold) < cost_floor
            for threshold in self.labels.downside_excess_return_thresholds
        ):
            raise ValueError(
                "forecast event thresholds cannot be smaller than the configured cost floor"
            )
        return self


class ReportingConfig(StrictConfigModel):
    formats: Annotated[tuple[ReportingFormat, ...], Field(min_length=1)] = (
        "json",
        "markdown",
    )
    include_data_health: StrictBool = True
    include_invalidation_conditions: StrictBool = True
    include_portfolio_fit: StrictBool = True

    @field_validator("formats")
    @classmethod
    def validate_unique_formats(
        cls,
        value: tuple[ReportingFormat, ...],
    ) -> tuple[ReportingFormat, ...]:
        if len(value) != len(set(value)):
            raise ValueError("reporting.formats must not contain duplicates")
        return value


def _local_clock_minutes(value: str) -> int:
    hour_text, minute_text = value.split(":", maxsplit=1)
    return int(hour_text) * 60 + int(minute_text)


class OperationStageWindowConfig(StrictConfigModel):
    """One explicit half-open Shanghai-local stage window."""

    stage: OperationStageName
    start_local: str
    end_local: str
    crosses_midnight: StrictBool = False

    @field_validator("start_local", "end_local")
    @classmethod
    def validate_local_clock(cls, value: str) -> str:
        if _HH_MM_PATTERN.fullmatch(value) is None:
            raise ValueError("operation stage clocks must use zero-padded 24-hour HH:MM format")
        return value

    @model_validator(mode="after")
    def validate_window_direction(self) -> Self:
        start = _local_clock_minutes(self.start_local)
        end = _local_clock_minutes(self.end_local)
        if start == end:
            raise ValueError("operation stage windows must have positive duration")
        if self.crosses_midnight and end >= start:
            raise ValueError(
                "a cross-midnight operation window must end earlier than it starts"
            )
        if not self.crosses_midnight and end <= start:
            raise ValueError(
                "an operation window ending on the same date must end after it starts"
            )
        return self


def _default_operation_stage_windows() -> tuple[OperationStageWindowConfig, ...]:
    return (
        OperationStageWindowConfig(
            stage="eod-ingest",
            start_local="15:30",
            end_local="17:30",
        ),
        OperationStageWindowConfig(
            stage="normalize-and-validate",
            start_local="18:00",
            end_local="20:00",
        ),
        OperationStageWindowConfig(
            stage="build-features",
            start_local="20:00",
            end_local="23:00",
        ),
        OperationStageWindowConfig(
            stage="train-or-score",
            start_local="23:00",
            end_local="02:00",
            crosses_midnight=True,
        ),
        OperationStageWindowConfig(
            stage="premarket-context-and-ledger",
            start_local="06:00",
            end_local="08:25",
        ),
        OperationStageWindowConfig(
            stage="portfolio-and-policy",
            start_local="08:30",
            end_local="08:40",
        ),
        OperationStageWindowConfig(
            stage="publish-report",
            start_local="08:40",
            end_local="09:00",
        ),
        OperationStageWindowConfig(
            stage="decision-review",
            start_local="15:00",
            end_local="15:30",
        ),
    )


class OperationsRetryConfig(StrictConfigModel):
    """Bounded retry policy; failure categories remain a runner responsibility."""

    maximum_attempts: PositiveInt = 3
    initial_backoff_seconds: PositiveFloat = 1.0
    maximum_backoff_seconds: PositiveFloat = 30.0
    backoff_multiplier: Annotated[
        StrictFloat,
        Field(ge=1.0, allow_inf_nan=False),
    ] = 2.0

    @model_validator(mode="after")
    def validate_backoff_range(self) -> Self:
        if self.maximum_backoff_seconds < self.initial_backoff_seconds:
            raise ValueError("maximum retry backoff cannot be below initial backoff")
        return self


class OperationsStalenessConfig(StrictConfigModel):
    """Explicit age budgets; market ages use official sessions, not wall-clock weekends."""

    maximum_canonical_data_age_sessions: PositiveInt = 1
    maximum_fallback_data_age_sessions: PositiveInt = 2
    maximum_ledger_age_minutes: PositiveInt = 15

    @model_validator(mode="after")
    def validate_fallback_age(self) -> Self:
        if (
            self.maximum_fallback_data_age_sessions
            < self.maximum_canonical_data_age_sessions
        ):
            raise ValueError(
                "fallback data age budget cannot be below canonical data age budget"
            )
        return self


class OperationsLeaseConfig(StrictConfigModel):
    """Single-host runner lease and heartbeat timing."""

    timeout_seconds: PositiveInt = 1800
    heartbeat_seconds: PositiveInt = 60

    @model_validator(mode="after")
    def validate_heartbeat(self) -> Self:
        if self.heartbeat_seconds >= self.timeout_seconds:
            raise ValueError("lease heartbeat must be shorter than the lease timeout")
        return self


class OperationsConfig(StrictConfigModel):
    """Versioned, static P9 operating schedule and bounded recovery policy.

    The 15:00 decision-review window is a close-time checkpoint only.  It does
    not assert that replay-safe P6 outcome evidence is already available.
    """

    policy_version: Literal["daily-operations.v1"] = "daily-operations.v1"
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    stage_windows: Annotated[
        tuple[OperationStageWindowConfig, ...],
        Field(min_length=8, max_length=8),
    ] = Field(default_factory=_default_operation_stage_windows)
    retry: OperationsRetryConfig = Field(default_factory=OperationsRetryConfig)
    staleness: OperationsStalenessConfig = Field(default_factory=OperationsStalenessConfig)
    lease: OperationsLeaseConfig = Field(default_factory=OperationsLeaseConfig)

    @model_validator(mode="after")
    def validate_static_schedule(self) -> Self:
        stages = tuple(window.stage for window in self.stage_windows)
        if stages != OPERATION_STAGE_ORDER:
            raise ValueError(
                "operation stage windows must contain the eight canonical stages in order"
            )

        crossing_stages = tuple(
            window.stage for window in self.stage_windows if window.crosses_midnight
        )
        if crossing_stages != ("train-or-score",):
            raise ValueError("train-or-score must be the only cross-midnight operation stage")

        first_start = _local_clock_minutes(self.stage_windows[0].start_local)
        if first_start < 15 * 60:
            raise ValueError("eod-ingest must start at or after the Shanghai close")
        prior_start: int | None = None
        prior_end: int | None = None
        prior_crosses_midnight = False
        day_offset = 0

        for window in self.stage_windows:
            start_clock = _local_clock_minutes(window.start_local)
            end_clock = _local_clock_minutes(window.end_local)
            if prior_start is not None and start_clock < prior_start:
                if not prior_crosses_midnight:
                    raise ValueError(
                        "operation stage clock order may roll dates only after a "
                        "cross-midnight window"
                    )
                day_offset += 1

            start = day_offset * 24 * 60 + start_clock
            end = day_offset * 24 * 60 + end_clock
            if window.crosses_midnight:
                end += 24 * 60
            if prior_end is not None and start < prior_end:
                raise ValueError("operation stage windows must be ordered and non-overlapping")

            prior_start = start_clock
            prior_end = end
            prior_crosses_midnight = window.crosses_midnight

        if prior_end is None or prior_end > first_start + 24 * 60:
            raise ValueError("operation stage windows must fit in one daily operating cycle")

        review = self.stage_windows[-1]
        if _local_clock_minutes(review.start_local) < 15 * 60:
            raise ValueError("decision-review must start at or after the Shanghai close")
        return self


class ProjectSettings(StrictConfigModel):
    """Typed, versioned configuration for the complete decision pipeline."""

    schema_version: Literal[1] = 1
    app: AppConfig = Field(default_factory=AppConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    providers: ProvidersConfig = Field(default_factory=ProvidersConfig)
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    feature_policy: FeaturePolicyConfig = Field(default_factory=FeaturePolicyConfig)
    market_regime: MarketRegimeConfig = Field(default_factory=MarketRegimeConfig)
    sector_rotation: SectorRotationConfig = Field(default_factory=SectorRotationConfig)
    stock_discovery: StockDiscoveryConfig = Field(default_factory=StockDiscoveryConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    portfolio_policy: PortfolioPolicyConfig = Field(default_factory=PortfolioPolicyConfig)
    forecast: ForecastConfig = Field(default_factory=ForecastConfig)
    operations: OperationsConfig = Field(default_factory=OperationsConfig)
    reporting: ReportingConfig = Field(default_factory=ReportingConfig)

    @model_validator(mode="after")
    def validate_operating_clock_contract(self) -> Self:
        if self.app.timezone != self.operations.timezone:
            raise ValueError("app and operations timezones must match")
        policy_window = next(
            window
            for window in self.operations.stage_windows
            if window.stage == "portfolio-and-policy"
        )
        if policy_window.start_local != self.app.decision_time:
            raise ValueError(
                "portfolio-and-policy must start at the configured decision time"
            )
        if self.forecast.feature_decision_time_local != self.app.decision_time:
            raise ValueError("app and forecast decision times must match")
        return self

    def resolve_path(self, path: Path, *, root: Path) -> Path:
        candidate = path if path.is_absolute() else root / path
        return candidate.resolve()


def settings_sha256(settings: ProjectSettings) -> str:
    """Return the SHA-256 of the canonical, fully typed project settings JSON."""

    if not isinstance(settings, ProjectSettings):
        raise TypeError("settings must be a ProjectSettings")
    validated = ProjectSettings.model_validate(
        settings.model_dump(mode="python", by_alias=True)
    )
    canonical = json.dumps(
        validated.model_dump(mode="json", by_alias=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def load_settings(path: Path | None = None) -> ProjectSettings:
    """Load project YAML without reading credentials or provider payloads.

    Secrets are intentionally excluded from project configuration. Provider
    adapters must obtain tokens from environment variables or an OS secret
    store at call time.
    """

    config_path = path or Path("configs/default.yaml")
    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file does not exist: {config_path}")

    raw = yaml.load(
        config_path.read_text(encoding="utf-8"),
        Loader=_UniqueKeySafeLoader,
    )
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"Configuration root must be a non-empty mapping: {config_path}")
    settings = ProjectSettings.model_validate(raw)
    canonical = settings.model_dump(mode="json", by_alias=True)
    missing_paths = _missing_config_paths(canonical, raw)
    if missing_paths:
        raise ValueError(
            "Configuration must explicitly define every versioned setting; missing: "
            + ", ".join(missing_paths)
        )
    return settings
