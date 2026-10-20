"""Validation-only probability calibration for Forecast V1."""

from __future__ import annotations

import hashlib
import json
import math
import warnings
from enum import Enum, StrEnum
from itertools import pairwise
from statistics import fmean
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from ashare_decision_engine.forecast.modeling import ForecastDependencyError


class CalibrationError(ValueError):
    """Raised when calibration evidence is insufficient or inconsistent."""


class CalibrationMethod(StrEnum):
    PLATT = "PLATT"
    ISOTONIC = "ISOTONIC"


class _StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )


FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]


class CalibrationCandidateScore(_StrictModel):
    schema_version: Literal["forecast-calibration-candidate-score.v1"] = (
        "forecast-calibration-candidate-score.v1"
    )
    method: CalibrationMethod
    selection_brier_score: Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
    selection_log_loss: Annotated[float, Field(ge=0.0, allow_inf_nan=False)]


class CalibrationArtifact(_StrictModel):
    """Safe JSON parameters for Platt or piecewise-linear isotonic calibration."""

    schema_version: Literal["forecast-calibration-artifact.v1"] = (
        "forecast-calibration-artifact.v1"
    )
    calibration_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    method: CalibrationMethod
    base_model_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    fit_sample_ids_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    select_sample_ids_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    final_fit_sample_ids_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    log_loss_epsilon: Annotated[float, Field(gt=0.0, lt=0.5, allow_inf_nan=False)]
    platt_max_iterations: Annotated[int, Field(gt=0)]
    platt_coefficient: FiniteFloat | None = None
    platt_intercept: FiniteFloat | None = None
    isotonic_x_thresholds: tuple[FiniteFloat, ...] = ()
    isotonic_y_thresholds: tuple[
        Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)], ...
    ] = ()
    candidate_scores: Annotated[tuple[CalibrationCandidateScore, ...], Field(min_length=1)]

    @field_validator("candidate_scores")
    @classmethod
    def validate_candidate_scores(
        cls,
        value: tuple[CalibrationCandidateScore, ...],
    ) -> tuple[CalibrationCandidateScore, ...]:
        methods = tuple(item.method for item in value)
        if methods != tuple(sorted(methods)) or len(methods) != len(set(methods)):
            raise ValueError("candidate scores must be unique and method-sorted")
        return value

    @model_validator(mode="after")
    def validate_parameters_and_identity(self) -> Self:
        if self.method is CalibrationMethod.PLATT:
            if self.platt_coefficient is None or self.platt_intercept is None:
                raise ValueError("Platt calibration requires coefficient and intercept")
            if self.isotonic_x_thresholds or self.isotonic_y_thresholds:
                raise ValueError("Platt calibration cannot contain isotonic thresholds")
        else:
            if self.platt_coefficient is not None or self.platt_intercept is not None:
                raise ValueError("isotonic calibration cannot contain Platt parameters")
            if len(self.isotonic_x_thresholds) < 2:
                raise ValueError("isotonic calibration requires at least two thresholds")
            if len(self.isotonic_x_thresholds) != len(self.isotonic_y_thresholds):
                raise ValueError("isotonic x/y thresholds must have equal length")
            if any(
                current <= previous
                for previous, current in pairwise(self.isotonic_x_thresholds)
            ):
                raise ValueError("isotonic x thresholds must be strictly increasing")
            if any(
                current < previous
                for previous, current in pairwise(self.isotonic_y_thresholds)
            ):
                raise ValueError("isotonic y thresholds must be nondecreasing")
        expected = _canonical_sha256(
            "forecast-calibration-artifact.v1",
            self.model_dump(mode="json", exclude={"calibration_id"}),
        )
        if self.calibration_id != expected:
            raise ValueError("calibration_id does not match canonical artifact content")
        return self

    def calibrate(self, raw_scores: tuple[float, ...]) -> tuple[float, ...]:
        artifact = _defensively_revalidate_calibration_artifact(self)
        if any(not math.isfinite(value) for value in raw_scores):
            raise CalibrationError("raw calibration scores must be finite")
        if artifact.method is CalibrationMethod.PLATT:
            assert artifact.platt_coefficient is not None
            assert artifact.platt_intercept is not None
            return tuple(
                _sigmoid(
                    artifact.platt_coefficient * value
                    + artifact.platt_intercept
                )
                for value in raw_scores
            )
        return tuple(
            _isotonic_interpolate(
                value,
                artifact.isotonic_x_thresholds,
                artifact.isotonic_y_thresholds,
            )
            for value in raw_scores
        )


def select_and_fit_calibrator(
    *,
    base_model_id: str,
    fit_scores: tuple[float, ...],
    fit_targets: tuple[bool, ...],
    fit_sample_ids: tuple[str, ...],
    select_scores: tuple[float, ...],
    select_targets: tuple[bool, ...],
    select_sample_ids: tuple[str, ...],
    allow_isotonic: bool,
    minimum_isotonic_rows: int,
    minimum_isotonic_class_rows: int,
    random_seed: int,
    log_loss_epsilon: float = 1e-15,
    platt_max_iterations: int = 2_000,
) -> CalibrationArtifact:
    """Choose on a later validation slice, then refit on the complete validation block."""

    _validate_partition(fit_scores, fit_targets, fit_sample_ids, name="calibration fit")
    _validate_partition(select_scores, select_targets, select_sample_ids, name="calibration select")
    if set(fit_sample_ids).intersection(select_sample_ids):
        raise CalibrationError("calibration fit and selection samples must be disjoint")
    if len(base_model_id) != 64 or any(character not in "0123456789abcdef" for character in base_model_id):
        raise CalibrationError("base_model_id must be a lowercase SHA256")
    if minimum_isotonic_rows <= 0 or minimum_isotonic_class_rows <= 0:
        raise CalibrationError("isotonic minimums must be positive")
    if not math.isfinite(log_loss_epsilon) or not 0.0 < log_loss_epsilon < 0.5:
        raise CalibrationError("log_loss_epsilon must be finite and between zero and 0.5")
    if type(platt_max_iterations) is not int or platt_max_iterations <= 0:
        raise CalibrationError("platt_max_iterations must be a positive integer")

    fit_platt = _fit_platt(
        fit_scores,
        fit_targets,
        random_seed=random_seed,
        max_iterations=platt_max_iterations,
    )
    candidates: dict[CalibrationMethod, tuple[Any, tuple[float, ...]]] = {
        CalibrationMethod.PLATT: (
            fit_platt,
            _apply_platt(fit_platt, select_scores),
        )
    }
    combined_targets = fit_targets + select_targets
    isotonic_eligible = (
        allow_isotonic
        and len(fit_scores) >= minimum_isotonic_rows
        and sum(fit_targets) >= minimum_isotonic_class_rows
        and len(fit_targets) - sum(fit_targets) >= minimum_isotonic_class_rows
    )
    if isotonic_eligible:
        fit_isotonic = _fit_isotonic(fit_scores, fit_targets)
        candidates[CalibrationMethod.ISOTONIC] = (
            fit_isotonic,
            _apply_isotonic(fit_isotonic, select_scores),
        )

    scored: list[CalibrationCandidateScore] = []
    for method, (_, probabilities) in candidates.items():
        scored.append(
            CalibrationCandidateScore(
                method=method,
                selection_brier_score=_brier(probabilities, select_targets),
                selection_log_loss=_log_loss(
                    probabilities,
                    select_targets,
                    epsilon=log_loss_epsilon,
                ),
            )
        )
    scored.sort(key=lambda item: item.method)
    selected = min(
        scored,
        key=lambda item: (
            item.selection_brier_score,
            item.selection_log_loss,
            0 if item.method is CalibrationMethod.PLATT else 1,
        ),
    ).method

    all_scores = fit_scores + select_scores
    all_sample_ids = fit_sample_ids + select_sample_ids
    if selected is CalibrationMethod.PLATT:
        fitted = _fit_platt(
            all_scores,
            combined_targets,
            random_seed=random_seed,
            max_iterations=platt_max_iterations,
        )
        data: dict[str, Any] = {
            "schema_version": "forecast-calibration-artifact.v1",
            "method": selected,
            "base_model_id": base_model_id,
            "fit_sample_ids_sha256": _ordered_ids_sha256(fit_sample_ids),
            "select_sample_ids_sha256": _ordered_ids_sha256(select_sample_ids),
            "final_fit_sample_ids_sha256": _ordered_ids_sha256(all_sample_ids),
            "log_loss_epsilon": log_loss_epsilon,
            "platt_max_iterations": platt_max_iterations,
            "platt_coefficient": fitted[0],
            "platt_intercept": fitted[1],
            "isotonic_x_thresholds": (),
            "isotonic_y_thresholds": (),
            "candidate_scores": tuple(scored),
        }
    else:
        fitted_iso = _fit_isotonic(all_scores, combined_targets)
        x_thresholds, y_thresholds = _extract_isotonic(fitted_iso)
        data = {
            "schema_version": "forecast-calibration-artifact.v1",
            "method": selected,
            "base_model_id": base_model_id,
            "fit_sample_ids_sha256": _ordered_ids_sha256(fit_sample_ids),
            "select_sample_ids_sha256": _ordered_ids_sha256(select_sample_ids),
            "final_fit_sample_ids_sha256": _ordered_ids_sha256(all_sample_ids),
            "log_loss_epsilon": log_loss_epsilon,
            "platt_max_iterations": platt_max_iterations,
            "platt_coefficient": None,
            "platt_intercept": None,
            "isotonic_x_thresholds": x_thresholds,
            "isotonic_y_thresholds": y_thresholds,
            "candidate_scores": tuple(scored),
        }
    data["calibration_id"] = _canonical_sha256(
        "forecast-calibration-artifact.v1",
        data,
    )
    return CalibrationArtifact.model_validate(data)


def _validate_partition(
    scores: tuple[float, ...],
    targets: tuple[bool, ...],
    sample_ids: tuple[str, ...],
    *,
    name: str,
) -> None:
    if not scores or len(scores) != len(targets) or len(scores) != len(sample_ids):
        raise CalibrationError(f"{name} scores, targets and sample IDs must align")
    if any(not math.isfinite(value) for value in scores):
        raise CalibrationError(f"{name} scores must be finite")
    if len(sample_ids) != len(set(sample_ids)):
        raise CalibrationError(f"{name} sample IDs must be unique")
    if len(set(targets)) != 2:
        raise CalibrationError(f"{name} requires both outcome classes")


def _defensively_revalidate_calibration_artifact(
    value: CalibrationArtifact,
) -> CalibrationArtifact:
    if type(value) is not CalibrationArtifact:
        raise TypeError("calibration artifact must be an exact CalibrationArtifact")
    try:
        canonical = CalibrationArtifact.model_validate(
            value.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as exc:
        raise CalibrationError(
            "calibration artifact failed defensive validation"
        ) from exc
    if canonical != value:
        raise CalibrationError("calibration artifact is not canonical")
    return canonical


def _fit_platt(
    scores: tuple[float, ...],
    targets: tuple[bool, ...],
    *,
    random_seed: int,
    max_iterations: int,
) -> tuple[float, float]:
    try:
        import numpy as np
        from sklearn.exceptions import ConvergenceWarning
        from sklearn.linear_model import LogisticRegression
    except (ImportError, OSError) as exc:
        raise ForecastDependencyError(
            "probability calibration requires the optional 'ml' dependency set"
        ) from exc
    estimator = LogisticRegression(
        C=1.0,
        solver="lbfgs",
        max_iter=max_iterations,
        random_state=random_seed,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ConvergenceWarning)
        estimator.fit(
            np.asarray(scores, dtype=np.float64).reshape(-1, 1),
            np.asarray(targets, dtype=np.int8),
        )
    if any(issubclass(item.category, ConvergenceWarning) for item in caught):
        raise CalibrationError(
            "Platt calibration did not converge within platt_max_iterations"
        )
    return float(estimator.coef_[0, 0]), float(estimator.intercept_[0])


def _fit_isotonic(scores: tuple[float, ...], targets: tuple[bool, ...]) -> Any:
    try:
        import numpy as np
        from sklearn.isotonic import IsotonicRegression
    except (ImportError, OSError) as exc:
        raise ForecastDependencyError(
            "isotonic calibration requires the optional 'ml' dependency set"
        ) from exc
    return IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0).fit(
        np.asarray(scores, dtype=np.float64),
        np.asarray(targets, dtype=np.int8),
    )


def _apply_platt(parameters: tuple[float, float], scores: tuple[float, ...]) -> tuple[float, ...]:
    coefficient, intercept = parameters
    return tuple(_sigmoid(coefficient * value + intercept) for value in scores)


def _apply_isotonic(estimator: Any, scores: tuple[float, ...]) -> tuple[float, ...]:
    values = estimator.predict(list(scores))
    return tuple(float(value) for value in values)


def _extract_isotonic(estimator: Any) -> tuple[tuple[float, ...], tuple[float, ...]]:
    return (
        tuple(float(value) for value in estimator.X_thresholds_),
        tuple(float(value) for value in estimator.y_thresholds_),
    )


def _brier(probabilities: tuple[float, ...], targets: tuple[bool, ...]) -> float:
    return fmean(
        (probability - (1.0 if target else 0.0)) ** 2
        for probability, target in zip(probabilities, targets, strict=True)
    )


def _log_loss(
    probabilities: tuple[float, ...],
    targets: tuple[bool, ...],
    *,
    epsilon: float,
) -> float:
    return fmean(
        -(
            (1.0 if target else 0.0) * math.log(min(max(probability, epsilon), 1.0 - epsilon))
            + (0.0 if target else 1.0)
            * math.log(1.0 - min(max(probability, epsilon), 1.0 - epsilon))
        )
        for probability, target in zip(probabilities, targets, strict=True)
    )


def _isotonic_interpolate(
    value: float,
    x_thresholds: tuple[float, ...],
    y_thresholds: tuple[float, ...],
) -> float:
    if value <= x_thresholds[0]:
        return y_thresholds[0]
    if value >= x_thresholds[-1]:
        return y_thresholds[-1]
    low = 0
    high = len(x_thresholds) - 1
    while high - low > 1:
        middle = (low + high) // 2
        if value < x_thresholds[middle]:
            high = middle
        else:
            low = middle
    span = x_thresholds[high] - x_thresholds[low]
    weight = (value - x_thresholds[low]) / span
    return y_thresholds[low] + weight * (y_thresholds[high] - y_thresholds[low])


def _ordered_ids_sha256(values: tuple[str, ...]) -> str:
    return _canonical_sha256("forecast-calibration-sample-ids.v1", list(values))


def _canonical_sha256(domain: str, value: object) -> str:
    payload = json.dumps(
        {"domain": domain, "value": _canonical_value(value)},
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _canonical_value(value: object) -> object:
    if isinstance(value, BaseModel):
        return _canonical_value(value.model_dump(mode="json", exclude_none=False))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): _canonical_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_canonical_value(item) for item in value]
    return value


def _sigmoid(value: float) -> float:
    if value >= 0.0:
        exponential = math.exp(-value)
        return 1.0 / (1.0 + exponential)
    exponential = math.exp(value)
    return exponential / (1.0 + exponential)


__all__ = [
    "CalibrationArtifact",
    "CalibrationCandidateScore",
    "CalibrationError",
    "CalibrationMethod",
    "select_and_fit_calibrator",
]
