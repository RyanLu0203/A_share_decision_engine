from datetime import date

import pydantic
import pytest

from ashare_decision_engine.config import ForecastPromotionConfig
from ashare_decision_engine.forecast.metrics import (
    ForecastEventTarget,
    ProbabilityMetricSummary,
    ProbabilityOutcome,
    evaluate_probability_outcomes,
)
from ashare_decision_engine.forecast.modeling import ModelFamily
from ashare_decision_engine.forecast.promotion import (
    FoldPerformance,
    ForecastRegistryStatus,
    PromotionAssessment,
    assess_forecast_promotion,
)


def _outcomes() -> tuple[ProbabilityOutcome, ...]:
    return (
        ProbabilityOutcome(
            prediction_id="p1",
            fold_id="f1",
            session_date=date(2025, 1, 2),
            symbol="000001.SZ",
            target=ForecastEventTarget.UPSIDE,
            calibrated_probability=0.9,
            naive_train_probability=0.5,
            expected_excess_return=0.04,
            outcome=True,
            realized_excess_return=0.04,
        ),
        ProbabilityOutcome(
            prediction_id="p2",
            fold_id="f1",
            session_date=date(2025, 1, 2),
            symbol="000002.SZ",
            target=ForecastEventTarget.UPSIDE,
            calibrated_probability=0.1,
            naive_train_probability=0.5,
            expected_excess_return=-0.03,
            outcome=False,
            realized_excess_return=-0.03,
        ),
        ProbabilityOutcome(
            prediction_id="p3",
            fold_id="f2",
            session_date=date(2025, 1, 3),
            symbol="000001.SZ",
            target=ForecastEventTarget.UPSIDE,
            calibrated_probability=0.8,
            naive_train_probability=0.5,
            expected_excess_return=0.03,
            outcome=True,
            realized_excess_return=0.03,
        ),
        ProbabilityOutcome(
            prediction_id="p4",
            fold_id="f2",
            session_date=date(2025, 1, 3),
            symbol="000002.SZ",
            target=ForecastEventTarget.UPSIDE,
            calibrated_probability=0.2,
            naive_train_probability=0.5,
            expected_excess_return=-0.02,
            outcome=False,
            realized_excess_return=-0.02,
        ),
    )


def _metrics(
    rows: tuple[ProbabilityOutcome, ...] | None = None,
) -> ProbabilityMetricSummary:
    return evaluate_probability_outcomes(
        _outcomes() if rows is None else rows,
        bin_count=2,
        top_k=1,
        estimated_round_trip_cost_bps=20.0,
    )


def _fold_performance() -> tuple[FoldPerformance, ...]:
    result = []
    for fold_id in ("f1", "f2"):
        metrics = _metrics(
            tuple(row for row in _outcomes() if row.fold_id == fold_id)
        )
        result.append(
            FoldPerformance(
                fold_id=fold_id,
                row_count=metrics.row_count,
                brier_improvement=metrics.brier_improvement,
                log_loss_improvement=metrics.log_loss_improvement,
            )
        )
    return tuple(result)


def _policy() -> ForecastPromotionConfig:
    return ForecastPromotionConfig(
        minimum_folds=2,
        minimum_oos_rows=4,
        minimum_label_coverage=0.9,
        minimum_brier_improvement=0.001,
        minimum_log_loss_improvement=0.001,
        maximum_expected_calibration_error=0.2,
        minimum_winning_fold_fraction=1.0,
        maximum_single_fold_improvement_share=0.5,
        precision_at_k=1,
        assumed_round_trip_cost_rate=0.002,
        minimum_top_k_cost_adjusted_excess_return=0.0,
        require_cost_aware_backtest=True,
    )


def test_statistical_pass_remains_disabled_for_synthetic_evidence() -> None:
    assessment = assess_forecast_promotion(
        model_id="a" * 64,
        model_family=ModelFamily.LOGISTIC_L2,
        source_readiness="SYNTHETIC_VALIDATED",
        policy_use_authorized=False,
        pooled_metrics=_metrics(),
        fold_performance=_fold_performance(),
        label_coverage=1.0,
        challenger_brier_improvement_over_linear=None,
        policy=_policy(),
    )

    assert assessment.statistical_eligible is False
    assert assessment.source_eligible is False
    assert assessment.operational_eligible is False
    assert assessment.effective_status is ForecastRegistryStatus.DISABLED
    assert assessment.execution_authorized is False
    assert "SYNTHETIC_EVIDENCE_HAS_NO_POLICY_AUTHORITY" in assessment.blockers
    assert "P7_POLICY_USE_FORBIDDEN" in assessment.blockers
    assert "COST_AWARE_BACKTEST_UNAVAILABLE" in assessment.blockers


def test_real_research_and_caller_boolean_cannot_self_promote() -> None:
    assessment = assess_forecast_promotion(
        model_id="b" * 64,
        model_family=ModelFamily.LOGISTIC_L2,
        source_readiness="RESEARCH_ONLY_DEGRADED",
        policy_use_authorized=True,
        pooled_metrics=_metrics(),
        fold_performance=_fold_performance(),
        label_coverage=1.0,
        challenger_brier_improvement_over_linear=None,
        policy=_policy(),
    )

    assert assessment.effective_status is ForecastRegistryStatus.DISABLED
    assert "REAL_SOURCE_READINESS_UNATTESTED" in assessment.blockers
    assert "P7_CALLER_CANNOT_AUTHORIZE_POLICY_USE" in assessment.blockers


def test_lightgbm_must_beat_linear_baseline() -> None:
    assessment = assess_forecast_promotion(
        model_id="c" * 64,
        model_family=ModelFamily.LIGHTGBM,
        source_readiness="SYNTHETIC_VALIDATED",
        policy_use_authorized=False,
        pooled_metrics=_metrics(),
        fold_performance=_fold_performance(),
        label_coverage=1.0,
        challenger_brier_improvement_over_linear=0.0,
        policy=_policy(),
    )
    assert assessment.statistical_eligible is False
    assert "CHALLENGER_DOES_NOT_BEAT_LINEAR" in assessment.blockers


def test_assessment_hash_rejects_tampering() -> None:
    assessment = assess_forecast_promotion(
        model_id="d" * 64,
        model_family=ModelFamily.LOGISTIC_L2,
        source_readiness="SYNTHETIC_VALIDATED",
        policy_use_authorized=False,
        pooled_metrics=_metrics(),
        fold_performance=_fold_performance(),
        label_coverage=1.0,
        challenger_brier_improvement_over_linear=None,
        policy=_policy(),
    )
    tampered = assessment.model_dump(mode="python")
    tampered["label_coverage"] = 0.95
    with pytest.raises(pydantic.ValidationError, match="assessment_id"):
        PromotionAssessment.model_validate(tampered)


def test_promotion_rejects_fold_row_and_weighted_metric_mismatch() -> None:
    folds = _fold_performance()
    wrong_rows = (
        folds[0].model_copy(update={"row_count": folds[0].row_count + 1}),
        folds[1],
    )
    with pytest.raises(ValueError, match="row counts"):
        assess_forecast_promotion(
            model_id="e" * 64,
            model_family=ModelFamily.LOGISTIC_L2,
            source_readiness="SYNTHETIC_VALIDATED",
            policy_use_authorized=False,
            pooled_metrics=_metrics(),
            fold_performance=wrong_rows,
            label_coverage=1.0,
            challenger_brier_improvement_over_linear=None,
            policy=_policy(),
        )

    wrong_improvement = (
        folds[0].model_copy(
            update={"brier_improvement": folds[0].brier_improvement + 0.01}
        ),
        folds[1],
    )
    with pytest.raises(ValueError, match="Brier improvements"):
        assess_forecast_promotion(
            model_id="f" * 64,
            model_family=ModelFamily.LOGISTIC_L2,
            source_readiness="SYNTHETIC_VALIDATED",
            policy_use_authorized=False,
            pooled_metrics=_metrics(),
            fold_performance=wrong_improvement,
            label_coverage=1.0,
            challenger_brier_improvement_over_linear=None,
            policy=_policy(),
        )

    wrong_log_loss = (
        folds[0].model_copy(
            update={
                "log_loss_improvement": folds[0].log_loss_improvement + 0.01
            }
        ),
        folds[1],
    )
    with pytest.raises(ValueError, match="log-loss improvements"):
        assess_forecast_promotion(
            model_id="1" * 64,
            model_family=ModelFamily.LOGISTIC_L2,
            source_readiness="SYNTHETIC_VALIDATED",
            policy_use_authorized=False,
            pooled_metrics=_metrics(),
            fold_performance=wrong_log_loss,
            label_coverage=1.0,
            challenger_brier_improvement_over_linear=None,
            policy=_policy(),
        )


def test_promotion_defensively_revalidates_metric_summary() -> None:
    metrics = _metrics()
    forged = metrics.model_copy(
        update={"brier_improvement": metrics.brier_improvement + 0.1}
    )

    with pytest.raises(ValueError, match="defensive validation"):
        assess_forecast_promotion(
            model_id="0" * 64,
            model_family=ModelFamily.LOGISTIC_L2,
            source_readiness="SYNTHETIC_VALIDATED",
            policy_use_authorized=False,
            pooled_metrics=forged,
            fold_performance=_fold_performance(),
            label_coverage=1.0,
            challenger_brier_improvement_over_linear=None,
            policy=_policy(),
        )
