"""Immutable contracts, explicit policy and canonical hashes for market regime v1."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import InitVar, dataclass, field
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from enum import StrEnum
from itertools import pairwise
from typing import Final

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.expected_universe import UniverseCoverageStatus
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.features.adjusted_returns import SUPPORTED_ADJUSTED_RETURN_POLICIES
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

MARKET_REGIME_SCHEMA_VERSION: Final = "market_regime.v1"
EXPOSURE_BAND_SEMANTICS: Final = "RESEARCH_RISK_ENVELOPE_NON_EXECUTION"
_HASH_DOMAIN: Final = b"ashare-decision-engine:market-regime:v1\0"
_POLICY_HASH_DOMAIN: Final = b"ashare-decision-engine:market-regime-policy:v1\0"
_POLICY_VERSION_CHARS: Final = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
)
_RESULT_FACTORY_TOKEN: Final = object()
_PRIOR_FACTORY_TOKEN: Final = object()


class MarketRegimeError(ValueError):
    """Raised when inputs or policy cannot produce a trusted regime result."""


class MarketRegimeIntegrityError(MarketRegimeError):
    """Raised when a supposedly trusted input violates its closed contract."""


class RegimeLabel(StrEnum):
    """The five labels accepted by the market-regime RFC."""

    RISK_ON = "RISK_ON"
    SELECTIVE_RISK_ON = "SELECTIVE_RISK_ON"
    NEUTRAL = "NEUTRAL"
    RISK_OFF = "RISK_OFF"
    STRESS = "STRESS"


class RegimeComponent(StrEnum):
    """Canonical component order used in calculation and serialization."""

    TREND = "trend"
    BREADTH = "breadth"
    LIQUIDITY = "liquidity"
    VOLATILITY_STRESS = "volatility_stress"
    STYLE_RELATIVE_STRENGTH = "style_relative_strength"
    EXTERNAL_RISK = "external_risk"


class ComponentAvailability(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class RegimeReadiness(StrEnum):
    READY = "READY"
    DEGRADED = "DEGRADED"


class RegimeWarning(StrEnum):
    EXTERNAL_RISK_UNAVAILABLE = "EXTERNAL_RISK_UNAVAILABLE"
    HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED = (
        "HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED"
    )
    HISTORICAL_SESSION_CALENDAR_UNATTESTED = (
        "HISTORICAL_SESSION_CALENDAR_UNATTESTED"
    )
    UNIVERSE_COVERAGE_DEGRADED = "UNIVERSE_COVERAGE_DEGRADED"
    MARKET_AS_OF_SESSION_UNATTESTED = "MARKET_AS_OF_SESSION_UNATTESTED"
    UPSTREAM_QUALITY_AMBER = "UPSTREAM_QUALITY_AMBER"
    INCOMPLETE_MEDIUM_TREND_WINDOW = "INCOMPLETE_MEDIUM_TREND_WINDOW"
    INCOMPLETE_LONG_TREND_WINDOW = "INCOMPLETE_LONG_TREND_WINDOW"
    LOW_LATEST_RETURN_COVERAGE = "LOW_LATEST_RETURN_COVERAGE"
    LOW_INDICATOR_COVERAGE = "LOW_INDICATOR_COVERAGE"
    LOW_HORIZON_SYMBOL_COVERAGE = "LOW_HORIZON_SYMBOL_COVERAGE"
    LOW_HISTORICAL_DAILY_COVERAGE = "LOW_HISTORICAL_DAILY_COVERAGE"
    REGIME_RETAINED_BY_HYSTERESIS = "REGIME_RETAINED_BY_HYSTERESIS"
    IMMEDIATE_STRESS_TRIGGER = "IMMEDIATE_STRESS_TRIGGER"


_COMPONENT_ORDER: Final[tuple[RegimeComponent, ...]] = tuple(RegimeComponent)
_LABEL_ORDER: Final[tuple[RegimeLabel, ...]] = tuple(RegimeLabel)
_WARNING_ORDER: Final[tuple[RegimeWarning, ...]] = tuple(RegimeWarning)


@dataclass(frozen=True, slots=True)
class RegimeWindowPolicy:
    trend_short_sessions: int = 20
    trend_medium_sessions: int = 60
    trend_long_sessions: int = 120
    liquidity_short_sessions: int = 5
    liquidity_baseline_sessions: int = 20
    minimum_history_sessions: int = 20

    def __post_init__(self) -> None:
        for name in (
            "trend_short_sessions",
            "trend_medium_sessions",
            "trend_long_sessions",
            "liquidity_short_sessions",
            "liquidity_baseline_sessions",
            "minimum_history_sessions",
        ):
            _require_positive_int(getattr(self, name), field_name=name)
        if not (
            self.trend_short_sessions
            < self.trend_medium_sessions
            < self.trend_long_sessions
        ):
            raise MarketRegimeError("trend windows must be strictly increasing")
        if self.liquidity_short_sessions > self.liquidity_baseline_sessions:
            raise MarketRegimeError(
                "liquidity_short_sessions must not exceed liquidity_baseline_sessions"
            )
        if self.minimum_history_sessions > self.trend_short_sessions:
            raise MarketRegimeError(
                "minimum_history_sessions must not exceed trend_short_sessions"
            )


@dataclass(frozen=True, slots=True)
class MinimumCoveragePolicy:
    cross_section_size: int = 3
    style_cohort_size: int = 1
    minimum_latest_return_coverage: Decimal = Decimal("0.60")
    minimum_indicator_coverage: Decimal = Decimal("0.60")
    minimum_horizon_symbol_coverage: Decimal = Decimal("0.60")
    minimum_historical_daily_coverage: Decimal = Decimal("0.60")

    def __post_init__(self) -> None:
        _require_positive_int(self.cross_section_size, field_name="cross_section_size")
        _require_positive_int(self.style_cohort_size, field_name="style_cohort_size")
        if self.cross_section_size < self.style_cohort_size * 2:
            raise MarketRegimeError(
                "cross_section_size must allow non-overlapping large and small cohorts"
            )
        _require_unit_decimal(
            self.minimum_latest_return_coverage,
            field_name="minimum_latest_return_coverage",
        )
        _require_unit_decimal(
            self.minimum_indicator_coverage,
            field_name="minimum_indicator_coverage",
        )
        _require_unit_decimal(
            self.minimum_horizon_symbol_coverage,
            field_name="minimum_horizon_symbol_coverage",
        )
        _require_unit_decimal(
            self.minimum_historical_daily_coverage,
            field_name="minimum_historical_daily_coverage",
        )


@dataclass(frozen=True, slots=True)
class RegimeWeightPolicy:
    trend: Decimal = Decimal("0.25")
    breadth: Decimal = Decimal("0.25")
    liquidity: Decimal = Decimal("0.15")
    volatility_stress: Decimal = Decimal("0.20")
    style_relative_strength: Decimal = Decimal("0.10")
    external_risk: Decimal = Decimal("0.05")

    def __post_init__(self) -> None:
        values = tuple(self.as_mapping().values())
        for component, value in self.as_mapping().items():
            _require_nonnegative_decimal(value, field_name=f"weights.{component.value}")
        if sum(values, Decimal(0)) != Decimal(1):
            raise MarketRegimeError("configured market-regime weights must sum exactly to one")
        if sum(values[:-1], Decimal(0)) <= 0:
            raise MarketRegimeError("at least one domestic component weight must be positive")

    def as_mapping(self) -> dict[RegimeComponent, Decimal]:
        return {
            RegimeComponent.TREND: self.trend,
            RegimeComponent.BREADTH: self.breadth,
            RegimeComponent.LIQUIDITY: self.liquidity,
            RegimeComponent.VOLATILITY_STRESS: self.volatility_stress,
            RegimeComponent.STYLE_RELATIVE_STRENGTH: self.style_relative_strength,
            RegimeComponent.EXTERNAL_RISK: self.external_risk,
        }


@dataclass(frozen=True, slots=True)
class NormalizationPolicy:
    trend_return_scale: Decimal = Decimal("0.08")
    liquidity_change_scale: Decimal = Decimal("0.30")
    style_spread_scale: Decimal = Decimal("0.10")
    normal_annualized_volatility: Decimal = Decimal("0.25")
    normal_drawdown: Decimal = Decimal("0.10")
    normal_down_fraction: Decimal = Decimal("0.50")

    def __post_init__(self) -> None:
        for name in (
            "trend_return_scale",
            "liquidity_change_scale",
            "style_spread_scale",
            "normal_annualized_volatility",
            "normal_drawdown",
            "normal_down_fraction",
        ):
            _require_positive_decimal(getattr(self, name), field_name=f"normalization.{name}")


@dataclass(frozen=True, slots=True)
class RegimeFormulaPolicy:
    version: str = "market-regime-formula.v1"
    trend_short_weight: Decimal = Decimal("0.20")
    trend_medium_weight: Decimal = Decimal("0.30")
    trend_long_weight: Decimal = Decimal("0.50")
    breadth_latest_weight: Decimal = Decimal("0.50")
    breadth_trailing_weight: Decimal = Decimal("0.50")
    liquidity_amount_weight: Decimal = Decimal("0.50")
    liquidity_turnover_weight: Decimal = Decimal("0.50")
    stress_volatility_weight: Decimal = Decimal("0.50")
    stress_drawdown_weight: Decimal = Decimal("0.35")
    stress_down_fraction_weight: Decimal = Decimal("0.15")

    def __post_init__(self) -> None:
        if (
            type(self.version) is not str
            or not self.version
            or len(self.version) > 64
            or any(character not in _POLICY_VERSION_CHARS for character in self.version)
        ):
            raise MarketRegimeError("formula version must be a stable identifier")
        groups = {
            "trend": (
                self.trend_short_weight,
                self.trend_medium_weight,
                self.trend_long_weight,
            ),
            "breadth": (self.breadth_latest_weight, self.breadth_trailing_weight),
            "liquidity": (
                self.liquidity_amount_weight,
                self.liquidity_turnover_weight,
            ),
            "stress": (
                self.stress_volatility_weight,
                self.stress_drawdown_weight,
                self.stress_down_fraction_weight,
            ),
        }
        for family, weights in groups.items():
            for value in weights:
                _require_nonnegative_decimal(
                    value,
                    field_name=f"formula.{family}_weight",
                )
            if sum(weights, Decimal(0)) != Decimal(1):
                raise MarketRegimeError(
                    f"formula {family} weights must sum exactly to one"
                )


@dataclass(frozen=True, slots=True)
class RegimeThresholdPolicy:
    risk_on_min: Decimal = Decimal("0.45")
    selective_risk_on_min: Decimal = Decimal("0.15")
    neutral_min: Decimal = Decimal("-0.20")
    risk_off_min: Decimal = Decimal("-0.50")
    style_agreement_for_broad_risk_on: Decimal = Decimal("0.20")

    def __post_init__(self) -> None:
        values = (
            self.risk_on_min,
            self.selective_risk_on_min,
            self.neutral_min,
            self.risk_off_min,
        )
        for name, value in zip(
            ("risk_on_min", "selective_risk_on_min", "neutral_min", "risk_off_min"),
            values,
            strict=True,
        ):
            _require_bounded_decimal(value, field_name=f"thresholds.{name}", lower=-1, upper=1)
        if not values[0] > values[1] > values[2] > values[3]:
            raise MarketRegimeError("regime label thresholds must be strictly descending")
        _require_bounded_decimal(
            self.style_agreement_for_broad_risk_on,
            field_name="thresholds.style_agreement_for_broad_risk_on",
            lower=-1,
            upper=1,
        )

    def composite_boundaries(self) -> tuple[Decimal, ...]:
        return (
            self.risk_on_min,
            self.selective_risk_on_min,
            self.neutral_min,
            self.risk_off_min,
        )


@dataclass(frozen=True, slots=True)
class RegimeHysteresisPolicy:
    margin: Decimal = Decimal("0.05")
    stress_exit_score: Decimal = Decimal("-0.25")
    maximum_prior_gap_days: int = 7

    def __post_init__(self) -> None:
        _require_bounded_decimal(
            self.margin,
            field_name="hysteresis.margin",
            lower=0,
            upper=1,
        )
        _require_positive_int(
            self.maximum_prior_gap_days,
            field_name="hysteresis.maximum_prior_gap_days",
        )
        _require_bounded_decimal(
            self.stress_exit_score,
            field_name="hysteresis.stress_exit_score",
            lower=-1,
            upper=1,
        )


@dataclass(frozen=True, slots=True)
class RegimeStressPolicy:
    hard_annualized_volatility: Decimal = Decimal("0.60")
    hard_drawdown: Decimal = Decimal("-0.20")
    hard_down_fraction: Decimal = Decimal("0.85")

    def __post_init__(self) -> None:
        _require_positive_decimal(
            self.hard_annualized_volatility,
            field_name="stress.hard_annualized_volatility",
        )
        _require_bounded_decimal(
            self.hard_drawdown,
            field_name="stress.hard_drawdown",
            lower=-1,
            upper=0,
        )
        if self.hard_drawdown == 0:
            raise MarketRegimeError("stress.hard_drawdown must be negative")
        _require_unit_decimal(self.hard_down_fraction, field_name="stress.hard_down_fraction")


@dataclass(frozen=True, slots=True)
class ConfidencePolicy:
    coverage_weight: Decimal = Decimal("0.40")
    agreement_weight: Decimal = Decimal("0.35")
    boundary_distance_weight: Decimal = Decimal("0.25")
    boundary_full_distance: Decimal = Decimal("0.25")
    transition_penalty: Decimal = Decimal("0.10")
    quality_amber_multiplier: Decimal = Decimal("0.80")

    def __post_init__(self) -> None:
        weights = (
            self.coverage_weight,
            self.agreement_weight,
            self.boundary_distance_weight,
        )
        for name, value in zip(
            ("coverage_weight", "agreement_weight", "boundary_distance_weight"),
            weights,
            strict=True,
        ):
            _require_nonnegative_decimal(value, field_name=f"confidence.{name}")
        if sum(weights, Decimal(0)) != Decimal(1):
            raise MarketRegimeError("confidence weights must sum exactly to one")
        _require_positive_decimal(
            self.boundary_full_distance,
            field_name="confidence.boundary_full_distance",
        )
        _require_unit_decimal(self.transition_penalty, field_name="confidence.transition_penalty")
        _require_unit_decimal(
            self.quality_amber_multiplier,
            field_name="confidence.quality_amber_multiplier",
        )


@dataclass(frozen=True, slots=True)
class ExposureBand:
    lower: Decimal
    upper: Decimal
    semantics: str = EXPOSURE_BAND_SEMANTICS

    def __post_init__(self) -> None:
        _require_unit_decimal(self.lower, field_name="exposure_band.lower")
        _require_unit_decimal(self.upper, field_name="exposure_band.upper")
        if self.lower > self.upper:
            raise MarketRegimeError("exposure band lower must not exceed upper")
        if self.semantics != EXPOSURE_BAND_SEMANTICS:
            raise MarketRegimeError("exposure band semantics cannot grant execution authority")


@dataclass(frozen=True, slots=True)
class RegimeExposureBandsPolicy:
    risk_on: ExposureBand = field(
        default_factory=lambda: ExposureBand(Decimal("0.70"), Decimal("0.90"))
    )
    selective_risk_on: ExposureBand = field(
        default_factory=lambda: ExposureBand(Decimal("0.50"), Decimal("0.75"))
    )
    neutral: ExposureBand = field(
        default_factory=lambda: ExposureBand(Decimal("0.30"), Decimal("0.55"))
    )
    risk_off: ExposureBand = field(
        default_factory=lambda: ExposureBand(Decimal("0.10"), Decimal("0.35"))
    )
    stress: ExposureBand = field(
        default_factory=lambda: ExposureBand(Decimal("0.00"), Decimal("0.15"))
    )

    def __post_init__(self) -> None:
        bands = tuple(self.as_mapping().values())
        for riskier, safer in pairwise(bands):
            if riskier.lower <= safer.lower or riskier.upper <= safer.upper:
                raise MarketRegimeError("exposure bands must strictly descend with risk")

    def as_mapping(self) -> dict[RegimeLabel, ExposureBand]:
        return {
            RegimeLabel.RISK_ON: self.risk_on,
            RegimeLabel.SELECTIVE_RISK_ON: self.selective_risk_on,
            RegimeLabel.NEUTRAL: self.neutral,
            RegimeLabel.RISK_OFF: self.risk_off,
            RegimeLabel.STRESS: self.stress,
        }


@dataclass(frozen=True, slots=True)
class MarketRegimePolicy:
    version: str = "regime_v1"
    windows: RegimeWindowPolicy = field(default_factory=RegimeWindowPolicy)
    minimums: MinimumCoveragePolicy = field(default_factory=MinimumCoveragePolicy)
    weights: RegimeWeightPolicy = field(default_factory=RegimeWeightPolicy)
    normalization: NormalizationPolicy = field(default_factory=NormalizationPolicy)
    formula: RegimeFormulaPolicy = field(default_factory=RegimeFormulaPolicy)
    thresholds: RegimeThresholdPolicy = field(default_factory=RegimeThresholdPolicy)
    hysteresis: RegimeHysteresisPolicy = field(default_factory=RegimeHysteresisPolicy)
    stress: RegimeStressPolicy = field(default_factory=RegimeStressPolicy)
    confidence: ConfidencePolicy = field(default_factory=ConfidencePolicy)
    exposure_bands: RegimeExposureBandsPolicy = field(
        default_factory=RegimeExposureBandsPolicy
    )
    numeric_quantum: Decimal = Decimal("0.000000000001")

    def __post_init__(self) -> None:
        if (
            type(self.version) is not str
            or not self.version
            or len(self.version) > 64
            or any(character not in _POLICY_VERSION_CHARS for character in self.version)
        ):
            raise MarketRegimeError("policy version must be a stable identifier")
        for name, value, expected in (
            ("windows", self.windows, RegimeWindowPolicy),
            ("minimums", self.minimums, MinimumCoveragePolicy),
            ("weights", self.weights, RegimeWeightPolicy),
            ("normalization", self.normalization, NormalizationPolicy),
            ("formula", self.formula, RegimeFormulaPolicy),
            ("thresholds", self.thresholds, RegimeThresholdPolicy),
            ("hysteresis", self.hysteresis, RegimeHysteresisPolicy),
            ("stress", self.stress, RegimeStressPolicy),
            ("confidence", self.confidence, ConfidencePolicy),
            ("exposure_bands", self.exposure_bands, RegimeExposureBandsPolicy),
        ):
            if type(value) is not expected:
                raise TypeError(f"policy.{name} must be {expected.__name__}")
        _require_positive_decimal(self.numeric_quantum, field_name="numeric_quantum")
        exponent = self.numeric_quantum.as_tuple().exponent
        if not isinstance(exponent, int) or exponent < -18:
            raise MarketRegimeError("numeric_quantum must not exceed 18 decimal places")

    @property
    def policy_sha256(self) -> str:
        """Return the domain-separated hash of every policy parameter."""

        return hashlib.sha256(
            _POLICY_HASH_DOMAIN + _canonical_json_bytes(_policy_payload(self))
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class PriorRegimeState:
    regime_id: str
    policy_version: str
    policy_sha256: str
    label: RegimeLabel
    as_of_date: date
    decision_time: datetime
    universe_hash: str
    symbol_scope_hash: str
    requested_exchanges: tuple[Exchange, ...]
    covered_exchanges: tuple[Exchange, ...]
    _factory_token: InitVar[object] = None

    def __post_init__(self, _factory_token: object) -> None:
        if _factory_token is not _PRIOR_FACTORY_TOKEN:
            raise MarketRegimeIntegrityError(
                "PriorRegimeState values must be created by prior_regime_state()"
            )
        if not _is_lower_sha256(self.regime_id):
            raise MarketRegimeIntegrityError("previous regime_id is invalid")
        if type(self.policy_version) is not str or not self.policy_version:
            raise MarketRegimeIntegrityError("previous policy_version is invalid")
        if not _is_lower_sha256(self.policy_sha256):
            raise MarketRegimeIntegrityError("previous policy_sha256 is invalid")
        if not isinstance(self.label, RegimeLabel):
            raise TypeError("previous label must be a RegimeLabel")
        if type(self.as_of_date) is not date:
            raise TypeError("previous as_of_date must be a date")
        normalized_time = _aware_utc(
            self.decision_time,
            field_name="previous decision_time",
        )
        object.__setattr__(self, "decision_time", normalized_time)
        if not _is_lower_sha256(self.universe_hash):
            raise MarketRegimeIntegrityError("previous universe_hash is invalid")
        if not _is_lower_sha256(self.symbol_scope_hash):
            raise MarketRegimeIntegrityError("previous symbol_scope_hash is invalid")
        for name, exchanges in (
            ("requested_exchanges", self.requested_exchanges),
            ("covered_exchanges", self.covered_exchanges),
        ):
            _require_exchange_scope(exchanges, field_name=f"previous {name}")


@dataclass(frozen=True, slots=True)
class MetricValue:
    name: str
    value: Decimal

    def __post_init__(self) -> None:
        if type(self.name) is not str or not self.name or not self.name.isascii():
            raise MarketRegimeIntegrityError("metric name must be non-empty ASCII")
        _require_finite_decimal(self.value, field_name=f"metric.{self.name}")


@dataclass(frozen=True, slots=True)
class ComponentScore:
    component: RegimeComponent
    availability: ComponentAvailability
    raw: Decimal | None
    normalized: Decimal | None
    configured_weight: Decimal
    effective_weight: Decimal
    contribution: Decimal
    observation_count: int
    metrics: tuple[MetricValue, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.component, RegimeComponent):
            raise MarketRegimeIntegrityError("component must be a RegimeComponent")
        if not isinstance(self.availability, ComponentAvailability):
            raise MarketRegimeIntegrityError("component availability is invalid")
        _require_nonnegative_decimal(self.configured_weight, field_name="configured_weight")
        _require_unit_decimal(self.effective_weight, field_name="effective_weight")
        _require_bounded_decimal(self.contribution, field_name="contribution", lower=-1, upper=1)
        if type(self.observation_count) is not int or self.observation_count < 0:
            raise MarketRegimeIntegrityError("component observation_count is invalid")
        if type(self.metrics) is not tuple or tuple(sorted(self.metrics, key=lambda x: x.name)) != self.metrics:
            raise MarketRegimeIntegrityError("component metrics must be sorted by name")
        if len({metric.name for metric in self.metrics}) != len(self.metrics):
            raise MarketRegimeIntegrityError("component metric names must be unique")
        if self.availability is ComponentAvailability.UNAVAILABLE:
            if self.raw is not None or self.normalized is not None:
                raise MarketRegimeIntegrityError("unavailable component cannot carry a score")
            if self.effective_weight != 0 or self.contribution != 0 or self.observation_count != 0:
                raise MarketRegimeIntegrityError("unavailable component must have zero effective values")
            if self.metrics:
                raise MarketRegimeIntegrityError("unavailable component cannot carry metrics")
        else:
            if self.raw is None or self.normalized is None:
                raise MarketRegimeIntegrityError("available component must carry raw and normalized scores")
            _require_finite_decimal(self.raw, field_name="component.raw")
            _require_bounded_decimal(
                self.normalized,
                field_name="component.normalized",
                lower=-1,
                upper=1,
            )
            if self.observation_count <= 0:
                raise MarketRegimeIntegrityError("available component needs observations")
            if self.effective_weight == 0 and self.contribution != 0:
                raise MarketRegimeIntegrityError(
                    "zero-weight component must have zero contribution"
                )


@dataclass(frozen=True, slots=True)
class ConfidenceBreakdown:
    coverage: Decimal
    quality_factor: Decimal
    agreement: Decimal
    boundary_distance: Decimal
    transition_stability: Decimal
    composite: Decimal

    def __post_init__(self) -> None:
        for name in (
            "coverage",
            "quality_factor",
            "agreement",
            "boundary_distance",
            "transition_stability",
            "composite",
        ):
            _require_unit_decimal(getattr(self, name), field_name=f"confidence.{name}")


@dataclass(frozen=True, slots=True)
class InputLineage:
    dataset: DatasetName
    reference: ManifestRef
    dataset_version: str
    dataset_content_hash: str
    schema_fingerprint: str
    commit_created_at: datetime
    projected_row_count: int
    effective_quality_status: QualityStatus

    def __post_init__(self) -> None:
        if not isinstance(self.dataset, DatasetName):
            raise MarketRegimeIntegrityError("lineage dataset is invalid")
        if not isinstance(self.reference, ManifestRef):
            raise MarketRegimeIntegrityError("lineage reference must be a ManifestRef")
        if self.dataset_version != self.reference.sha256:
            raise MarketRegimeIntegrityError(
                "lineage dataset_version must equal its manifest reference SHA"
            )
        for name, value in (
            ("dataset_content_hash", self.dataset_content_hash),
            ("schema_fingerprint", self.schema_fingerprint),
        ):
            if not _is_lower_sha256(value):
                raise MarketRegimeIntegrityError(f"lineage {name} is invalid")
        normalized = _aware_utc(self.commit_created_at, field_name="lineage.commit_created_at")
        object.__setattr__(self, "commit_created_at", normalized)
        if type(self.projected_row_count) is not int or self.projected_row_count < 0:
            raise MarketRegimeIntegrityError("lineage projected_row_count is invalid")
        if self.effective_quality_status not in {QualityStatus.GREEN, QualityStatus.AMBER}:
            raise MarketRegimeIntegrityError("lineage quality status is invalid")


@dataclass(frozen=True, slots=True)
class RegimeLineage:
    adjusted_return_policy_version: str
    history_start_date: date
    output_start_date: date
    symbol_scope: tuple[str, ...]
    symbol_scope_hash: str
    universe_format_version: str
    universe_hash: str
    universe_count: int
    universe_trade_date: date
    universe_coverage_status: UniverseCoverageStatus
    requested_exchanges: tuple[Exchange, ...]
    covered_exchanges: tuple[Exchange, ...]
    security_master_version: str
    calendar_version: str
    reference_quality_status: QualityStatus
    inputs: tuple[InputLineage, ...]

    def __post_init__(self) -> None:
        if self.adjusted_return_policy_version not in SUPPORTED_ADJUSTED_RETURN_POLICIES:
            raise MarketRegimeIntegrityError("adjusted return lineage policy is invalid")
        if type(self.history_start_date) is not date or type(self.output_start_date) is not date:
            raise MarketRegimeIntegrityError("lineage dates must be date values")
        if self.history_start_date > self.output_start_date:
            raise MarketRegimeIntegrityError("lineage history must not start after output")
        if self.symbol_scope != tuple(sorted(set(self.symbol_scope))):
            raise MarketRegimeIntegrityError("lineage symbol scope must be sorted and unique")
        if not _is_lower_sha256(self.symbol_scope_hash):
            raise MarketRegimeIntegrityError("lineage symbol scope hash is invalid")
        if self.universe_format_version != "expected-universe-snapshot.v1":
            raise MarketRegimeIntegrityError("lineage universe format is invalid")
        if not _is_lower_sha256(self.universe_hash):
            raise MarketRegimeIntegrityError("lineage universe hash is invalid")
        if type(self.universe_count) is not int or self.universe_count != len(self.symbol_scope):
            raise MarketRegimeIntegrityError("lineage universe count is invalid")
        if type(self.universe_trade_date) is not date:
            raise MarketRegimeIntegrityError("lineage universe trade date is invalid")
        if not isinstance(self.universe_coverage_status, UniverseCoverageStatus):
            raise MarketRegimeIntegrityError("lineage universe coverage is invalid")
        for name, exchanges in (
            ("requested_exchanges", self.requested_exchanges),
            ("covered_exchanges", self.covered_exchanges),
        ):
            _require_exchange_scope(exchanges, field_name=f"lineage {name}")
        if not _is_lower_sha256(self.security_master_version) or not _is_lower_sha256(
            self.calendar_version
        ):
            raise MarketRegimeIntegrityError("lineage universe source versions are invalid")
        if self.reference_quality_status not in {
            QualityStatus.GREEN,
            QualityStatus.AMBER,
        }:
            raise MarketRegimeIntegrityError("lineage reference quality is invalid")
        expected_datasets = (
            DatasetName.DAILY_BAR,
            DatasetName.ADJUSTMENT_FACTOR,
            DatasetName.DAILY_INDICATOR,
        )
        if tuple(item.dataset for item in self.inputs) != expected_datasets:
            raise MarketRegimeIntegrityError("lineage inputs are not in canonical dataset order")


@dataclass(frozen=True, slots=True)
class MarketRegimeResult:
    schema_version: str
    policy_version: str
    policy_sha256: str
    formula_version: str
    regime_id: str
    decision_time: datetime
    as_of_date: date
    readiness: RegimeReadiness
    components: tuple[ComponentScore, ...]
    composite: Decimal
    label: RegimeLabel
    exposure_band: ExposureBand
    confidence: ConfidenceBreakdown
    previous_label: RegimeLabel | None
    previous_as_of_date: date | None
    previous_regime_id: str | None
    previous_decision_time: datetime | None
    previous_universe_hash: str | None
    previous_symbol_scope_hash: str | None
    previous_requested_exchanges: tuple[Exchange, ...] | None
    previous_covered_exchanges: tuple[Exchange, ...] | None
    hysteresis_retained: bool
    stress_triggers: tuple[str, ...]
    warnings: tuple[RegimeWarning, ...]
    lineage: RegimeLineage
    _factory_token: InitVar[object] = None

    def __post_init__(self, _factory_token: object) -> None:
        if _factory_token is not _RESULT_FACTORY_TOKEN:
            raise MarketRegimeIntegrityError(
                "MarketRegimeResult values must be created by calculate_market_regime()"
            )
        if self.schema_version != MARKET_REGIME_SCHEMA_VERSION:
            raise MarketRegimeIntegrityError("market regime schema version is invalid")
        if type(self.policy_version) is not str or not self.policy_version:
            raise MarketRegimeIntegrityError("market regime policy version is invalid")
        if not _is_lower_sha256(self.policy_sha256):
            raise MarketRegimeIntegrityError("market regime policy_sha256 is invalid")
        if type(self.formula_version) is not str or not self.formula_version:
            raise MarketRegimeIntegrityError("market regime formula_version is invalid")
        if not _is_lower_sha256(self.regime_id):
            raise MarketRegimeIntegrityError("regime_id is not a lowercase SHA-256")
        normalized_time = _aware_utc(self.decision_time, field_name="result.decision_time")
        object.__setattr__(self, "decision_time", normalized_time)
        if type(self.as_of_date) is not date:
            raise MarketRegimeIntegrityError("result as_of_date must be a date")
        if not isinstance(self.readiness, RegimeReadiness):
            raise MarketRegimeIntegrityError("result readiness is invalid")
        if tuple(component.component for component in self.components) != _COMPONENT_ORDER:
            raise MarketRegimeIntegrityError("components are not in canonical order")
        if sum((item.effective_weight for item in self.components), Decimal(0)) != Decimal(1):
            raise MarketRegimeIntegrityError("effective component weights must sum to one")
        _require_bounded_decimal(self.composite, field_name="result.composite", lower=-1, upper=1)
        if sum((item.contribution for item in self.components), Decimal(0)) != self.composite:
            raise MarketRegimeIntegrityError("component contributions do not sum to composite")
        if not isinstance(self.label, RegimeLabel):
            raise MarketRegimeIntegrityError("result label is invalid")
        if self.previous_label is not None and not isinstance(self.previous_label, RegimeLabel):
            raise MarketRegimeIntegrityError("result previous_label is invalid")
        previous_values = (
            self.previous_label,
            self.previous_as_of_date,
            self.previous_regime_id,
            self.previous_decision_time,
            self.previous_universe_hash,
            self.previous_symbol_scope_hash,
            self.previous_requested_exchanges,
            self.previous_covered_exchanges,
        )
        if any(value is None for value in previous_values) and any(
            value is not None for value in previous_values
        ):
            raise MarketRegimeIntegrityError("result previous-state lineage is incomplete")
        if self.previous_as_of_date is not None and type(self.previous_as_of_date) is not date:
            raise MarketRegimeIntegrityError("result previous_as_of_date is invalid")
        if self.previous_decision_time is not None:
            object.__setattr__(
                self,
                "previous_decision_time",
                _aware_utc(
                    self.previous_decision_time,
                    field_name="result previous_decision_time",
                ),
            )
        if self.previous_regime_id is not None and not _is_lower_sha256(
            self.previous_regime_id
        ):
            raise MarketRegimeIntegrityError("result previous_regime_id is invalid")
        for name, value in (
            ("previous_universe_hash", self.previous_universe_hash),
            ("previous_symbol_scope_hash", self.previous_symbol_scope_hash),
        ):
            if value is not None and not _is_lower_sha256(value):
                raise MarketRegimeIntegrityError(f"result {name} is invalid")
        if self.previous_requested_exchanges is not None:
            _require_exchange_scope(
                self.previous_requested_exchanges,
                field_name="result previous_requested_exchanges",
            )
        if self.previous_covered_exchanges is not None:
            _require_exchange_scope(
                self.previous_covered_exchanges,
                field_name="result previous_covered_exchanges",
            )
        if type(self.hysteresis_retained) is not bool:
            raise MarketRegimeIntegrityError("hysteresis_retained must be boolean")
        if self.stress_triggers != tuple(sorted(set(self.stress_triggers))):
            raise MarketRegimeIntegrityError("stress triggers must be sorted and unique")
        canonical_warnings = tuple(item for item in _WARNING_ORDER if item in self.warnings)
        if self.warnings != canonical_warnings:
            raise MarketRegimeIntegrityError("warnings are not unique and canonical")
        if self.regime_id != _regime_hash(_result_payload(self)):
            raise MarketRegimeIntegrityError("regime_id does not match the semantic payload")

    def semantic_bytes(self) -> bytes:
        """Return the canonical bytes hashed into ``regime_id``."""

        return _canonical_json_bytes(_result_payload(self))


def prior_regime_state(result: MarketRegimeResult) -> PriorRegimeState:
    """Create a hysteresis input from one intact factory-produced result."""

    if type(result) is not MarketRegimeResult:
        raise TypeError("result must be a MarketRegimeResult")
    if result.regime_id != _regime_hash(_result_payload(result)):
        raise MarketRegimeIntegrityError("previous result hash is invalid")
    return PriorRegimeState(
        regime_id=result.regime_id,
        policy_version=result.policy_version,
        policy_sha256=result.policy_sha256,
        label=result.label,
        as_of_date=result.as_of_date,
        decision_time=result.decision_time,
        universe_hash=result.lineage.universe_hash,
        symbol_scope_hash=result.lineage.symbol_scope_hash,
        requested_exchanges=result.lineage.requested_exchanges,
        covered_exchanges=result.lineage.covered_exchanges,
        _factory_token=_PRIOR_FACTORY_TOKEN,
    )


def _policy_payload(policy: MarketRegimePolicy) -> dict[str, object]:
    windows = policy.windows
    minimums = policy.minimums
    normalization = policy.normalization
    thresholds = policy.thresholds
    hysteresis = policy.hysteresis
    stress = policy.stress
    confidence = policy.confidence
    formula = policy.formula
    return {
        "confidence": {
            "agreement_weight": _decimal_text(confidence.agreement_weight),
            "boundary_distance_weight": _decimal_text(
                confidence.boundary_distance_weight
            ),
            "boundary_full_distance": _decimal_text(confidence.boundary_full_distance),
            "coverage_weight": _decimal_text(confidence.coverage_weight),
            "quality_amber_multiplier": _decimal_text(
                confidence.quality_amber_multiplier
            ),
            "transition_penalty": _decimal_text(confidence.transition_penalty),
        },
        "exposure_bands": {
            label.value: {
                "lower": _decimal_text(band.lower),
                "semantics": band.semantics,
                "upper": _decimal_text(band.upper),
            }
            for label, band in policy.exposure_bands.as_mapping().items()
        },
        "formula": {
            "breadth_latest_weight": _decimal_text(formula.breadth_latest_weight),
            "breadth_trailing_weight": _decimal_text(formula.breadth_trailing_weight),
            "liquidity_amount_weight": _decimal_text(formula.liquidity_amount_weight),
            "liquidity_turnover_weight": _decimal_text(
                formula.liquidity_turnover_weight
            ),
            "stress_down_fraction_weight": _decimal_text(
                formula.stress_down_fraction_weight
            ),
            "stress_drawdown_weight": _decimal_text(formula.stress_drawdown_weight),
            "stress_volatility_weight": _decimal_text(
                formula.stress_volatility_weight
            ),
            "trend_long_weight": _decimal_text(formula.trend_long_weight),
            "trend_medium_weight": _decimal_text(formula.trend_medium_weight),
            "trend_short_weight": _decimal_text(formula.trend_short_weight),
            "version": formula.version,
        },
        "hysteresis": {
            "margin": _decimal_text(hysteresis.margin),
            "maximum_prior_gap_days": hysteresis.maximum_prior_gap_days,
            "stress_exit_score": _decimal_text(hysteresis.stress_exit_score),
        },
        "minimums": {
            "cross_section_size": minimums.cross_section_size,
            "minimum_historical_daily_coverage": _decimal_text(
                minimums.minimum_historical_daily_coverage
            ),
            "minimum_horizon_symbol_coverage": _decimal_text(
                minimums.minimum_horizon_symbol_coverage
            ),
            "minimum_indicator_coverage": _decimal_text(
                minimums.minimum_indicator_coverage
            ),
            "minimum_latest_return_coverage": _decimal_text(
                minimums.minimum_latest_return_coverage
            ),
            "style_cohort_size": minimums.style_cohort_size,
        },
        "normalization": {
            "liquidity_change_scale": _decimal_text(
                normalization.liquidity_change_scale
            ),
            "normal_annualized_volatility": _decimal_text(
                normalization.normal_annualized_volatility
            ),
            "normal_down_fraction": _decimal_text(normalization.normal_down_fraction),
            "normal_drawdown": _decimal_text(normalization.normal_drawdown),
            "style_spread_scale": _decimal_text(normalization.style_spread_scale),
            "trend_return_scale": _decimal_text(normalization.trend_return_scale),
        },
        "numeric_quantum": _decimal_text(policy.numeric_quantum),
        "stress": {
            "hard_annualized_volatility": _decimal_text(
                stress.hard_annualized_volatility
            ),
            "hard_down_fraction": _decimal_text(stress.hard_down_fraction),
            "hard_drawdown": _decimal_text(stress.hard_drawdown),
        },
        "thresholds": {
            "neutral_min": _decimal_text(thresholds.neutral_min),
            "risk_off_min": _decimal_text(thresholds.risk_off_min),
            "risk_on_min": _decimal_text(thresholds.risk_on_min),
            "selective_risk_on_min": _decimal_text(
                thresholds.selective_risk_on_min
            ),
            "style_agreement_for_broad_risk_on": _decimal_text(
                thresholds.style_agreement_for_broad_risk_on
            ),
        },
        "version": policy.version,
        "weights": {
            component.value: _decimal_text(value)
            for component, value in policy.weights.as_mapping().items()
        },
        "windows": {
            "liquidity_baseline_sessions": windows.liquidity_baseline_sessions,
            "liquidity_short_sessions": windows.liquidity_short_sessions,
            "minimum_history_sessions": windows.minimum_history_sessions,
            "trend_long_sessions": windows.trend_long_sessions,
            "trend_medium_sessions": windows.trend_medium_sessions,
            "trend_short_sessions": windows.trend_short_sessions,
        },
    }


def _result_payload(result: MarketRegimeResult) -> dict[str, object]:
    return _result_payload_from_fields(
        {
            "schema_version": result.schema_version,
            "policy_version": result.policy_version,
            "policy_sha256": result.policy_sha256,
            "formula_version": result.formula_version,
            "decision_time": result.decision_time,
            "as_of_date": result.as_of_date,
            "readiness": result.readiness,
            "components": result.components,
            "composite": result.composite,
            "label": result.label,
            "exposure_band": result.exposure_band,
            "confidence": result.confidence,
            "previous_label": result.previous_label,
            "previous_as_of_date": result.previous_as_of_date,
            "previous_regime_id": result.previous_regime_id,
            "previous_decision_time": result.previous_decision_time,
            "previous_universe_hash": result.previous_universe_hash,
            "previous_symbol_scope_hash": result.previous_symbol_scope_hash,
            "previous_requested_exchanges": result.previous_requested_exchanges,
            "previous_covered_exchanges": result.previous_covered_exchanges,
            "hysteresis_retained": result.hysteresis_retained,
            "stress_triggers": result.stress_triggers,
            "warnings": result.warnings,
            "lineage": result.lineage,
        }
    )


def _result_payload_from_fields(fields: Mapping[str, object]) -> dict[str, object]:
    components = fields["components"]
    confidence = fields["confidence"]
    exposure = fields["exposure_band"]
    lineage = fields["lineage"]
    if not isinstance(components, tuple) or not isinstance(confidence, ConfidenceBreakdown):
        raise MarketRegimeIntegrityError("cannot serialize incomplete result fields")
    if not isinstance(exposure, ExposureBand) or not isinstance(lineage, RegimeLineage):
        raise MarketRegimeIntegrityError("cannot serialize incomplete result lineage")
    return {
        "as_of_date": _date_text(fields["as_of_date"]),
        "components": [
            {
                "availability": item.availability.value,
                "component": item.component.value,
                "configured_weight": _decimal_text(item.configured_weight),
                "contribution": _decimal_text(item.contribution),
                "effective_weight": _decimal_text(item.effective_weight),
                "metrics": [
                    {"name": metric.name, "value": _decimal_text(metric.value)}
                    for metric in item.metrics
                ],
                "normalized": None if item.normalized is None else _decimal_text(item.normalized),
                "observation_count": item.observation_count,
                "raw": None if item.raw is None else _decimal_text(item.raw),
            }
            for item in components
        ],
        "composite": _decimal_text(fields["composite"]),
        "confidence": {
            "agreement": _decimal_text(confidence.agreement),
            "boundary_distance": _decimal_text(confidence.boundary_distance),
            "composite": _decimal_text(confidence.composite),
            "coverage": _decimal_text(confidence.coverage),
            "quality_factor": _decimal_text(confidence.quality_factor),
            "transition_stability": _decimal_text(confidence.transition_stability),
        },
        "decision_time": _datetime_text(fields["decision_time"]),
        "exposure_band": {
            "lower": _decimal_text(exposure.lower),
            "semantics": exposure.semantics,
            "upper": _decimal_text(exposure.upper),
        },
        "formula_version": fields["formula_version"],
        "hysteresis_retained": fields["hysteresis_retained"],
        "label": _enum_text(fields["label"]),
        "lineage": {
            "adjusted_return_policy_version": lineage.adjusted_return_policy_version,
            "history_start_date": lineage.history_start_date.isoformat(),
            "inputs": [
                {
                    "commit_created_at": _datetime_text(item.commit_created_at),
                    "dataset": item.dataset.value,
                    "dataset_content_hash": item.dataset_content_hash,
                    "dataset_version": item.dataset_version,
                    "effective_quality_status": item.effective_quality_status.value,
                    "manifest_ref": {
                        "path": item.reference.path,
                        "sha256": item.reference.sha256,
                    },
                    "projected_row_count": item.projected_row_count,
                    "schema_fingerprint": item.schema_fingerprint,
                }
                for item in lineage.inputs
            ],
            "output_start_date": lineage.output_start_date.isoformat(),
            "symbol_scope": list(lineage.symbol_scope),
            "symbol_scope_hash": lineage.symbol_scope_hash,
            "universe": {
                "calendar_version": lineage.calendar_version,
                "coverage_status": lineage.universe_coverage_status.value,
                "covered_exchanges": [
                    item.value for item in lineage.covered_exchanges
                ],
                "format_version": lineage.universe_format_version,
                "security_master_version": lineage.security_master_version,
                "requested_exchanges": [
                    item.value for item in lineage.requested_exchanges
                ],
                "reference_quality_status": lineage.reference_quality_status.value,
                "trade_date": lineage.universe_trade_date.isoformat(),
                "universe_count": lineage.universe_count,
                "universe_hash": lineage.universe_hash,
            },
        },
        "policy_version": fields["policy_version"],
        "policy_sha256": fields["policy_sha256"],
        "previous_label": (
            None if fields["previous_label"] is None else _enum_text(fields["previous_label"])
        ),
        "previous_as_of_date": (
            None
            if fields["previous_as_of_date"] is None
            else _date_text(fields["previous_as_of_date"])
        ),
        "previous_regime_id": fields["previous_regime_id"],
        "previous_decision_time": (
            None
            if fields["previous_decision_time"] is None
            else _datetime_text(fields["previous_decision_time"])
        ),
        "previous_universe_hash": fields["previous_universe_hash"],
        "previous_symbol_scope_hash": fields["previous_symbol_scope_hash"],
        "previous_requested_exchanges": (
            _optional_exchange_values(fields["previous_requested_exchanges"])
        ),
        "previous_covered_exchanges": (
            _optional_exchange_values(fields["previous_covered_exchanges"])
        ),
        "readiness": _enum_text(fields["readiness"]),
        "schema_version": fields["schema_version"],
        "stress_triggers": list(_string_tuple(fields["stress_triggers"])),
        "warnings": [_enum_text(item) for item in _enum_tuple(fields["warnings"])],
    }


def _regime_hash(payload: object) -> str:
    return hashlib.sha256(_HASH_DOMAIN + _canonical_json_bytes(payload)).hexdigest()


def _canonical_json_bytes(payload: object) -> bytes:
    try:
        return json.dumps(
            payload,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise MarketRegimeIntegrityError("regime payload is not canonical JSON") from error


def _metrics(values: Mapping[str, Decimal], quantum: Decimal) -> tuple[MetricValue, ...]:
    return tuple(
        MetricValue(name=name, value=_quantize(value, quantum))
        for name, value in sorted(values.items())
    )


def _mean(values: Sequence[Decimal]) -> Decimal:
    if not values:
        raise MarketRegimeError("cannot calculate a mean without observations")
    return sum(values, Decimal(0)) / Decimal(len(values))


def _median(values: Sequence[Decimal]) -> Decimal:
    if not values:
        raise MarketRegimeError("cannot calculate a median without observations")
    ordered = tuple(sorted(values))
    midpoint = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[midpoint]
    return (ordered[midpoint - 1] + ordered[midpoint]) / Decimal(2)


def _positive_share(values: Sequence[Decimal]) -> Decimal:
    if not values:
        raise MarketRegimeError("cannot calculate breadth without observations")
    return Decimal(sum(value > 0 for value in values)) / Decimal(len(values))


def _sample_standard_deviation(values: Sequence[Decimal]) -> Decimal:
    if len(values) < 2:
        raise MarketRegimeError("volatility requires at least two observations")
    center = _mean(values)
    variance = sum(((value - center) ** 2 for value in values), Decimal(0)) / Decimal(
        len(values) - 1
    )
    return _sqrt(variance)


def _sqrt(value: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 50
        return value.sqrt(context=context)


def _maximum_drawdown(values: Sequence[Decimal]) -> Decimal:
    wealth = Decimal(1)
    peak = Decimal(1)
    worst = Decimal(0)
    for value in values:
        wealth *= Decimal(1) + value
        if wealth > peak:
            peak = wealth
        drawdown = wealth / peak - Decimal(1)
        if drawdown < worst:
            worst = drawdown
    return worst


def _quantize(value: Decimal, quantum: Decimal) -> Decimal:
    _require_finite_decimal(value, field_name="numeric value")
    with localcontext() as context:
        context.prec = 50
        try:
            return value.quantize(quantum, rounding=ROUND_HALF_EVEN, context=context)
        except DecimalException as error:
            raise MarketRegimeError("numeric value cannot be represented at policy quantum") from error


def _clamp_unit(value: Decimal) -> Decimal:
    return max(Decimal(-1), min(Decimal(1), value))


def _clamp_zero_one(value: Decimal) -> Decimal:
    return max(Decimal(0), min(Decimal(1), value))


def _require_positive_int(value: object, *, field_name: str) -> None:
    if type(value) is not int or value <= 0:
        raise MarketRegimeError(f"{field_name} must be a positive integer")


def _require_finite_decimal(value: object, *, field_name: str) -> None:
    if type(value) is not Decimal or not value.is_finite():
        raise MarketRegimeError(f"{field_name} must be a finite Decimal")


def _require_positive_decimal(value: object, *, field_name: str) -> None:
    _require_finite_decimal(value, field_name=field_name)
    assert isinstance(value, Decimal)
    if value <= 0:
        raise MarketRegimeError(f"{field_name} must be positive")


def _require_nonnegative_decimal(value: object, *, field_name: str) -> None:
    _require_finite_decimal(value, field_name=field_name)
    assert isinstance(value, Decimal)
    if value < 0:
        raise MarketRegimeError(f"{field_name} must be non-negative")


def _require_unit_decimal(value: object, *, field_name: str) -> None:
    _require_bounded_decimal(value, field_name=field_name, lower=0, upper=1)


def _require_bounded_decimal(
    value: object,
    *,
    field_name: str,
    lower: int,
    upper: int,
) -> None:
    _require_finite_decimal(value, field_name=field_name)
    assert isinstance(value, Decimal)
    if value < Decimal(lower) or value > Decimal(upper):
        raise MarketRegimeError(f"{field_name} must be in [{lower}, {upper}]")


def _aware_utc(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise MarketRegimeIntegrityError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _require_exchange_scope(value: object, *, field_name: str) -> None:
    if type(value) is not tuple or any(not isinstance(item, Exchange) for item in value):
        raise MarketRegimeIntegrityError(
            f"{field_name} must contain canonical Exchange values"
        )
    if value != tuple(sorted(set(value), key=lambda item: item.value)):
        raise MarketRegimeIntegrityError(f"{field_name} must be sorted and unique")


def _optional_exchange_values(value: object) -> list[str] | None:
    if value is None:
        return None
    _require_exchange_scope(value, field_name="serialized exchange scope")
    assert isinstance(value, tuple)
    return [item.value for item in value]


def _is_lower_sha256(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _decimal_text(value: object) -> str:
    _require_finite_decimal(value, field_name="serialized decimal")
    return format(value, "f")


def _datetime_text(value: object) -> str:
    return _aware_utc(value, field_name="serialized datetime").isoformat().replace(
        "+00:00", "Z"
    )


def _date_text(value: object) -> str:
    if type(value) is not date:
        raise MarketRegimeIntegrityError("serialized date must be a date")
    return value.isoformat()


def _enum_text(value: object) -> str:
    if not isinstance(value, StrEnum):
        raise MarketRegimeIntegrityError("serialized enum is invalid")
    return value.value


def _string_tuple(value: object) -> tuple[str, ...]:
    if type(value) is not tuple or any(type(item) is not str for item in value):
        raise MarketRegimeIntegrityError("serialized string tuple is invalid")
    return value


def _enum_tuple(value: object) -> tuple[StrEnum, ...]:
    if type(value) is not tuple or any(not isinstance(item, StrEnum) for item in value):
        raise MarketRegimeIntegrityError("serialized enum tuple is invalid")
    return value


__all__ = [
    "EXPOSURE_BAND_SEMANTICS",
    "MARKET_REGIME_SCHEMA_VERSION",
    "ComponentAvailability",
    "ComponentScore",
    "ConfidenceBreakdown",
    "ConfidencePolicy",
    "ExposureBand",
    "InputLineage",
    "MarketRegimeError",
    "MarketRegimeIntegrityError",
    "MarketRegimePolicy",
    "MarketRegimeResult",
    "MetricValue",
    "MinimumCoveragePolicy",
    "NormalizationPolicy",
    "PriorRegimeState",
    "RegimeComponent",
    "RegimeExposureBandsPolicy",
    "RegimeFormulaPolicy",
    "RegimeHysteresisPolicy",
    "RegimeLabel",
    "RegimeLineage",
    "RegimeReadiness",
    "RegimeStressPolicy",
    "RegimeThresholdPolicy",
    "RegimeWarning",
    "RegimeWeightPolicy",
    "RegimeWindowPolicy",
    "prior_regime_state",
]
