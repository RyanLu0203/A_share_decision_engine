"""Pure, dependency-light out-of-sample forecast metrics.

The functions in this module deliberately operate on already materialised OOS
rows.  They neither fit a model nor infer a training base rate, which keeps the
evaluation boundary auditable and prevents a test-period base rate leak.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date
from enum import StrEnum
from statistics import fmean
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator


class ForecastMetricError(ValueError):
    """Raised when OOS metric inputs are incomplete or internally inconsistent."""


class _StrictMetricModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )


FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]
Probability = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]


class ForecastEventTarget(StrEnum):
    """Independent binary event whose probability is being evaluated."""

    UPSIDE = "UPSIDE"
    DOWNSIDE = "DOWNSIDE"


class RidgeRankingDirection(StrEnum):
    """Closed V1 portfolio direction for the continuous Ridge baseline."""

    HIGHER_EXPECTED_EXCESS_RETURN = "HIGHER_EXPECTED_EXCESS_RETURN"


class ProbabilityOutcome(_StrictMetricModel):
    """One untouched event probability and independent Ridge score with its outcome."""

    schema_version: Literal["forecast-probability-outcome.v1"] = (
        "forecast-probability-outcome.v1"
    )
    prediction_id: Annotated[str, Field(min_length=1)]
    fold_id: Annotated[str, Field(min_length=1)]
    session_date: date
    symbol: Annotated[str, Field(min_length=1)]
    target: Literal["UPSIDE", "DOWNSIDE"]
    calibrated_probability: Probability
    naive_train_probability: Probability
    expected_excess_return: FiniteFloat
    ranking_direction: Literal["HIGHER_EXPECTED_EXCESS_RETURN"] = (
        "HIGHER_EXPECTED_EXCESS_RETURN"
    )
    outcome: StrictBool
    realized_excess_return: FiniteFloat


class ReliabilityBin(_StrictMetricModel):
    schema_version: Literal["forecast-reliability-bin.v1"] = (
        "forecast-reliability-bin.v1"
    )
    index: Annotated[int, Field(ge=0)]
    lower_bound: Probability
    upper_bound: Probability
    includes_upper_bound: StrictBool
    count: Annotated[int, Field(ge=0)]
    mean_probability: Probability | None
    event_rate: Probability | None
    absolute_gap: Probability | None

    @model_validator(mode="after")
    def validate_bounds_and_empty_state(self) -> Self:
        if self.upper_bound <= self.lower_bound:
            raise ValueError("reliability bin upper_bound must exceed lower_bound")
        values = (self.mean_probability, self.event_rate, self.absolute_gap)
        if self.count == 0 and any(value is not None for value in values):
            raise ValueError("empty reliability bins must not contain derived values")
        if self.count > 0 and any(value is None for value in values):
            raise ValueError("non-empty reliability bins require all derived values")
        return self


class ProbabilityMetricSummary(_StrictMetricModel):
    """Reconstructable event-probability and Ridge-ranking OOS diagnostics."""

    schema_version: Literal["forecast-probability-metrics.v1"] = (
        "forecast-probability-metrics.v1"
    )
    row_count: Annotated[int, Field(gt=0)]
    positive_count: Annotated[int, Field(ge=0)]
    negative_count: Annotated[int, Field(ge=0)]
    session_count: Annotated[int, Field(gt=0)]
    target: Literal["UPSIDE", "DOWNSIDE"]
    ranking_direction: Literal["HIGHER_EXPECTED_EXCESS_RETURN"] = (
        "HIGHER_EXPECTED_EXCESS_RETURN"
    )
    brier_score: Probability
    naive_brier_score: Probability
    brier_improvement: FiniteFloat
    log_loss: Annotated[float, Field(ge=0.0, allow_inf_nan=False)]
    naive_log_loss: Annotated[float, Field(ge=0.0, allow_inf_nan=False)]
    log_loss_improvement: FiniteFloat
    expected_calibration_error: Probability
    maximum_calibration_error: Probability
    reliability_bins: tuple[ReliabilityBin, ...]
    precision_at_k: Probability
    mean_daily_base_rate_at_k: Probability
    precision_lift_at_k: FiniteFloat
    mean_daily_rank_ic: Annotated[float, Field(ge=-1.0, le=1.0, allow_inf_nan=False)]
    positive_rank_ic_session_fraction: Probability
    mean_cost_adjusted_top_k_excess_return: FiniteFloat
    top_k: Annotated[int, Field(gt=0)]
    estimated_round_trip_cost_bps: Annotated[float, Field(ge=0.0, allow_inf_nan=False)]

    @field_validator("reliability_bins")
    @classmethod
    def validate_reliability_bins(
        cls,
        value: tuple[ReliabilityBin, ...],
    ) -> tuple[ReliabilityBin, ...]:
        if not value:
            raise ValueError("reliability_bins must not be empty")
        if tuple(item.index for item in value) != tuple(range(len(value))):
            raise ValueError("reliability bins must use contiguous ordered indexes")
        return value

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        if self.positive_count + self.negative_count != self.row_count:
            raise ValueError("positive and negative counts must reconstruct row_count")
        if self.session_count > self.row_count:
            raise ValueError("session_count cannot exceed row_count")
        if sum(item.count for item in self.reliability_bins) != self.row_count:
            raise ValueError("reliability bins must reconstruct row_count")
        if not _close(
            self.brier_improvement,
            self.naive_brier_score - self.brier_score,
        ):
            raise ValueError("brier improvement must reconstruct from its scores")
        if not _close(
            self.log_loss_improvement,
            self.naive_log_loss - self.log_loss,
        ):
            raise ValueError("log-loss improvement must reconstruct from its scores")

        bin_count = len(self.reliability_bins)
        weighted_gap = 0.0
        maximum_gap = 0.0
        for index, item in enumerate(self.reliability_bins):
            expected_lower = index / bin_count
            expected_upper = (index + 1) / bin_count
            if not _close(item.lower_bound, expected_lower) or not _close(
                item.upper_bound,
                expected_upper,
            ):
                raise ValueError("reliability bins must use fixed-width boundaries")
            if item.includes_upper_bound is not (index == bin_count - 1):
                raise ValueError("only the final reliability bin may include its upper bound")
            if item.count == 0:
                continue
            assert item.mean_probability is not None
            assert item.event_rate is not None
            assert item.absolute_gap is not None
            in_bin = item.lower_bound <= item.mean_probability and (
                item.mean_probability <= item.upper_bound
                if item.includes_upper_bound
                else item.mean_probability < item.upper_bound
            )
            if not in_bin:
                raise ValueError("reliability-bin mean probability escapes its boundaries")
            if not _close(
                item.absolute_gap,
                abs(item.mean_probability - item.event_rate),
            ):
                raise ValueError("reliability-bin gap must reconstruct from its means")
            weighted_gap += item.count * item.absolute_gap
            maximum_gap = max(maximum_gap, item.absolute_gap)
        if not _close(self.expected_calibration_error, weighted_gap / self.row_count):
            raise ValueError("ECE must reconstruct from the reliability bins")
        if not _close(self.maximum_calibration_error, maximum_gap):
            raise ValueError("maximum calibration error must reconstruct from the bins")

        expected_lift = (
            self.precision_at_k / self.mean_daily_base_rate_at_k
            if self.mean_daily_base_rate_at_k > 0.0
            else 0.0
        )
        if not _close(self.precision_lift_at_k, expected_lift):
            raise ValueError("precision lift must reconstruct from precision and base rate")
        return self


def evaluate_probability_outcomes(
    rows: tuple[ProbabilityOutcome, ...],
    *,
    bin_count: int,
    top_k: int,
    estimated_round_trip_cost_bps: float,
    log_loss_epsilon: float = 1e-15,
) -> ProbabilityMetricSummary:
    """Compute deterministic OOS metrics from bound prediction/outcome rows."""

    if not rows:
        raise ForecastMetricError("probability outcomes must not be empty")
    if bin_count < 2:
        raise ForecastMetricError("bin_count must be at least 2")
    if top_k <= 0:
        raise ForecastMetricError("top_k must be positive")
    if not math.isfinite(estimated_round_trip_cost_bps) or estimated_round_trip_cost_bps < 0:
        raise ForecastMetricError("estimated_round_trip_cost_bps must be finite and nonnegative")
    if not math.isfinite(log_loss_epsilon) or not 0 < log_loss_epsilon < 0.5:
        raise ForecastMetricError("log_loss_epsilon must be between 0 and 0.5")

    canonical_rows = tuple(_defensively_validate_outcome(row) for row in rows)
    targets = {row.target for row in canonical_rows}
    if len(targets) != 1:
        raise ForecastMetricError("one metric summary requires one independent event target")
    ranking_directions = {row.ranking_direction for row in canonical_rows}
    if ranking_directions != {"HIGHER_EXPECTED_EXCESS_RETURN"}:
        raise ForecastMetricError("Forecast V1 supports only high-Ridge-score long ranking")

    prediction_ids = [row.prediction_id for row in canonical_rows]
    if len(prediction_ids) != len(set(prediction_ids)):
        raise ForecastMetricError("prediction_id values must be unique")
    semantic_keys = [
        (row.fold_id, row.session_date, row.symbol)
        for row in canonical_rows
    ]
    if len(semantic_keys) != len(set(semantic_keys)):
        raise ForecastMetricError("fold/session/symbol outcome identities must be unique")

    actual = [1.0 if row.outcome else 0.0 for row in canonical_rows]
    predicted = [row.calibrated_probability for row in canonical_rows]
    naive = [row.naive_train_probability for row in canonical_rows]
    brier = fmean(
        (probability - target) ** 2
        for probability, target in zip(predicted, actual, strict=True)
    )
    naive_brier = fmean(
        (probability - target) ** 2
        for probability, target in zip(naive, actual, strict=True)
    )
    log_loss = _binary_log_loss(predicted, actual, epsilon=log_loss_epsilon)
    naive_log_loss = _binary_log_loss(naive, actual, epsilon=log_loss_epsilon)
    bins = _reliability_bins(predicted, actual, bin_count=bin_count)
    ece = sum(item.count * (item.absolute_gap or 0.0) for item in bins) / len(canonical_rows)
    maximum_calibration_error = max((item.absolute_gap or 0.0) for item in bins)

    grouped: dict[date, list[ProbabilityOutcome]] = defaultdict(list)
    for row in canonical_rows:
        grouped[row.session_date].append(row)

    daily_precision: list[float] = []
    daily_base_rate: list[float] = []
    daily_rank_ic: list[float] = []
    daily_net_return: list[float] = []
    cost_rate = estimated_round_trip_cost_bps / 10_000.0
    for session_rows in grouped.values():
        event_ranked = sorted(
            session_rows,
            key=lambda row: (-row.calibrated_probability, row.symbol, row.prediction_id),
        )
        event_selected = event_ranked[: min(top_k, len(event_ranked))]
        ridge_ranked = sorted(
            session_rows,
            key=lambda row: (-row.expected_excess_return, row.symbol, row.prediction_id),
        )
        ridge_selected = ridge_ranked[: min(top_k, len(ridge_ranked))]
        daily_precision.append(
            fmean(1.0 if row.outcome else 0.0 for row in event_selected)
        )
        daily_base_rate.append(fmean(1.0 if row.outcome else 0.0 for row in session_rows))
        daily_net_return.append(
            fmean(row.realized_excess_return - cost_rate for row in ridge_selected)
        )
        rank_ic = _spearman(
            [row.expected_excess_return for row in session_rows],
            [row.realized_excess_return for row in session_rows],
        )
        if rank_ic is not None:
            daily_rank_ic.append(rank_ic)

    mean_rank_ic = fmean(daily_rank_ic) if daily_rank_ic else 0.0
    positive_rank_fraction = (
        fmean(1.0 if value > 0.0 else 0.0 for value in daily_rank_ic)
        if daily_rank_ic
        else 0.0
    )
    precision = fmean(daily_precision)
    base_rate_at_k = fmean(daily_base_rate)
    precision_lift = precision / base_rate_at_k if base_rate_at_k > 0 else 0.0

    return ProbabilityMetricSummary(
        row_count=len(canonical_rows),
        positive_count=sum(row.outcome for row in canonical_rows),
        negative_count=sum(not row.outcome for row in canonical_rows),
        session_count=len(grouped),
        target=next(iter(targets)),
        ranking_direction="HIGHER_EXPECTED_EXCESS_RETURN",
        brier_score=brier,
        naive_brier_score=naive_brier,
        brier_improvement=naive_brier - brier,
        log_loss=log_loss,
        naive_log_loss=naive_log_loss,
        log_loss_improvement=naive_log_loss - log_loss,
        expected_calibration_error=ece,
        maximum_calibration_error=maximum_calibration_error,
        reliability_bins=bins,
        precision_at_k=precision,
        mean_daily_base_rate_at_k=base_rate_at_k,
        precision_lift_at_k=precision_lift,
        mean_daily_rank_ic=mean_rank_ic,
        positive_rank_ic_session_fraction=positive_rank_fraction,
        mean_cost_adjusted_top_k_excess_return=fmean(daily_net_return),
        top_k=top_k,
        estimated_round_trip_cost_bps=estimated_round_trip_cost_bps,
    )


def _defensively_validate_outcome(row: ProbabilityOutcome) -> ProbabilityOutcome:
    if type(row) is not ProbabilityOutcome:
        raise TypeError("rows must contain exact ProbabilityOutcome instances")
    try:
        canonical = ProbabilityOutcome.model_validate(
            row.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (TypeError, ValueError) as exc:
        raise ForecastMetricError("probability outcome failed defensive validation") from exc
    if canonical != row:
        raise ForecastMetricError("probability outcome is not canonical")
    return canonical


def _close(left: float, right: float) -> bool:
    return math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12)


def _binary_log_loss(
    probabilities: list[float],
    targets: list[float],
    *,
    epsilon: float,
) -> float:
    terms: list[float] = []
    for probability, target in zip(probabilities, targets, strict=True):
        bounded = min(max(probability, epsilon), 1.0 - epsilon)
        terms.append(-(target * math.log(bounded) + (1.0 - target) * math.log(1.0 - bounded)))
    return fmean(terms)


def _reliability_bins(
    probabilities: list[float],
    targets: list[float],
    *,
    bin_count: int,
) -> tuple[ReliabilityBin, ...]:
    members: list[list[tuple[float, float]]] = [[] for _ in range(bin_count)]
    for probability, target in zip(probabilities, targets, strict=True):
        index = min(int(probability * bin_count), bin_count - 1)
        members[index].append((probability, target))

    result: list[ReliabilityBin] = []
    for index, items in enumerate(members):
        lower = index / bin_count
        upper = (index + 1) / bin_count
        if items:
            mean_probability = fmean(item[0] for item in items)
            event_rate = fmean(item[1] for item in items)
            gap = abs(mean_probability - event_rate)
        else:
            mean_probability = None
            event_rate = None
            gap = None
        result.append(
            ReliabilityBin(
                index=index,
                lower_bound=lower,
                upper_bound=upper,
                includes_upper_bound=index == bin_count - 1,
                count=len(items),
                mean_probability=mean_probability,
                event_rate=event_rate,
                absolute_gap=gap,
            )
        )
    return tuple(result)


def _spearman(x_values: list[float], y_values: list[float]) -> float | None:
    if len(x_values) < 2 or len(x_values) != len(y_values):
        return None
    x_ranks = _average_ranks(x_values)
    y_ranks = _average_ranks(y_values)
    x_mean = fmean(x_ranks)
    y_mean = fmean(y_ranks)
    numerator = sum(
        (x_value - x_mean) * (y_value - y_mean)
        for x_value, y_value in zip(x_ranks, y_ranks, strict=True)
    )
    x_norm = math.sqrt(sum((value - x_mean) ** 2 for value in x_ranks))
    y_norm = math.sqrt(sum((value - y_mean) ** 2 for value in y_ranks))
    if x_norm == 0.0 or y_norm == 0.0:
        return None
    return numerator / (x_norm * y_norm)


def _average_ranks(values: list[float]) -> list[float]:
    ordered = sorted(enumerate(values), key=lambda item: (item[1], item[0]))
    ranks = [0.0] * len(values)
    start = 0
    while start < len(ordered):
        end = start + 1
        while end < len(ordered) and ordered[end][1] == ordered[start][1]:
            end += 1
        average_rank = (start + 1 + end) / 2.0
        for index, _ in ordered[start:end]:
            ranks[index] = average_rank
        start = end
    return ranks


__all__ = [
    "ForecastEventTarget",
    "ForecastMetricError",
    "ProbabilityMetricSummary",
    "ProbabilityOutcome",
    "ReliabilityBin",
    "RidgeRankingDirection",
    "evaluate_probability_outcomes",
]
