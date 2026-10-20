"""Deterministic point-in-time portfolio risk features.

The module consumes only the factory-produced factor-adjusted return boundary.
It performs no I/O, does not discover newer data, and deliberately has no
dependency on the research forecast package.  Missing correlation evidence is
conservative: under-observed symbols share one unresolved cluster instead of
becoming independent singleton risks.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DecimalException,
    localcontext,
)
from enum import Enum, StrEnum
from itertools import combinations
from typing import Annotated, Any, Final, Literal, Self
from weakref import ReferenceType, ref
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.features.adjusted_returns import (
    SUPPORTED_ADJUSTED_RETURN_POLICIES,
    AdjustedDailyReturnBatch,
    AdjustedDailyReturnError,
    AdjustedReturnStatus,
    _require_attestation,
    _validate_output_table,
)
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
)

PORTFOLIO_RISK_POLICY_SCHEMA_VERSION: Final = "portfolio-risk-policy.v1"
PORTFOLIO_RISK_RESULT_SCHEMA_VERSION: Final = "portfolio-risk-result.v1"
UNRESOLVED_CORRELATION_CLUSTER_ID: Final = "UNRESOLVED_CORRELATION"

_ZERO: Final = Decimal(0)
_ONE: Final = Decimal(1)
_NEGATIVE_ONE: Final = Decimal(-1)
_SHANGHAI: Final = ZoneInfo("Asia/Shanghai")
_SYMBOL: Final = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_SHA256: Final = re.compile(r"^[0-9a-f]{64}$")
_VERSION: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_RISK_CONTEXT: Final = Context(
    prec=128,
    rounding=ROUND_HALF_EVEN,
    Emin=-999999,
    Emax=999999,
)
_MAX_WINDOW: Final = 10_000
_QUALITY_RANK: Final = {
    QualityStatus.GREEN: 0,
    QualityStatus.AMBER: 1,
}
_RISK_FACTORY_REGISTRY: dict[
    int,
    tuple[ReferenceType[PortfolioRiskResult], str],
] = {}

FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False)]
NonNegativeDecimal = Annotated[Decimal, Field(ge=_ZERO, allow_inf_nan=False)]
UnitDecimal = Annotated[Decimal, Field(ge=_ZERO, le=_ONE, allow_inf_nan=False)]
SignedUnitDecimal = Annotated[
    Decimal,
    Field(ge=_NEGATIVE_ONE, le=_ONE, allow_inf_nan=False),
]
Sha256 = Annotated[str, Field(pattern=_SHA256.pattern)]
Symbol = Annotated[str, Field(pattern=_SYMBOL.pattern)]
WarningCode = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Z][A-Z0-9_]*$"),
]


class PortfolioRiskError(ValueError):
    """Raised when a risk request is invalid."""


class PortfolioRiskIntegrityError(PortfolioRiskError):
    """Raised when risk evidence or derived output violates its contract."""


class PairCorrelationStatus(StrEnum):
    """Availability state for a pairwise correlation estimate."""

    AVAILABLE = "AVAILABLE"
    INSUFFICIENT_OVERLAP = "INSUFFICIENT_OVERLAP"
    UNDEFINED_ZERO_VARIANCE = "UNDEFINED_ZERO_VARIANCE"


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )


class PortfolioRiskPolicy(_StrictFrozenModel):
    """Versioned numerical and evidence policy for portfolio risk features."""

    schema_version: Literal["portfolio-risk-policy.v1"] = PORTFOLIO_RISK_POLICY_SCHEMA_VERSION
    policy_version: Annotated[str, Field(pattern=_VERSION.pattern)] = "portfolio-risk-policy.v1"
    annualization_sessions: Annotated[StrictInt, Field(gt=0, le=_MAX_WINDOW)] = 252
    lookback_sessions: Annotated[StrictInt, Field(ge=2, le=_MAX_WINDOW)] = 120
    minimum_symbol_observations: Annotated[
        StrictInt,
        Field(ge=2, le=_MAX_WINDOW),
    ] = 60
    minimum_pair_overlap: Annotated[StrictInt, Field(ge=2, le=_MAX_WINDOW)] = 60
    positive_correlation_threshold: Annotated[
        Decimal,
        Field(gt=_ZERO, le=_ONE, allow_inf_nan=False),
    ] = Decimal("0.70")
    metric_quantum: Annotated[
        Decimal,
        Field(gt=_ZERO, le=_ONE, allow_inf_nan=False),
    ] = Decimal("0.000000000001")

    @field_validator("positive_correlation_threshold", "metric_quantum", mode="before")
    @classmethod
    def require_explicit_decimal(cls, value: object, info: Any) -> Decimal:
        return _explicit_decimal(value, field_name=str(info.field_name))

    @model_validator(mode="after")
    def validate_windows_and_quantum(self) -> Self:
        if self.minimum_symbol_observations > self.lookback_sessions:
            raise ValueError("minimum_symbol_observations cannot exceed lookback_sessions")
        if self.minimum_pair_overlap > self.lookback_sessions:
            raise ValueError("minimum_pair_overlap cannot exceed lookback_sessions")
        normalized_quantum = self.metric_quantum.normalize()
        exponent = normalized_quantum.as_tuple().exponent
        if (
            normalized_quantum.as_tuple().digits != (1,)
            or not isinstance(exponent, int)
            or not -18 <= exponent <= 0
        ):
            raise ValueError("metric_quantum must be a power of ten from 1e-18 through 1")
        return self

    @property
    def policy_sha256(self) -> str:
        return _content_hash(
            "portfolio-risk-policy.v1",
            self.model_dump(mode="python", exclude_none=False),
        )


class SymbolRiskMetric(_StrictFrozenModel):
    """Risk diagnostics for one symbol's bounded trailing observations."""

    symbol: Symbol
    observation_count: Annotated[StrictInt, Field(ge=0, le=_MAX_WINDOW)]
    observed_start_date: date | None
    observed_end_date: date | None
    risk_metrics_available: StrictBool
    annualized_volatility: NonNegativeDecimal | None
    annualized_downside_volatility: NonNegativeDecimal | None
    maximum_drawdown: (
        Annotated[
            Decimal,
            Field(ge=_NEGATIVE_ONE, le=_ZERO, allow_inf_nan=False),
        ]
        | None
    )
    correlation_resolved: StrictBool
    cluster_id: Annotated[str, Field(min_length=1, max_length=128)]

    @model_validator(mode="after")
    def validate_metric_shape(self) -> Self:
        dates = (self.observed_start_date, self.observed_end_date)
        if self.observation_count == 0:
            if any(item is not None for item in dates):
                raise ValueError("zero observations cannot carry observed dates")
        elif any(item is None for item in dates):
            raise ValueError("positive observations require both observed dates")
        elif self.observed_start_date > self.observed_end_date:  # type: ignore[operator]
            raise ValueError("observed_start_date cannot follow observed_end_date")

        values = (
            self.annualized_volatility,
            self.annualized_downside_volatility,
            self.maximum_drawdown,
        )
        if self.risk_metrics_available != all(item is not None for item in values):
            raise ValueError("risk metric availability must exactly match the numeric diagnostics")
        return self


class PairCorrelation(_StrictFrozenModel):
    """Pairwise overlap and correlation for two canonically ordered symbols."""

    left_symbol: Symbol
    right_symbol: Symbol
    overlap_count: Annotated[StrictInt, Field(ge=0, le=_MAX_WINDOW)]
    overlap_start_date: date | None
    overlap_end_date: date | None
    status: PairCorrelationStatus
    correlation: SignedUnitDecimal | None
    positive_threshold_edge: StrictBool

    @model_validator(mode="after")
    def validate_pair_shape(self) -> Self:
        if self.left_symbol >= self.right_symbol:
            raise ValueError("pair symbols must be strictly increasing")
        dates = (self.overlap_start_date, self.overlap_end_date)
        if self.overlap_count == 0:
            if any(item is not None for item in dates):
                raise ValueError("zero overlap cannot carry overlap dates")
        elif any(item is None for item in dates):
            raise ValueError("positive overlap requires both overlap dates")
        elif self.overlap_start_date > self.overlap_end_date:  # type: ignore[operator]
            raise ValueError("overlap_start_date cannot follow overlap_end_date")

        if self.status is PairCorrelationStatus.AVAILABLE:
            if self.correlation is None:
                raise ValueError("available pair correlation requires a value")
        elif self.correlation is not None or self.positive_threshold_edge:
            raise ValueError("unavailable pair correlation cannot form a graph edge")
        return self


class CorrelationCluster(_StrictFrozenModel):
    """One deterministic connected component or the conservative unknown bucket."""

    cluster_id: Annotated[str, Field(min_length=1, max_length=128)]
    symbols: Annotated[tuple[Symbol, ...], Field(min_length=1)]
    unresolved: StrictBool

    @model_validator(mode="after")
    def validate_cluster(self) -> Self:
        if self.symbols != tuple(sorted(set(self.symbols))):
            raise ValueError("cluster symbols must be sorted and unique")
        if self.unresolved:
            if self.cluster_id != UNRESOLVED_CORRELATION_CLUSTER_ID:
                raise ValueError("unresolved symbols require the fixed cluster ID")
        elif self.cluster_id != _resolved_cluster_id(self.symbols):
            raise ValueError("resolved cluster ID does not match its symbols")
        return self


class PortfolioRiskResult(_StrictFrozenModel):
    """Content-addressed deterministic risk evidence for one decision cutoff."""

    schema_version: Literal["portfolio-risk-result.v1"] = PORTFOLIO_RISK_RESULT_SCHEMA_VERSION
    risk_id: Sha256
    policy: PortfolioRiskPolicy
    policy_sha256: Sha256
    input_content_sha256: Sha256
    stock_discovery_projection_sha256: Sha256
    input_policy_version: Annotated[str, Field(pattern=_VERSION.pattern)]
    decision_time: datetime
    as_of_date: date
    history_start_date: date
    quality_status: QualityStatus
    symbols: Annotated[tuple[Symbol, ...], Field(min_length=1)]
    symbol_metrics: tuple[SymbolRiskMetric, ...]
    pair_correlations: tuple[PairCorrelation, ...]
    clusters: Annotated[tuple[CorrelationCluster, ...], Field(min_length=1)]
    warnings: tuple[WarningCode, ...]

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="decision_time")

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if self.policy_sha256 != self.policy.policy_sha256:
            raise ValueError("policy_sha256 does not match the embedded policy")
        if self.input_policy_version not in SUPPORTED_ADJUSTED_RETURN_POLICIES:
            raise ValueError("input adjusted-return policy version is invalid")
        if self.as_of_date >= self.decision_time.astimezone(_SHANGHAI).date():
            raise ValueError("risk as_of_date must strictly predate the decision date")
        if self.history_start_date > self.as_of_date:
            raise ValueError("risk history cannot start after as_of_date")
        if self.quality_status not in {QualityStatus.GREEN, QualityStatus.AMBER}:
            raise ValueError("risk input quality must be GREEN or AMBER")
        if self.symbols != tuple(sorted(set(self.symbols))):
            raise ValueError("risk symbols must be sorted and unique")
        if tuple(item.symbol for item in self.symbol_metrics) != self.symbols:
            raise ValueError("symbol metrics must exactly cover the risk symbol scope")

        expected_pair_keys = tuple(combinations(self.symbols, 2))
        actual_pair_keys = tuple(
            (item.left_symbol, item.right_symbol) for item in self.pair_correlations
        )
        if actual_pair_keys != expected_pair_keys:
            raise ValueError("pair correlations must exactly cover canonical symbol pairs")
        for pair in self.pair_correlations:
            if pair.status is PairCorrelationStatus.AVAILABLE:
                if pair.overlap_count < self.policy.minimum_pair_overlap:
                    raise ValueError("available correlation has insufficient overlap")
                expected_edge = pair.correlation >= (  # type: ignore[operator]
                    self.policy.positive_correlation_threshold
                )
                if pair.positive_threshold_edge is not expected_edge:
                    raise ValueError("pair graph edge differs from policy threshold")
            elif (
                pair.status is PairCorrelationStatus.INSUFFICIENT_OVERLAP
                and pair.overlap_count >= self.policy.minimum_pair_overlap
            ):
                raise ValueError("pair with sufficient overlap has the wrong status")
            elif (
                pair.status is PairCorrelationStatus.UNDEFINED_ZERO_VARIANCE
                and pair.overlap_count < self.policy.minimum_pair_overlap
            ):
                raise ValueError("zero-variance status requires sufficient overlap")

        expected_unresolved = _expected_unresolved_symbols(
            symbols=self.symbols,
            metrics=self.symbol_metrics,
            pairs=self.pair_correlations,
            policy=self.policy,
        )
        metric_unresolved = {
            item.symbol for item in self.symbol_metrics if not item.correlation_resolved
        }
        if metric_unresolved != expected_unresolved:
            raise ValueError("symbol correlation readiness differs from visible evidence")

        expected_clusters = _build_clusters(
            self.symbols,
            self.pair_correlations,
            unresolved_symbols=expected_unresolved,
        )
        if self.clusters != expected_clusters:
            raise ValueError("correlation clusters differ from the deterministic graph")
        cluster_by_symbol = {
            symbol: cluster.cluster_id for cluster in self.clusters for symbol in cluster.symbols
        }
        if set(cluster_by_symbol) != set(self.symbols):
            raise ValueError("correlation clusters must partition the symbol scope")
        if any(
            metric.cluster_id != cluster_by_symbol[metric.symbol] for metric in self.symbol_metrics
        ):
            raise ValueError("symbol metric cluster IDs do not match the partition")
        for metric in self.symbol_metrics:
            expected_available = metric.observation_count >= self.policy.minimum_symbol_observations
            if metric.risk_metrics_available is not expected_available:
                raise ValueError("risk metric availability differs from policy minimum")

        expected_warnings = _result_warnings(
            quality_status=self.quality_status,
            metrics=self.symbol_metrics,
            pairs=self.pair_correlations,
            unresolved_symbols=expected_unresolved,
        )
        if self.warnings != expected_warnings:
            raise ValueError("risk warnings differ from the visible evidence")
        expected_id = _content_hash(
            "portfolio-risk-result.v1",
            self.model_dump(mode="python", exclude={"risk_id"}, exclude_none=False),
        )
        if self.risk_id != expected_id:
            raise ValueError("risk_id does not match canonical result content")
        return self

    def require_integrity(self) -> None:
        """Reject reconstructed or copied-and-mutated risk evidence.

        Public hashes make a result content-addressed, but they are not a factory
        provenance proof: a caller can change the metrics and recompute ``risk_id``.
        The private seal is attached only by ``calculate_portfolio_risk`` and is
        deliberately excluded from serialization.  P9 may later add a trusted
        rehydration boundary; P8 accepts only the in-process factory product.
        """

        payload = self.model_dump(mode="python", exclude_none=False)
        registration = _RISK_FACTORY_REGISTRY.get(id(self))
        expected_seal = _content_hash("portfolio-risk-factory-seal.v1", payload)
        if (
            registration is None
            or registration[0]() is not self
            or registration[1] != expected_seal
        ):
            raise PortfolioRiskIntegrityError(
                "portfolio risk is not an intact factory-produced result"
            )
        try:
            canonical = PortfolioRiskResult.model_validate(payload, strict=True)
        except (ValidationError, TypeError, ValueError) as error:
            raise PortfolioRiskIntegrityError(
                "portfolio risk failed defensive validation"
            ) from error
        if canonical.model_dump(mode="python", exclude_none=False) != payload:
            raise PortfolioRiskIntegrityError(
                "portfolio risk is not in canonical validated form"
            )


def _register_portfolio_risk_result(result: PortfolioRiskResult) -> None:
    """Register only the exact object returned by the deterministic factory."""

    key = id(result)

    def discard(reference: ReferenceType[PortfolioRiskResult]) -> None:
        registered = _RISK_FACTORY_REGISTRY.get(key)
        if registered is not None and registered[0] is reference:
            _RISK_FACTORY_REGISTRY.pop(key, None)

    reference = ref(result, discard)
    seal = _content_hash(
        "portfolio-risk-factory-seal.v1",
        result.model_dump(mode="python", exclude_none=False),
    )
    _RISK_FACTORY_REGISTRY[key] = (reference, seal)


def calculate_portfolio_risk(
    adjusted_returns: AdjustedDailyReturnBatch,
    *,
    policy: PortfolioRiskPolicy,
) -> PortfolioRiskResult:
    """Calculate bounded trailing risk and deterministic correlation clusters."""

    canonical_policy = _canonical_policy(policy)
    batch = _require_adjusted_return_batch(adjusted_returns)
    try:
        with localcontext(_RISK_CONTEXT):
            return _calculate_portfolio_risk_fixed(batch, policy=canonical_policy)
    except PortfolioRiskError:
        raise
    except (DecimalException, OverflowError, ValidationError, TypeError, ValueError) as error:
        raise PortfolioRiskIntegrityError(
            "portfolio risk calculation violated its deterministic contract"
        ) from error


def _calculate_portfolio_risk_fixed(
    batch: AdjustedDailyReturnBatch,
    *,
    policy: PortfolioRiskPolicy,
) -> PortfolioRiskResult:
    rows = batch.table.to_pylist()
    present_symbols = tuple(sorted({str(row["symbol"]) for row in rows}))
    symbols = batch.symbols if batch.symbols is not None else present_symbols
    if not symbols:
        raise PortfolioRiskIntegrityError("risk calculation requires a non-empty symbol scope")

    returns_by_symbol: dict[str, list[tuple[date, Decimal]]] = {symbol: [] for symbol in symbols}
    for row in rows:
        symbol = str(row["symbol"])
        if symbol not in returns_by_symbol:
            raise PortfolioRiskIntegrityError("adjusted-return row escapes the symbol scope")
        if row["return_status"] != AdjustedReturnStatus.OK.value:
            continue
        trade_date = row["trade_date"]
        value = row["factor_adjusted_close_return"]
        if type(trade_date) is not date:
            raise PortfolioRiskIntegrityError("return trade_date must be an exact date")
        if not isinstance(value, Decimal) or not value.is_finite() or value < _NEGATIVE_ONE:
            raise PortfolioRiskIntegrityError(
                "usable adjusted returns must be finite Decimals no lower than -1"
            )
        returns_by_symbol[symbol].append((trade_date, value))

    trailing: dict[str, tuple[tuple[date, Decimal], ...]] = {}
    metric_values: dict[str, tuple[Decimal, Decimal, Decimal] | None] = {}
    for symbol in symbols:
        observations = tuple(returns_by_symbol[symbol][-policy.lookback_sessions :])
        trailing[symbol] = observations
        metric_values[symbol] = (
            _risk_statistics(observations, policy=policy)
            if len(observations) >= policy.minimum_symbol_observations
            else None
        )

    pairs = tuple(
        _pair_correlation(left, right, trailing=trailing, policy=policy)
        for left, right in combinations(symbols, 2)
    )
    unresolved = _expected_unresolved_from_counts_and_pairs(
        symbols=symbols,
        observation_counts={symbol: len(trailing[symbol]) for symbol in symbols},
        pairs=pairs,
        policy=policy,
    )
    clusters = _build_clusters(symbols, pairs, unresolved_symbols=unresolved)
    cluster_by_symbol = {
        symbol: cluster.cluster_id for cluster in clusters for symbol in cluster.symbols
    }

    metrics = tuple(
        _symbol_metric(
            symbol,
            observations=trailing[symbol],
            values=metric_values[symbol],
            correlation_resolved=symbol not in unresolved,
            cluster_id=cluster_by_symbol[symbol],
        )
        for symbol in symbols
    )
    warnings = _result_warnings(
        quality_status=batch.quality_status,
        metrics=metrics,
        pairs=pairs,
        unresolved_symbols=unresolved,
    )
    fields: dict[str, object] = {
        "schema_version": PORTFOLIO_RISK_RESULT_SCHEMA_VERSION,
        "policy": policy,
        "policy_sha256": policy.policy_sha256,
        "input_content_sha256": _batch_content_sha256(batch),
        "stock_discovery_projection_sha256": _stock_discovery_projection_sha256(
            batch.table.to_pylist()
        ),
        "input_policy_version": batch.policy_version,
        "decision_time": batch.decision_time,
        "as_of_date": batch.end_date,
        "history_start_date": batch.output_start_date,
        "quality_status": batch.quality_status,
        "symbols": symbols,
        "symbol_metrics": metrics,
        "pair_correlations": pairs,
        "clusters": clusters,
        "warnings": warnings,
    }
    risk_id = _content_hash("portfolio-risk-result.v1", fields)
    result = PortfolioRiskResult(risk_id=risk_id, **fields)  # type: ignore[arg-type]
    _register_portfolio_risk_result(result)
    return result


def _canonical_policy(value: object) -> PortfolioRiskPolicy:
    if type(value) is not PortfolioRiskPolicy:
        raise TypeError("policy must be a PortfolioRiskPolicy")
    try:
        canonical = PortfolioRiskPolicy.model_validate(
            value.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as error:
        raise PortfolioRiskIntegrityError(
            "portfolio risk policy failed defensive validation"
        ) from error
    if canonical != value:
        raise PortfolioRiskIntegrityError(
            "portfolio risk policy is not in canonical validated form"
        )
    return canonical


def _require_adjusted_return_batch(value: object) -> AdjustedDailyReturnBatch:
    if type(value) is not AdjustedDailyReturnBatch:
        raise TypeError("adjusted_returns must be a factory-produced AdjustedDailyReturnBatch")
    batch = value
    try:
        if batch.policy_version not in SUPPORTED_ADJUSTED_RETURN_POLICIES:
            raise PortfolioRiskIntegrityError("adjusted-return policy version is invalid")
        decision_time = _aware_utc(batch.decision_time, field_name="decision_time")
        if batch.decision_time != decision_time:
            raise PortfolioRiskIntegrityError("batch decision_time is not canonical UTC")
        if any(
            type(item) is not date
            for item in (
                batch.history_start_date,
                batch.output_start_date,
                batch.end_date,
            )
        ) or not (batch.history_start_date <= batch.output_start_date <= batch.end_date):
            raise PortfolioRiskIntegrityError("adjusted-return date scope is invalid")
        if batch.end_date >= decision_time.astimezone(_SHANGHAI).date():
            raise PortfolioRiskIntegrityError(
                "portfolio risk input must end before the Shanghai decision date"
            )
        if batch.symbols is not None and (
            type(batch.symbols) is not tuple
            or any(
                type(symbol) is not str or _SYMBOL.fullmatch(symbol) is None
                for symbol in batch.symbols
            )
            or batch.symbols != tuple(sorted(set(batch.symbols)))
        ):
            raise PortfolioRiskIntegrityError("adjusted-return symbol scope is invalid")
        daily_quality = _require_attestation(
            batch.daily_bar_attestation,
            dataset=DatasetName.DAILY_BAR,
            decision_time=decision_time,
            canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
            minimum_projected_rows=batch.table.num_rows,
        )
        factor_quality = _require_attestation(
            batch.adjustment_factor_attestation,
            dataset=DatasetName.ADJUSTMENT_FACTOR,
            decision_time=decision_time,
            canonical_schema_fingerprint=ADJUSTMENT_FACTOR_SPEC.schema_fingerprint,
            minimum_projected_rows=batch.table.num_rows,
        )
        expected_quality = max(
            (daily_quality, factor_quality),
            key=_QUALITY_RANK.__getitem__,
        )
        if batch.quality_status is not expected_quality:
            raise PortfolioRiskIntegrityError("adjusted-return quality was tampered")
        _validate_output_table(
            batch.table,
            history_start_date=batch.history_start_date,
            output_start_date=batch.output_start_date,
            end_date=batch.end_date,
            symbols=batch.symbols,
            decision_time=decision_time,
            policy_version=batch.policy_version,
        )
    except PortfolioRiskError:
        raise
    except (AdjustedDailyReturnError, AttributeError, TypeError, ValueError) as error:
        raise PortfolioRiskIntegrityError(
            "adjusted-return batch failed defensive integrity validation"
        ) from error
    return batch


def _risk_statistics(
    observations: tuple[tuple[date, Decimal], ...],
    *,
    policy: PortfolioRiskPolicy,
) -> tuple[Decimal, Decimal, Decimal]:
    count = len(observations)
    if count < 2:
        raise PortfolioRiskIntegrityError("risk statistics require two observations")
    values = tuple(item[1] for item in observations)
    mean = sum(values, _ZERO) / Decimal(count)
    variance = sum(((value - mean) ** 2 for value in values), _ZERO) / Decimal(count - 1)
    annualized_volatility = (variance * policy.annualization_sessions).sqrt()
    downside_variance = sum(
        ((min(value, _ZERO)) ** 2 for value in values),
        _ZERO,
    ) / Decimal(count)
    annualized_downside = (downside_variance * policy.annualization_sessions).sqrt()

    wealth = _ONE
    peak = _ONE
    maximum_drawdown = _ZERO
    for value in values:
        wealth *= _ONE + value
        if wealth > peak:
            peak = wealth
        drawdown = wealth / peak - _ONE
        if drawdown < maximum_drawdown:
            maximum_drawdown = drawdown
    return (
        _quantize(annualized_volatility, policy.metric_quantum),
        _quantize(annualized_downside, policy.metric_quantum),
        _quantize(maximum_drawdown, policy.metric_quantum),
    )


def _pair_correlation(
    left: str,
    right: str,
    *,
    trailing: Mapping[str, tuple[tuple[date, Decimal], ...]],
    policy: PortfolioRiskPolicy,
) -> PairCorrelation:
    left_by_date = dict(trailing[left])
    right_by_date = dict(trailing[right])
    overlap_dates = tuple(sorted(set(left_by_date) & set(right_by_date)))
    count = len(overlap_dates)
    start = overlap_dates[0] if overlap_dates else None
    end = overlap_dates[-1] if overlap_dates else None
    if count < policy.minimum_pair_overlap:
        return PairCorrelation(
            left_symbol=left,
            right_symbol=right,
            overlap_count=count,
            overlap_start_date=start,
            overlap_end_date=end,
            status=PairCorrelationStatus.INSUFFICIENT_OVERLAP,
            correlation=None,
            positive_threshold_edge=False,
        )

    left_values = tuple(left_by_date[item] for item in overlap_dates)
    right_values = tuple(right_by_date[item] for item in overlap_dates)
    left_mean = sum(left_values, _ZERO) / Decimal(count)
    right_mean = sum(right_values, _ZERO) / Decimal(count)
    left_deltas = tuple(item - left_mean for item in left_values)
    right_deltas = tuple(item - right_mean for item in right_values)
    left_sum_squares = sum((item**2 for item in left_deltas), _ZERO)
    right_sum_squares = sum((item**2 for item in right_deltas), _ZERO)
    if left_sum_squares == _ZERO or right_sum_squares == _ZERO:
        return PairCorrelation(
            left_symbol=left,
            right_symbol=right,
            overlap_count=count,
            overlap_start_date=start,
            overlap_end_date=end,
            status=PairCorrelationStatus.UNDEFINED_ZERO_VARIANCE,
            correlation=None,
            positive_threshold_edge=False,
        )

    covariance_numerator = sum(
        (
            left_delta * right_delta
            for left_delta, right_delta in zip(
                left_deltas,
                right_deltas,
                strict=True,
            )
        ),
        _ZERO,
    )
    denominator = (left_sum_squares * right_sum_squares).sqrt()
    raw_correlation = covariance_numerator / denominator
    raw_correlation = max(_NEGATIVE_ONE, min(_ONE, raw_correlation))
    correlation = _quantize(raw_correlation, policy.metric_quantum)
    return PairCorrelation(
        left_symbol=left,
        right_symbol=right,
        overlap_count=count,
        overlap_start_date=start,
        overlap_end_date=end,
        status=PairCorrelationStatus.AVAILABLE,
        correlation=correlation,
        positive_threshold_edge=(correlation >= policy.positive_correlation_threshold),
    )


def _symbol_metric(
    symbol: str,
    *,
    observations: tuple[tuple[date, Decimal], ...],
    values: tuple[Decimal, Decimal, Decimal] | None,
    correlation_resolved: bool,
    cluster_id: str,
) -> SymbolRiskMetric:
    start = observations[0][0] if observations else None
    end = observations[-1][0] if observations else None
    volatility, downside, drawdown = values or (None, None, None)
    return SymbolRiskMetric(
        symbol=symbol,
        observation_count=len(observations),
        observed_start_date=start,
        observed_end_date=end,
        risk_metrics_available=values is not None,
        annualized_volatility=volatility,
        annualized_downside_volatility=downside,
        maximum_drawdown=drawdown,
        correlation_resolved=correlation_resolved,
        cluster_id=cluster_id,
    )


def _expected_unresolved_symbols(
    *,
    symbols: tuple[str, ...],
    metrics: tuple[SymbolRiskMetric, ...],
    pairs: tuple[PairCorrelation, ...],
    policy: PortfolioRiskPolicy,
) -> set[str]:
    return _expected_unresolved_from_counts_and_pairs(
        symbols=symbols,
        observation_counts={item.symbol: item.observation_count for item in metrics},
        pairs=pairs,
        policy=policy,
    )


def _expected_unresolved_from_counts_and_pairs(
    *,
    symbols: tuple[str, ...],
    observation_counts: Mapping[str, int],
    pairs: tuple[PairCorrelation, ...],
    policy: PortfolioRiskPolicy,
) -> set[str]:
    unresolved = {
        symbol
        for symbol in symbols
        if observation_counts[symbol] < policy.minimum_symbol_observations
    }
    initially_resolved = set(symbols) - unresolved
    for pair in pairs:
        if (
            pair.left_symbol in initially_resolved
            and pair.right_symbol in initially_resolved
            and pair.status is not PairCorrelationStatus.AVAILABLE
        ):
            unresolved.update((pair.left_symbol, pair.right_symbol))

    # A known positive edge into the unresolved bucket must not be split across
    # two cap groups. Propagate transitively so a thin-history constituent
    # cannot let an otherwise correlated component evade a cluster limit.
    changed = True
    while changed:
        changed = False
        for pair in pairs:
            if not pair.positive_threshold_edge:
                continue
            endpoints = {pair.left_symbol, pair.right_symbol}
            if endpoints & unresolved and not endpoints <= unresolved:
                unresolved.update(endpoints)
                changed = True
    return unresolved


def _build_clusters(
    symbols: tuple[str, ...],
    pairs: tuple[PairCorrelation, ...],
    *,
    unresolved_symbols: set[str],
) -> tuple[CorrelationCluster, ...]:
    resolved = tuple(symbol for symbol in symbols if symbol not in unresolved_symbols)
    adjacency: dict[str, set[str]] = {symbol: set() for symbol in resolved}
    for pair in pairs:
        if (
            pair.positive_threshold_edge
            and pair.left_symbol in adjacency
            and pair.right_symbol in adjacency
        ):
            adjacency[pair.left_symbol].add(pair.right_symbol)
            adjacency[pair.right_symbol].add(pair.left_symbol)

    components: list[tuple[str, ...]] = []
    unseen = set(resolved)
    while unseen:
        start = min(unseen)
        stack = [start]
        component: set[str] = set()
        while stack:
            symbol = stack.pop()
            if symbol in component:
                continue
            component.add(symbol)
            unseen.discard(symbol)
            stack.extend(sorted(adjacency[symbol] - component, reverse=True))
        components.append(tuple(sorted(component)))

    clusters: list[CorrelationCluster] = []
    if unresolved_symbols:
        clusters.append(
            CorrelationCluster(
                cluster_id=UNRESOLVED_CORRELATION_CLUSTER_ID,
                symbols=tuple(sorted(unresolved_symbols)),
                unresolved=True,
            )
        )
    clusters.extend(
        CorrelationCluster(
            cluster_id=_resolved_cluster_id(component),
            symbols=component,
            unresolved=False,
        )
        for component in sorted(components)
    )
    return tuple(clusters)


def _resolved_cluster_id(symbols: tuple[str, ...]) -> str:
    return _content_hash(
        "portfolio-risk-correlation-cluster.v1",
        {"symbols": symbols},
    )


def _result_warnings(
    *,
    quality_status: QualityStatus,
    metrics: tuple[SymbolRiskMetric, ...],
    pairs: tuple[PairCorrelation, ...],
    unresolved_symbols: set[str],
) -> tuple[str, ...]:
    warnings: set[str] = set()
    if quality_status is QualityStatus.AMBER:
        warnings.add("INPUT_QUALITY_AMBER")
    if any(not item.risk_metrics_available for item in metrics):
        warnings.add("INSUFFICIENT_RISK_OBSERVATIONS")
    if any(item.status is PairCorrelationStatus.INSUFFICIENT_OVERLAP for item in pairs):
        warnings.add("INSUFFICIENT_PAIR_OVERLAP")
    if any(item.status is PairCorrelationStatus.UNDEFINED_ZERO_VARIANCE for item in pairs):
        warnings.add("UNDEFINED_ZERO_VARIANCE_CORRELATION")
    if unresolved_symbols:
        warnings.add("UNRESOLVED_CORRELATION")
    return tuple(sorted(warnings))


def _quantize(value: Decimal, quantum: Decimal) -> Decimal:
    rounded = value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return _ZERO if rounded == _ZERO else rounded


def _explicit_decimal(value: object, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{field_name} must be an explicit Decimal")
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite")
    return value


def _aware_utc(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _batch_content_sha256(batch: AdjustedDailyReturnBatch) -> str:
    return _content_hash(
        "portfolio-risk-adjusted-return-input.v1",
        {
            "policy_version": batch.policy_version,
            "decision_time": batch.decision_time,
            "history_start_date": batch.history_start_date,
            "output_start_date": batch.output_start_date,
            "end_date": batch.end_date,
            "symbols": batch.symbols,
            "daily_bar_attestation": _attestation_payload(batch.daily_bar_attestation),
            "adjustment_factor_attestation": _attestation_payload(
                batch.adjustment_factor_attestation
            ),
            "rows": batch.table.to_pylist(),
        },
    )


def _stock_discovery_projection_sha256(rows: object) -> str:
    """Reproduce the P5 projection identity without importing the decision layer."""

    encoded = json.dumps(
        _stock_discovery_jsonable(rows),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("ascii")
    return hashlib.sha256(
        b"stock-discovery-adjusted-return-projection.v1\0" + encoded
    ).hexdigest()


def _stock_discovery_jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise PortfolioRiskIntegrityError(
                "non-finite Decimal cannot enter the P5-compatible projection hash"
            )
        return format(value, "f")
    if isinstance(value, datetime):
        return _aware_utc(
            value,
            field_name="P5-compatible hashed datetime",
        ).isoformat().replace("+00:00", "Z")
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, Mapping):
        return {
            str(key): _stock_discovery_jsonable(item)
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_stock_discovery_jsonable(item) for item in value]
    if value is None or type(value) in {str, int, bool}:
        return value
    raise PortfolioRiskIntegrityError(
        f"unsupported P5-compatible hash value: {type(value).__name__}"
    )


def _attestation_payload(value: Any) -> dict[str, object]:
    payload: dict[str, object] = {
        "dataset": value.dataset,
        "canonical_schema_fingerprint": value.canonical_schema_fingerprint,
        "commit_created_at": value.commit_created_at,
        "decision_time": value.decision_time,
        "projected_row_count": value.projected_row_count,
        "effective_quality_status": value.effective_quality_status,
    }
    for name in (
        "dataset_version",
        "dataset_content_hash",
        "head_row_count",
        "commit_status",
        "partition_status",
        "batch_status",
        "reconciliation_status",
        "effective_status",
    ):
        if hasattr(value, name):
            payload[name] = getattr(value, name)
    reference = getattr(value, "reference", None)
    if reference is not None:
        payload["reference"] = {
            "path": reference.path,
            "sha256": reference.sha256,
        }
    return payload


def _content_hash(domain: str, payload: object) -> str:
    return hashlib.sha256(
        domain.encode("ascii") + b"\0" + _canonical_json_bytes(payload)
    ).hexdigest()


def _canonical_json_bytes(payload: object) -> bytes:
    return json.dumps(
        _jsonable(payload),
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _jsonable(value: object) -> object:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise PortfolioRiskIntegrityError("non-finite Decimal cannot be hashed")
        sign, digits, exponent = value.as_tuple()
        if not isinstance(exponent, int):
            raise PortfolioRiskIntegrityError("finite Decimal exponent must be integral")
        canonical_digits = list(digits)
        canonical_exponent = exponent
        if value == _ZERO:
            sign = 0
            canonical_digits = [0]
            canonical_exponent = 0
        else:
            while canonical_digits[-1] == 0:
                canonical_digits.pop()
                canonical_exponent += 1
        return {
            "__decimal__": {
                "sign": sign,
                "digits": canonical_digits,
                "exponent": canonical_exponent,
            }
        }
    if isinstance(value, datetime):
        return {
            "__datetime_utc__": _aware_utc(
                value,
                field_name="hashed datetime",
            )
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        }
    if type(value) is date:
        return {"__date__": value.isoformat()}
    if isinstance(value, BaseModel):
        return _jsonable(value.model_dump(mode="python", exclude_none=False))
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            raise PortfolioRiskIntegrityError("canonical mappings require string keys")
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    raise PortfolioRiskIntegrityError(f"unsupported canonical hash value: {type(value)!r}")


__all__ = [
    "PORTFOLIO_RISK_POLICY_SCHEMA_VERSION",
    "PORTFOLIO_RISK_RESULT_SCHEMA_VERSION",
    "UNRESOLVED_CORRELATION_CLUSTER_ID",
    "CorrelationCluster",
    "PairCorrelation",
    "PairCorrelationStatus",
    "PortfolioRiskError",
    "PortfolioRiskIntegrityError",
    "PortfolioRiskPolicy",
    "PortfolioRiskResult",
    "SymbolRiskMetric",
    "calculate_portfolio_risk",
]
