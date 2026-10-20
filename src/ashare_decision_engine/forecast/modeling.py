"""Deterministic, lazy-loaded Forecast V1 estimator adapters.

No optional ML dependency is imported at module import time.  Fitted linear
models are represented as strict JSON-safe parameters rather than pickle or
joblib payloads, so replay never executes arbitrary serialized Python code.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
import warnings
from enum import Enum, StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from ashare_decision_engine.config import ForecastLightGBMConfig


class ForecastDependencyError(RuntimeError):
    """Raised when an explicitly requested optional ML runtime is unavailable."""


class ForecastModelError(ValueError):
    """Raised when estimator inputs cannot produce a trustworthy model."""


class ModelFamily(StrEnum):
    LOGISTIC_L2 = "LOGISTIC_L2"
    RIDGE_L2 = "RIDGE_L2"
    LIGHTGBM = "LIGHTGBM"


class _StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )


FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]
PositiveFloat = Annotated[float, Field(gt=0.0, allow_inf_nan=False)]


class FeatureAttribution(_StrictModel):
    schema_version: Literal["forecast-feature-attribution.v1"] = (
        "forecast-feature-attribution.v1"
    )
    feature_name: Annotated[str, Field(min_length=1)]
    signed_importance: FiniteFloat
    absolute_importance: Annotated[float, Field(ge=0.0, allow_inf_nan=False)]
    interpretation: Literal["STANDARDIZED_COEFFICIENT", "NON_CAUSAL_GAIN"]

    @model_validator(mode="after")
    def validate_absolute_value(self) -> Self:
        if not math.isclose(
            self.absolute_importance,
            abs(self.signed_importance),
            rel_tol=0.0,
            abs_tol=1e-12,
        ):
            raise ValueError("absolute_importance must match signed_importance")
        return self


class LinearModelArtifact(_StrictModel):
    """Safe, JSON-only representation of a fitted Logistic or Ridge model."""

    schema_version: Literal["forecast-linear-model.v1"] = "forecast-linear-model.v1"
    model_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    family: Literal[ModelFamily.LOGISTIC_L2, ModelFamily.RIDGE_L2]
    feature_names: Annotated[tuple[str, ...], Field(min_length=1)]
    scaler_mean: tuple[FiniteFloat, ...]
    scaler_scale: tuple[PositiveFloat, ...]
    coefficients: tuple[FiniteFloat, ...]
    intercept: FiniteFloat
    train_sample_ids_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    parameter_value: PositiveFloat
    maximum_iterations: Annotated[StrictInt, Field(gt=0)] | None
    random_seed: StrictInt
    python_version: Annotated[str, Field(min_length=1)]
    numpy_version: Annotated[str, Field(min_length=1)]
    sklearn_version: Annotated[str, Field(min_length=1)]
    feature_attribution: tuple[FeatureAttribution, ...]

    @field_validator("feature_names")
    @classmethod
    def validate_feature_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not name for name in value) or len(value) != len(set(value)):
            raise ValueError("feature_names must be non-empty and unique")
        return value

    @model_validator(mode="after")
    def validate_shapes_and_identity(self) -> Self:
        width = len(self.feature_names)
        if not (
            len(self.scaler_mean)
            == len(self.scaler_scale)
            == len(self.coefficients)
            == len(self.feature_attribution)
            == width
        ):
            raise ValueError("linear artifact vectors must match feature_names")
        if self.family is ModelFamily.LOGISTIC_L2 and self.maximum_iterations is None:
            raise ValueError("Logistic artifact requires maximum_iterations")
        if self.family is ModelFamily.RIDGE_L2 and self.maximum_iterations is not None:
            raise ValueError("Ridge artifact cannot contain maximum_iterations")
        if tuple(item.feature_name for item in self.feature_attribution) != tuple(
            sorted(
                self.feature_names,
                key=lambda name: (
                    -abs(self.coefficients[self.feature_names.index(name)]),
                    name,
                ),
            )
        ):
            raise ValueError("feature attribution must be deterministically importance-sorted")
        expected = _linear_model_id(self.model_dump(mode="json", exclude={"model_id"}))
        if self.model_id != expected:
            raise ValueError("linear model_id does not match canonical artifact content")
        return self

    def decision_function(
        self,
        feature_names: tuple[str, ...],
        matrix: tuple[tuple[float, ...], ...],
    ) -> tuple[float, ...]:
        artifact = _defensively_revalidate_model_artifact(
            self,
            LinearModelArtifact,
            name="linear model artifact",
        )
        _validate_prediction_matrix(feature_names, matrix, expected=artifact.feature_names)
        result: list[float] = []
        for row in matrix:
            score = artifact.intercept + math.fsum(
                ((value - mean) / scale) * coefficient
                for value, mean, scale, coefficient in zip(
                    row,
                    artifact.scaler_mean,
                    artifact.scaler_scale,
                    artifact.coefficients,
                    strict=True,
                )
            )
            if not math.isfinite(score):
                raise ForecastModelError("linear inference produced a non-finite score")
            result.append(score)
        return tuple(result)

    def uncalibrated_probabilities(
        self,
        feature_names: tuple[str, ...],
        matrix: tuple[tuple[float, ...], ...],
    ) -> tuple[float, ...]:
        artifact = _defensively_revalidate_model_artifact(
            self,
            LinearModelArtifact,
            name="linear model artifact",
        )
        if artifact.family is not ModelFamily.LOGISTIC_L2:
            raise ForecastModelError("Ridge scores are not probabilities")
        return tuple(
            _sigmoid(value)
            for value in artifact.decision_function(feature_names, matrix)
        )


class LightGBMParameter(_StrictModel):
    """One immutable, canonically ordered native LightGBM parameter."""

    name: Annotated[str, Field(min_length=1, pattern=r"^[a-z][a-z0-9_]*$")]
    value: bool | float | int | str


class LightGBMModelArtifact(_StrictModel):
    """Native LightGBM text plus an exact environment and data manifest."""

    schema_version: Literal["forecast-lightgbm-model.v1"] = (
        "forecast-lightgbm-model.v1"
    )
    model_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    feature_names: Annotated[tuple[str, ...], Field(min_length=1)]
    model_text: Annotated[str, Field(min_length=1)]
    model_text_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    train_sample_ids_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    parameters: tuple[LightGBMParameter, ...]
    random_seed: StrictInt
    lightgbm_version: Annotated[str, Field(min_length=1)]
    feature_attribution: tuple[FeatureAttribution, ...]

    @field_validator("feature_names")
    @classmethod
    def validate_feature_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not name for name in value) or len(value) != len(set(value)):
            raise ValueError("LightGBM feature_names must be non-empty and unique")
        return value

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        parameter_names = tuple(item.name for item in self.parameters)
        if parameter_names != tuple(sorted(set(parameter_names))):
            raise ValueError("LightGBM parameters must be unique and name-sorted")
        parameters = {item.name: item.value for item in self.parameters}
        required: dict[str, bool | int | str] = {
            "deterministic": True,
            "force_col_wise": True,
            "num_threads": 1,
            "objective": "binary",
            "seed": self.random_seed,
            "feature_fraction_seed": self.random_seed,
            "bagging_seed": self.random_seed,
            "data_random_seed": self.random_seed,
        }
        if any(parameters.get(key) != value for key, value in required.items()):
            raise ValueError("LightGBM artifact violates the deterministic seed profile")
        if {"is_unbalance", "scale_pos_weight"}.intersection(parameters):
            raise ValueError("LightGBM probability artifact cannot use class weighting")
        attribution_names = tuple(
            item.feature_name for item in self.feature_attribution
        )
        if set(attribution_names) != set(self.feature_names) or len(
            attribution_names
        ) != len(self.feature_names):
            raise ValueError("LightGBM attribution must exactly cover feature_names")
        if self.feature_attribution != tuple(
            sorted(
                self.feature_attribution,
                key=lambda item: (-item.absolute_importance, item.feature_name),
            )
        ):
            raise ValueError("LightGBM attribution must be importance-sorted")
        if hashlib.sha256(self.model_text.encode("utf-8")).hexdigest() != self.model_text_sha256:
            raise ValueError("LightGBM model text hash mismatch")
        expected = _canonical_sha256(
            "forecast-lightgbm-model.v1",
            self.model_dump(mode="json", exclude={"model_id"}),
        )
        if self.model_id != expected:
            raise ValueError("LightGBM model_id does not match canonical artifact content")
        return self

    def decision_function(
        self,
        feature_names: tuple[str, ...],
        matrix: tuple[tuple[float, ...], ...],
    ) -> tuple[float, ...]:
        """Replay native raw margins only in the exact registered LightGBM runtime."""

        artifact = _defensively_revalidate_model_artifact(
            self,
            LightGBMModelArtifact,
            name="LightGBM model artifact",
        )
        _validate_prediction_matrix(feature_names, matrix, expected=artifact.feature_names)
        try:
            import lightgbm as lgb
            import numpy as np
        except (ImportError, OSError) as exc:
            raise ForecastDependencyError(
                "LightGBM replay requires the optional 'ml' extra and native OpenMP runtime"
            ) from exc
        runtime_version = importlib.metadata.version("lightgbm")
        if runtime_version != artifact.lightgbm_version:
            raise ForecastDependencyError(
                "LightGBM replay runtime differs from the fitted artifact manifest"
            )
        booster = lgb.Booster(model_str=artifact.model_text)
        prediction = booster.predict(
            np.asarray(matrix, dtype=np.float64),
            raw_score=True,
        )
        result = tuple(float(value) for value in prediction)
        if len(result) != len(matrix) or any(not math.isfinite(value) for value in result):
            raise ForecastModelError("LightGBM replay produced invalid raw scores")
        return result


def fit_logistic_l2(
    *,
    feature_names: tuple[str, ...],
    matrix: tuple[tuple[float, ...], ...],
    targets: tuple[bool, ...],
    sample_ids: tuple[str, ...],
    c: float,
    random_seed: int,
    max_iterations: int = 2_000,
) -> LinearModelArtifact:
    """Fit the registered Logistic baseline with a train-only scaler."""

    _validate_training_inputs(feature_names, matrix, sample_ids)
    if len(targets) != len(matrix):
        raise ForecastModelError("targets must match the training matrix row count")
    if len(set(targets)) != 2:
        raise ForecastModelError("Logistic training requires both outcome classes")
    if not math.isfinite(c) or c <= 0.0:
        raise ForecastModelError("Logistic C must be finite and positive")
    if type(max_iterations) is not int or max_iterations <= 0:
        raise ForecastModelError("Logistic max_iterations must be a positive integer")

    try:
        import numpy as np
        from sklearn.exceptions import ConvergenceWarning
        from sklearn.linear_model import LogisticRegression
        from sklearn.preprocessing import StandardScaler
    except (ImportError, OSError) as exc:
        raise ForecastDependencyError(
            "Forecast Logistic requires the optional 'ml' dependency set"
        ) from exc

    values = np.asarray(matrix, dtype=np.float64)
    scaler = StandardScaler().fit(values)
    transformed = scaler.transform(values)
    estimator = LogisticRegression(
        C=c,
        solver="lbfgs",
        max_iter=max_iterations,
        random_state=random_seed,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ConvergenceWarning)
        estimator.fit(transformed, np.asarray(targets, dtype=np.int8))
    if any(issubclass(item.category, ConvergenceWarning) for item in caught):
        raise ForecastModelError(
            "Logistic training did not converge within maximum_iterations"
        )
    coefficients = tuple(float(value) for value in estimator.coef_[0])
    return _build_linear_artifact(
        family=ModelFamily.LOGISTIC_L2,
        feature_names=feature_names,
        scaler_mean=tuple(float(value) for value in scaler.mean_),
        scaler_scale=tuple(float(value) for value in scaler.scale_),
        coefficients=coefficients,
        intercept=float(estimator.intercept_[0]),
        sample_ids=sample_ids,
        parameter_value=c,
        maximum_iterations=max_iterations,
        random_seed=random_seed,
    )


def fit_ridge_l2(
    *,
    feature_names: tuple[str, ...],
    matrix: tuple[tuple[float, ...], ...],
    targets: tuple[float, ...],
    sample_ids: tuple[str, ...],
    alpha: float,
    random_seed: int,
) -> LinearModelArtifact:
    """Fit a Ridge magnitude/ranking baseline; its output is never a probability."""

    _validate_training_inputs(feature_names, matrix, sample_ids)
    if len(targets) != len(matrix) or any(not math.isfinite(value) for value in targets):
        raise ForecastModelError("finite Ridge targets must match the training matrix")
    if not math.isfinite(alpha) or alpha <= 0.0:
        raise ForecastModelError("Ridge alpha must be finite and positive")
    try:
        import numpy as np
        from sklearn.linear_model import Ridge
        from sklearn.preprocessing import StandardScaler
    except (ImportError, OSError) as exc:
        raise ForecastDependencyError(
            "Forecast Ridge requires the optional 'ml' dependency set"
        ) from exc

    values = np.asarray(matrix, dtype=np.float64)
    scaler = StandardScaler().fit(values)
    transformed = scaler.transform(values)
    estimator = Ridge(alpha=alpha, solver="svd").fit(
        transformed,
        np.asarray(targets, dtype=np.float64),
    )
    coefficients = tuple(float(value) for value in estimator.coef_)
    return _build_linear_artifact(
        family=ModelFamily.RIDGE_L2,
        feature_names=feature_names,
        scaler_mean=tuple(float(value) for value in scaler.mean_),
        scaler_scale=tuple(float(value) for value in scaler.scale_),
        coefficients=coefficients,
        intercept=float(estimator.intercept_),
        sample_ids=sample_ids,
        parameter_value=alpha,
        maximum_iterations=None,
        random_seed=random_seed,
    )


def fit_lightgbm_classifier(
    *,
    feature_names: tuple[str, ...],
    matrix: tuple[tuple[float, ...], ...],
    targets: tuple[bool, ...],
    sample_ids: tuple[str, ...],
    parameters: dict[str, bool | float | int | str],
    random_seed: int,
) -> LightGBMModelArtifact:
    """Fit the optional challenger, failing explicitly when its native runtime is absent."""

    _validate_training_inputs(feature_names, matrix, sample_ids)
    if len(targets) != len(matrix) or len(set(targets)) != 2:
        raise ForecastModelError("LightGBM training requires two classes and aligned targets")
    required = {
        "deterministic": True,
        "force_col_wise": True,
        "num_threads": 1,
    }
    if any(parameters.get(key) != value for key, value in required.items()):
        raise ForecastModelError(
            "LightGBM parameters must set deterministic=true, force_col_wise=true, num_threads=1"
        )
    forbidden = {"is_unbalance", "scale_pos_weight"}.intersection(parameters)
    if forbidden:
        raise ForecastModelError(
            "probability challenger forbids class weighting parameters that distort calibration"
        )
    try:
        import lightgbm as lgb
        import numpy as np
    except (ImportError, OSError) as exc:
        raise ForecastDependencyError(
            "LightGBM challenger unavailable; install the 'ml' extra and native OpenMP runtime"
        ) from exc

    effective: dict[str, bool | float | int | str] = {
        "objective": "binary",
        "verbosity": -1,
        "seed": random_seed,
        "feature_fraction_seed": random_seed,
        "bagging_seed": random_seed,
        "data_random_seed": random_seed,
        **parameters,
    }
    rounds_raw = effective.pop("num_boost_round", 100)
    if isinstance(rounds_raw, bool) or not isinstance(rounds_raw, int) or rounds_raw <= 0:
        raise ForecastModelError("num_boost_round must be a positive integer")
    dataset = lgb.Dataset(
        np.asarray(matrix, dtype=np.float64),
        label=np.asarray(targets, dtype=np.int8),
        feature_name=list(feature_names),
        free_raw_data=False,
    )
    booster = lgb.train(effective, dataset, num_boost_round=rounds_raw)
    model_text = str(booster.model_to_string())
    gains = tuple(float(value) for value in booster.feature_importance(importance_type="gain"))
    attributions = tuple(
        sorted(
            (
                FeatureAttribution(
                    feature_name=name,
                    signed_importance=gain,
                    absolute_importance=abs(gain),
                    interpretation="NON_CAUSAL_GAIN",
                )
                for name, gain in zip(feature_names, gains, strict=True)
            ),
            key=lambda item: (-item.absolute_importance, item.feature_name),
        )
    )
    data: dict[str, Any] = {
        "schema_version": "forecast-lightgbm-model.v1",
        "feature_names": feature_names,
        "model_text": model_text,
        "model_text_sha256": hashlib.sha256(model_text.encode("utf-8")).hexdigest(),
        "train_sample_ids_sha256": _ordered_ids_sha256(sample_ids),
        "parameters": tuple(
            LightGBMParameter(name=name, value=value)
            for name, value in sorted(
                (effective | {"num_boost_round": rounds_raw}).items()
            )
        ),
        "random_seed": random_seed,
        "lightgbm_version": importlib.metadata.version("lightgbm"),
        "feature_attribution": attributions,
    }
    data["model_id"] = _canonical_sha256("forecast-lightgbm-model.v1", data)
    return LightGBMModelArtifact.model_validate(data)


def lightgbm_runtime_status() -> tuple[bool, str | None]:
    """Probe the optional challenger without affecting baseline imports."""

    try:
        import lightgbm  # noqa: F401
    except (ImportError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, None


def lightgbm_parameters_from_config(
    config: ForecastLightGBMConfig,
) -> dict[str, bool | float | int | str]:
    """Map the closed config profile to native deterministic training parameters."""

    if type(config) is not ForecastLightGBMConfig:
        raise TypeError("config must be a ForecastLightGBMConfig")
    config = _defensively_revalidate_model_artifact(
        config,
        ForecastLightGBMConfig,
        name="LightGBM config",
    )
    return {
        "boosting_type": config.boosting_type,
        "num_leaves": config.num_leaves,
        "max_depth": config.max_depth,
        "learning_rate": config.learning_rate,
        "num_boost_round": config.n_estimators,
        "min_child_samples": config.min_child_samples,
        "min_split_gain": config.min_split_gain,
        "feature_fraction": config.feature_fraction,
        "bagging_fraction": config.bagging_fraction,
        "bagging_freq": config.bagging_freq,
        "lambda_l1": config.lambda_l1,
        "lambda_l2": config.lambda_l2,
        "deterministic": config.deterministic,
        "force_col_wise": config.force_col_wise,
        "num_threads": config.num_threads,
    }


def _build_linear_artifact(
    *,
    family: Literal[ModelFamily.LOGISTIC_L2, ModelFamily.RIDGE_L2],
    feature_names: tuple[str, ...],
    scaler_mean: tuple[float, ...],
    scaler_scale: tuple[float, ...],
    coefficients: tuple[float, ...],
    intercept: float,
    sample_ids: tuple[str, ...],
    parameter_value: float,
    maximum_iterations: int | None,
    random_seed: int,
) -> LinearModelArtifact:
    import platform

    attributions = tuple(
        sorted(
            (
                FeatureAttribution(
                    feature_name=name,
                    signed_importance=coefficient,
                    absolute_importance=abs(coefficient),
                    interpretation="STANDARDIZED_COEFFICIENT",
                )
                for name, coefficient in zip(feature_names, coefficients, strict=True)
            ),
            key=lambda item: (-item.absolute_importance, item.feature_name),
        )
    )
    data: dict[str, Any] = {
        "schema_version": "forecast-linear-model.v1",
        "family": family,
        "feature_names": feature_names,
        "scaler_mean": scaler_mean,
        "scaler_scale": scaler_scale,
        "coefficients": coefficients,
        "intercept": intercept,
        "train_sample_ids_sha256": _ordered_ids_sha256(sample_ids),
        "parameter_value": parameter_value,
        "maximum_iterations": maximum_iterations,
        "random_seed": random_seed,
        "python_version": platform.python_version(),
        "numpy_version": importlib.metadata.version("numpy"),
        "sklearn_version": importlib.metadata.version("scikit-learn"),
        "feature_attribution": attributions,
    }
    data["model_id"] = _linear_model_id(data)
    return LinearModelArtifact.model_validate(data)


def _validate_training_inputs(
    feature_names: tuple[str, ...],
    matrix: tuple[tuple[float, ...], ...],
    sample_ids: tuple[str, ...],
) -> None:
    if not feature_names or len(feature_names) != len(set(feature_names)):
        raise ForecastModelError("feature_names must be non-empty and unique")
    if not matrix or len(matrix) != len(sample_ids):
        raise ForecastModelError("sample_ids must match a non-empty training matrix")
    if len(sample_ids) != len(set(sample_ids)):
        raise ForecastModelError("training sample_ids must be unique")
    for row in matrix:
        if len(row) != len(feature_names) or any(not math.isfinite(value) for value in row):
            raise ForecastModelError("training matrix must be finite and rectangular")


def _validate_prediction_matrix(
    feature_names: tuple[str, ...],
    matrix: tuple[tuple[float, ...], ...],
    *,
    expected: tuple[str, ...],
) -> None:
    if feature_names != expected:
        raise ForecastModelError("prediction feature order does not match the model schema")
    for row in matrix:
        if len(row) != len(expected) or any(not math.isfinite(value) for value in row):
            raise ForecastModelError("prediction matrix must be finite and rectangular")


def _defensively_revalidate_model_artifact[ModelT: BaseModel](
    value: ModelT,
    model_type: type[ModelT],
    *,
    name: str,
) -> ModelT:
    if type(value) is not model_type:
        raise TypeError(f"{name} must be an exact {model_type.__name__}")
    try:
        canonical = model_type.model_validate(
            value.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as exc:
        raise ForecastModelError(f"{name} failed defensive validation") from exc
    if canonical != value:
        raise ForecastModelError(f"{name} is not canonical")
    return canonical


def _ordered_ids_sha256(values: tuple[str, ...]) -> str:
    return _canonical_sha256("forecast-ordered-sample-ids.v1", list(values))


def _linear_model_id(value: object) -> str:
    return _canonical_sha256("forecast-linear-model.v1", value)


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
    "FeatureAttribution",
    "ForecastDependencyError",
    "ForecastModelError",
    "LightGBMModelArtifact",
    "LightGBMParameter",
    "LinearModelArtifact",
    "ModelFamily",
    "fit_lightgbm_classifier",
    "fit_logistic_l2",
    "fit_ridge_l2",
    "lightgbm_parameters_from_config",
    "lightgbm_runtime_status",
]
