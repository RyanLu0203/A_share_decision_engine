"""Immutable public contracts for the sector-rotation baseline."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.decision._sector_rotation_utils import (
    _aware_utc,
    _content_hash,
    _require_finite_decimal,
)

SECTOR_ROTATION_POLICY_FORMAT_VERSION: Final = "sector-rotation-policy.v1"
SECTOR_ROTATION_LEADERBOARD_FORMAT_VERSION: Final = "sector-rotation-leaderboard.v1"

_ONE: Final = Decimal(1)
_ZERO: Final = Decimal(0)
_TWO: Final = Decimal(2)


class SectorStage(StrEnum):
    """Closed stage labels used by the v1 sector baseline."""

    EMERGING = "EMERGING"
    ADVANCING = "ADVANCING"
    EXTENDED = "EXTENDED"
    WEAKENING = "WEAKENING"
    DECLINING = "DECLINING"


class SectorComponentName(StrEnum):
    """Closed score components in policy order."""

    RELATIVE_STRENGTH = "relative_strength"
    BREADTH = "breadth"
    VOLUME_AND_TURNOVER = "volume_and_turnover"
    TREND_QUALITY = "trend_quality"
    EARNINGS_MOMENTUM = "earnings_momentum"
    VALUATION = "valuation"
    CATALYST_EVIDENCE = "catalyst_evidence"


class OptionalEvidenceStatus(StrEnum):
    """Whether one optional component has source-backed values."""

    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class EvidenceProvenanceKind(StrEnum):
    """Accepted provenance semantics for optional component values."""

    PIT_CANONICAL_METRIC = "pit_canonical_metric"
    STRUCTURED_TIMESTAMPED_EVENTS = "structured_timestamped_events"


class SectorRotationReadiness(StrEnum):
    """Decision readiness, deliberately separate from input integrity."""

    READY = "READY"
    DEGRADED = "DEGRADED"


UnitDecimal = Annotated[Decimal, Field(ge=Decimal("0"), le=Decimal("1"))]
SignedUnitDecimal = Annotated[Decimal, Field(ge=Decimal("-1"), le=Decimal("1"))]
PositiveDecimal = Annotated[Decimal, Field(gt=Decimal("0"))]
FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
VersionIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]*$"),
]
WarningCode = Annotated[
    str,
    Field(min_length=2, max_length=96, pattern=r"^[A-Z][A-Z0-9_]*$"),
]


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        revalidate_instances="always",
    )


class SectorComponentWeights(_StrictFrozenModel):
    """Configured component weights; unavailable optionals are renormalized."""

    relative_strength: UnitDecimal
    breadth: UnitDecimal
    volume_and_turnover: UnitDecimal
    trend_quality: UnitDecimal
    earnings_momentum: UnitDecimal
    valuation: UnitDecimal
    catalyst_evidence: UnitDecimal

    @model_validator(mode="after")
    def validate_total(self) -> Self:
        if sum(self.as_mapping().values(), _ZERO) != _ONE:
            raise ValueError("sector component weights must sum exactly to 1")
        if (
            sum(
                (
                    self.relative_strength,
                    self.breadth,
                    self.volume_and_turnover,
                    self.trend_quality,
                ),
                _ZERO,
            )
            <= _ZERO
        ):
            raise ValueError("required sector components must have positive total weight")
        return self

    def as_mapping(self) -> Mapping[SectorComponentName, Decimal]:
        return {
            SectorComponentName.RELATIVE_STRENGTH: self.relative_strength,
            SectorComponentName.BREADTH: self.breadth,
            SectorComponentName.VOLUME_AND_TURNOVER: self.volume_and_turnover,
            SectorComponentName.TREND_QUALITY: self.trend_quality,
            SectorComponentName.EARNINGS_MOMENTUM: self.earnings_momentum,
            SectorComponentName.VALUATION: self.valuation,
            SectorComponentName.CATALYST_EVIDENCE: self.catalyst_evidence,
        }


class SectorRotationPolicy(_StrictFrozenModel):
    """All policy choices and stage thresholds required by the v1 baseline."""

    format_version: Literal["sector-rotation-policy.v1"] = SECTOR_ROTATION_POLICY_FORMAT_VERSION
    policy_version: VersionIdentifier
    taxonomy: Annotated[str, Field(min_length=1, pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")]
    taxonomy_version: VersionIdentifier
    industry_level: Annotated[StrictInt, Field(gt=0)]
    horizons: Annotated[tuple[StrictInt, ...], Field(min_length=2)]
    horizon_weights: Annotated[tuple[UnitDecimal, ...], Field(min_length=2)]
    component_weights: SectorComponentWeights
    minimum_sector_constituents: Annotated[StrictInt, Field(gt=0)]
    minimum_sector_coverage: UnitDecimal
    minimum_daily_benchmark_coverage: UnitDecimal
    maximum_stale_calendar_days: Annotated[StrictInt, Field(ge=0)]
    overextension_return_floor: FiniteDecimal
    overextension_volatility_ratio_floor: PositiveDecimal
    emerging_short_rs_floor: FiniteDecimal
    emerging_acceleration_floor: FiniteDecimal
    advancing_score_floor: SignedUnitDecimal
    advancing_breadth_floor: UnitDecimal
    weakening_acceleration_ceiling: FiniteDecimal
    weakening_breadth_ceiling: UnitDecimal
    declining_score_ceiling: SignedUnitDecimal
    declining_long_rs_ceiling: FiniteDecimal
    quality_amber_confidence_multiplier: UnitDecimal
    numeric_quantum: PositiveDecimal

    @field_validator("horizons")
    @classmethod
    def validate_horizons(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if value != tuple(sorted(set(value))) or any(item <= 0 for item in value):
            raise ValueError("horizons must be strictly increasing positive integers")
        if value[-1] < 2 * value[0]:
            raise ValueError("longest horizon must cover two shortest-horizon liquidity windows")
        return value

    @field_validator("numeric_quantum")
    @classmethod
    def validate_quantum(cls, value: Decimal) -> Decimal:
        _require_finite_decimal(value, field_name="numeric_quantum")
        if value >= _ONE or value.normalize().as_tuple().digits != (1,):
            raise ValueError("numeric_quantum must be a decimal power of ten below 1")
        return value

    @model_validator(mode="after")
    def validate_policy(self) -> Self:
        if len(self.horizons) != len(self.horizon_weights):
            raise ValueError("horizons and horizon_weights must have equal length")
        if sum(self.horizon_weights, _ZERO) != _ONE:
            raise ValueError("horizon_weights must sum exactly to 1")
        if self.minimum_sector_coverage <= _ZERO:
            raise ValueError("minimum_sector_coverage must be positive")
        if self.minimum_daily_benchmark_coverage <= _ZERO:
            raise ValueError("minimum_daily_benchmark_coverage must be positive")
        return self


class SectorEvidenceValue(_StrictFrozenModel):
    """One already-normalized, source-backed optional sector score."""

    industry_code: Annotated[str, Field(min_length=1)]
    industry_name: Annotated[str, Field(min_length=1)]
    score: SignedUnitDecimal


class OptionalSectorEvidence(_StrictFrozenModel):
    """Explicit available/unavailable state for one optional score family."""

    component: Literal[
        SectorComponentName.EARNINGS_MOMENTUM,
        SectorComponentName.VALUATION,
        SectorComponentName.CATALYST_EVIDENCE,
    ]
    status: OptionalEvidenceStatus
    evidence_version: VersionIdentifier
    provenance_kind: EvidenceProvenanceKind | None
    source_content_sha256: Sha256 | None
    available_at: datetime | None
    quality_status: QualityStatus | None
    values: tuple[SectorEvidenceValue, ...]
    unavailable_reason: WarningCode | None

    @field_validator("available_at")
    @classmethod
    def normalize_available_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _aware_utc(value, field_name="available_at")

    @field_validator("values")
    @classmethod
    def validate_values(
        cls,
        value: tuple[SectorEvidenceValue, ...],
    ) -> tuple[SectorEvidenceValue, ...]:
        codes = tuple(item.industry_code for item in value)
        if codes != tuple(sorted(set(codes))):
            raise ValueError("optional evidence values must be sorted and unique by code")
        return value

    @model_validator(mode="after")
    def validate_state(self) -> Self:
        if self.status is OptionalEvidenceStatus.UNAVAILABLE:
            if (
                any(
                    value is not None
                    for value in (
                        self.provenance_kind,
                        self.source_content_sha256,
                        self.available_at,
                        self.quality_status,
                    )
                )
                or self.values
            ):
                raise ValueError("unavailable optional evidence cannot carry values/provenance")
            if self.unavailable_reason is None:
                raise ValueError("unavailable optional evidence requires a reason code")
            return self

        if (
            self.provenance_kind is None
            or self.source_content_sha256 is None
            or self.available_at is None
            or self.quality_status not in {QualityStatus.GREEN, QualityStatus.AMBER}
            or not self.values
            or self.unavailable_reason is not None
        ):
            raise ValueError(
                "available optional evidence requires PIT provenance, values and GREEN/AMBER quality"
            )
        expected_provenance = (
            EvidenceProvenanceKind.STRUCTURED_TIMESTAMPED_EVENTS
            if self.component is SectorComponentName.CATALYST_EVIDENCE
            else EvidenceProvenanceKind.PIT_CANONICAL_METRIC
        )
        if self.provenance_kind is not expected_provenance:
            raise ValueError("optional evidence provenance does not match its component")
        return self


class SectorHorizonDiagnostic(_StrictFrozenModel):
    """Relative-strength evidence over the last N observed market dates."""

    sessions: Annotated[StrictInt, Field(gt=0)]
    observed_start_date: date
    observed_end_date: date
    horizon_semantics: Literal[
        "last_n_observed_market_dates_unverified_against_calendar.v1"
    ] = "last_n_observed_market_dates_unverified_against_calendar.v1"
    configured_weight: UnitDecimal
    sector_return: FiniteDecimal
    benchmark_return: FiniteDecimal
    excess_return: FiniteDecimal
    cross_sector_percentile_score: SignedUnitDecimal

    @model_validator(mode="after")
    def validate_observed_window(self) -> Self:
        if self.observed_start_date > self.observed_end_date:
            raise ValueError("observed horizon start cannot follow its end")
        return self


class SectorComponentDiagnostic(_StrictFrozenModel):
    """One score component with its complete weight/contribution trace."""

    component: SectorComponentName
    available: bool
    raw_value: FiniteDecimal | None
    normalized_value: SignedUnitDecimal | None
    configured_weight: UnitDecimal
    effective_weight: UnitDecimal
    contribution: FiniteDecimal
    warning: WarningCode | None

    @model_validator(mode="after")
    def validate_availability(self) -> Self:
        if self.available:
            if self.raw_value is None or self.normalized_value is None or self.warning is not None:
                raise ValueError("available component requires values and no warning")
        elif (
            self.raw_value is not None
            or self.normalized_value is not None
            or self.effective_weight != _ZERO
            or self.contribution != _ZERO
            or self.warning is None
        ):
            raise ValueError(
                "unavailable component must retain an explicit warning and zero weight"
            )
        return self


class SectorStageEvidence(_StrictFrozenModel):
    """Exact values used by the closed stage classifier."""

    short_horizon_excess_return: FiniteDecimal
    long_horizon_excess_return: FiniteDecimal
    relative_strength_acceleration: FiniteDecimal
    weighted_breadth: UnitDecimal
    short_horizon_sector_return: FiniteDecimal
    short_return_volatility_ratio: FiniteDecimal
    fresh_opportunity_eligible: bool


class SectorRawComponentEvidence(_StrictFrozenModel):
    """Raw, reconstructible inputs behind breadth, liquidity and trend scores."""

    formula_version: Literal["sector-component-formulas.v1"] = "sector-component-formulas.v1"
    weighted_breadth: UnitDecimal
    amount_symmetric_expansion: SignedUnitDecimal
    turnover_symmetric_expansion: SignedUnitDecimal
    leadership_concentration: UnitDecimal
    positive_session_share: UnitDecimal
    terminal_drawdown: Annotated[Decimal, Field(ge=Decimal("-1"), le=Decimal("0"))]
    volume_and_turnover_formula: Literal[
        "mean(amount_symmetric_expansion,turnover_symmetric_expansion,clamp(1-2*leadership_concentration))"
    ] = "mean(amount_symmetric_expansion,turnover_symmetric_expansion,clamp(1-2*leadership_concentration))"
    trend_quality_formula: Literal[
        "mean(2*positive_session_share-1,clamp(1+2*terminal_drawdown))"
    ] = "mean(2*positive_session_share-1,clamp(1+2*terminal_drawdown))"


class DatasetProjectionLineage(_StrictFrozenModel):
    """Exact manifest and projection identity for a non-market source."""

    dataset: Literal[
        DatasetName.INDUSTRY_TAXONOMY,
        DatasetName.INDUSTRY_MEMBERSHIP,
    ]
    manifest_path: Annotated[str, Field(min_length=1)]
    manifest_sha256: Sha256
    dataset_version: Sha256
    schema_version: VersionIdentifier
    effective_quality: QualityStatus
    projected_row_count: Annotated[StrictInt, Field(ge=0)]
    projected_content_sha256: Sha256


class MarketHeadLineage(_StrictFrozenModel):
    """Exact verified commit-head identity retained by the leaderboard."""

    dataset: Literal[
        DatasetName.DAILY_BAR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.SUSPENSION,
    ]
    manifest_path: Annotated[str, Field(min_length=1)]
    manifest_sha256: Sha256
    dataset_version: Sha256
    dataset_content_hash: Sha256
    schema_version: VersionIdentifier
    canonical_schema_fingerprint: Sha256
    commit_created_at: datetime
    decision_time: datetime
    effective_quality: QualityStatus
    projected_row_count: Annotated[StrictInt, Field(ge=0)]
    projected_content_sha256: Sha256

    @field_validator("commit_created_at", "decision_time")
    @classmethod
    def normalize_times(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="market lineage timestamp")


class SectorRotationLineage(_StrictFrozenModel):
    """Storage-attested source closure bound into one leaderboard."""

    decision_snapshot_reference_path: Annotated[str, Field(min_length=1)]
    decision_snapshot_reference_sha256: Sha256
    decision_snapshot_id: Sha256
    expected_universe_artifact_path: Annotated[str, Field(min_length=1)]
    expected_universe_artifact_sha256: Sha256
    expected_universe_hash: Sha256
    expected_universe_count: Annotated[StrictInt, Field(ge=0)]
    expected_universe_symbols: tuple[str, ...]
    industry_sources: tuple[DatasetProjectionLineage, DatasetProjectionLineage]
    market_heads: tuple[
        MarketHeadLineage,
        MarketHeadLineage,
        MarketHeadLineage,
        MarketHeadLineage,
    ]

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        if tuple(item.dataset for item in self.industry_sources) != (
            DatasetName.INDUSTRY_MEMBERSHIP,
            DatasetName.INDUSTRY_TAXONOMY,
        ):
            raise ValueError("industry lineage must use canonical dataset order")
        if tuple(item.dataset for item in self.market_heads) != (
            DatasetName.ADJUSTMENT_FACTOR,
            DatasetName.DAILY_BAR,
            DatasetName.DAILY_INDICATOR,
            DatasetName.SUSPENSION,
        ):
            raise ValueError("market-head lineage must use canonical dataset order")
        if self.expected_universe_symbols != tuple(sorted(set(self.expected_universe_symbols))):
            raise ValueError("lineage universe symbols must be sorted and unique")
        if self.expected_universe_count != len(self.expected_universe_symbols):
            raise ValueError("lineage universe count must equal its symbol count")
        return self


class SectorDiagnostic(_StrictFrozenModel):
    """Immutable diagnostic row in leaderboard order."""

    rank: Annotated[StrictInt, Field(gt=0)]
    industry_code: Annotated[str, Field(min_length=1)]
    industry_name: Annotated[str, Field(min_length=1)]
    constituent_count: Annotated[StrictInt, Field(gt=0)]
    covered_constituent_count: Annotated[StrictInt, Field(ge=0)]
    average_history_coverage: UnitDecimal
    minimum_daily_history_coverage: UnitDecimal
    horizons: tuple[SectorHorizonDiagnostic, ...]
    components: tuple[SectorComponentDiagnostic, ...]
    score: SignedUnitDecimal
    confidence: UnitDecimal
    quality_status: QualityStatus
    readiness_status: SectorRotationReadiness
    stage: SectorStage
    stage_evidence: SectorStageEvidence
    raw_component_evidence: SectorRawComponentEvidence
    warnings: tuple[WarningCode, ...]

    @model_validator(mode="after")
    def validate_row(self) -> Self:
        if self.covered_constituent_count > self.constituent_count:
            raise ValueError("covered constituent count cannot exceed constituent count")
        if tuple(item.sessions for item in self.horizons) != tuple(
            sorted(item.sessions for item in self.horizons)
        ):
            raise ValueError("horizon diagnostics must be ordered")
        component_names = tuple(item.component for item in self.components)
        if component_names != tuple(SectorComponentName):
            raise ValueError("component diagnostics must use the closed canonical order")
        if sum((item.effective_weight for item in self.components), _ZERO) != _ONE:
            raise ValueError("effective component weights must sum exactly to 1")
        if self.score != sum((item.contribution for item in self.components), _ZERO):
            raise ValueError("sector score must equal its component contributions")
        if self.warnings != tuple(sorted(set(self.warnings))):
            raise ValueError("sector warnings must be sorted and unique")
        expected_eligible = self.stage in {
            SectorStage.EMERGING,
            SectorStage.ADVANCING,
        }
        if self.stage_evidence.fresh_opportunity_eligible is not expected_eligible:
            raise ValueError("fresh-opportunity eligibility must follow the stage label")
        return self


class SectorRotationLeaderboard(_StrictFrozenModel):
    """One immutable, reproducible sector leaderboard for a decision time."""

    format_version: Literal["sector-rotation-leaderboard.v1"] = (
        SECTOR_ROTATION_LEADERBOARD_FORMAT_VERSION
    )
    leaderboard_id: Sha256
    policy_version: VersionIdentifier
    policy_sha256: Sha256
    input_snapshot_id: Sha256
    input_fingerprint: Sha256
    lineage: SectorRotationLineage
    decision_time: datetime
    latest_market_date: date
    taxonomy: str
    taxonomy_version: str
    industry_level: Annotated[StrictInt, Field(gt=0)]
    benchmark_definition: Literal["equal_weight_effective_universe_daily.v1"]
    usage_semantics: Literal["diagnostic_only_not_order_or_execution_authority"] = (
        "diagnostic_only_not_order_or_execution_authority"
    )
    quality_status: QualityStatus
    readiness_status: SectorRotationReadiness
    warnings: tuple[WarningCode, ...]
    rank_tie_break: Literal["score_desc,confidence_desc,industry_code_asc"] = (
        "score_desc,confidence_desc,industry_code_asc"
    )
    sectors: Annotated[tuple[SectorDiagnostic, ...], Field(min_length=1)]

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="decision_time")

    @model_validator(mode="after")
    def validate_leaderboard(self) -> Self:
        if self.warnings != tuple(sorted(set(self.warnings))):
            raise ValueError("leaderboard warnings must be sorted and unique")
        if tuple(item.rank for item in self.sectors) != tuple(range(1, len(self.sectors) + 1)):
            raise ValueError("sector ranks must be contiguous in leaderboard order")
        expected_order = tuple(
            sorted(
                self.sectors,
                key=lambda item: (-item.score, -item.confidence, item.industry_code),
            )
        )
        if self.sectors != expected_order:
            raise ValueError("sector rows do not follow the declared tie break")
        if len({item.industry_code for item in self.sectors}) != len(self.sectors):
            raise ValueError("leaderboard industry codes must be unique")
        expected_id = _content_hash(
            "sector-rotation-leaderboard.v1",
            self.model_dump(mode="json", exclude={"leaderboard_id"}),
        )
        if self.leaderboard_id != expected_id:
            raise ValueError("leaderboard_id does not match canonical content")
        return self
