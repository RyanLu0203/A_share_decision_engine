"""Strict immutable contracts for the research-only stock-discovery baseline."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import Annotated, Any, Final, Literal, Self, cast
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.expected_universe import UniverseCoverageStatus
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    RiskWarningStatus,
)

STOCK_DISCOVERY_POLICY_FORMAT_VERSION: Final = "stock-discovery-policy.v1"
STOCK_DISCOVERY_RESULT_FORMAT_VERSION: Final = "stock-discovery-result.v1"
STOCK_DISCOVERY_USAGE_SEMANTICS: Final = (
    "research_priority_only_not_recommendation_or_execution_authority"
)

_ONE = Decimal(1)
_ZERO = Decimal(0)
_CANONICAL_SYMBOL = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_SHANGHAI: Final = ZoneInfo("Asia/Shanghai")
_QUALITY_RANK: Final = {
    QualityStatus.GREEN: 0,
    QualityStatus.AMBER: 1,
    QualityStatus.RED: 2,
}

FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False)]
PositiveDecimal = Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
NonNegativeDecimal = Annotated[Decimal, Field(ge=_ZERO, allow_inf_nan=False)]
UnitDecimal = Annotated[Decimal, Field(ge=_ZERO, le=_ONE, allow_inf_nan=False)]
SignedUnitDecimal = Annotated[Decimal, Field(ge=-_ONE, le=_ONE, allow_inf_nan=False)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
VersionIdentifier = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
]
Symbol = Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
WarningCode = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Z][A-Z0-9_]*$")]


class StockDiscoveryError(ValueError):
    """Raised when inputs cannot produce an honest deterministic screen."""


class StockDiscoveryIntegrityError(StockDiscoveryError):
    """Raised when a supposedly closed input violates its contract."""


class StockDiscoveryReadiness(StrEnum):
    DEGRADED = "DEGRADED"


class StockComponentName(StrEnum):
    RELATIVE_STRENGTH = "relative_strength"
    TREND_AND_STRUCTURE = "trend_and_structure"
    STRUCTURAL_LOW = "structural_low"
    VOLUME_QUALITY = "volume_quality"
    FUNDAMENTAL_QUALITY = "fundamental_quality"
    VALUATION = "valuation"
    CATALYST_EVIDENCE = "catalyst_evidence"


class EvidenceAvailability(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class ClearanceState(StrEnum):
    CLEAR = "CLEAR"
    BLOCKED = "BLOCKED"
    UNKNOWN = "UNKNOWN"


class PriceLimitState(StrEnum):
    CLEAR = "CLEAR"
    ONE_PRICE_LIMIT_UP = "ONE_PRICE_LIMIT_UP"
    ONE_PRICE_LIMIT_DOWN = "ONE_PRICE_LIMIT_DOWN"
    UNKNOWN = "UNKNOWN"


class StockExclusionReason(StrEnum):
    NOT_LISTED = "NOT_LISTED"
    INELIGIBLE_EXCHANGE = "INELIGIBLE_EXCHANGE"
    INELIGIBLE_BOARD = "INELIGIBLE_BOARD"
    INSUFFICIENT_LISTING_AGE = "INSUFFICIENT_LISTING_AGE"
    INSUFFICIENT_RETURN_HISTORY = "INSUFFICIENT_RETURN_HISTORY"
    INCOMPLETE_HORIZON_COVERAGE = "INCOMPLETE_HORIZON_COVERAGE"
    INSUFFICIENT_RECENT_TRADING_ACTIVITY = "INSUFFICIENT_RECENT_TRADING_ACTIVITY"
    LATEST_MARKET_DATA_MISSING = "LATEST_MARKET_DATA_MISSING"
    LOW_MEDIAN_AMOUNT = "LOW_MEDIAN_AMOUNT"
    RISK_WARNING_EXCLUDED = "RISK_WARNING_EXCLUDED"
    INDUSTRY_MEMBERSHIP_MISSING = "INDUSTRY_MEMBERSHIP_MISSING"
    ELIGIBILITY_EVIDENCE_MISSING = "ELIGIBILITY_EVIDENCE_MISSING"
    SUSPENDED = "SUSPENDED"
    CORPORATE_ACTION_BLOCKED = "CORPORATE_ACTION_BLOCKED"
    CORPORATE_ACTION_CLEARANCE_UNKNOWN = "CORPORATE_ACTION_CLEARANCE_UNKNOWN"
    ONE_PRICE_LIMIT_CONDITION = "ONE_PRICE_LIMIT_CONDITION"
    PRICE_LIMIT_CLEARANCE_UNKNOWN = "PRICE_LIMIT_CLEARANCE_UNKNOWN"
    ELIGIBILITY_DATA_QUALITY_RED = "ELIGIBILITY_DATA_QUALITY_RED"
    MANDATORY_COMPONENT_UNAVAILABLE = "MANDATORY_COMPONENT_UNAVAILABLE"
    INPUT_QUALITY_RED = "INPUT_QUALITY_RED"
    FALLING_KNIFE_VETO = "FALLING_KNIFE_VETO"


class FallingKnifeTrigger(StrEnum):
    LONG_RETURN_DRAWDOWN = "LONG_RETURN_DRAWDOWN"
    NEGATIVE_ACCELERATION = "NEGATIVE_ACCELERATION"
    DECLINE_VOLUME_EXPANSION = "DECLINE_VOLUME_EXPANSION"
    DECLINING_SECTOR_WITHOUT_RS = "DECLINING_SECTOR_WITHOUT_RS"


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, validate_default=True)


class StockComponentWeights(_StrictFrozenModel):
    relative_strength: UnitDecimal = Decimal("0.22")
    trend_and_structure: UnitDecimal = Decimal("0.22")
    structural_low: UnitDecimal = Decimal("0.18")
    volume_quality: UnitDecimal = Decimal("0.12")
    fundamental_quality: UnitDecimal = Decimal("0.14")
    valuation: UnitDecimal = Decimal("0.06")
    catalyst_evidence: UnitDecimal = Decimal("0.06")

    @model_validator(mode="after")
    def validate_sum(self) -> Self:
        if sum(self.as_mapping().values(), _ZERO) != _ONE:
            raise ValueError("stock-discovery component weights must sum exactly to 1")
        if sum(tuple(self.as_mapping().values())[:4], _ZERO) <= _ZERO:
            raise ValueError("at least one mandatory stock component must have positive weight")
        return self

    def as_mapping(self) -> dict[StockComponentName, Decimal]:
        return {
            StockComponentName.RELATIVE_STRENGTH: self.relative_strength,
            StockComponentName.TREND_AND_STRUCTURE: self.trend_and_structure,
            StockComponentName.STRUCTURAL_LOW: self.structural_low,
            StockComponentName.VOLUME_QUALITY: self.volume_quality,
            StockComponentName.FUNDAMENTAL_QUALITY: self.fundamental_quality,
            StockComponentName.VALUATION: self.valuation,
            StockComponentName.CATALYST_EVIDENCE: self.catalyst_evidence,
        }


class StockHardFilterPolicy(_StrictFrozenModel):
    allowed_exchanges: tuple[Exchange, ...] = tuple(Exchange)
    allowed_boards: tuple[Board, ...] = tuple(Board)
    minimum_listing_age_days: Annotated[StrictInt, Field(ge=0)] = 120
    minimum_history_sessions: Annotated[StrictInt, Field(gt=0)] = 120
    liquidity_window_sessions: Annotated[StrictInt, Field(gt=0)] = 20
    minimum_median_amount_cny: NonNegativeDecimal = Decimal("30000000")
    allow_risk_warning: StrictBool = False
    require_industry_membership: StrictBool = True
    exclude_latest_observed_suspension: StrictBool = True
    require_corporate_action_clearance: StrictBool = False
    require_price_limit_clearance: StrictBool = False
    recent_activity_window_observed_dates: Annotated[StrictInt, Field(gt=0)] = 60
    minimum_recent_observations: Annotated[StrictInt, Field(ge=0)] = 45
    minimum_latest_data_coverage: UnitDecimal = Decimal("0.60")

    @field_validator("allowed_exchanges", "allowed_boards")
    @classmethod
    def canonicalize_allowed_values(cls, value: tuple[Any, ...]) -> tuple[Any, ...]:
        if not value or len(value) != len(set(value)):
            raise ValueError("allowed exchange/board values must be non-empty and unique")
        return tuple(sorted(value, key=lambda item: item.value))

    @model_validator(mode="after")
    def validate_windows(self) -> Self:
        if self.liquidity_window_sessions > self.minimum_history_sessions:
            raise ValueError("liquidity window cannot exceed minimum history")
        if self.minimum_recent_observations > self.recent_activity_window_observed_dates:
            raise ValueError("minimum recent observations cannot exceed its observed-date window")
        return self


class StockNormalizationPolicy(_StrictFrozenModel):
    relative_strength_scale: PositiveDecimal = Decimal("0.20")
    trend_slope_scale: PositiveDecimal = Decimal("0.05")
    volume_expansion_scale: PositiveDecimal = Decimal("1")
    structural_low_location_target: UnitDecimal = Decimal("0.25")
    structural_low_location_width: Annotated[
        Decimal, Field(gt=_ZERO, le=_ONE, allow_inf_nan=False)
    ] = Decimal("0.25")
    volatility_ratio_scale: PositiveDecimal = Decimal("2")


class StockFormulaPolicy(_StrictFrozenModel):
    relative_strength_market_weight: UnitDecimal = Decimal("0.60")
    relative_strength_sector_weight: UnitDecimal = Decimal("0.40")
    trend_short_slope_weight: UnitDecimal = Decimal("0.30")
    trend_medium_slope_weight: UnitDecimal = Decimal("0.30")
    trend_reclaim_weight: UnitDecimal = Decimal("0.20")
    trend_higher_low_weight: UnitDecimal = Decimal("0.20")
    volume_up_down_weight: UnitDecimal = Decimal("0.50")
    volume_turnover_weight: UnitDecimal = Decimal("0.50")
    structural_location_weight: UnitDecimal = Decimal("0.40")
    structural_base_weight: UnitDecimal = Decimal("0.30")
    structural_stabilization_weight: UnitDecimal = Decimal("0.30")

    @model_validator(mode="after")
    def validate_formula_weights(self) -> Self:
        groups = (
            (
                self.relative_strength_market_weight,
                self.relative_strength_sector_weight,
            ),
            (
                self.trend_short_slope_weight,
                self.trend_medium_slope_weight,
                self.trend_reclaim_weight,
                self.trend_higher_low_weight,
            ),
            (self.volume_up_down_weight, self.volume_turnover_weight),
            (
                self.structural_location_weight,
                self.structural_base_weight,
                self.structural_stabilization_weight,
            ),
        )
        if any(sum(group, _ZERO) != _ONE for group in groups):
            raise ValueError("every stock formula weight family must sum exactly to 1")
        return self


class FallingKnifePolicy(_StrictFrozenModel):
    long_return_ceiling: SignedUnitDecimal = Decimal("-0.20")
    acceleration_ceiling: SignedUnitDecimal = Decimal("-0.05")
    down_volume_ratio_floor: PositiveDecimal = Decimal("1.30")
    sector_declining_stock_rs_ceiling: SignedUnitDecimal = Decimal("0")
    veto_trigger_count: Annotated[StrictInt, Field(gt=0, le=4)] = 2
    score_cap: UnitDecimal = Decimal("0.25")


class StockConfidencePolicy(_StrictFrozenModel):
    coverage_weight: UnitDecimal = Decimal("0.40")
    component_availability_weight: UnitDecimal = Decimal("0.30")
    quality_weight: UnitDecimal = Decimal("0.30")
    quality_amber_multiplier: Annotated[Decimal, Field(gt=_ZERO, le=_ONE, allow_inf_nan=False)] = (
        Decimal("0.80")
    )

    @model_validator(mode="after")
    def validate_sum(self) -> Self:
        if self.coverage_weight + self.component_availability_weight + self.quality_weight != _ONE:
            raise ValueError("stock confidence weights must sum exactly to 1")
        return self


class StockDiscoveryPolicy(_StrictFrozenModel):
    format_version: Literal["stock-discovery-policy.v1"] = STOCK_DISCOVERY_POLICY_FORMAT_VERSION
    version: VersionIdentifier = "stock_discovery.v1"
    formula_version: VersionIdentifier = "stock-opportunity-score.v1"
    horizons: tuple[Annotated[StrictInt, Field(gt=0)], ...] = (20, 60, 120)
    horizon_weights: tuple[UnitDecimal, ...] = (
        Decimal("0.20"),
        Decimal("0.30"),
        Decimal("0.50"),
    )
    weights: StockComponentWeights = Field(default_factory=StockComponentWeights)
    hard_filters: StockHardFilterPolicy = Field(default_factory=StockHardFilterPolicy)
    normalization: StockNormalizationPolicy = Field(default_factory=StockNormalizationPolicy)
    formula: StockFormulaPolicy = Field(default_factory=StockFormulaPolicy)
    falling_knife: FallingKnifePolicy = Field(default_factory=FallingKnifePolicy)
    confidence: StockConfidencePolicy = Field(default_factory=StockConfidencePolicy)
    top_k_for_deep_diagnosis: Annotated[StrictInt, Field(gt=0)] = 30
    top_k_for_daily_report: Annotated[StrictInt, Field(gt=0)] = 10
    numeric_quantum: PositiveDecimal = Decimal("0.000000000001")

    @field_validator("horizons")
    @classmethod
    def validate_horizons(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if value != (20, 60, 120):
            raise ValueError("stock-discovery-policy.v1 requires exact 20/60/120 horizons")
        return value

    @model_validator(mode="after")
    def validate_policy(self) -> Self:
        if len(self.horizons) != len(self.horizon_weights):
            raise ValueError("horizons and horizon_weights must have equal length")
        if sum(self.horizon_weights, _ZERO) != _ONE:
            raise ValueError("stock horizon weights must sum exactly to 1")
        if self.hard_filters.minimum_history_sessions < self.horizons[-1]:
            raise ValueError("minimum history must cover the longest horizon")
        if self.top_k_for_daily_report > self.top_k_for_deep_diagnosis:
            raise ValueError("daily-report top K cannot exceed diagnosis top K")
        normalized_quantum = self.numeric_quantum.normalize()
        exponent = normalized_quantum.as_tuple().exponent
        if (
            normalized_quantum.as_tuple().digits != (1,)
            or not isinstance(exponent, int)
            or not -18 <= exponent <= 0
        ):
            raise ValueError(
                "numeric_quantum must be a power of ten from 1e-18 through 1"
            )
        return self

    @property
    def policy_sha256(self) -> str:
        return _content_hash(
            "stock-discovery-policy.v1",
            self.model_dump(mode="json"),
        )


class StockEligibilityEvidence(_StrictFrozenModel):
    evidence_version: VersionIdentifier
    symbol: Symbol
    as_of_date: date
    available_at: datetime
    suspension_clearance: ClearanceState
    corporate_action_clearance: ClearanceState
    price_limit_state: PriceLimitState
    quality_status: QualityStatus
    source_content_sha256: Sha256
    provenance_kind: Literal["P3_DECISION_SNAPSHOT_DERIVED"] = "P3_DECISION_SNAPSHOT_DERIVED"

    @field_validator("available_at")
    @classmethod
    def normalize_time(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="eligibility available_at")


class StockHardFilterDiagnostic(_StrictFrozenModel):
    """Raw, typed facts needed to reconstruct every policy hard filter."""

    universe_trade_date: date
    listing_status: ListingStatus
    record_effective_on_universe_trade_date: StrictBool
    legally_listed_on_universe_trade_date: StrictBool
    exchange: Exchange
    board: Board
    listing_age_calendar_days: StrictInt
    risk_warning_status: RiskWarningStatus
    usable_return_observation_count: Annotated[StrictInt, Field(ge=0)]
    recent_activity_observed_date_count: Annotated[StrictInt, Field(ge=0)]
    recent_bar_observation_count: Annotated[StrictInt, Field(ge=0)]
    liquidity_observed_date_count: Annotated[StrictInt, Field(ge=0)]
    liquidity_amount_observation_count: Annotated[StrictInt, Field(ge=0)]
    median_amount_cny: NonNegativeDecimal | None
    latest_ok_adjusted_return_present: StrictBool
    latest_daily_bar_amount_present: StrictBool
    latest_turnover_rate_present: StrictBool
    industry_membership_present: StrictBool
    eligibility_evidence_present: StrictBool
    suspension_clearance: ClearanceState | None
    corporate_action_clearance: ClearanceState | None
    price_limit_state: PriceLimitState | None
    eligibility_quality_status: QualityStatus | None

    @model_validator(mode="after")
    def validate_raw_evidence_shape(self) -> Self:
        if self.recent_bar_observation_count > self.recent_activity_observed_date_count:
            raise ValueError("recent bar count cannot exceed observed-date count")
        if self.liquidity_amount_observation_count > self.liquidity_observed_date_count:
            raise ValueError("liquidity amount count cannot exceed observed-date count")
        if (self.liquidity_amount_observation_count == 0) != (
            self.median_amount_cny is None
        ):
            raise ValueError("median amount must exactly follow amount observations")
        eligibility_values = (
            self.suspension_clearance,
            self.corporate_action_clearance,
            self.price_limit_state,
            self.eligibility_quality_status,
        )
        if self.eligibility_evidence_present != all(
            item is not None for item in eligibility_values
        ) or (not self.eligibility_evidence_present and any(
            item is not None for item in eligibility_values
        )):
            raise ValueError("eligibility diagnostic must be wholly present or absent")
        return self

    def base_exclusion_reasons(
        self,
        policy: StockDiscoveryPolicy,
    ) -> tuple[StockExclusionReason, ...]:
        """Reconstruct the exclusions determined before score diagnostics."""

        hard = policy.hard_filters
        if (
            self.recent_activity_observed_date_count
            > hard.recent_activity_window_observed_dates
            or self.liquidity_observed_date_count > hard.liquidity_window_sessions
        ):
            raise ValueError("hard-filter observed-date counts exceed policy windows")
        reasons: set[StockExclusionReason] = set()
        if (
            self.listing_status is not ListingStatus.LISTED
            or not self.record_effective_on_universe_trade_date
            or not self.legally_listed_on_universe_trade_date
        ):
            reasons.add(StockExclusionReason.NOT_LISTED)
        if self.exchange not in hard.allowed_exchanges:
            reasons.add(StockExclusionReason.INELIGIBLE_EXCHANGE)
        if self.board not in hard.allowed_boards:
            reasons.add(StockExclusionReason.INELIGIBLE_BOARD)
        if self.listing_age_calendar_days < hard.minimum_listing_age_days:
            reasons.add(StockExclusionReason.INSUFFICIENT_LISTING_AGE)
        if self.usable_return_observation_count < hard.minimum_history_sessions:
            reasons.add(StockExclusionReason.INSUFFICIENT_RETURN_HISTORY)
        if self.recent_bar_observation_count < hard.minimum_recent_observations:
            reasons.add(StockExclusionReason.INSUFFICIENT_RECENT_TRADING_ACTIVITY)
        latest_coverage = Decimal(
            sum(
                (
                    self.latest_ok_adjusted_return_present,
                    self.latest_daily_bar_amount_present,
                    self.latest_turnover_rate_present,
                )
            )
        ) / Decimal(3)
        if latest_coverage < hard.minimum_latest_data_coverage:
            reasons.add(StockExclusionReason.LATEST_MARKET_DATA_MISSING)
        if (
            self.liquidity_observed_date_count < hard.liquidity_window_sessions
            or self.liquidity_amount_observation_count < hard.liquidity_window_sessions
            or self.median_amount_cny is None
            or self.median_amount_cny < hard.minimum_median_amount_cny
        ):
            reasons.add(StockExclusionReason.LOW_MEDIAN_AMOUNT)
        if (
            not hard.allow_risk_warning
            and self.risk_warning_status is not RiskWarningStatus.NORMAL
        ):
            reasons.add(StockExclusionReason.RISK_WARNING_EXCLUDED)
        if hard.require_industry_membership and not self.industry_membership_present:
            reasons.add(StockExclusionReason.INDUSTRY_MEMBERSHIP_MISSING)
        if not self.eligibility_evidence_present:
            reasons.add(StockExclusionReason.ELIGIBILITY_EVIDENCE_MISSING)
        else:
            if self.eligibility_quality_status is QualityStatus.RED:
                reasons.add(StockExclusionReason.ELIGIBILITY_DATA_QUALITY_RED)
            if (
                hard.exclude_latest_observed_suspension
                and self.suspension_clearance is ClearanceState.BLOCKED
            ):
                reasons.add(StockExclusionReason.SUSPENDED)
            if self.corporate_action_clearance is ClearanceState.BLOCKED:
                reasons.add(StockExclusionReason.CORPORATE_ACTION_BLOCKED)
            elif (
                hard.require_corporate_action_clearance
                and self.corporate_action_clearance is ClearanceState.UNKNOWN
            ):
                reasons.add(StockExclusionReason.CORPORATE_ACTION_CLEARANCE_UNKNOWN)
            if self.price_limit_state in {
                PriceLimitState.ONE_PRICE_LIMIT_UP,
                PriceLimitState.ONE_PRICE_LIMIT_DOWN,
            }:
                reasons.add(StockExclusionReason.ONE_PRICE_LIMIT_CONDITION)
            elif (
                hard.require_price_limit_clearance
                and self.price_limit_state is PriceLimitState.UNKNOWN
            ):
                reasons.add(StockExclusionReason.PRICE_LIMIT_CLEARANCE_UNKNOWN)
        return tuple(item for item in StockExclusionReason if item in reasons)


class StockFallingKnifeDiagnostic(_StrictFrozenModel):
    """Raw evidence sufficient to reconstruct every falling-knife trigger."""

    return_acceleration: FiniteDecimal | None
    up_amount_cny: NonNegativeDecimal | None
    down_amount_cny: NonNegativeDecimal | None

    @model_validator(mode="after")
    def validate_amount_pair(self) -> Self:
        if (self.up_amount_cny is None) != (self.down_amount_cny is None):
            raise ValueError("falling-knife amount evidence must be a complete pair")
        return self


class StockEvidenceValue(_StrictFrozenModel):
    symbol: Symbol
    score: SignedUnitDecimal


class OptionalStockEvidence(_StrictFrozenModel):
    component: StockComponentName
    status: EvidenceAvailability
    evidence_version: VersionIdentifier
    provenance_kind: Literal["PIT_CANONICAL_METRIC"] | None
    source_content_sha256: Sha256 | None
    available_at: datetime | None
    quality_status: QualityStatus | None
    values: tuple[StockEvidenceValue, ...]
    unavailable_reason: WarningCode | None

    @field_validator("available_at")
    @classmethod
    def normalize_optional_time(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _aware_utc(value, field_name="optional available_at")

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if self.component not in _OPTIONAL_COMPONENTS:
            raise ValueError("optional stock evidence has a mandatory component")
        symbols = tuple(item.symbol for item in self.values)
        if symbols != tuple(sorted(set(symbols))):
            raise ValueError("optional evidence values must be symbol-sorted and unique")
        provenance = (
            self.provenance_kind,
            self.source_content_sha256,
            self.available_at,
            self.quality_status,
        )
        if self.status is EvidenceAvailability.AVAILABLE:
            if any(item is None for item in provenance) or self.unavailable_reason is not None:
                raise ValueError("available optional evidence requires complete provenance")
        elif (
            any(item is not None for item in provenance)
            or self.values
            or self.unavailable_reason is None
        ):
            raise ValueError("unavailable evidence must contain only an explicit reason")
        return self


class StockMetric(_StrictFrozenModel):
    name: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-z0-9_]+$")]
    value: FiniteDecimal


class StockHorizonDiagnostic(_StrictFrozenModel):
    sessions: Annotated[StrictInt, Field(gt=0)]
    observed_start_date: date
    observed_end_date: date
    horizon_semantics: Literal["last_n_observed_market_dates_unverified_against_calendar.v1"] = (
        "last_n_observed_market_dates_unverified_against_calendar.v1"
    )
    configured_weight: UnitDecimal
    stock_return: FiniteDecimal
    market_return: FiniteDecimal
    sector_return: FiniteDecimal
    market_excess_return: FiniteDecimal
    sector_excess_return: FiniteDecimal

    @model_validator(mode="after")
    def validate_observed_interval(self) -> Self:
        if self.observed_start_date > self.observed_end_date:
            raise ValueError("horizon observed start cannot follow its end")
        return self


class StockComponentDiagnostic(_StrictFrozenModel):
    component: StockComponentName
    available: StrictBool
    raw_value: FiniteDecimal | None
    normalized_value: UnitDecimal | None
    configured_weight: UnitDecimal
    effective_weight: UnitDecimal
    contribution: FiniteDecimal
    evidence_quality_status: QualityStatus | None
    metrics: tuple[StockMetric, ...]
    warning: WarningCode | None

    @model_validator(mode="after")
    def validate_component(self) -> Self:
        if self.metrics != tuple(sorted(self.metrics, key=lambda item: item.name)):
            raise ValueError("component metrics must be name-sorted")
        if len({item.name for item in self.metrics}) != len(self.metrics):
            raise ValueError("component metric names must be unique")
        if self.available:
            if self.raw_value is None or self.normalized_value is None or self.warning is not None:
                raise ValueError("available component requires values and no warning")
        elif (
            self.raw_value is not None
            or self.normalized_value is not None
            or self.effective_weight != _ZERO
            or self.contribution != _ZERO
            or self.metrics
            or self.warning is None
        ):
            raise ValueError("unavailable component must be explicit and zero-weight")
        if self.component not in _OPTIONAL_COMPONENTS:
            if self.evidence_quality_status is not None:
                raise ValueError("mandatory component cannot carry optional evidence quality")
        elif self.available:
            if self.evidence_quality_status not in {
                QualityStatus.GREEN,
                QualityStatus.AMBER,
            }:
                raise ValueError("available optional component requires usable evidence quality")
        elif self.evidence_quality_status is QualityStatus.RED:
            expected_warning = f"{self.component.value.upper()}_QUALITY_RED"
            if self.warning != expected_warning:
                raise ValueError("RED optional evidence must use its canonical warning")
        elif self.evidence_quality_status is not None:
            raise ValueError("unavailable optional component has inapplicable evidence quality")
        return self


class StockCandidateConfidence(_StrictFrozenModel):
    usable_return_observation_count: Annotated[StrictInt, Field(ge=0)]
    latest_ok_adjusted_return_present: StrictBool
    latest_daily_bar_amount_present: StrictBool
    latest_turnover_rate_present: StrictBool
    history_coverage: UnitDecimal
    history_coverage_definition: Literal[
        "count_of_ok_adjusted_returns_divided_by_minimum_history_observations.v1"
    ] = "count_of_ok_adjusted_returns_divided_by_minimum_history_observations.v1"
    latest_data_coverage: UnitDecimal
    latest_data_coverage_definition: Literal[
        "presence_of_ok_adjusted_return,daily_bar_amount,turnover_rate_pct_on_as_of_date.v1"
    ] = "presence_of_ok_adjusted_return,daily_bar_amount,turnover_rate_pct_on_as_of_date.v1"
    component_availability: UnitDecimal
    quality_factor: UnitDecimal
    composite: UnitDecimal


class StockCandidate(_StrictFrozenModel):
    symbol: Symbol
    industry_code: str | None
    industry_name: str | None
    hard_filter: StockHardFilterDiagnostic
    eligible: StrictBool
    exclusion_reasons: tuple[StockExclusionReason, ...]
    rank: Annotated[StrictInt, Field(gt=0)] | None
    weighted_score_before_cap: UnitDecimal | None
    score: UnitDecimal | None
    falling_knife_triggers: tuple[FallingKnifeTrigger, ...]
    falling_knife_diagnostic: StockFallingKnifeDiagnostic
    falling_knife_vetoed: StrictBool
    falling_knife_capped: StrictBool
    horizons: tuple[StockHorizonDiagnostic, ...]
    components: tuple[StockComponentDiagnostic, ...]
    confidence: StockCandidateConfidence
    quality_status: QualityStatus
    warnings: tuple[WarningCode, ...]

    @model_validator(mode="after")
    def validate_candidate(self) -> Self:
        if (self.industry_code is None) != (self.industry_name is None):
            raise ValueError("candidate industry code/name must be jointly present")
        if self.hard_filter.industry_membership_present != (
            self.industry_code is not None
        ):
            raise ValueError("candidate industry fields differ from hard-filter evidence")
        if (
            self.confidence.usable_return_observation_count
            != self.hard_filter.usable_return_observation_count
            or self.confidence.latest_ok_adjusted_return_present
            is not self.hard_filter.latest_ok_adjusted_return_present
            or self.confidence.latest_daily_bar_amount_present
            is not self.hard_filter.latest_daily_bar_amount_present
            or self.confidence.latest_turnover_rate_present
            is not self.hard_filter.latest_turnover_rate_present
        ):
            raise ValueError("candidate confidence differs from hard-filter evidence")
        if self.exclusion_reasons != tuple(
            item for item in StockExclusionReason if item in self.exclusion_reasons
        ):
            raise ValueError("exclusion reasons must be unique and canonical")
        if self.falling_knife_triggers != tuple(
            item for item in FallingKnifeTrigger if item in self.falling_knife_triggers
        ):
            raise ValueError("falling-knife triggers must be unique and canonical")
        if tuple(item.component for item in self.components) != tuple(StockComponentName):
            raise ValueError("stock components must use canonical order")
        if self.warnings != tuple(sorted(set(self.warnings))):
            raise ValueError("candidate warnings must be sorted and unique")
        if self.eligible != (not self.exclusion_reasons):
            raise ValueError("candidate eligibility must exactly follow exclusions")
        if self.eligible != (self.rank is not None):
            raise ValueError("only eligible candidates may carry a rank")
        available = tuple(item for item in self.components if item.available)
        effective_sum = sum((item.effective_weight for item in available), _ZERO)
        contribution_sum = sum((item.contribution for item in available), _ZERO)
        if self.weighted_score_before_cap is None:
            if effective_sum != _ZERO or contribution_sum != _ZERO or self.score is not None:
                raise ValueError("unscored candidate cannot carry effective score weight")
        elif effective_sum != _ONE or contribution_sum != self.weighted_score_before_cap:
            raise ValueError("stock score must reconstruct from effective contributions")
        if self.score is not None and self.weighted_score_before_cap is None:
            raise ValueError("final score requires a weighted pre-cap score")
        if self.falling_knife_vetoed != (
            StockExclusionReason.FALLING_KNIFE_VETO in self.exclusion_reasons
        ):
            raise ValueError("falling-knife veto must match its exclusion reason")
        return self


class StockDiscoveryLineage(_StrictFrozenModel):
    input_snapshot_id: Sha256
    decision_snapshot_reference_path: Annotated[str, Field(min_length=1)]
    decision_snapshot_reference_sha256: Sha256
    expected_universe_hash: Sha256
    expected_universe_count: Annotated[StrictInt, Field(ge=0)]
    expected_universe_symbols: tuple[Symbol, ...]
    adjusted_return_policy_version: VersionIdentifier
    adjusted_returns_content_sha256: Sha256
    daily_bars_content_sha256: Sha256
    daily_indicators_content_sha256: Sha256
    sector_leaderboard_id: Sha256
    sector_policy_sha256: Sha256
    sector_lineage_sha256: Sha256
    membership_content_sha256: Sha256
    eligibility_evidence_sha256: Sha256
    optional_evidence_sha256: Sha256

    @model_validator(mode="after")
    def validate_universe(self) -> Self:
        if self.expected_universe_symbols != tuple(sorted(set(self.expected_universe_symbols))):
            raise ValueError("lineage universe symbols must be sorted and unique")
        if self.expected_universe_count != len(self.expected_universe_symbols):
            raise ValueError("lineage universe count must match symbols")
        return self


class StockDiscoveryResult(_StrictFrozenModel):
    format_version: Literal["stock-discovery-result.v1"] = STOCK_DISCOVERY_RESULT_FORMAT_VERSION
    discovery_id: Sha256
    policy_version: VersionIdentifier
    policy_sha256: Sha256
    formula_version: VersionIdentifier
    policy: StockDiscoveryPolicy
    input_snapshot_id: Sha256
    decision_time: datetime
    as_of_date: date
    usage_semantics: Literal["research_priority_only_not_recommendation_or_execution_authority"] = (
        STOCK_DISCOVERY_USAGE_SEMANTICS
    )
    execution_authorized: Literal[False] = False
    historical_universe_coverage_attested: Literal[False] = False
    historical_calendar_coverage_attested: Literal[False] = False
    readiness: Literal[StockDiscoveryReadiness.DEGRADED] = StockDiscoveryReadiness.DEGRADED
    universe_coverage_status: UniverseCoverageStatus
    core_input_quality_status: QualityStatus
    quality_status: QualityStatus
    warnings: tuple[WarningCode, ...]
    rank_tie_break: Literal["score_desc,confidence_desc,symbol_asc"] = (
        "score_desc,confidence_desc,symbol_asc"
    )
    candidates: tuple[StockCandidate, ...]
    full_ranking: tuple[Symbol, ...]
    top_k_for_deep_diagnosis: Annotated[StrictInt, Field(gt=0)]
    top_k_for_daily_report: Annotated[StrictInt, Field(gt=0)]
    deep_diagnosis_pool: tuple[Symbol, ...]
    daily_report_pool: tuple[Symbol, ...]
    lineage: StockDiscoveryLineage

    @field_validator("decision_time")
    @classmethod
    def normalize_time(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="decision_time")

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if (
            self.policy_version != self.policy.version
            or self.formula_version != self.policy.formula_version
            or self.policy_sha256 != self.policy.policy_sha256
            or self.top_k_for_deep_diagnosis != self.policy.top_k_for_deep_diagnosis
            or self.top_k_for_daily_report != self.policy.top_k_for_daily_report
        ):
            raise ValueError("result policy identity does not match embedded policy")
        if self.input_snapshot_id != self.lineage.input_snapshot_id:
            raise ValueError("result and lineage input_snapshot_id must match")
        if self.warnings != tuple(sorted(set(self.warnings))):
            raise ValueError("result warnings must be sorted and unique")
        mandatory_warnings = {
            "CURRENT_UNIVERSE_HISTORICAL_COVERAGE_UNATTESTED",
            "EXECUTION_SESSION_TRADABILITY_UNATTESTED",
            "HISTORICAL_SESSION_CALENDAR_UNATTESTED",
            "RESEARCH_ONLY_NON_EXECUTION",
        }
        if not mandatory_warnings.issubset(self.warnings):
            raise ValueError("result omits mandatory research-boundary warnings")
        symbols = tuple(item.symbol for item in self.candidates)
        if symbols != tuple(sorted(set(symbols))):
            raise ValueError("candidate records must be symbol-sorted and unique")
        if (
            symbols != self.lineage.expected_universe_symbols
            or len(symbols) != self.lineage.expected_universe_count
        ):
            raise ValueError("candidates must exactly cover the lineage universe")
        expected_universe_trade_date = self.decision_time.astimezone(_SHANGHAI).date()
        universe_trade_dates = {
            candidate.hard_filter.universe_trade_date for candidate in self.candidates
        }
        if (
            universe_trade_dates != {expected_universe_trade_date}
            or self.as_of_date > expected_universe_trade_date
        ):
            raise ValueError("candidate universe trade-date evidence is inconsistent")
        for candidate in self.candidates:
            if tuple(item.sessions for item in candidate.horizons) not in {
                (),
                self.policy.horizons,
            }:
                raise ValueError("candidate horizons must match the embedded policy")
            for horizon in candidate.horizons:
                if horizon.observed_end_date > self.as_of_date:
                    raise ValueError("candidate horizon uses a future observation")
                if (
                    horizon.market_excess_return != horizon.stock_return - horizon.market_return
                    or horizon.sector_excess_return != horizon.stock_return - horizon.sector_return
                ):
                    raise ValueError("candidate horizon excess-return arithmetic is invalid")
            if candidate.horizons:
                if any(
                    horizon.configured_weight != configured_weight
                    for horizon, configured_weight in zip(
                        candidate.horizons,
                        self.policy.horizon_weights,
                        strict=True,
                    )
                ):
                    raise ValueError("candidate horizon weights differ from policy")
                if any(
                    horizon.observed_end_date != self.as_of_date for horizon in candidate.horizons
                ):
                    raise ValueError("candidate horizons must end on as_of_date")
                starts = tuple(horizon.observed_start_date for horizon in candidate.horizons)
                if starts != tuple(sorted(starts, reverse=True)):
                    raise ValueError("candidate horizon starts are not nested")
                if (
                    candidate.hard_filter.usable_return_observation_count
                    < self.policy.horizons[-1]
                    or not candidate.hard_filter.latest_ok_adjusted_return_present
                ):
                    raise ValueError(
                        "complete horizons contradict usable-return evidence"
                    )
            incomplete = StockExclusionReason.INCOMPLETE_HORIZON_COVERAGE in (
                candidate.exclusion_reasons
            )
            if incomplete is bool(candidate.horizons):
                raise ValueError("horizon availability and exclusion reason disagree")
            mandatory = candidate.components[:4]
            optional = candidate.components[4:]
            eligibility_quality = candidate.hard_filter.eligibility_quality_status
            if eligibility_quality is None:
                eligibility_quality = QualityStatus.AMBER
            optional_quality: tuple[QualityStatus, ...] = tuple(
                component.evidence_quality_status
                for component in optional
                if component.evidence_quality_status is not None
            )
            expected_candidate_quality = max(
                (self.core_input_quality_status, eligibility_quality, *optional_quality),
                key=_QUALITY_RANK.__getitem__,
            )
            if candidate.quality_status is not expected_candidate_quality:
                raise ValueError("candidate quality does not follow visible input evidence")
            volume_component = mandatory[3]
            if volume_component.available and (
                candidate.hard_filter.liquidity_observed_date_count
                != self.policy.hard_filters.liquidity_window_sessions
                or candidate.hard_filter.liquidity_amount_observation_count
                != self.policy.hard_filters.liquidity_window_sessions
                or not candidate.hard_filter.latest_ok_adjusted_return_present
                or not candidate.hard_filter.latest_daily_bar_amount_present
                or not candidate.hard_filter.latest_turnover_rate_present
            ):
                raise ValueError(
                    "available volume quality contradicts liquidity-window evidence"
                )
            if candidate.eligible and not all(item.available for item in mandatory):
                raise ValueError("ranked candidate requires every mandatory component")
            if candidate.quality_status is QualityStatus.RED and candidate.eligible:
                raise ValueError("RED-quality candidate cannot be ranked")
            configured_weights = self.policy.weights.as_mapping()
            for component in candidate.components:
                _validate_component_formula(
                    component,
                    policy=self.policy,
                    horizons=candidate.horizons,
                )
            expected_triggers = _expected_falling_knife_triggers(
                candidate,
                policy=self.policy,
            )
            if candidate.falling_knife_triggers != expected_triggers:
                raise ValueError("falling-knife triggers do not follow raw evidence")
            if (
                ("FALLING_KNIFE_RISK_DETECTED" in candidate.warnings)
                is not bool(expected_triggers)
            ):
                raise ValueError("falling-knife warning does not match raw evidence")
            suspension_unknown = (
                candidate.hard_filter.eligibility_evidence_present
                and candidate.hard_filter.suspension_clearance
                is ClearanceState.UNKNOWN
            )
            if (
                "LATEST_OBSERVED_SUSPENSION_CLEARANCE_UNATTESTED"
                in candidate.warnings
            ) is not suspension_unknown:
                raise ValueError("suspension warning does not match raw evidence")
            expected_candidate_warnings = {
                component.warning
                for component in candidate.components
                if component.warning is not None
            }
            if candidate.quality_status is QualityStatus.AMBER:
                expected_candidate_warnings.add("CANDIDATE_INPUT_QUALITY_AMBER")
            elif candidate.quality_status is QualityStatus.RED:
                expected_candidate_warnings.add("CANDIDATE_INPUT_QUALITY_RED")
            if expected_triggers:
                expected_candidate_warnings.add("FALLING_KNIFE_RISK_DETECTED")
            if (
                candidate.confidence.latest_data_coverage
                < self.policy.hard_filters.minimum_latest_data_coverage
            ):
                expected_candidate_warnings.add("LATEST_DATA_COVERAGE_BELOW_POLICY")
            if suspension_unknown:
                expected_candidate_warnings.add(
                    "LATEST_OBSERVED_SUSPENSION_CLEARANCE_UNATTESTED"
                )
            if candidate.warnings != tuple(sorted(expected_candidate_warnings)):
                raise ValueError("candidate warnings do not follow diagnostic evidence")
            if any(
                component.configured_weight != configured_weights[component.component]
                for component in candidate.components
            ):
                raise ValueError("candidate component weights differ from policy")
            positive_available = tuple(
                component
                for component in candidate.components
                if component.available and component.configured_weight > Decimal(0)
            )
            expected_effective = {
                component.component: Decimal(0) for component in candidate.components
            }
            residual_target: StockComponentName | None = None
            if positive_available:
                denominator = sum(
                    (component.configured_weight for component in positive_available),
                    Decimal(0),
                )
                for component in positive_available:
                    expected_effective[component.component] = (
                        component.configured_weight / denominator
                    ).quantize(
                        self.policy.numeric_quantum,
                        rounding=ROUND_HALF_EVEN,
                    )
                residual_target = positive_available[-1].component
                expected_effective[residual_target] += Decimal(1) - sum(
                    expected_effective.values(),
                    Decimal(0),
                )
            if any(
                component.effective_weight != expected_effective[component.component]
                for component in candidate.components
            ):
                raise ValueError("candidate effective weights do not follow policy")
            expected_contributions = {
                component.component: Decimal(0) for component in candidate.components
            }
            if residual_target is not None:
                for component in positive_available:
                    expected_contributions[component.component] = (
                        expected_effective[component.component]
                        * cast(Decimal, component.normalized_value)
                    ).quantize(
                        self.policy.numeric_quantum,
                        rounding=ROUND_HALF_EVEN,
                    )
                expected_weighted_score = sum(
                    (
                        expected_effective[component.component]
                        * cast(Decimal, component.normalized_value)
                        for component in positive_available
                    ),
                    Decimal(0),
                ).quantize(
                    self.policy.numeric_quantum,
                    rounding=ROUND_HALF_EVEN,
                )
                expected_contributions[residual_target] += expected_weighted_score - sum(
                    expected_contributions.values(), Decimal(0)
                )
                if candidate.weighted_score_before_cap != expected_weighted_score:
                    raise ValueError("candidate weighted score is not reconstructible")
            elif candidate.weighted_score_before_cap is not None:
                raise ValueError("candidate cannot score without positive available weight")
            if any(
                component.contribution != expected_contributions[component.component]
                for component in candidate.components
            ):
                raise ValueError("component contribution is not weight-times-score")
            expected_veto = (
                len(candidate.falling_knife_triggers)
                >= self.policy.falling_knife.veto_trigger_count
            )
            if candidate.falling_knife_vetoed is not expected_veto:
                raise ValueError("falling-knife veto does not match embedded policy")
            expected_reasons = set(candidate.hard_filter.base_exclusion_reasons(self.policy))
            if not candidate.horizons:
                expected_reasons.add(StockExclusionReason.INCOMPLETE_HORIZON_COVERAGE)
            if not all(item.available for item in candidate.components[:4]):
                expected_reasons.add(StockExclusionReason.MANDATORY_COMPONENT_UNAVAILABLE)
            if candidate.quality_status is QualityStatus.RED:
                expected_reasons.add(StockExclusionReason.INPUT_QUALITY_RED)
            if expected_veto:
                expected_reasons.add(StockExclusionReason.FALLING_KNIFE_VETO)
            canonical_reasons = tuple(
                item for item in StockExclusionReason if item in expected_reasons
            )
            if candidate.exclusion_reasons != canonical_reasons:
                raise ValueError("candidate exclusions do not follow raw evidence and policy")
            if candidate.weighted_score_before_cap is not None:
                expected_score = candidate.weighted_score_before_cap
                if candidate.falling_knife_triggers:
                    expected_score = min(
                        expected_score,
                        self.policy.falling_knife.score_cap,
                    )
                if candidate.score != expected_score:
                    raise ValueError("candidate score does not follow cap policy")
            if candidate.falling_knife_triggers and candidate.score is not None:
                if (
                    candidate.score > self.policy.falling_knife.score_cap
                    or not candidate.falling_knife_capped
                ):
                    raise ValueError("falling-knife trigger must activate the score cap")
            elif candidate.falling_knife_capped:
                raise ValueError("score cap cannot activate without a trigger and score")
            expected_availability = sum(
                (
                    component.configured_weight
                    for component in candidate.components
                    if component.available
                ),
                Decimal(0),
            ).quantize(
                self.policy.numeric_quantum,
                rounding=ROUND_HALF_EVEN,
            )
            if candidate.confidence.component_availability != expected_availability:
                raise ValueError("confidence component availability is invalid")
            expected_history_coverage = min(
                _ONE,
                Decimal(candidate.confidence.usable_return_observation_count)
                / Decimal(self.policy.hard_filters.minimum_history_sessions),
            ).quantize(
                self.policy.numeric_quantum,
                rounding=ROUND_HALF_EVEN,
            )
            if candidate.confidence.history_coverage != expected_history_coverage:
                raise ValueError("confidence history coverage evidence is invalid")
            latest_field_count = sum(
                (
                    candidate.confidence.latest_ok_adjusted_return_present,
                    candidate.confidence.latest_daily_bar_amount_present,
                    candidate.confidence.latest_turnover_rate_present,
                )
            )
            expected_latest_coverage = (
                Decimal(latest_field_count) / Decimal(3)
            ).quantize(
                self.policy.numeric_quantum,
                rounding=ROUND_HALF_EVEN,
            )
            if candidate.confidence.latest_data_coverage != expected_latest_coverage:
                raise ValueError("confidence latest-data coverage evidence is invalid")
            expected_quality = {
                QualityStatus.GREEN: Decimal(1),
                QualityStatus.AMBER: self.policy.confidence.quality_amber_multiplier,
                QualityStatus.RED: Decimal(0),
            }[candidate.quality_status].quantize(
                self.policy.numeric_quantum,
                rounding=ROUND_HALF_EVEN,
            )
            if candidate.confidence.quality_factor != expected_quality:
                raise ValueError("confidence quality factor is invalid")
            coverage = (
                candidate.confidence.history_coverage + candidate.confidence.latest_data_coverage
            ) / Decimal(2)
            expected_confidence = (
                coverage * self.policy.confidence.coverage_weight
                + expected_availability * self.policy.confidence.component_availability_weight
                + expected_quality * self.policy.confidence.quality_weight
            ).quantize(
                self.policy.numeric_quantum,
                rounding=ROUND_HALF_EVEN,
            )
            if candidate.confidence.composite != expected_confidence:
                raise ValueError("candidate confidence formula is invalid")
        expected_result_quality = max(
            (
                self.core_input_quality_status,
                *(candidate.quality_status for candidate in self.candidates),
            ),
            key=_QUALITY_RANK.__getitem__,
        )
        if self.quality_status is not expected_result_quality:
            raise ValueError("result quality does not follow candidate input quality")
        expected_result_warnings = {
            "CURRENT_UNIVERSE_HISTORICAL_COVERAGE_UNATTESTED",
            "EXECUTION_SESSION_TRADABILITY_UNATTESTED",
            "HISTORICAL_SESSION_CALENDAR_UNATTESTED",
            "LATEST_DATA_COVERAGE_IS_THREE_FIELD_PRESENCE_RATIO",
            "LISTING_AGE_USES_CALENDAR_DAYS",
            "RESEARCH_ONLY_NON_EXECUTION",
        }
        if self.universe_coverage_status is not UniverseCoverageStatus.FULL_A_SHARE:
            expected_result_warnings.add("UNIVERSE_NOT_FULL_A_SHARE")
        for candidate in self.candidates:
            expected_result_warnings.update(candidate.warnings)
            if (
                candidate.hard_filter.corporate_action_clearance
                is ClearanceState.UNKNOWN
            ):
                expected_result_warnings.add(
                    "CORPORATE_ACTION_CLEARANCE_UNATTESTED"
                )
            if candidate.hard_filter.price_limit_state is PriceLimitState.UNKNOWN:
                expected_result_warnings.add("PRICE_LIMIT_CLEARANCE_UNATTESTED")
        if self.quality_status is QualityStatus.AMBER:
            expected_result_warnings.add("INPUT_QUALITY_AMBER")
        elif self.quality_status is QualityStatus.RED:
            expected_result_warnings.add("INPUT_QUALITY_RED")
        if self.warnings != tuple(sorted(expected_result_warnings)):
            raise ValueError("result warnings do not follow candidate evidence and quality")
        by_symbol = {item.symbol: item for item in self.candidates}
        ranked = tuple(item for item in self.candidates if item.eligible)
        expected = tuple(
            item.symbol
            for item in sorted(
                ranked,
                key=lambda item: (
                    -_score(item),
                    -item.confidence.composite,
                    item.symbol,
                ),
            )
        )
        if self.full_ranking != expected:
            raise ValueError("full ranking violates its deterministic tie break")
        if tuple(by_symbol[symbol].rank for symbol in self.full_ranking) != tuple(
            range(1, len(self.full_ranking) + 1)
        ):
            raise ValueError("candidate ranks must be contiguous")
        if self.deep_diagnosis_pool != self.full_ranking[: len(self.deep_diagnosis_pool)]:
            raise ValueError("deep diagnosis pool must be a ranking prefix")
        if self.daily_report_pool != self.full_ranking[: len(self.daily_report_pool)]:
            raise ValueError("daily report pool must be a ranking prefix")
        if len(self.deep_diagnosis_pool) != min(
            self.top_k_for_deep_diagnosis,
            len(self.full_ranking),
        ):
            raise ValueError("deep diagnosis pool length does not match top K")
        if len(self.daily_report_pool) != min(
            self.top_k_for_daily_report,
            len(self.full_ranking),
        ):
            raise ValueError("daily report pool length does not match top K")
        if self.daily_report_pool != self.deep_diagnosis_pool[: len(self.daily_report_pool)]:
            raise ValueError("daily report pool must be contained in diagnosis pool")
        expected_id = _content_hash(
            "stock-discovery-result.v1",
            self.model_dump(mode="json", exclude={"discovery_id"}),
        )
        if self.discovery_id != expected_id:
            raise ValueError("discovery_id does not match canonical content")
        return self


_OPTIONAL_COMPONENTS: Final = (
    StockComponentName.FUNDAMENTAL_QUALITY,
    StockComponentName.VALUATION,
    StockComponentName.CATALYST_EVIDENCE,
)


def _expected_falling_knife_triggers(
    candidate: StockCandidate,
    *,
    policy: StockDiscoveryPolicy,
) -> tuple[FallingKnifeTrigger, ...]:
    diagnostic = candidate.falling_knife_diagnostic
    if not candidate.horizons:
        if (
            diagnostic.return_acceleration is not None
            or diagnostic.up_amount_cny is not None
            or diagnostic.down_amount_cny is not None
        ):
            raise ValueError("incomplete horizons cannot carry falling-knife evidence")
        return ()
    if diagnostic.return_acceleration is None:
        raise ValueError("complete horizons require return-acceleration evidence")
    volume_component = candidate.components[3]
    if volume_component.available:
        volume_metrics = {item.name: item.value for item in volume_component.metrics}
        if (
            diagnostic.up_amount_cny != volume_metrics["up_amount_cny"]
            or diagnostic.down_amount_cny != volume_metrics["down_amount_cny"]
        ):
            raise ValueError(
                "falling-knife amount evidence differs from volume-quality metrics"
            )
    long = candidate.horizons[-1]
    triggers: set[FallingKnifeTrigger] = set()
    if long.stock_return <= policy.falling_knife.long_return_ceiling:
        triggers.add(FallingKnifeTrigger.LONG_RETURN_DRAWDOWN)
    if diagnostic.return_acceleration <= policy.falling_knife.acceleration_ceiling:
        triggers.add(FallingKnifeTrigger.NEGATIVE_ACCELERATION)
    if diagnostic.up_amount_cny is not None and diagnostic.down_amount_cny is not None:
        up = diagnostic.up_amount_cny
        down = diagnostic.down_amount_cny
        if (up == _ZERO and down > _ZERO) or (
            up > _ZERO and down / up >= policy.falling_knife.down_volume_ratio_floor
        ):
            triggers.add(FallingKnifeTrigger.DECLINE_VOLUME_EXPANSION)
    if (
        long.sector_return < _ZERO
        and long.sector_excess_return
        <= policy.falling_knife.sector_declining_stock_rs_ceiling
    ):
        triggers.add(FallingKnifeTrigger.DECLINING_SECTOR_WITHOUT_RS)
    return tuple(item for item in FallingKnifeTrigger if item in triggers)


def _validate_component_formula(
    component: StockComponentDiagnostic,
    *,
    policy: StockDiscoveryPolicy,
    horizons: tuple[StockHorizonDiagnostic, ...],
) -> None:
    if not component.available:
        return
    metrics = {item.name: item.value for item in component.metrics}
    expected_names = _expected_metric_names(component.component)
    if tuple(metrics) != expected_names:
        raise ValueError(
            f"{component.component.value} metric schema differs from formula version"
        )

    if component.component is StockComponentName.RELATIVE_STRENGTH:
        if tuple(item.sessions for item in horizons) != policy.horizons:
            raise ValueError("relative-strength component requires complete horizons")
        expected_market = sum(
            (
                item.market_excess_return * item.configured_weight
                for item in horizons
            ),
            _ZERO,
        )
        expected_sector = sum(
            (
                item.sector_excess_return * item.configured_weight
                for item in horizons
            ),
            _ZERO,
        )
        if (
            metrics["weighted_market_excess_return"] != expected_market
            or metrics["weighted_sector_excess_return"] != expected_sector
        ):
            raise ValueError("relative-strength metrics do not reconstruct from horizons")
        raw = (
            expected_market * policy.formula.relative_strength_market_weight
            + expected_sector * policy.formula.relative_strength_sector_weight
        )
        normalized = _opportunity_score(
            raw / policy.normalization.relative_strength_scale
        )
    elif component.component is StockComponentName.TREND_AND_STRUCTURE:
        higher_low = metrics["higher_low_signal"]
        reclaim = metrics["reclaim_signal"]
        if higher_low not in {-_ONE, _ONE} or reclaim not in {-_ONE, _ONE}:
            raise ValueError("trend binary repair signals must equal -1 or 1")
        raw = (
            _clamp_signed(
                metrics["short_ma_slope"] / policy.normalization.trend_slope_scale
            )
            * policy.formula.trend_short_slope_weight
            + _clamp_signed(
                metrics["medium_ma_slope"] / policy.normalization.trend_slope_scale
            )
            * policy.formula.trend_medium_slope_weight
            + reclaim * policy.formula.trend_reclaim_weight
            + higher_low * policy.formula.trend_higher_low_weight
        )
        normalized = _opportunity_score(raw)
    elif component.component is StockComponentName.STRUCTURAL_LOW:
        location = metrics["price_range_location"]
        volatility_ratio = metrics["recent_to_baseline_volatility_ratio"]
        if not _ZERO <= location <= _ONE or volatility_ratio < _ZERO:
            raise ValueError("structural-low metrics escape their declared domains")
        location_signal = _clamp_signed(
            _ONE
            - Decimal(2)
            * abs(location - policy.normalization.structural_low_location_target)
            / policy.normalization.structural_low_location_width
        )
        base_signal = _clamp_signed(
            _ONE
            - volatility_ratio / policy.normalization.volatility_ratio_scale
        )
        stabilization_signal = _clamp_signed(
            metrics["stabilization_return_spread"]
            / policy.normalization.relative_strength_scale
        )
        raw = (
            location_signal * policy.formula.structural_location_weight
            + base_signal * policy.formula.structural_base_weight
            + stabilization_signal
            * policy.formula.structural_stabilization_weight
        )
        normalized = _opportunity_score(raw)
    elif component.component is StockComponentName.VOLUME_QUALITY:
        up_amount = metrics["up_amount_cny"]
        down_amount = metrics["down_amount_cny"]
        if up_amount < _ZERO or down_amount < _ZERO:
            raise ValueError("volume amount metrics must be nonnegative")
        total_amount = up_amount + down_amount
        up_down_signal = (
            _ZERO
            if total_amount == _ZERO
            else (up_amount - down_amount) / total_amount
        )
        turnover_signal = _clamp_signed(
            metrics["turnover_symmetric_expansion"]
            / policy.normalization.volume_expansion_scale
        )
        raw = (
            up_down_signal * policy.formula.volume_up_down_weight
            + turnover_signal * policy.formula.volume_turnover_weight
        )
        normalized = _opportunity_score(raw)
    else:
        raw = metrics["pit_evidence_score"]
        if not -_ONE <= raw <= _ONE:
            raise ValueError("optional PIT evidence score must be in [-1, 1]")
        normalized = _opportunity_score(raw)

    if component.raw_value != raw or component.normalized_value != normalized:
        raise ValueError(
            f"{component.component.value} raw/normalized values do not follow policy"
        )


def _expected_metric_names(component: StockComponentName) -> tuple[str, ...]:
    return {
        StockComponentName.RELATIVE_STRENGTH: (
            "weighted_market_excess_return",
            "weighted_sector_excess_return",
        ),
        StockComponentName.TREND_AND_STRUCTURE: (
            "higher_low_signal",
            "medium_ma_slope",
            "reclaim_signal",
            "short_ma_slope",
        ),
        StockComponentName.STRUCTURAL_LOW: (
            "price_range_location",
            "recent_to_baseline_volatility_ratio",
            "stabilization_return_spread",
        ),
        StockComponentName.VOLUME_QUALITY: (
            "down_amount_cny",
            "turnover_symmetric_expansion",
            "up_amount_cny",
        ),
        StockComponentName.FUNDAMENTAL_QUALITY: ("pit_evidence_score",),
        StockComponentName.VALUATION: ("pit_evidence_score",),
        StockComponentName.CATALYST_EVIDENCE: ("pit_evidence_score",),
    }[component]


def _clamp_signed(value: Decimal) -> Decimal:
    return min(_ONE, max(-_ONE, value))


def _opportunity_score(value: Decimal) -> Decimal:
    return (_clamp_signed(value) + _ONE) / Decimal(2)


def _score(candidate: StockCandidate) -> Decimal:
    if candidate.score is None:  # pragma: no cover - eligible invariant guards this
        raise ValueError("ranked candidate has no score")
    return candidate.score


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _jsonable(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise StockDiscoveryIntegrityError("cannot hash non-finite Decimal")
        return format(value, "f")
    if isinstance(value, datetime):
        return _aware_utc(value, field_name="hashed datetime").isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if value is None or type(value) in {str, int, bool}:
        return value
    raise StockDiscoveryIntegrityError(f"unsupported canonical hash value: {type(value)!r}")


def _content_hash(domain: str, payload: object) -> str:
    encoded = json.dumps(
        _jsonable(payload),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("ascii")
    return hashlib.sha256(domain.encode("ascii") + b"\0" + encoded).hexdigest()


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
]
