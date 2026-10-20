"""Offline purged walk-forward Forecast V1 experiment orchestration.

The orchestrator emits only research artifacts.  It never converts a
probability into an action and its promotion assessment is structurally locked
to ``DISABLED`` for this policy version.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum, StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)

from ashare_decision_engine.config import ForecastConfig
from ashare_decision_engine.forecast.calibration import (
    CalibrationArtifact,
    select_and_fit_calibrator,
)
from ashare_decision_engine.forecast.contracts import (
    FORECAST_DECISION_TIME_LOCAL,
    FORECAST_REGULAR_SESSION_CLOSE_TIME_LOCAL,
    ForecastFeaturePanel,
    ForecastFeatureRow,
    ForecastLabelPanel,
    ForecastLabelRow,
    ForecastLabelStatus,
    ForecastReadiness,
)
from ashare_decision_engine.forecast.metrics import (
    ProbabilityMetricSummary,
    ProbabilityOutcome,
    evaluate_probability_outcomes,
)
from ashare_decision_engine.forecast.modeling import (
    LinearModelArtifact,
    ModelFamily,
    fit_logistic_l2,
    fit_ridge_l2,
    lightgbm_runtime_status,
)
from ashare_decision_engine.forecast.promotion import (
    FoldPerformance,
    PromotionAssessment,
    assess_forecast_promotion,
)
from ashare_decision_engine.forecast.registry import (
    ForecastArtifactKind,
    ForecastArtifactReference,
    publish_forecast_artifact,
)
from ashare_decision_engine.forecast.splits import (
    ForecastPurgedFold,
    ForecastPurgedWalkForwardPlan,
    ForecastSplitError,
    build_purged_walk_forward_plan,
)


class ForecastExperimentError(ValueError):
    """Raised when an offline experiment lacks a complete auditable partition."""


class ForecastBinaryTarget(StrEnum):
    UPSIDE = "UPSIDE"
    DOWNSIDE = "DOWNSIDE"


class ChallengerCapabilityStatus(StrEnum):
    DISABLED_BY_CONFIG = "DISABLED_BY_CONFIG"
    UNAVAILABLE = "UNAVAILABLE"
    AVAILABLE_NOT_EVALUATED = "AVAILABLE_NOT_EVALUATED"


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


class ChallengerCapability(_StrictModel):
    schema_version: Literal["forecast-challenger-capability.v1"] = (
        "forecast-challenger-capability.v1"
    )
    family: Literal[ModelFamily.LIGHTGBM] = ModelFamily.LIGHTGBM
    status: ChallengerCapabilityStatus
    reason: Annotated[str, Field(min_length=1)]


class ForecastOOSPrediction(_StrictModel):
    """One calibrated OOS probability, separate from any policy action."""

    schema_version: Literal["forecast-oos-prediction.v1"] = (
        "forecast-oos-prediction.v1"
    )
    prediction_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    fold_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    probability_model_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    ridge_model_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    calibration_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    label_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    sample_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    decision_date: date
    symbol: Annotated[str, Field(min_length=1)]
    horizon_sessions: Annotated[int, Field(gt=0)]
    target: ForecastBinaryTarget
    train_knowledge_cutoff: datetime
    label_available_at: datetime
    raw_score: FiniteFloat
    calibrated_probability: Probability
    naive_train_probability: Probability
    expected_excess_return: FiniteFloat
    outcome: StrictBool
    realized_excess_return: FiniteFloat
    is_oos: Literal[True] = True
    execution_authorized: Literal[False] = False

    @field_validator("train_knowledge_cutoff", "label_available_at")
    @classmethod
    def normalize_evidence_times(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("OOS evidence times must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if self.label_available_at <= self.train_knowledge_cutoff:
            # Test labels may already have matured when an offline replay runs, but
            # never before the fold cutoff that precedes the test block.
            raise ValueError("OOS label must mature after the fold training cutoff")
        expected = _experiment_sha256(
            "forecast-oos-prediction.v1",
            self.model_dump(mode="python", exclude={"prediction_id"}),
        )
        if self.prediction_id != expected:
            raise ValueError("prediction_id does not match canonical OOS content")
        return self


class ForecastFoldExperiment(_StrictModel):
    schema_version: Literal["forecast-fold-experiment.v1"] = (
        "forecast-fold-experiment.v1"
    )
    fold_run_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    fold_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    probability_model: LinearModelArtifact
    ridge_model: LinearModelArtifact
    calibration: CalibrationArtifact
    predictions: Annotated[tuple[ForecastOOSPrediction, ...], Field(min_length=1)]
    metrics: ProbabilityMetricSummary

    @model_validator(mode="after")
    def validate_fold_run(self) -> Self:
        if self.probability_model.family is not ModelFamily.LOGISTIC_L2:
            raise ValueError("fold probability_model must be the Logistic baseline")
        if self.ridge_model.family is not ModelFamily.RIDGE_L2:
            raise ValueError("fold ridge_model must be the continuous Ridge baseline")
        if self.calibration.base_model_id != self.probability_model.model_id:
            raise ValueError("fold calibrator must bind its probability model")
        if any(
            row.fold_id != self.fold_id
            or row.probability_model_id != self.probability_model.model_id
            or row.ridge_model_id != self.ridge_model.model_id
            or row.calibration_id != self.calibration.calibration_id
            for row in self.predictions
        ):
            raise ValueError("fold predictions do not bind their exact model artifacts")
        targets = {row.target for row in self.predictions}
        horizons = {row.horizon_sessions for row in self.predictions}
        if len(targets) != 1 or len(horizons) != 1:
            raise ValueError("one fold run must contain one horizon and binary target")
        target = next(iter(targets))
        if self.metrics.target != target.value:
            raise ValueError("fold metrics target differs from its OOS predictions")
        if self.metrics.row_count != len(self.predictions):
            raise ValueError("fold metrics must reconstruct all OOS predictions")
        expected = _experiment_sha256(
            "forecast-fold-experiment.v1",
            self.model_dump(mode="python", exclude={"fold_run_id"}),
        )
        if self.fold_run_id != expected:
            raise ValueError("fold_run_id does not match canonical fold evidence")
        return self


class ForecastExperimentResult(_StrictModel):
    """Self-contained result for one horizon and one independent binary target."""

    schema_version: Literal["forecast-experiment-result.v1"] = (
        "forecast-experiment-result.v1"
    )
    experiment_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    config_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    config: ForecastConfig
    policy_version: Annotated[str, Field(min_length=1)]
    feature_panel_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    label_panel_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    split_plan_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    horizon_sessions: Annotated[int, Field(gt=0)]
    target: ForecastBinaryTarget
    readiness: ForecastReadiness
    fold_runs: Annotated[tuple[ForecastFoldExperiment, ...], Field(min_length=1)]
    pooled_metrics: ProbabilityMetricSummary
    promotion_assessment: PromotionAssessment
    challenger_capability: ChallengerCapability
    label_coverage: Probability
    policy_use_authorized: Literal[False] = False
    execution_authorized: Literal[False] = False

    @model_validator(mode="after")
    def validate_experiment(self) -> Self:
        expected_config_sha256 = _experiment_sha256(
            "forecast-config.v1",
            self.config,
        )
        if self.config_sha256 != expected_config_sha256:
            raise ValueError("config_sha256 does not match the embedded Forecast V1 config")
        if self.policy_version != self.config.policy_version:
            raise ValueError("experiment policy_version differs from its embedded config")
        fold_ids = tuple(item.fold_id for item in self.fold_runs)
        if len(fold_ids) != len(set(fold_ids)):
            raise ValueError("experiment fold IDs must be unique")
        predictions = tuple(row for fold in self.fold_runs for row in fold.predictions)
        prediction_ids = tuple(row.prediction_id for row in predictions)
        sample_ids = tuple(row.sample_id for row in predictions)
        if len(prediction_ids) != len(set(prediction_ids)):
            raise ValueError("experiment OOS prediction IDs must be unique")
        if len(sample_ids) != len(set(sample_ids)):
            raise ValueError("each sample may appear in only one OOS test block")
        if self.pooled_metrics.row_count != len(predictions):
            raise ValueError("pooled metrics must reconstruct every OOS prediction")
        if any(
            row.horizon_sessions != self.horizon_sessions or row.target is not self.target
            for row in predictions
        ):
            raise ValueError("OOS predictions differ from experiment horizon or target")
        if self.pooled_metrics.target != self.target.value:
            raise ValueError("pooled metric target differs from the experiment target")
        for fold in self.fold_runs:
            expected_fold_metrics = _metrics_from_predictions(
                fold.predictions,
                config=self.config,
            )
            if fold.metrics != expected_fold_metrics:
                raise ValueError("fold metrics do not replay from OOS predictions")
            if (
                fold.probability_model.parameter_value != self.config.models.logistic_c
                or fold.probability_model.maximum_iterations
                != self.config.models.logistic_max_iterations
                or fold.ridge_model.parameter_value != self.config.models.ridge_alpha
                or fold.probability_model.random_seed != self.config.models.seed
                or fold.ridge_model.random_seed != self.config.models.seed
                or fold.calibration.log_loss_epsilon
                != self.config.calibration.log_loss_epsilon
            ):
                raise ValueError("fold artifacts differ from the embedded model config")
        expected_pooled_metrics = _metrics_from_predictions(
            predictions,
            config=self.config,
        )
        if self.pooled_metrics != expected_pooled_metrics:
            raise ValueError("pooled metrics do not replay from OOS predictions")
        expected_promotion = assess_forecast_promotion(
            model_id=_linear_candidate_id(
                self.fold_runs,
                horizon_sessions=self.horizon_sessions,
                target=self.target,
                config=self.config,
            ),
            model_family=ModelFamily.LOGISTIC_L2,
            source_readiness=self.readiness.value,
            policy_use_authorized=False,
            pooled_metrics=self.pooled_metrics,
            fold_performance=_fold_performance(self.fold_runs),
            label_coverage=self.label_coverage,
            challenger_brier_improvement_over_linear=None,
            policy=self.config.promotion,
        )
        if self.promotion_assessment != expected_promotion:
            raise ValueError("promotion assessment does not replay from experiment evidence")
        if self.promotion_assessment.effective_status.value != "DISABLED":
            raise ValueError("Forecast V1 experiment must remain disabled")
        expected = _experiment_sha256(
            "forecast-experiment-result.v1",
            self.model_dump(mode="python", exclude={"experiment_id"}),
        )
        if self.experiment_id != expected:
            raise ValueError("experiment_id does not match canonical experiment content")
        return self


class ForecastExperimentArtifactBundle(_StrictModel):
    schema_version: Literal["forecast-experiment-artifact-bundle.v1"] = (
        "forecast-experiment-artifact-bundle.v1"
    )
    feature_panel: ForecastArtifactReference
    label_panel: ForecastArtifactReference
    split_plan: ForecastArtifactReference
    models: Annotated[tuple[ForecastArtifactReference, ...], Field(min_length=1)]
    calibrations: Annotated[tuple[ForecastArtifactReference, ...], Field(min_length=1)]
    report: ForecastArtifactReference
    experiment: ForecastArtifactReference


@dataclass(frozen=True, slots=True)
class _JoinedRow:
    feature: ForecastFeatureRow
    label: ForecastLabelRow


def run_logistic_ridge_walk_forward(
    feature_panel: ForecastFeaturePanel,
    label_panel: ForecastLabelPanel,
    split_plan: ForecastPurgedWalkForwardPlan,
    *,
    horizon_sessions: int,
    target: ForecastBinaryTarget,
    config: ForecastConfig,
) -> ForecastExperimentResult:
    """Run the registered linear baselines on untouched walk-forward test blocks."""

    _validate_bound_inputs(feature_panel, label_panel, split_plan, config)
    if type(horizon_sessions) is not int or horizon_sessions not in label_panel.horizons:
        raise ForecastExperimentError("horizon_sessions must exist in the label panel")
    if not isinstance(target, ForecastBinaryTarget):
        raise TypeError("target must be a ForecastBinaryTarget")

    joined, relevant_label_count = _join_available_rows(
        feature_panel,
        label_panel,
        horizon_sessions=horizon_sessions,
    )
    label_coverage = len(joined) / relevant_label_count
    fold_runs = tuple(
        _run_fold(
            fold,
            joined=joined,
            target=target,
            horizon_sessions=horizon_sessions,
            config=config,
        )
        for fold in split_plan.folds
    )
    predictions = tuple(row for fold in fold_runs for row in fold.predictions)
    pooled_metrics = _metrics_from_predictions(predictions, config=config)
    candidate_id = _linear_candidate_id(
        fold_runs,
        horizon_sessions=horizon_sessions,
        target=target,
        config=config,
    )
    promotion = assess_forecast_promotion(
        model_id=candidate_id,
        model_family=ModelFamily.LOGISTIC_L2,
        source_readiness=feature_panel.readiness.value,
        policy_use_authorized=feature_panel.policy_use_authorized,
        pooled_metrics=pooled_metrics,
        fold_performance=_fold_performance(fold_runs),
        label_coverage=label_coverage,
        challenger_brier_improvement_over_linear=None,
        policy=config.promotion,
    )
    challenger = _challenger_capability(config)
    fields = {
        "schema_version": "forecast-experiment-result.v1",
        "config_sha256": _experiment_sha256("forecast-config.v1", config),
        "config": config,
        "policy_version": config.policy_version,
        "feature_panel_id": feature_panel.panel_id,
        "label_panel_id": label_panel.panel_id,
        "split_plan_id": split_plan.plan_id,
        "horizon_sessions": horizon_sessions,
        "target": target,
        "readiness": feature_panel.readiness,
        "fold_runs": fold_runs,
        "pooled_metrics": pooled_metrics,
        "promotion_assessment": promotion,
        "challenger_capability": challenger,
        "label_coverage": label_coverage,
        "policy_use_authorized": False,
        "execution_authorized": False,
    }
    result = ForecastExperimentResult(
        experiment_id=_experiment_sha256(
            "forecast-experiment-result.v1",
            fields,
        ),
        **fields,  # type: ignore[arg-type]
    )
    _validate_result_against_inputs(
        result,
        feature_panel=feature_panel,
        label_panel=label_panel,
        split_plan=split_plan,
    )
    return result


def publish_forecast_experiment_artifacts(
    root: object,
    *,
    feature_panel: ForecastFeaturePanel,
    label_panel: ForecastLabelPanel,
    split_plan: ForecastPurgedWalkForwardPlan,
    result: ForecastExperimentResult,
) -> ForecastExperimentArtifactBundle:
    """Publish exact research inputs, models, OOS rows and report as immutable JSON."""

    from pathlib import Path

    if not isinstance(root, Path):
        raise TypeError("forecast artifact root must be a Path")
    if not isinstance(result, ForecastExperimentResult):
        raise TypeError("result must be a ForecastExperimentResult")
    _defensively_revalidate(result, ForecastExperimentResult, "experiment result")
    _validate_bound_inputs(feature_panel, label_panel, split_plan, result.config)
    if (
        result.feature_panel_id != feature_panel.panel_id
        or result.label_panel_id != label_panel.panel_id
        or result.split_plan_id != split_plan.plan_id
    ):
        raise ForecastExperimentError("experiment result does not bind supplied evidence")
    _validate_result_against_inputs(
        result,
        feature_panel=feature_panel,
        label_panel=label_panel,
        split_plan=split_plan,
    )

    def publish_evidence(role: str, content: BaseModel) -> ForecastArtifactReference:
        return publish_forecast_artifact(
            root,
            kind=ForecastArtifactKind.EXPERIMENTS,
            payload={"artifact_role": role, "content": content.model_dump(mode="json")},
        )

    model_references = tuple(
        publish_forecast_artifact(
            root,
            kind=ForecastArtifactKind.MODELS,
            payload={
                "artifact_role": (
                    "fold_probability_model"
                    if model.family is ModelFamily.LOGISTIC_L2
                    else "fold_continuous_return_model"
                ),
                "content": model.model_dump(mode="json"),
            },
        )
        for fold in result.fold_runs
        for model in (fold.probability_model, fold.ridge_model)
    )
    calibration_references = tuple(
        publish_forecast_artifact(
            root,
            kind=ForecastArtifactKind.CALIBRATION,
            payload={
                "artifact_role": "fold_probability_calibration",
                "content": fold.calibration.model_dump(mode="json"),
            },
        )
        for fold in result.fold_runs
    )
    report_reference = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.REPORTS,
        payload={
            "artifact_role": "oos_calibration_and_promotion_report",
            "content": {
                "config_sha256": result.config_sha256,
                "pooled_metrics": result.pooled_metrics.model_dump(mode="json"),
                "promotion_assessment": result.promotion_assessment.model_dump(mode="json"),
                "fold_metrics": [fold.metrics.model_dump(mode="json") for fold in result.fold_runs],
            },
        },
    )
    experiment_reference = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.EXPERIMENTS,
        payload={
            "artifact_role": "forecast_experiment_with_oos_predictions",
            "content": result.model_dump(mode="json"),
        },
    )
    return ForecastExperimentArtifactBundle(
        feature_panel=publish_evidence("forecast_feature_panel", feature_panel),
        label_panel=publish_evidence("forecast_label_panel", label_panel),
        split_plan=publish_evidence("forecast_split_plan", split_plan),
        models=model_references,
        calibrations=calibration_references,
        report=report_reference,
        experiment=experiment_reference,
    )


def _run_fold(
    fold: ForecastPurgedFold,
    *,
    joined: tuple[_JoinedRow, ...],
    target: ForecastBinaryTarget,
    horizon_sessions: int,
    config: ForecastConfig,
) -> ForecastFoldExperiment:
    train = _partition(
        joined,
        fold.train_decision_dates,
        label_cutoff=fold.calibration_fit_start_time,
    )
    calibration_fit = _partition(
        joined,
        fold.calibration_fit_decision_dates,
        label_cutoff=fold.calibration_select_start_time,
    )
    calibration_select = _partition(
        joined,
        fold.calibration_select_decision_dates,
        label_cutoff=fold.test_start_time,
    )
    test = _partition(joined, fold.test_decision_dates, label_cutoff=None)
    minimums = config.walk_forward
    _require_partition_rows(train, minimums.minimum_train_rows, "train")
    _require_partition_rows(
        calibration_fit + calibration_select,
        minimums.minimum_calibration_rows,
        "calibration",
    )
    _require_partition_rows(test, minimums.minimum_test_rows, "test")
    for name, rows in (
        ("train", train),
        ("calibration fit", calibration_fit),
        ("calibration select", calibration_select),
        ("test", test),
    ):
        _require_class_rows(rows, target=target, minimum=minimums.minimum_class_rows, name=name)
    for name, rows in (
        ("calibration fit", calibration_fit),
        ("calibration select", calibration_select),
    ):
        if len(rows) < config.calibration.minimum_samples_per_partition:
            raise ForecastExperimentError(
                f"{name} has fewer than the configured calibration minimum"
            )

    feature_names = tuple(item.name for item in train[0].feature.features)
    train_matrix = _matrix(train, feature_names=feature_names)
    train_targets = _binary_targets(train, target=target)
    train_ids = tuple(item.feature.sample_id for item in train)
    probability_model = fit_logistic_l2(
        feature_names=feature_names,
        matrix=train_matrix,
        targets=train_targets,
        sample_ids=train_ids,
        c=config.models.logistic_c,
        max_iterations=config.models.logistic_max_iterations,
        random_seed=config.models.seed,
    )
    ridge_model = fit_ridge_l2(
        feature_names=feature_names,
        matrix=train_matrix,
        targets=tuple(float(_required_excess(item.label)) for item in train),
        sample_ids=train_ids,
        alpha=config.models.ridge_alpha,
        random_seed=config.models.seed,
    )
    fit_scores = probability_model.decision_function(
        feature_names,
        _matrix(calibration_fit, feature_names=feature_names),
    )
    select_scores = probability_model.decision_function(
        feature_names,
        _matrix(calibration_select, feature_names=feature_names),
    )
    calibration = select_and_fit_calibrator(
        base_model_id=probability_model.model_id,
        fit_scores=fit_scores,
        fit_targets=_binary_targets(calibration_fit, target=target),
        fit_sample_ids=tuple(item.feature.sample_id for item in calibration_fit),
        select_scores=select_scores,
        select_targets=_binary_targets(calibration_select, target=target),
        select_sample_ids=tuple(item.feature.sample_id for item in calibration_select),
        allow_isotonic=True,
        minimum_isotonic_rows=config.calibration.minimum_samples_per_partition,
        minimum_isotonic_class_rows=config.walk_forward.minimum_class_rows,
        random_seed=config.models.seed,
        log_loss_epsilon=config.calibration.log_loss_epsilon,
    )
    test_matrix = _matrix(test, feature_names=feature_names)
    raw_scores = probability_model.decision_function(feature_names, test_matrix)
    probabilities = calibration.calibrate(raw_scores)
    expected_returns = ridge_model.decision_function(feature_names, test_matrix)
    naive_probability = sum(train_targets) / len(train_targets)
    predictions = tuple(
        _prediction(
            row,
            fold=fold,
            probability_model=probability_model,
            ridge_model=ridge_model,
            calibration=calibration,
            horizon_sessions=horizon_sessions,
            target=target,
            raw_score=raw_score,
            calibrated_probability=probability,
            naive_probability=naive_probability,
            expected_excess_return=expected_return,
        )
        for row, raw_score, probability, expected_return in zip(
            test,
            raw_scores,
            probabilities,
            expected_returns,
            strict=True,
        )
    )
    metrics = _metrics_from_predictions(predictions, config=config)
    fields = {
        "schema_version": "forecast-fold-experiment.v1",
        "fold_id": fold.fold_id,
        "probability_model": probability_model,
        "ridge_model": ridge_model,
        "calibration": calibration,
        "predictions": predictions,
        "metrics": metrics,
    }
    return ForecastFoldExperiment(
        fold_run_id=_experiment_sha256("forecast-fold-experiment.v1", fields),
        **fields,  # type: ignore[arg-type]
    )


def _prediction(
    row: _JoinedRow,
    *,
    fold: ForecastPurgedFold,
    probability_model: LinearModelArtifact,
    ridge_model: LinearModelArtifact,
    calibration: CalibrationArtifact,
    horizon_sessions: int,
    target: ForecastBinaryTarget,
    raw_score: float,
    calibrated_probability: float,
    naive_probability: float,
    expected_excess_return: float,
) -> ForecastOOSPrediction:
    label_available_at = row.label.available_at
    if label_available_at is None:
        raise ForecastExperimentError("OOS row label must be available")
    fields = {
        "schema_version": "forecast-oos-prediction.v1",
        "fold_id": fold.fold_id,
        "probability_model_id": probability_model.model_id,
        "ridge_model_id": ridge_model.model_id,
        "calibration_id": calibration.calibration_id,
        "label_id": row.label.label_id,
        "sample_id": row.feature.sample_id,
        "decision_date": row.feature.decision_date,
        "symbol": row.feature.symbol,
        "horizon_sessions": horizon_sessions,
        "target": target,
        "train_knowledge_cutoff": fold.test_start_time,
        "label_available_at": label_available_at,
        "raw_score": raw_score,
        "calibrated_probability": calibrated_probability,
        "naive_train_probability": naive_probability,
        "expected_excess_return": expected_excess_return,
        "outcome": _binary_target(row.label, target=target),
        "realized_excess_return": float(_required_excess(row.label)),
        "is_oos": True,
        "execution_authorized": False,
    }
    return ForecastOOSPrediction(
        prediction_id=_experiment_sha256("forecast-oos-prediction.v1", fields),
        **fields,  # type: ignore[arg-type]
    )


def _validate_bound_inputs(
    feature_panel: ForecastFeaturePanel,
    label_panel: ForecastLabelPanel,
    split_plan: ForecastPurgedWalkForwardPlan,
    config: ForecastConfig,
) -> None:
    if not isinstance(feature_panel, ForecastFeaturePanel):
        raise TypeError("feature_panel must be a ForecastFeaturePanel")
    if not isinstance(label_panel, ForecastLabelPanel):
        raise TypeError("label_panel must be a ForecastLabelPanel")
    if not isinstance(split_plan, ForecastPurgedWalkForwardPlan):
        raise TypeError("split_plan must be a ForecastPurgedWalkForwardPlan")
    if not isinstance(config, ForecastConfig):
        raise TypeError("config must be a ForecastConfig")
    _defensively_revalidate(feature_panel, ForecastFeaturePanel, "feature panel")
    _defensively_revalidate(label_panel, ForecastLabelPanel, "label panel")
    _defensively_revalidate(split_plan, ForecastPurgedWalkForwardPlan, "split plan")
    _defensively_revalidate(config, ForecastConfig, "forecast config")
    if label_panel.feature_panel_id != feature_panel.panel_id:
        raise ForecastExperimentError("label panel does not bind the feature panel")
    if split_plan.label_panel_id != label_panel.panel_id:
        raise ForecastExperimentError("split plan does not bind the label panel")
    if (
        feature_panel.policy_version != config.policy_version
        or label_panel.policy_version != config.policy_version
        or split_plan.policy_version != config.policy_version
    ):
        raise ForecastExperimentError("forecast evidence differs from configured policy")
    if (
        config.feature_decision_time_local != FORECAST_DECISION_TIME_LOCAL
        or config.regular_session_close_time_local
        != FORECAST_REGULAR_SESSION_CLOSE_TIME_LOCAL
    ):
        raise ForecastExperimentError(
            "forecast clock policy differs from the Forecast V1 contracts"
        )
    if label_panel.benchmark_id != config.benchmark:
        raise ForecastExperimentError("forecast label benchmark differs from configuration")
    if label_panel.horizons != config.horizons_trading_days:
        raise ForecastExperimentError("forecast label horizons differ from configuration")
    if feature_panel.feature_schema.feature_set_version != config.feature_set_version:
        raise ForecastExperimentError(
            "forecast feature schema version differs from configuration"
        )
    if label_panel.label_version != config.label_version:
        raise ForecastExperimentError(
            "forecast label version differs from configuration"
        )
    expected_quantum = Decimal(str(config.labels.return_quantum))
    if label_panel.return_quantum != expected_quantum:
        raise ForecastExperimentError(
            "forecast return quantum differs from configuration"
        )
    expected_thresholds = {
        horizon: (Decimal(str(upside)), Decimal(str(downside)))
        for horizon, upside, downside in zip(
            config.horizons_trading_days,
            config.labels.upside_excess_return_thresholds,
            config.labels.downside_excess_return_thresholds,
            strict=True,
        )
    }
    actual_thresholds: dict[int, tuple[Decimal, Decimal]] = {}
    for label in label_panel.rows:
        actual_thresholds.setdefault(
            label.horizon_sessions,
            (label.upside_threshold, label.downside_threshold),
        )
    if actual_thresholds != expected_thresholds:
        raise ForecastExperimentError(
            "forecast label thresholds differ from configuration"
        )

    features_by_sample = {row.sample_id: row for row in feature_panel.rows}
    label_sample_ids = {row.sample_id for row in label_panel.rows}
    if label_sample_ids != set(features_by_sample):
        raise ForecastExperimentError(
            "forecast labels must exactly cover the feature-panel sample manifest"
        )
    for label in label_panel.rows:
        feature = features_by_sample[label.sample_id]
        if (
            label.symbol != feature.symbol
            or label.exchange is not feature.exchange
            or label.origin_decision_time != feature.decision_time
            or label.origin_decision_date != feature.decision_date
            or label.origin_as_of_date != feature.as_of_date
        ):
            raise ForecastExperimentError(
                "forecast label identity differs from its feature sample"
            )

    calibration_fit_dates = math.floor(
        config.walk_forward.calibration_sessions * config.calibration.fit_fraction
    )
    calibration_select_dates = (
        config.walk_forward.calibration_sessions - calibration_fit_dates
    )
    try:
        expected_plan = build_purged_walk_forward_plan(
            label_panel,
            policy_version=config.policy_version,
            minimum_train_decision_dates=(
                config.walk_forward.minimum_train_sessions
            ),
            calibration_fit_decision_dates=calibration_fit_dates,
            calibration_select_decision_dates=calibration_select_dates,
            test_decision_dates=config.walk_forward.test_sessions,
            step_decision_dates=config.walk_forward.step_sessions,
            embargo_decision_dates=config.walk_forward.embargo_sessions,
        )
    except ForecastSplitError as exc:
        raise ForecastExperimentError(
            "configured walk-forward plan cannot be replayed from label evidence"
        ) from exc
    if split_plan != expected_plan:
        raise ForecastExperimentError(
            "split plan is not the exact deterministic replay of forecast configuration"
        )
    if not (
        feature_panel.readiness is label_panel.readiness
        and feature_panel.readiness is split_plan.readiness
    ):
        raise ForecastExperimentError("forecast readiness differs across bound evidence")


def _defensively_revalidate(
    value: BaseModel,
    model_type: type[BaseModel],
    name: str,
) -> None:
    """Reject ``model_copy(update=...)`` instances with stale nested identities."""

    try:
        replay = model_type.model_validate(
            value.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except ValidationError as exc:
        raise ForecastExperimentError(
            f"{name} failed defensive contract revalidation"
        ) from exc
    if replay != value:
        raise ForecastExperimentError(
            f"{name} changed during defensive contract revalidation"
        )


def _validate_result_against_inputs(
    result: ForecastExperimentResult,
    *,
    feature_panel: ForecastFeaturePanel,
    label_panel: ForecastLabelPanel,
    split_plan: ForecastPurgedWalkForwardPlan,
) -> None:
    """Close the OOS result over its exact feature, label and fold manifests."""

    if (
        result.feature_panel_id != feature_panel.panel_id
        or result.label_panel_id != label_panel.panel_id
        or result.split_plan_id != split_plan.plan_id
        or result.readiness is not feature_panel.readiness
    ):
        raise ForecastExperimentError(
            "experiment result identity differs from supplied forecast evidence"
        )
    expected_fold_ids = tuple(fold.fold_id for fold in split_plan.folds)
    if tuple(fold.fold_id for fold in result.fold_runs) != expected_fold_ids:
        raise ForecastExperimentError(
            "experiment folds differ from the exact split-plan manifest"
        )
    joined, denominator = _join_available_rows(
        feature_panel,
        label_panel,
        horizon_sessions=result.horizon_sessions,
    )
    expected_coverage = len(joined) / denominator
    if not math.isclose(
        result.label_coverage,
        expected_coverage,
        rel_tol=0.0,
        abs_tol=1e-15,
    ):
        raise ForecastExperimentError(
            "experiment label coverage does not replay from supplied evidence"
        )
    for fold_run, fold in zip(result.fold_runs, split_plan.folds, strict=True):
        train = _partition(
            joined,
            fold.train_decision_dates,
            label_cutoff=fold.calibration_fit_start_time,
        )
        calibration_fit = _partition(
            joined,
            fold.calibration_fit_decision_dates,
            label_cutoff=fold.calibration_select_start_time,
        )
        calibration_select = _partition(
            joined,
            fold.calibration_select_decision_dates,
            label_cutoff=fold.test_start_time,
        )
        test_dates = set(fold.test_decision_dates)
        expected_rows = tuple(
            row for row in joined if row.feature.decision_date in test_dates
        )
        expected_identities = tuple(
            (
                row.feature.sample_id,
                row.label.label_id,
                row.feature.decision_date,
                row.feature.symbol,
            )
            for row in expected_rows
        )
        actual_identities = tuple(
            (row.sample_id, row.label_id, row.decision_date, row.symbol)
            for row in fold_run.predictions
        )
        if actual_identities != expected_identities:
            raise ForecastExperimentError(
                "OOS predictions do not exactly cover their split-plan test rows"
            )
        feature_names = feature_panel.feature_schema.feature_names
        if (
            fold_run.probability_model.feature_names != feature_names
            or fold_run.ridge_model.feature_names != feature_names
        ):
            raise ForecastExperimentError(
                "fold model schema differs from the feature-panel schema"
            )
        train_ids = tuple(row.feature.sample_id for row in train)
        if (
            fold_run.probability_model.train_sample_ids_sha256
            != _string_sequence_sha256("forecast-ordered-sample-ids.v1", train_ids)
            or fold_run.ridge_model.train_sample_ids_sha256
            != _string_sequence_sha256("forecast-ordered-sample-ids.v1", train_ids)
        ):
            raise ForecastExperimentError(
                "fold model training manifest differs from split evidence"
            )
        fit_ids = tuple(row.feature.sample_id for row in calibration_fit)
        select_ids = tuple(row.feature.sample_id for row in calibration_select)
        if (
            fold_run.calibration.fit_sample_ids_sha256
            != _string_sequence_sha256("forecast-calibration-sample-ids.v1", fit_ids)
            or fold_run.calibration.select_sample_ids_sha256
            != _string_sequence_sha256(
                "forecast-calibration-sample-ids.v1",
                select_ids,
            )
            or fold_run.calibration.final_fit_sample_ids_sha256
            != _string_sequence_sha256(
                "forecast-calibration-sample-ids.v1",
                fit_ids + select_ids,
            )
        ):
            raise ForecastExperimentError(
                "fold calibration manifest differs from split evidence"
            )
        test_matrix = _matrix(expected_rows, feature_names=feature_names)
        raw_scores = fold_run.probability_model.decision_function(
            feature_names,
            test_matrix,
        )
        probabilities = fold_run.calibration.calibrate(raw_scores)
        expected_returns = fold_run.ridge_model.decision_function(
            feature_names,
            test_matrix,
        )
        train_targets = _binary_targets(train, target=result.target)
        naive_probability = sum(train_targets) / len(train_targets)
        for prediction, joined_row, raw_score, probability, expected_return in zip(
            fold_run.predictions,
            expected_rows,
            raw_scores,
            probabilities,
            expected_returns,
            strict=True,
        ):
            if not all(
                math.isclose(actual, expected, rel_tol=0.0, abs_tol=1e-12)
                for actual, expected in (
                    (prediction.raw_score, raw_score),
                    (prediction.calibrated_probability, probability),
                    (prediction.naive_train_probability, naive_probability),
                    (prediction.expected_excess_return, expected_return),
                    (
                        prediction.realized_excess_return,
                        float(_required_excess(joined_row.label)),
                    ),
                )
            ):
                raise ForecastExperimentError(
                    "OOS prediction values do not replay from bound fold artifacts"
                )
            if (
                prediction.outcome
                is not _binary_target(joined_row.label, target=result.target)
                or prediction.label_available_at != joined_row.label.available_at
            ):
                raise ForecastExperimentError(
                    "OOS prediction outcome differs from its bound label"
                )
        if any(
            row.train_knowledge_cutoff != fold.test_start_time
            for row in fold_run.predictions
        ):
            raise ForecastExperimentError(
                "OOS prediction cutoff differs from its split-plan boundary"
            )


def _string_sequence_sha256(domain: str, values: tuple[str, ...]) -> str:
    payload = json.dumps(
        {"domain": domain, "value": list(values)},
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _join_available_rows(
    feature_panel: ForecastFeaturePanel,
    label_panel: ForecastLabelPanel,
    *,
    horizon_sessions: int,
) -> tuple[tuple[_JoinedRow, ...], int]:
    feature_by_sample = {row.sample_id: row for row in feature_panel.rows}
    eligible_sample_ids = {
        row.sample_id for row in feature_panel.rows if row.training_eligible
    }
    relevant_labels = tuple(
        row
        for row in label_panel.rows
        if row.horizon_sessions == horizon_sessions
        and row.sample_id in eligible_sample_ids
    )
    joined: list[_JoinedRow] = []
    for label in relevant_labels:
        feature = feature_by_sample.get(label.sample_id)
        if feature is None:
            raise ForecastExperimentError("label row has no feature-panel sample")
        if label.status is ForecastLabelStatus.AVAILABLE and feature.training_eligible:
            joined.append(_JoinedRow(feature=feature, label=label))
    if len(relevant_labels) != len(eligible_sample_ids):
        raise ForecastExperimentError(
            "label coverage denominator does not match eligible feature samples"
        )
    if not relevant_labels:
        raise ForecastExperimentError("label panel has no eligible rows for requested horizon")
    if not joined:
        raise ForecastExperimentError("no complete training-eligible labels remain")
    return tuple(joined), len(relevant_labels)


def _partition(
    rows: tuple[_JoinedRow, ...],
    decision_dates: tuple[date, ...],
    *,
    label_cutoff: datetime | None,
) -> tuple[_JoinedRow, ...]:
    date_set = set(decision_dates)
    selected = tuple(row for row in rows if row.feature.decision_date in date_set)
    if label_cutoff is not None and any(
        row.label.available_at is None or row.label.available_at > label_cutoff
        for row in selected
    ):
        raise ForecastExperimentError("partition contains a label unavailable at its fit cutoff")
    return selected


def _matrix(
    rows: tuple[_JoinedRow, ...],
    *,
    feature_names: tuple[str, ...],
) -> tuple[tuple[float, ...], ...]:
    matrix: list[tuple[float, ...]] = []
    for row in rows:
        names = tuple(item.name for item in row.feature.features)
        if names != feature_names:
            raise ForecastExperimentError("feature order changed within an experiment")
        if any(item.value is None for item in row.feature.features):
            raise ForecastExperimentError("eligible model row contains a missing feature")
        values = tuple(float(item.value) for item in row.feature.features if item.value is not None)
        if any(not math.isfinite(value) for value in values):
            raise ForecastExperimentError("model matrix contains a non-finite feature")
        matrix.append(values)
    return tuple(matrix)


def _binary_targets(
    rows: tuple[_JoinedRow, ...],
    *,
    target: ForecastBinaryTarget,
) -> tuple[bool, ...]:
    return tuple(_binary_target(row.label, target=target) for row in rows)


def _binary_target(label: ForecastLabelRow, *, target: ForecastBinaryTarget) -> bool:
    value = label.upside_target if target is ForecastBinaryTarget.UPSIDE else label.downside_target
    if value is None:
        raise ForecastExperimentError("available label is missing its binary target")
    return value


def _required_excess(label: ForecastLabelRow) -> Decimal:
    if label.excess_return is None:
        raise ForecastExperimentError("available label is missing excess return")
    return label.excess_return


def _require_partition_rows(
    rows: tuple[_JoinedRow, ...],
    minimum: int,
    name: str,
) -> None:
    if len(rows) < minimum:
        raise ForecastExperimentError(f"{name} partition has fewer than {minimum} rows")


def _require_class_rows(
    rows: tuple[_JoinedRow, ...],
    *,
    target: ForecastBinaryTarget,
    minimum: int,
    name: str,
) -> None:
    targets = _binary_targets(rows, target=target)
    positive = sum(targets)
    negative = len(targets) - positive
    if positive < minimum or negative < minimum:
        raise ForecastExperimentError(
            f"{name} partition lacks the configured minimum for both classes"
        )


def _metrics_from_predictions(
    predictions: tuple[ForecastOOSPrediction, ...],
    *,
    config: ForecastConfig,
) -> ProbabilityMetricSummary:
    return evaluate_probability_outcomes(
        tuple(
            ProbabilityOutcome(
                prediction_id=row.prediction_id,
                fold_id=row.fold_id,
                session_date=row.decision_date,
                symbol=row.symbol,
                target=row.target.value,
                calibrated_probability=row.calibrated_probability,
                naive_train_probability=row.naive_train_probability,
                expected_excess_return=row.expected_excess_return,
                outcome=row.outcome,
                realized_excess_return=row.realized_excess_return,
            )
            for row in predictions
        ),
        bin_count=config.calibration.reliability_bins,
        top_k=config.promotion.precision_at_k,
        estimated_round_trip_cost_bps=(
            config.promotion.assumed_round_trip_cost_rate * 10_000.0
        ),
        log_loss_epsilon=config.calibration.log_loss_epsilon,
    )


def _fold_performance(
    fold_runs: tuple[ForecastFoldExperiment, ...],
) -> tuple[FoldPerformance, ...]:
    return tuple(
        FoldPerformance(
            fold_id=fold.fold_id,
            row_count=fold.metrics.row_count,
            brier_improvement=fold.metrics.brier_improvement,
            log_loss_improvement=fold.metrics.log_loss_improvement,
        )
        for fold in fold_runs
    )


def _linear_candidate_id(
    fold_runs: tuple[ForecastFoldExperiment, ...],
    *,
    horizon_sessions: int,
    target: ForecastBinaryTarget,
    config: ForecastConfig,
) -> str:
    """Bind every probability, calibration and Ridge artifact behind the report."""

    return _experiment_sha256(
        "forecast-linear-candidate.v1",
        {
            "family": ModelFamily.LOGISTIC_L2,
            "horizon_sessions": horizon_sessions,
            "model_ids": tuple(
                fold.probability_model.model_id for fold in fold_runs
            ),
            "ridge_model_ids": tuple(fold.ridge_model.model_id for fold in fold_runs),
            "calibration_ids": tuple(
                fold.calibration.calibration_id for fold in fold_runs
            ),
            "config_sha256": _experiment_sha256("forecast-config.v1", config),
            "policy_version": config.policy_version,
            "target": target,
        },
    )


def _challenger_capability(config: ForecastConfig) -> ChallengerCapability:
    if not config.models.lightgbm.enabled:
        return ChallengerCapability(
            status=ChallengerCapabilityStatus.DISABLED_BY_CONFIG,
            reason="LIGHTGBM_CHALLENGER_DISABLED_BY_VERSIONED_CONFIG",
        )
    available, reason = lightgbm_runtime_status()
    if not available:
        return ChallengerCapability(
            status=ChallengerCapabilityStatus.UNAVAILABLE,
            reason=f"LIGHTGBM_RUNTIME_UNAVAILABLE: {reason}",
        )
    return ChallengerCapability(
        status=ChallengerCapabilityStatus.AVAILABLE_NOT_EVALUATED,
        reason="LIGHTGBM_REQUIRES_A_SEPARATE_CHALLENGER_EXPERIMENT_AND_LINEAR_COMPARISON",
    )


def _experiment_sha256(domain: str, value: object) -> str:
    payload = json.dumps(
        {"domain": domain, "value": _experiment_json_value(value)},
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _experiment_json_value(value: object) -> Any:
    if isinstance(value, BaseModel):
        return _experiment_json_value(value.model_dump(mode="python", exclude_none=False))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): _experiment_json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_experiment_json_value(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value.normalize())
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("forecast experiment hashes reject non-finite floats")
        return {"float_hex": value.hex()}
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise TypeError(f"unsupported forecast experiment hash value: {type(value).__name__}")


__all__ = [
    "ChallengerCapability",
    "ChallengerCapabilityStatus",
    "ForecastBinaryTarget",
    "ForecastExperimentArtifactBundle",
    "ForecastExperimentError",
    "ForecastExperimentResult",
    "ForecastFoldExperiment",
    "ForecastOOSPrediction",
    "publish_forecast_experiment_artifacts",
    "run_logistic_ridge_walk_forward",
]
