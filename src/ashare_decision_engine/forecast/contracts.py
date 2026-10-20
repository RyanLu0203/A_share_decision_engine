"""Strict, content-addressed contracts for the research-only forecast layer.

The contracts in this module contain no estimator implementation and import no
machine-learning library.  They separate feature-time evidence from later
outcome evidence so a future label source cannot silently become a feature.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_EVEN, Context, Decimal, DecimalException, localcontext
from enum import StrEnum
from typing import Annotated, Any, Final, Literal, Self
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

from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange

FORECAST_SOURCE_GATE_FORMAT_VERSION: Final = "forecast-source-gate.v1"
FORECAST_FEATURE_SCHEMA_FORMAT_VERSION: Final = "forecast-feature-schema.v1"
FORECAST_FEATURE_ROW_FORMAT_VERSION: Final = "forecast-feature-row.v1"
FORECAST_FEATURE_PANEL_FORMAT_VERSION: Final = "forecast-feature-panel.v1"
FORECAST_OPEN_SESSION_SEQUENCE_FORMAT_VERSION: Final = (
    "forecast-open-session-sequence.v1"
)
FORECAST_RETURN_OBSERVATION_FORMAT_VERSION: Final = (
    "forecast-return-observation.v1"
)
FORECAST_LABEL_ROW_FORMAT_VERSION: Final = "forecast-label-row.v1"
FORECAST_LABEL_PANEL_FORMAT_VERSION: Final = "forecast-label-panel.v1"
FORECAST_DECIMAL_CONTEXT: Final = Context(prec=128, rounding=ROUND_HALF_EVEN)
FORECAST_DECISION_TIME_LOCAL: Final = "08:30"
FORECAST_REGULAR_SESSION_CLOSE_TIME_LOCAL: Final = "15:00"

_SHANGHAI: Final = ZoneInfo("Asia/Shanghai")
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
_IDENTIFIER_RE: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SYMBOL_RE: Final = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_REASON_RE: Final = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")
_ZERO: Final = Decimal(0)
_ONE: Final = Decimal(1)
_FORECAST_DECISION_TIME: Final = time(8, 30)
_REGULAR_SESSION_CLOSE: Final = time(15)

Sha256 = Annotated[str, Field(pattern=_SHA256_RE.pattern)]
VersionIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=_VERSION_RE.pattern),
]
FeatureName = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=_IDENTIFIER_RE.pattern),
]
ReasonCode = Annotated[
    str,
    Field(min_length=2, max_length=128, pattern=_REASON_RE.pattern),
]
Symbol = Annotated[str, Field(pattern=_SYMBOL_RE.pattern)]
FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False)]
NonNegativeDecimal = Annotated[Decimal, Field(ge=_ZERO, allow_inf_nan=False)]
PositiveDecimal = Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
ReturnDecimal = Annotated[Decimal, Field(ge=-_ONE, allow_inf_nan=False)]
NegativeReturnThresholdDecimal = Annotated[
    Decimal,
    Field(ge=-_ONE, lt=_ZERO, allow_inf_nan=False),
]


class ForecastContractError(ValueError):
    """Raised when forecast evidence violates a deterministic contract."""


class ForecastInputMode(StrEnum):
    """Closed source modes admitted by Forecast V1."""

    SYNTHETIC_CLOSED = "SYNTHETIC_CLOSED"
    P3_P5_RESEARCH = "P3_P5_RESEARCH"


class ForecastReadiness(StrEnum):
    """Readiness is evidence status, never policy or execution authority."""

    SYNTHETIC_VALIDATED = "SYNTHETIC_VALIDATED"
    RESEARCH_ONLY_DEGRADED = "RESEARCH_ONLY_DEGRADED"


class ForecastReturnSeriesKind(StrEnum):
    STOCK = "STOCK"
    BENCHMARK = "BENCHMARK"


class ForecastLabelStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    CALENDAR_SEQUENCE_UNAVAILABLE = "CALENDAR_SEQUENCE_UNAVAILABLE"
    CALENDAR_NOT_AVAILABLE_AT_ORIGIN = "CALENDAR_NOT_AVAILABLE_AT_ORIGIN"
    ORIGIN_SESSION_UNAVAILABLE = "ORIGIN_SESSION_UNAVAILABLE"
    DECISION_SESSION_NOT_NEXT_OPEN_SESSION = "DECISION_SESSION_NOT_NEXT_OPEN_SESSION"
    HORIZON_UNAVAILABLE = "HORIZON_UNAVAILABLE"
    STOCK_RETURN_PATH_UNAVAILABLE = "STOCK_RETURN_PATH_UNAVAILABLE"
    BENCHMARK_RETURN_PATH_UNAVAILABLE = "BENCHMARK_RETURN_PATH_UNAVAILABLE"
    RETURN_PATH_DISCONTINUITY = "RETURN_PATH_DISCONTINUITY"
    RETURN_PATH_NOT_FORWARD_OF_DECISION = "RETURN_PATH_NOT_FORWARD_OF_DECISION"
    RETURN_EVIDENCE_AFTER_CUTOFF = "RETURN_EVIDENCE_AFTER_CUTOFF"


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        revalidate_instances="always",
    )


class ForecastSourceGate(_StrictFrozenModel):
    """Immutable explanation of whether a forecast source can be trusted."""

    format_version: Literal["forecast-source-gate.v1"] = (
        FORECAST_SOURCE_GATE_FORMAT_VERSION
    )
    gate_id: Sha256
    input_mode: ForecastInputMode
    source_ids: Annotated[tuple[Sha256, ...], Field(min_length=1)]
    historical_universe_coverage_attested: StrictBool
    historical_session_calendar_attested: StrictBool
    benchmark_history_attested: StrictBool
    corporate_action_reconciliation_attested: StrictBool
    readiness: ForecastReadiness
    blockers: tuple[ReasonCode, ...]
    policy_use_authorized: Literal[False] = False

    @field_validator("source_ids")
    @classmethod
    def validate_source_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("forecast source IDs must be sorted and unique")
        return value

    @field_validator("blockers")
    @classmethod
    def validate_blockers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("forecast source blockers must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_gate(self) -> Self:
        expected_blockers = _source_gate_blockers(
            input_mode=self.input_mode,
            historical_universe_coverage_attested=(
                self.historical_universe_coverage_attested
            ),
            historical_session_calendar_attested=(
                self.historical_session_calendar_attested
            ),
            benchmark_history_attested=self.benchmark_history_attested,
            corporate_action_reconciliation_attested=(
                self.corporate_action_reconciliation_attested
            ),
        )
        if self.blockers != expected_blockers:
            raise ValueError("forecast source blockers do not follow source evidence")
        expected_readiness = (
            ForecastReadiness.SYNTHETIC_VALIDATED
            if self.input_mode is ForecastInputMode.SYNTHETIC_CLOSED
            and not expected_blockers
            else ForecastReadiness.RESEARCH_ONLY_DEGRADED
        )
        if self.readiness is not expected_readiness:
            raise ValueError("forecast readiness does not follow source evidence")
        payload = self.model_dump(mode="python", exclude={"gate_id"})
        if self.gate_id != canonical_forecast_sha256(
            FORECAST_SOURCE_GATE_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("forecast source gate ID does not match canonical content")
        return self


class ForecastFeatureSchema(_StrictFrozenModel):
    """Closed ordered numeric feature definition used by every panel row."""

    format_version: Literal["forecast-feature-schema.v1"] = (
        FORECAST_FEATURE_SCHEMA_FORMAT_VERSION
    )
    schema_id: Sha256
    feature_set_version: VersionIdentifier
    feature_names: Annotated[tuple[FeatureName, ...], Field(min_length=1)]
    numeric_quantum: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)] = Decimal(
        "0.000000000001"
    )

    @field_validator("feature_names")
    @classmethod
    def validate_feature_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("forecast feature names must be unique")
        return value

    @field_validator("numeric_quantum")
    @classmethod
    def normalize_numeric_quantum(cls, value: Decimal) -> Decimal:
        return _canonical_power_of_ten(value, minimum_exponent=-18)

    @model_validator(mode="after")
    def validate_schema(self) -> Self:
        if not _is_power_of_ten(self.numeric_quantum, minimum_exponent=-18):
            raise ValueError("numeric_quantum must be a power of ten from 1e-18 through 1")
        payload = self.model_dump(mode="python", exclude={"schema_id"})
        if self.schema_id != canonical_forecast_sha256(
            FORECAST_FEATURE_SCHEMA_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("forecast feature schema ID does not match canonical content")
        return self


class ForecastFeatureValue(_StrictFrozenModel):
    name: FeatureName
    value: FiniteDecimal | None


class ForecastFeatureRow(_StrictFrozenModel):
    """One complete decision-date/symbol feature row with source lineage."""

    format_version: Literal["forecast-feature-row.v1"] = (
        FORECAST_FEATURE_ROW_FORMAT_VERSION
    )
    row_content_sha256: Sha256
    sample_id: Sha256
    policy_version: VersionIdentifier
    feature_set_version: VersionIdentifier
    decision_snapshot_id: Sha256
    market_sector_baseline_id: Sha256
    stock_discovery_baseline_id: Sha256
    decision_time: datetime
    decision_date: date
    as_of_date: date
    symbol: Symbol
    exchange: Exchange
    quality_status: QualityStatus
    candidate_eligible: StrictBool
    features: Annotated[tuple[ForecastFeatureValue, ...], Field(min_length=1)]
    exclusion_reason_codes: tuple[ReasonCode, ...]
    missing_feature_reason_codes: tuple[ReasonCode, ...]
    training_eligible: StrictBool

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="decision_time")

    @field_validator("exclusion_reason_codes", "missing_feature_reason_codes")
    @classmethod
    def validate_reason_codes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("forecast row reason codes must be sorted and unique")
        return value

    @field_validator("features")
    @classmethod
    def validate_features(
        cls,
        value: tuple[ForecastFeatureValue, ...],
    ) -> tuple[ForecastFeatureValue, ...]:
        names = tuple(item.name for item in value)
        if len(names) != len(set(names)):
            raise ValueError("forecast row feature names must be unique")
        return value

    @model_validator(mode="after")
    def validate_row(self) -> Self:
        if self.decision_date != self.decision_time.astimezone(_SHANGHAI).date():
            raise ValueError("decision_date must equal the Shanghai decision date")
        expected_decision_time = datetime.combine(
            self.decision_date,
            _FORECAST_DECISION_TIME,
            _SHANGHAI,
        ).astimezone(UTC)
        if self.decision_time != expected_decision_time:
            raise ValueError(
                "Forecast V1 decision_time must be exactly 08:30 Asia/Shanghai"
            )
        if self.as_of_date >= self.decision_date:
            raise ValueError("feature as_of_date must precede decision_date")
        expected_exchange = _exchange_for_symbol(self.symbol)
        if self.exchange is not expected_exchange:
            raise ValueError("feature row exchange does not match symbol suffix")
        has_missing = any(item.value is None for item in self.features)
        if has_missing != bool(self.missing_feature_reason_codes):
            raise ValueError("missing feature values require explicit reason codes")
        if self.candidate_eligible == bool(self.exclusion_reason_codes):
            raise ValueError("candidate eligibility must exactly follow exclusion reasons")
        expected_training_eligible = (
            self.candidate_eligible
            and not has_missing
            and self.quality_status is not QualityStatus.RED
        )
        if self.training_eligible is not expected_training_eligible:
            raise ValueError("training eligibility does not follow visible row evidence")
        expected_sample_id = canonical_forecast_sha256(
            "forecast-sample.v1",
            {
                "decision_time": self.decision_time,
                "feature_set_version": self.feature_set_version,
                "stock_discovery_baseline_id": self.stock_discovery_baseline_id,
                "symbol": self.symbol,
            },
        )
        if self.sample_id != expected_sample_id:
            raise ValueError("forecast sample ID does not match its source identity")
        payload = self.model_dump(mode="python", exclude={"row_content_sha256"})
        if self.row_content_sha256 != canonical_forecast_sha256(
            FORECAST_FEATURE_ROW_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("forecast feature row hash does not match canonical content")
        return self


class ForecastFeaturePanel(_StrictFrozenModel):
    """A deterministic longitudinal panel of complete decision-date groups."""

    format_version: Literal["forecast-feature-panel.v1"] = (
        FORECAST_FEATURE_PANEL_FORMAT_VERSION
    )
    panel_id: Sha256
    policy_version: VersionIdentifier
    feature_schema: ForecastFeatureSchema
    source_gate: ForecastSourceGate
    rows: Annotated[tuple[ForecastFeatureRow, ...], Field(min_length=1)]
    readiness: ForecastReadiness
    policy_use_authorized: Literal[False] = False

    @field_validator("rows")
    @classmethod
    def validate_row_order(
        cls,
        value: tuple[ForecastFeatureRow, ...],
    ) -> tuple[ForecastFeatureRow, ...]:
        keys = tuple((item.decision_date, item.symbol) for item in value)
        if keys != tuple(sorted(set(keys))):
            raise ValueError("forecast feature rows must be date/symbol sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_panel(self) -> Self:
        if self.readiness is not self.source_gate.readiness:
            raise ValueError("feature panel readiness differs from its source gate")
        expected_names = self.feature_schema.feature_names
        times_by_date: dict[date, datetime] = {}
        lineage_by_date: dict[date, tuple[str, str, str]] = {}
        for row in self.rows:
            if (
                row.policy_version != self.policy_version
                or row.feature_set_version != self.feature_schema.feature_set_version
                or tuple(item.name for item in row.features) != expected_names
            ):
                raise ValueError("feature row differs from its panel policy or schema")
            prior_time = times_by_date.setdefault(row.decision_date, row.decision_time)
            if prior_time != row.decision_time:
                raise ValueError("one decision date must use one exact decision_time")
            lineage = (
                row.decision_snapshot_id,
                row.market_sector_baseline_id,
                row.stock_discovery_baseline_id,
            )
            prior_lineage = lineage_by_date.setdefault(row.decision_date, lineage)
            if prior_lineage != lineage:
                raise ValueError(
                    "one decision date must use one exact source-lineage tuple"
                )
        source_ids = tuple(
            sorted({item.stock_discovery_baseline_id for item in self.rows})
        )
        if self.source_gate.source_ids != source_ids:
            raise ValueError("feature panel rows differ from source-gate IDs")
        payload = self.model_dump(mode="python", exclude={"panel_id"})
        if self.panel_id != canonical_forecast_sha256(
            FORECAST_FEATURE_PANEL_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("forecast feature panel ID does not match canonical content")
        return self


class ForecastOpenSessionSequence(_StrictFrozenModel):
    """An explicitly attested official open-session sequence for one exchange."""

    format_version: Literal["forecast-open-session-sequence.v1"] = (
        FORECAST_OPEN_SESSION_SEQUENCE_FORMAT_VERSION
    )
    sequence_id: Sha256
    exchange: Exchange
    start_date: date
    end_date: date
    open_sessions: Annotated[tuple[date, ...], Field(min_length=1)]
    available_at: datetime
    source_reference: Annotated[str, Field(min_length=1, max_length=512)]
    source_content_sha256: Sha256

    @field_validator("available_at")
    @classmethod
    def normalize_available_at(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="calendar available_at")

    @field_validator("source_reference")
    @classmethod
    def validate_source_reference(cls, value: str) -> str:
        return _canonical_reference(value, field_name="calendar source_reference")

    @field_validator("open_sessions")
    @classmethod
    def validate_open_sessions(cls, value: tuple[date, ...]) -> tuple[date, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("open sessions must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_sequence(self) -> Self:
        if self.start_date > self.end_date:
            raise ValueError("calendar sequence start_date cannot follow end_date")
        if self.open_sessions[0] < self.start_date or self.open_sessions[-1] > self.end_date:
            raise ValueError("open sessions escape the attested calendar range")
        payload = self.model_dump(mode="python", exclude={"sequence_id"})
        if self.sequence_id != canonical_forecast_sha256(
            FORECAST_OPEN_SESSION_SEQUENCE_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("open-session sequence ID does not match canonical content")
        return self


class ForecastReturnObservation(_StrictFrozenModel):
    """One close-to-close return with explicit independent source timing."""

    format_version: Literal["forecast-return-observation.v1"] = (
        FORECAST_RETURN_OBSERVATION_FORMAT_VERSION
    )
    observation_id: Sha256
    series_kind: ForecastReturnSeriesKind
    series_id: Annotated[str, Field(min_length=1, max_length=128)]
    session_date: date
    previous_session_date: date
    session_close_at: datetime
    available_at: datetime
    return_value: ReturnDecimal
    source_reference: Annotated[str, Field(min_length=1, max_length=512)]
    source_content_sha256: Sha256

    @field_validator("session_close_at", "available_at")
    @classmethod
    def normalize_times(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="return observation time")

    @field_validator("source_reference")
    @classmethod
    def validate_source_reference(cls, value: str) -> str:
        return _canonical_reference(value, field_name="return source_reference")

    @model_validator(mode="after")
    def validate_observation(self) -> Self:
        if self.series_kind is ForecastReturnSeriesKind.STOCK:
            if _SYMBOL_RE.fullmatch(self.series_id) is None:
                raise ValueError("stock return series_id must be a canonical symbol")
        elif _VERSION_RE.fullmatch(self.series_id) is None:
            raise ValueError("benchmark return series_id must be a stable identifier")
        if self.previous_session_date >= self.session_date:
            raise ValueError("return previous_session_date must precede session_date")
        expected_close = datetime.combine(
            self.session_date,
            _REGULAR_SESSION_CLOSE,
            _SHANGHAI,
        ).astimezone(UTC)
        if self.session_close_at != expected_close:
            raise ValueError(
                "return session_close_at must be exactly 15:00 Asia/Shanghai "
                "on session_date"
            )
        if self.available_at < self.session_close_at:
            raise ValueError("return cannot be available before its session close")
        payload = self.model_dump(mode="python", exclude={"observation_id"})
        if self.observation_id != canonical_forecast_sha256(
            FORECAST_RETURN_OBSERVATION_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("return observation ID does not match canonical content")
        return self


class ForecastLabelRow(_StrictFrozenModel):
    """One feature sample's target at one exact official-session horizon."""

    format_version: Literal["forecast-label-row.v1"] = FORECAST_LABEL_ROW_FORMAT_VERSION
    label_id: Sha256
    label_version: VersionIdentifier
    policy_version: VersionIdentifier
    label_source_sha256: Sha256
    sample_id: Sha256
    symbol: Symbol
    exchange: Exchange
    origin_decision_time: datetime
    origin_decision_date: date
    origin_as_of_date: date
    horizon_sessions: Annotated[StrictInt, Field(gt=0)]
    label_end_session_date: date | None
    available_at: datetime | None
    stock_forward_return: ReturnDecimal | None
    benchmark_forward_return: ReturnDecimal | None
    excess_return: FiniteDecimal | None
    return_quantum: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
    upside_threshold: PositiveDecimal
    downside_threshold: NegativeReturnThresholdDecimal
    upside_target: StrictBool | None
    downside_target: StrictBool | None
    status: ForecastLabelStatus

    @field_validator("origin_decision_time", "available_at")
    @classmethod
    def normalize_times(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _aware_utc(value, field_name="label time")

    @field_validator("return_quantum")
    @classmethod
    def normalize_return_quantum(cls, value: Decimal) -> Decimal:
        return _canonical_power_of_ten(value, minimum_exponent=-18)

    @model_validator(mode="after")
    def validate_label(self) -> Self:
        if self.origin_decision_date != self.origin_decision_time.astimezone(_SHANGHAI).date():
            raise ValueError("origin_decision_date must equal the Shanghai decision date")
        expected_decision_time = datetime.combine(
            self.origin_decision_date,
            _FORECAST_DECISION_TIME,
            _SHANGHAI,
        ).astimezone(UTC)
        if self.origin_decision_time != expected_decision_time:
            raise ValueError(
                "Forecast V1 origin_decision_time must be exactly 08:30 Asia/Shanghai"
            )
        if self.origin_as_of_date >= self.origin_decision_date:
            raise ValueError("label origin as_of_date must precede its decision date")
        if self.exchange is not _exchange_for_symbol(self.symbol):
            raise ValueError("label exchange does not match symbol suffix")
        if not _is_power_of_ten(self.return_quantum, minimum_exponent=-18):
            raise ValueError("return_quantum must be a power of ten from 1e-18 through 1")
        outcome_values = (
            self.available_at,
            self.stock_forward_return,
            self.benchmark_forward_return,
            self.excess_return,
            self.upside_target,
            self.downside_target,
        )
        if self.status is ForecastLabelStatus.AVAILABLE:
            endpoint = self.label_end_session_date
            available_at = self.available_at
            stock_return = self.stock_forward_return
            benchmark_return = self.benchmark_forward_return
            excess_return = self.excess_return
            upside_target = self.upside_target
            downside_target = self.downside_target
            if (
                endpoint is None
                or available_at is None
                or stock_return is None
                or benchmark_return is None
                or excess_return is None
                or upside_target is None
                or downside_target is None
            ):
                raise ValueError("available label requires complete outcome evidence")
            if endpoint <= self.origin_as_of_date:
                raise ValueError("available label endpoint must follow its origin close")
            if available_at <= self.origin_decision_time:
                raise ValueError("future label must become available after feature decision time")
            if available_at.astimezone(_SHANGHAI).date() < endpoint:
                raise ValueError("future label cannot be available before its endpoint date")
            try:
                with localcontext(FORECAST_DECIMAL_CONTEXT):
                    expected_excess = (stock_return - benchmark_return).quantize(
                        self.return_quantum,
                        rounding=ROUND_HALF_EVEN,
                    )
                    quantized_stock = stock_return.quantize(
                        self.return_quantum,
                        rounding=ROUND_HALF_EVEN,
                    )
                    quantized_benchmark = benchmark_return.quantize(
                        self.return_quantum,
                        rounding=ROUND_HALF_EVEN,
                    )
            except DecimalException as exc:
                raise ValueError(
                    "available label returns cannot be quantized deterministically"
                ) from exc
            if stock_return != quantized_stock or benchmark_return != quantized_benchmark:
                raise ValueError("available label returns must follow return_quantum")
            if excess_return != expected_excess:
                raise ValueError("label excess return arithmetic is invalid")
            if upside_target is not (excess_return > self.upside_threshold):
                raise ValueError("upside target does not follow its strict threshold")
            if downside_target is not (excess_return < self.downside_threshold):
                raise ValueError("downside target does not follow its strict threshold")
            if upside_target and downside_target:
                raise ValueError("upside and downside targets cannot both be true")
        elif any(item is not None for item in outcome_values):
            raise ValueError("unavailable label cannot carry partial outcome values")
        payload = self.model_dump(mode="python", exclude={"label_id"})
        if self.label_id != canonical_forecast_sha256(
            FORECAST_LABEL_ROW_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("forecast label ID does not match canonical content")
        return self


class ForecastLabelPanel(_StrictFrozenModel):
    """Complete long-form labels for every feature sample and horizon."""

    format_version: Literal["forecast-label-panel.v1"] = (
        FORECAST_LABEL_PANEL_FORMAT_VERSION
    )
    panel_id: Sha256
    label_version: VersionIdentifier
    policy_version: VersionIdentifier
    feature_panel_id: Sha256
    label_source_sha256: Sha256
    benchmark_id: VersionIdentifier
    label_as_of: datetime
    return_quantum: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
    horizons: Annotated[tuple[Annotated[StrictInt, Field(gt=0)], ...], Field(min_length=1)]
    rows: Annotated[tuple[ForecastLabelRow, ...], Field(min_length=1)]
    readiness: ForecastReadiness
    policy_use_authorized: Literal[False] = False

    @field_validator("label_as_of")
    @classmethod
    def normalize_label_as_of(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="label_as_of")

    @field_validator("return_quantum")
    @classmethod
    def normalize_return_quantum(cls, value: Decimal) -> Decimal:
        return _canonical_power_of_ten(value, minimum_exponent=-18)

    @field_validator("horizons")
    @classmethod
    def validate_horizons(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("forecast label horizons must be sorted and unique")
        return value

    @field_validator("rows")
    @classmethod
    def validate_row_order(
        cls,
        value: tuple[ForecastLabelRow, ...],
    ) -> tuple[ForecastLabelRow, ...]:
        keys = tuple(
            (item.origin_decision_date, item.symbol, item.horizon_sessions)
            for item in value
        )
        if keys != tuple(sorted(set(keys))):
            raise ValueError("forecast labels must be date/symbol/horizon sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_panel(self) -> Self:
        by_sample: dict[str, list[ForecastLabelRow]] = {}
        thresholds_by_horizon: dict[int, tuple[Decimal, Decimal]] = {}
        times_by_date: dict[date, datetime] = {}
        if not _is_power_of_ten(self.return_quantum, minimum_exponent=-18):
            raise ValueError("return_quantum must be a power of ten from 1e-18 through 1")
        for row in self.rows:
            if (
                row.label_version != self.label_version
                or row.policy_version != self.policy_version
                or row.label_source_sha256 != self.label_source_sha256
                or row.return_quantum != self.return_quantum
            ):
                raise ValueError("label row differs from its panel identity")
            if row.available_at is not None and row.available_at > self.label_as_of:
                raise ValueError("label row uses evidence after label_as_of")
            by_sample.setdefault(row.sample_id, []).append(row)
            prior_time = times_by_date.setdefault(
                row.origin_decision_date,
                row.origin_decision_time,
            )
            if prior_time != row.origin_decision_time:
                raise ValueError("one label decision date must use one exact decision time")
            thresholds = (row.upside_threshold, row.downside_threshold)
            prior_thresholds = thresholds_by_horizon.setdefault(
                row.horizon_sessions,
                thresholds,
            )
            if prior_thresholds != thresholds:
                raise ValueError("one horizon must use one exact pair of label thresholds")
        for rows in by_sample.values():
            if tuple(item.horizon_sessions for item in rows) != self.horizons:
                raise ValueError("each feature sample must retain every configured horizon")
            identity = {
                (item.symbol, item.exchange, item.origin_decision_time, item.origin_as_of_date)
                for item in rows
            }
            if len(identity) != 1:
                raise ValueError("one sample's label rows have inconsistent origins")
        payload = self.model_dump(mode="python", exclude={"panel_id"})
        if self.panel_id != canonical_forecast_sha256(
            FORECAST_LABEL_PANEL_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("forecast label panel ID does not match canonical content")
        return self


def create_forecast_source_gate(
    *,
    input_mode: ForecastInputMode,
    source_ids: Sequence[str],
    historical_universe_coverage_attested: bool,
    historical_session_calendar_attested: bool,
    benchmark_history_attested: bool,
    corporate_action_reconciliation_attested: bool,
) -> ForecastSourceGate:
    """Build the only supported source-readiness declaration."""

    canonical_source_ids = tuple(sorted(source_ids))
    blockers = _source_gate_blockers(
        input_mode=input_mode,
        historical_universe_coverage_attested=historical_universe_coverage_attested,
        historical_session_calendar_attested=historical_session_calendar_attested,
        benchmark_history_attested=benchmark_history_attested,
        corporate_action_reconciliation_attested=corporate_action_reconciliation_attested,
    )
    readiness = (
        ForecastReadiness.SYNTHETIC_VALIDATED
        if input_mode is ForecastInputMode.SYNTHETIC_CLOSED and not blockers
        else ForecastReadiness.RESEARCH_ONLY_DEGRADED
    )
    fields: dict[str, object] = {
        "format_version": FORECAST_SOURCE_GATE_FORMAT_VERSION,
        "input_mode": input_mode,
        "source_ids": canonical_source_ids,
        "historical_universe_coverage_attested": historical_universe_coverage_attested,
        "historical_session_calendar_attested": historical_session_calendar_attested,
        "benchmark_history_attested": benchmark_history_attested,
        "corporate_action_reconciliation_attested": (
            corporate_action_reconciliation_attested
        ),
        "readiness": readiness,
        "blockers": blockers,
        "policy_use_authorized": False,
    }
    return ForecastSourceGate(
        gate_id=canonical_forecast_sha256(
            FORECAST_SOURCE_GATE_FORMAT_VERSION,
            fields,
        ),
        **fields,  # type: ignore[arg-type]
    )


def create_forecast_feature_schema(
    *,
    feature_set_version: str,
    feature_names: Sequence[str],
    numeric_quantum: Decimal = Decimal("0.000000000001"),
) -> ForecastFeatureSchema:
    fields: dict[str, object] = {
        "format_version": FORECAST_FEATURE_SCHEMA_FORMAT_VERSION,
        "feature_set_version": feature_set_version,
        "feature_names": tuple(feature_names),
        "numeric_quantum": numeric_quantum,
    }
    return ForecastFeatureSchema(
        schema_id=canonical_forecast_sha256(
            FORECAST_FEATURE_SCHEMA_FORMAT_VERSION,
            fields,
        ),
        **fields,  # type: ignore[arg-type]
    )


def create_forecast_feature_row(
    *,
    policy_version: str,
    feature_set_version: str,
    decision_snapshot_id: str,
    market_sector_baseline_id: str,
    stock_discovery_baseline_id: str,
    decision_time: datetime,
    as_of_date: date,
    symbol: str,
    exchange: Exchange,
    quality_status: QualityStatus,
    candidate_eligible: bool,
    features: Sequence[ForecastFeatureValue],
    exclusion_reason_codes: Sequence[str] = (),
    missing_feature_reason_codes: Sequence[str] = (),
) -> ForecastFeatureRow:
    normalized_time = _aware_utc(decision_time, field_name="decision_time")
    canonical_features = tuple(features)
    training_eligible = (
        candidate_eligible
        and all(item.value is not None for item in canonical_features)
        and quality_status is not QualityStatus.RED
    )
    sample_id = canonical_forecast_sha256(
        "forecast-sample.v1",
        {
            "decision_time": normalized_time,
            "feature_set_version": feature_set_version,
            "stock_discovery_baseline_id": stock_discovery_baseline_id,
            "symbol": symbol,
        },
    )
    fields: dict[str, object] = {
        "format_version": FORECAST_FEATURE_ROW_FORMAT_VERSION,
        "sample_id": sample_id,
        "policy_version": policy_version,
        "feature_set_version": feature_set_version,
        "decision_snapshot_id": decision_snapshot_id,
        "market_sector_baseline_id": market_sector_baseline_id,
        "stock_discovery_baseline_id": stock_discovery_baseline_id,
        "decision_time": normalized_time,
        "decision_date": normalized_time.astimezone(_SHANGHAI).date(),
        "as_of_date": as_of_date,
        "symbol": symbol,
        "exchange": exchange,
        "quality_status": quality_status,
        "candidate_eligible": candidate_eligible,
        "features": canonical_features,
        "exclusion_reason_codes": tuple(sorted(exclusion_reason_codes)),
        "missing_feature_reason_codes": tuple(sorted(missing_feature_reason_codes)),
        "training_eligible": training_eligible,
    }
    return ForecastFeatureRow(
        row_content_sha256=canonical_forecast_sha256(
            FORECAST_FEATURE_ROW_FORMAT_VERSION,
            fields,
        ),
        **fields,  # type: ignore[arg-type]
    )


def create_forecast_feature_panel(
    *,
    policy_version: str,
    schema: ForecastFeatureSchema,
    source_gate: ForecastSourceGate,
    rows: Sequence[ForecastFeatureRow],
) -> ForecastFeaturePanel:
    canonical_rows = tuple(sorted(rows, key=lambda item: (item.decision_date, item.symbol)))
    fields: dict[str, object] = {
        "format_version": FORECAST_FEATURE_PANEL_FORMAT_VERSION,
        "policy_version": policy_version,
        "feature_schema": schema,
        "source_gate": source_gate,
        "rows": canonical_rows,
        "readiness": source_gate.readiness,
        "policy_use_authorized": False,
    }
    return ForecastFeaturePanel(
        panel_id=canonical_forecast_sha256(
            FORECAST_FEATURE_PANEL_FORMAT_VERSION,
            fields,
        ),
        **fields,  # type: ignore[arg-type]
    )


def create_forecast_open_session_sequence(
    *,
    exchange: Exchange,
    start_date: date,
    end_date: date,
    open_sessions: Sequence[date],
    available_at: datetime,
    source_reference: str,
    source_content_sha256: str,
) -> ForecastOpenSessionSequence:
    fields: dict[str, object] = {
        "format_version": FORECAST_OPEN_SESSION_SEQUENCE_FORMAT_VERSION,
        "exchange": exchange,
        "start_date": start_date,
        "end_date": end_date,
        "open_sessions": tuple(open_sessions),
        "available_at": _aware_utc(available_at, field_name="calendar available_at"),
        "source_reference": source_reference,
        "source_content_sha256": source_content_sha256,
    }
    return ForecastOpenSessionSequence(
        sequence_id=canonical_forecast_sha256(
            FORECAST_OPEN_SESSION_SEQUENCE_FORMAT_VERSION,
            fields,
        ),
        **fields,  # type: ignore[arg-type]
    )


def create_forecast_return_observation(
    *,
    series_kind: ForecastReturnSeriesKind,
    series_id: str,
    session_date: date,
    previous_session_date: date,
    session_close_at: datetime,
    available_at: datetime,
    return_value: Decimal,
    source_reference: str,
    source_content_sha256: str,
) -> ForecastReturnObservation:
    fields: dict[str, object] = {
        "format_version": FORECAST_RETURN_OBSERVATION_FORMAT_VERSION,
        "series_kind": series_kind,
        "series_id": series_id,
        "session_date": session_date,
        "previous_session_date": previous_session_date,
        "session_close_at": _aware_utc(session_close_at, field_name="session_close_at"),
        "available_at": _aware_utc(available_at, field_name="available_at"),
        "return_value": return_value,
        "source_reference": source_reference,
        "source_content_sha256": source_content_sha256,
    }
    return ForecastReturnObservation(
        observation_id=canonical_forecast_sha256(
            FORECAST_RETURN_OBSERVATION_FORMAT_VERSION,
            fields,
        ),
        **fields,  # type: ignore[arg-type]
    )


def create_forecast_label_row(**fields: object) -> ForecastLabelRow:
    """Create a label row while keeping ID computation out of label logic."""

    payload = {"format_version": FORECAST_LABEL_ROW_FORMAT_VERSION, **fields}
    return ForecastLabelRow(
        label_id=canonical_forecast_sha256(
            FORECAST_LABEL_ROW_FORMAT_VERSION,
            payload,
        ),
        **payload,  # type: ignore[arg-type]
    )


def create_forecast_label_panel(**fields: object) -> ForecastLabelPanel:
    """Create a label panel from already canonical rows."""

    canonical_fields = dict(fields)
    rows = canonical_fields.get("rows")
    if isinstance(rows, Sequence):
        canonical_fields["rows"] = tuple(
            sorted(
                rows,
                key=lambda item: (
                    item.origin_decision_date,
                    item.symbol,
                    item.horizon_sessions,
                ),
            )
        )
    horizons = canonical_fields.get("horizons")
    if isinstance(horizons, Sequence):
        canonical_fields["horizons"] = tuple(sorted(horizons))
    payload = {
        "format_version": FORECAST_LABEL_PANEL_FORMAT_VERSION,
        **canonical_fields,
    }
    return ForecastLabelPanel(
        panel_id=canonical_forecast_sha256(
            FORECAST_LABEL_PANEL_FORMAT_VERSION,
            payload,
        ),
        **payload,  # type: ignore[arg-type]
    )


def canonical_forecast_sha256(domain: str, value: object) -> str:
    """Hash canonical semantic JSON under an explicit domain separator."""

    if not isinstance(domain, str) or not domain or "\x00" in domain:
        raise TypeError("forecast hash domain must be a non-empty string")
    payload = json.dumps(
        _canonical_json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(domain.encode("utf-8") + b"\0" + payload).hexdigest()


def _canonical_json_value(value: object) -> Any:
    if isinstance(value, BaseModel):
        return _canonical_json_value(value.model_dump(mode="python", exclude_none=False))
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("canonical forecast mappings require string keys")
        return {
            key: _canonical_json_value(item)
            for key, item in sorted(value.items())
        }
    if isinstance(value, (tuple, list)):
        return [_canonical_json_value(item) for item in value]
    if isinstance(value, Decimal):
        return _canonical_decimal_text(value)
    if isinstance(value, datetime):
        return _aware_utc(value, field_name="datetime").isoformat().replace(
            "+00:00",
            "Z",
        )
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise TypeError(f"unsupported canonical forecast value: {type(value).__name__}")


def _canonical_decimal_text(value: Decimal) -> str:
    if not value.is_finite():
        raise TypeError("canonical forecast decimals must be finite")
    sign, digit_tuple, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise TypeError("canonical forecast decimal exponent is invalid")
    digits = list(digit_tuple)
    if not digits or all(digit == 0 for digit in digits):
        return "0"
    while digits[-1] == 0:
        digits.pop()
        exponent += 1
    coefficient = "".join(str(digit) for digit in digits)
    return f"{'-' if sign else ''}{coefficient}e{exponent}"


def _source_gate_blockers(
    *,
    input_mode: ForecastInputMode,
    historical_universe_coverage_attested: bool,
    historical_session_calendar_attested: bool,
    benchmark_history_attested: bool,
    corporate_action_reconciliation_attested: bool,
) -> tuple[str, ...]:
    if not isinstance(input_mode, ForecastInputMode):
        raise TypeError("input_mode must be a ForecastInputMode")
    for name, value in (
        ("historical_universe_coverage_attested", historical_universe_coverage_attested),
        ("historical_session_calendar_attested", historical_session_calendar_attested),
        ("benchmark_history_attested", benchmark_history_attested),
        (
            "corporate_action_reconciliation_attested",
            corporate_action_reconciliation_attested,
        ),
    ):
        if type(value) is not bool:
            raise TypeError(f"{name} must be a strict bool")
    blockers: set[str] = set()
    if input_mode is ForecastInputMode.P3_P5_RESEARCH:
        blockers.add("P3_P5_RESEARCH_INPUT_NOT_PROMOTABLE")
    if not historical_universe_coverage_attested:
        blockers.add("HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED")
    if not historical_session_calendar_attested:
        blockers.add("HISTORICAL_SESSION_CALENDAR_UNATTESTED")
    if not benchmark_history_attested:
        blockers.add("BENCHMARK_HISTORY_UNATTESTED")
    if not corporate_action_reconciliation_attested:
        blockers.add("CORPORATE_ACTION_RECONCILIATION_UNATTESTED")
    return tuple(sorted(blockers))


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _canonical_reference(value: str, *, field_name: str) -> str:
    if value != value.strip() or not value or "\n" in value or "\r" in value:
        raise ValueError(f"{field_name} must be canonical single-line text")
    return value


def _exchange_for_symbol(symbol: str) -> Exchange:
    return {
        "SH": Exchange.SSE,
        "SZ": Exchange.SZSE,
        "BJ": Exchange.BSE,
    }[symbol[-2:]]


def _is_power_of_ten(value: Decimal, *, minimum_exponent: int) -> bool:
    if not value.is_finite() or value <= 0:
        return False
    sign, digit_tuple, exponent = value.as_tuple()
    digits = list(digit_tuple)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        if not isinstance(exponent, int):
            return False
        exponent += 1
    return (
        sign == 0
        and tuple(digits) == (1,)
        and isinstance(exponent, int)
        and minimum_exponent <= exponent <= 0
    )


def _canonical_power_of_ten(value: Decimal, *, minimum_exponent: int) -> Decimal:
    if not value.is_finite() or value <= 0:
        raise ValueError("quantum must be a positive finite Decimal")
    sign, digit_tuple, exponent = value.as_tuple()
    digits = list(digit_tuple)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        if not isinstance(exponent, int):
            raise ValueError("quantum exponent is invalid")
        exponent += 1
    if (
        sign != 0
        or tuple(digits) != (1,)
        or not isinstance(exponent, int)
        or not minimum_exponent <= exponent <= 0
    ):
        raise ValueError("quantum must be a supported power of ten")
    return Decimal((0, (1,), exponent))


__all__ = [
    "FORECAST_DECIMAL_CONTEXT",
    "FORECAST_DECISION_TIME_LOCAL",
    "FORECAST_FEATURE_PANEL_FORMAT_VERSION",
    "FORECAST_FEATURE_ROW_FORMAT_VERSION",
    "FORECAST_FEATURE_SCHEMA_FORMAT_VERSION",
    "FORECAST_LABEL_PANEL_FORMAT_VERSION",
    "FORECAST_LABEL_ROW_FORMAT_VERSION",
    "FORECAST_OPEN_SESSION_SEQUENCE_FORMAT_VERSION",
    "FORECAST_REGULAR_SESSION_CLOSE_TIME_LOCAL",
    "FORECAST_RETURN_OBSERVATION_FORMAT_VERSION",
    "FORECAST_SOURCE_GATE_FORMAT_VERSION",
    "ForecastContractError",
    "ForecastFeaturePanel",
    "ForecastFeatureRow",
    "ForecastFeatureSchema",
    "ForecastFeatureValue",
    "ForecastInputMode",
    "ForecastLabelPanel",
    "ForecastLabelRow",
    "ForecastLabelStatus",
    "ForecastOpenSessionSequence",
    "ForecastReadiness",
    "ForecastReturnObservation",
    "ForecastReturnSeriesKind",
    "ForecastSourceGate",
    "canonical_forecast_sha256",
    "create_forecast_feature_panel",
    "create_forecast_feature_row",
    "create_forecast_feature_schema",
    "create_forecast_label_panel",
    "create_forecast_label_row",
    "create_forecast_open_session_sequence",
    "create_forecast_return_observation",
    "create_forecast_source_gate",
]
