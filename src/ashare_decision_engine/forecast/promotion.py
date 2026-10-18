"""Fail-closed statistical and source promotion gates for Forecast V1."""

from __future__ import annotations

import hashlib
import json
import math
from enum import StrEnum
from statistics import fmean
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from ashare_decision_engine.config import ForecastPromotionConfig
from ashare_decision_engine.forecast.metrics import ProbabilityMetricSummary
from ashare_decision_engine.forecast.modeling import ModelFamily


class ForecastRegistryStatus(StrEnum):
    DISABLED = "DISABLED"
    PROMOTED = "PROMOTED"
    RETIRED = "RETIRED"


class _StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )


FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]
Probability = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]


class FoldPerformance(_StrictModel):
    schema_version: Literal["forecast-fold-performance.v1"] = (
        "forecast-fold-performance.v1"
    )
    fold_id: Annotated[str, Field(min_length=1)]
    row_count: Annotated[int, Field(gt=0)]
    brier_improvement: FiniteFloat
    log_loss_improvement: FiniteFloat


class PromotionAssessment(_StrictModel):
    """Evidence assessment whose current-stage effective status is always disabled."""

    schema_version: Literal["forecast-promotion-assessment.v1"] = (
        "forecast-promotion-assessment.v1"
    )
    assessment_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    model_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    model_family: ModelFamily
    source_readiness: Literal[
        "SYNTHETIC_VALIDATED",
        "RESEARCH_ONLY_DEGRADED",
        "TRUSTED_REAL_OOS",
    ]
    statistical_eligible: StrictBool
    source_eligible: StrictBool
    operational_eligible: StrictBool
    effective_status: Literal[ForecastRegistryStatus.DISABLED]
    execution_authorized: Literal[False] = False
    passed_criteria: tuple[str, ...]
    blockers: tuple[str, ...]
    label_coverage: Probability
    winning_fold_fraction: Probability
    maximum_single_fold_improvement_share: Probability
    challenger_brier_improvement_over_linear: FiniteFloat | None

    @model_validator(mode="after")
    def validate_identity_and_closed_boundary(self) -> Self:
        if self.source_eligible or self.operational_eligible:
            raise ValueError("Forecast V1 cannot be source- or operationally eligible")
        if self.effective_status is not ForecastRegistryStatus.DISABLED:
            raise ValueError("Forecast V1 assessments must remain disabled")
        if self.blockers != tuple(sorted(set(self.blockers))):
            raise ValueError("promotion blockers must be unique and sorted")
        if self.passed_criteria != tuple(sorted(set(self.passed_criteria))):
            raise ValueError("passed criteria must be unique and sorted")
        expected_source_blocker = {
            "SYNTHETIC_VALIDATED": "SYNTHETIC_EVIDENCE_HAS_NO_POLICY_AUTHORITY",
            "RESEARCH_ONLY_DEGRADED": "REAL_SOURCE_READINESS_UNATTESTED",
            "TRUSTED_REAL_OOS": "P7_TRUSTED_REAL_OOS_STATE_RESERVED_FOR_FUTURE_POLICY",
        }[self.source_readiness]
        if expected_source_blocker not in self.blockers:
            raise ValueError("promotion blockers must reflect source readiness")
        if "P7_POLICY_USE_FORBIDDEN" not in self.blockers:
            raise ValueError("Forecast V1 must retain its policy-use blocker")
        statistical_blockers = set(self.blockers).difference(
            {
                "P7_POLICY_USE_FORBIDDEN",
                "P7_CALLER_CANNOT_AUTHORIZE_POLICY_USE",
                "REAL_SOURCE_READINESS_UNATTESTED",
                "SYNTHETIC_EVIDENCE_HAS_NO_POLICY_AUTHORITY",
                "P7_TRUSTED_REAL_OOS_STATE_RESERVED_FOR_FUTURE_POLICY",
            }
        )
        expected_statistical_eligibility = not statistical_blockers
        if self.statistical_eligible is not expected_statistical_eligibility:
            raise ValueError("statistical eligibility differs from recorded blockers")
        expected = _assessment_id(self.model_dump(mode="json", exclude={"assessment_id"}))
        if self.assessment_id != expected:
            raise ValueError("assessment_id does not match canonical assessment content")
        return self


def assess_forecast_promotion(
    *,
    model_id: str,
    model_family: ModelFamily,
    source_readiness: Literal[
        "SYNTHETIC_VALIDATED",
        "RESEARCH_ONLY_DEGRADED",
        "TRUSTED_REAL_OOS",
    ],
    policy_use_authorized: bool,
    pooled_metrics: ProbabilityMetricSummary,
    fold_performance: tuple[FoldPerformance, ...],
    label_coverage: float,
    challenger_brier_improvement_over_linear: float | None,
    policy: ForecastPromotionConfig,
) -> PromotionAssessment:
    """Evaluate transparent statistics while enforcing the P7 disabled boundary."""

    canonical_policy = _defensively_validate_policy(policy)
    canonical_metrics = _defensively_validate_metrics(pooled_metrics)
    canonical_folds = tuple(
        _defensively_validate_fold(item) for item in fold_performance
    )
    if len(model_id) != 64 or any(character not in "0123456789abcdef" for character in model_id):
        raise ValueError("model_id must be a lowercase SHA256")
    if not math.isfinite(label_coverage) or not 0.0 <= label_coverage <= 1.0:
        raise ValueError("label_coverage must be finite and between zero and one")
    fold_ids = tuple(item.fold_id for item in canonical_folds)
    if len(fold_ids) != len(set(fold_ids)):
        raise ValueError("fold performance IDs must be unique")
    if challenger_brier_improvement_over_linear is not None and not math.isfinite(
        challenger_brier_improvement_over_linear
    ):
        raise ValueError("challenger improvement must be finite")
    fold_row_count = sum(item.row_count for item in canonical_folds)
    if fold_row_count != canonical_metrics.row_count:
        raise ValueError("fold row counts must reconstruct pooled metric rows")
    weighted_brier_improvement = math.fsum(
        item.row_count * item.brier_improvement for item in canonical_folds
    ) / fold_row_count
    weighted_log_loss_improvement = math.fsum(
        item.row_count * item.log_loss_improvement for item in canonical_folds
    ) / fold_row_count
    if not _close(
        weighted_brier_improvement,
        canonical_metrics.brier_improvement,
    ):
        raise ValueError("fold Brier improvements must reconstruct pooled improvement")
    if not _close(
        weighted_log_loss_improvement,
        canonical_metrics.log_loss_improvement,
    ):
        raise ValueError("fold log-loss improvements must reconstruct pooled improvement")

    passed: set[str] = set()
    blockers: set[str] = set()

    _record_gate(
        len(canonical_folds) >= canonical_policy.minimum_folds,
        "MINIMUM_FOLDS_PASSED",
        "INSUFFICIENT_OOS_FOLDS",
        passed,
        blockers,
    )
    _record_gate(
        canonical_metrics.row_count >= canonical_policy.minimum_oos_rows,
        "MINIMUM_OOS_ROWS_PASSED",
        "INSUFFICIENT_OOS_ROWS",
        passed,
        blockers,
    )
    _record_gate(
        label_coverage >= canonical_policy.minimum_label_coverage,
        "LABEL_COVERAGE_PASSED",
        "LABEL_COVERAGE_BELOW_GATE",
        passed,
        blockers,
    )
    _record_gate(
        canonical_metrics.brier_improvement
        >= canonical_policy.minimum_brier_improvement,
        "BRIER_IMPROVEMENT_PASSED",
        "BRIER_DOES_NOT_BEAT_NAIVE",
        passed,
        blockers,
    )
    _record_gate(
        canonical_metrics.log_loss_improvement
        >= canonical_policy.minimum_log_loss_improvement,
        "LOG_LOSS_IMPROVEMENT_PASSED",
        "LOG_LOSS_DOES_NOT_BEAT_NAIVE",
        passed,
        blockers,
    )
    _record_gate(
        canonical_metrics.expected_calibration_error
        <= canonical_policy.maximum_expected_calibration_error,
        "CALIBRATION_ERROR_PASSED",
        "CALIBRATION_ERROR_ABOVE_GATE",
        passed,
        blockers,
    )
    _record_gate(
        canonical_metrics.mean_cost_adjusted_top_k_excess_return
        >= canonical_policy.minimum_top_k_cost_adjusted_excess_return,
        "TOP_K_COST_RETURN_PASSED",
        "TOP_K_COST_RETURN_BELOW_GATE",
        passed,
        blockers,
    )

    winning_fold_fraction = (
        fmean(1.0 if item.brier_improvement > 0.0 else 0.0 for item in canonical_folds)
        if canonical_folds
        else 0.0
    )
    _record_gate(
        winning_fold_fraction >= canonical_policy.minimum_winning_fold_fraction,
        "FOLD_STABILITY_PASSED",
        "TOO_FEW_WINNING_FOLDS",
        passed,
        blockers,
    )
    positive_improvements = [
        item.row_count * item.brier_improvement
        for item in canonical_folds
        if item.brier_improvement > 0.0
    ]
    improvement_total = math.fsum(positive_improvements)
    dominance = (
        max(positive_improvements) / improvement_total
        if improvement_total > 0.0
        else 1.0
    )
    _record_gate(
        dominance <= canonical_policy.maximum_single_fold_improvement_share,
        "SINGLE_FOLD_DOMINANCE_PASSED",
        "SINGLE_FOLD_DRIVES_IMPROVEMENT",
        passed,
        blockers,
    )
    if canonical_policy.require_cost_aware_backtest:
        blockers.add("COST_AWARE_BACKTEST_UNAVAILABLE")
    if model_family is ModelFamily.LIGHTGBM:
        _record_gate(
            challenger_brier_improvement_over_linear is not None
            and challenger_brier_improvement_over_linear > 0.0,
            "CHALLENGER_BEATS_LINEAR_PASSED",
            "CHALLENGER_DOES_NOT_BEAT_LINEAR",
            passed,
            blockers,
        )

    statistical_blockers = {
        item
        for item in blockers
        if item
        not in {
            "P7_POLICY_USE_FORBIDDEN",
            "REAL_SOURCE_READINESS_UNATTESTED",
            "SYNTHETIC_EVIDENCE_HAS_NO_POLICY_AUTHORITY",
        }
    }
    statistical_eligible = not statistical_blockers

    if source_readiness == "SYNTHETIC_VALIDATED":
        blockers.add("SYNTHETIC_EVIDENCE_HAS_NO_POLICY_AUTHORITY")
    elif source_readiness == "RESEARCH_ONLY_DEGRADED":
        blockers.add("REAL_SOURCE_READINESS_UNATTESTED")
    else:
        blockers.add("P7_TRUSTED_REAL_OOS_STATE_RESERVED_FOR_FUTURE_POLICY")

    if policy_use_authorized:
        blockers.add("P7_CALLER_CANNOT_AUTHORIZE_POLICY_USE")
    blockers.add("P7_POLICY_USE_FORBIDDEN")

    data = {
        "schema_version": "forecast-promotion-assessment.v1",
        "model_id": model_id,
        "model_family": model_family,
        "source_readiness": source_readiness,
        "statistical_eligible": statistical_eligible,
        "source_eligible": False,
        "operational_eligible": False,
        "effective_status": ForecastRegistryStatus.DISABLED,
        "execution_authorized": False,
        "passed_criteria": tuple(sorted(passed)),
        "blockers": tuple(sorted(blockers)),
        "label_coverage": label_coverage,
        "winning_fold_fraction": winning_fold_fraction,
        "maximum_single_fold_improvement_share": dominance,
        "challenger_brier_improvement_over_linear": (
            challenger_brier_improvement_over_linear
        ),
    }
    data["assessment_id"] = _assessment_id(data)
    return PromotionAssessment.model_validate(data)


def _defensively_validate_metrics(
    value: ProbabilityMetricSummary,
) -> ProbabilityMetricSummary:
    if type(value) is not ProbabilityMetricSummary:
        raise TypeError("pooled_metrics must be an exact ProbabilityMetricSummary")
    try:
        canonical = ProbabilityMetricSummary.model_validate(
            value.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("pooled_metrics failed defensive validation") from exc
    if canonical != value:
        raise ValueError("pooled_metrics is not canonical")
    return canonical


def _defensively_validate_policy(
    value: ForecastPromotionConfig,
) -> ForecastPromotionConfig:
    if type(value) is not ForecastPromotionConfig:
        raise TypeError("policy must be an exact ForecastPromotionConfig")
    try:
        canonical = ForecastPromotionConfig.model_validate(
            value.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("promotion policy failed defensive validation") from exc
    if canonical != value:
        raise ValueError("promotion policy is not canonical")
    return canonical


def _defensively_validate_fold(value: FoldPerformance) -> FoldPerformance:
    if type(value) is not FoldPerformance:
        raise TypeError("fold_performance must contain exact FoldPerformance instances")
    try:
        canonical = FoldPerformance.model_validate(
            value.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("fold performance failed defensive validation") from exc
    if canonical != value:
        raise ValueError("fold performance is not canonical")
    return canonical


def _close(left: float, right: float) -> bool:
    return math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12)


def _record_gate(
    condition: bool,
    success: str,
    failure: str,
    passed: set[str],
    blockers: set[str],
) -> None:
    (passed if condition else blockers).add(success if condition else failure)


def _assessment_id(value: object) -> str:
    payload = json.dumps(
        {"domain": "forecast-promotion-assessment.v1", "value": value},
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


__all__ = [
    "FoldPerformance",
    "ForecastRegistryStatus",
    "PromotionAssessment",
    "assess_forecast_promotion",
]
