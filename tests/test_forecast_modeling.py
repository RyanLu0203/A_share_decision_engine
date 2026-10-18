import hashlib

import pydantic
import pytest

from ashare_decision_engine.config import ForecastLightGBMConfig
from ashare_decision_engine.forecast.modeling import (
    FeatureAttribution,
    ForecastModelError,
    LightGBMModelArtifact,
    LightGBMParameter,
    LinearModelArtifact,
    _canonical_sha256,
    fit_lightgbm_classifier,
    fit_logistic_l2,
    fit_ridge_l2,
    lightgbm_parameters_from_config,
    lightgbm_runtime_status,
)

FEATURES = ("momentum", "quality")
MATRIX = (
    (-2.0, -1.0),
    (-1.0, -1.0),
    (-1.0, 0.0),
    (0.0, -1.0),
    (0.0, 1.0),
    (1.0, 0.0),
    (1.0, 1.0),
    (2.0, 1.0),
)
SAMPLE_IDS = tuple(f"sample-{index}" for index in range(len(MATRIX)))


def test_logistic_is_deterministic_json_safe_and_feature_ordered() -> None:
    arguments = {
        "feature_names": FEATURES,
        "matrix": MATRIX,
        "targets": (False, False, False, False, True, True, True, True),
        "sample_ids": SAMPLE_IDS,
        "c": 1.0,
        "random_seed": 1729,
    }
    first = fit_logistic_l2(**arguments)
    second = fit_logistic_l2(**arguments)

    assert first == second
    assert first.model_id == second.model_id
    probabilities = first.uncalibrated_probabilities(FEATURES, MATRIX)
    assert all(0.0 <= value <= 1.0 for value in probabilities)
    assert probabilities[0] < probabilities[-1]

    with pytest.raises(ForecastModelError, match="feature order"):
        first.decision_function(tuple(reversed(FEATURES)), MATRIX)

    tampered = first.model_dump(mode="python")
    tampered["intercept"] += 0.1
    with pytest.raises(pydantic.ValidationError, match="model_id"):
        LinearModelArtifact.model_validate(tampered)

    stale = first.model_copy(update={"intercept": first.intercept + 0.1})
    with pytest.raises(ForecastModelError, match="defensive validation"):
        stale.decision_function(FEATURES, MATRIX)


def test_ridge_outputs_magnitude_and_cannot_claim_probability() -> None:
    artifact = fit_ridge_l2(
        feature_names=FEATURES,
        matrix=MATRIX,
        targets=(-0.04, -0.03, -0.02, -0.01, 0.01, 0.02, 0.03, 0.04),
        sample_ids=SAMPLE_IDS,
        alpha=1.0,
        random_seed=1729,
    )

    predictions = artifact.decision_function(FEATURES, MATRIX)
    assert predictions[0] < predictions[-1]
    with pytest.raises(ForecastModelError, match="not probabilities"):
        artifact.uncalibrated_probabilities(FEATURES, MATRIX)


def test_probability_estimators_reject_single_class_training() -> None:
    with pytest.raises(ForecastModelError, match="both outcome classes"):
        fit_logistic_l2(
            feature_names=FEATURES,
            matrix=MATRIX,
            targets=(True,) * len(MATRIX),
            sample_ids=SAMPLE_IDS,
            c=1.0,
            random_seed=1729,
        )


def test_logistic_fails_closed_when_optimizer_does_not_converge() -> None:
    with pytest.raises(ForecastModelError, match="did not converge"):
        fit_logistic_l2(
            feature_names=FEATURES,
            matrix=MATRIX,
            targets=(False, False, False, False, True, True, True, True),
            sample_ids=SAMPLE_IDS,
            c=1.0,
            random_seed=1729,
            max_iterations=1,
        )


def test_lightgbm_artifact_parameters_are_deeply_immutable_and_revalidated() -> None:
    model_text = "synthetic-lightgbm-text"
    parameters = tuple(
        LightGBMParameter(name=name, value=value)
        for name, value in sorted(
            {
                "bagging_seed": 7,
                "data_random_seed": 7,
                "deterministic": True,
                "feature_fraction_seed": 7,
                "force_col_wise": True,
                "num_threads": 1,
                "objective": "binary",
                "seed": 7,
            }.items()
        )
    )
    fields = {
        "schema_version": "forecast-lightgbm-model.v1",
        "feature_names": ("signal",),
        "model_text": model_text,
        "model_text_sha256": hashlib.sha256(model_text.encode()).hexdigest(),
        "train_sample_ids_sha256": "a" * 64,
        "parameters": parameters,
        "random_seed": 7,
        "lightgbm_version": "0.test",
        "feature_attribution": (
            FeatureAttribution(
                feature_name="signal",
                signed_importance=1.0,
                absolute_importance=1.0,
                interpretation="NON_CAUSAL_GAIN",
            ),
        ),
    }
    artifact = LightGBMModelArtifact(
        model_id=_canonical_sha256("forecast-lightgbm-model.v1", fields),
        **fields,
    )

    with pytest.raises(pydantic.ValidationError, match="frozen"):
        artifact.parameters[0].value = False

    tampered = artifact.model_dump(mode="python")
    tampered["parameters"] = tuple(
        sorted(
            (*tampered["parameters"], {"name": "scale_pos_weight", "value": 2.0}),
            key=lambda item: item["name"],
        )
    )
    tampered["model_id"] = _canonical_sha256(
        "forecast-lightgbm-model.v1",
        {key: value for key, value in tampered.items() if key != "model_id"},
    )
    with pytest.raises(pydantic.ValidationError, match="class weighting"):
        LightGBMModelArtifact.model_validate(tampered)

    stale = artifact.model_copy(update={"model_text": "tampered"})
    with pytest.raises(ForecastModelError, match="defensive validation"):
        stale.decision_function(("signal",), ((1.0,),))


def test_lightgbm_challenger_enforces_deterministic_probability_parameters() -> None:
    with pytest.raises(ForecastModelError, match="deterministic"):
        fit_lightgbm_classifier(
            feature_names=FEATURES,
            matrix=MATRIX,
            targets=(False, False, False, False, True, True, True, True),
            sample_ids=SAMPLE_IDS,
            parameters={"deterministic": False, "force_col_wise": True, "num_threads": 1},
            random_seed=1729,
        )

    with pytest.raises(ForecastModelError, match="class weighting"):
        fit_lightgbm_classifier(
            feature_names=FEATURES,
            matrix=MATRIX,
            targets=(False, False, False, False, True, True, True, True),
            sample_ids=SAMPLE_IDS,
            parameters={
                "deterministic": True,
                "force_col_wise": True,
                "num_threads": 1,
                "is_unbalance": True,
            },
            random_seed=1729,
        )


def test_lightgbm_probe_is_import_safe_and_explicit() -> None:
    available, reason = lightgbm_runtime_status()
    assert isinstance(available, bool)
    assert (available and reason is None) or (not available and reason)


def test_lightgbm_config_maps_to_the_closed_native_parameter_profile() -> None:
    config = ForecastLightGBMConfig(n_estimators=17, num_leaves=7, max_depth=3)
    parameters = lightgbm_parameters_from_config(config)

    assert parameters["num_boost_round"] == 17
    assert parameters["num_leaves"] == 7
    assert parameters["deterministic"] is True
    assert parameters["force_col_wise"] is True
    assert parameters["num_threads"] == 1

    stale = config.model_copy(update={"learning_rate": -1.0})
    with pytest.raises(ForecastModelError, match="defensive validation"):
        lightgbm_parameters_from_config(stale)


def test_lightgbm_native_text_round_trip_when_runtime_is_available() -> None:
    available, reason = lightgbm_runtime_status()
    if not available:
        pytest.skip(reason or "LightGBM runtime unavailable")
    parameters = lightgbm_parameters_from_config(
        ForecastLightGBMConfig(
            n_estimators=5,
            num_leaves=3,
            max_depth=2,
            min_child_samples=1,
        )
    )
    artifact = fit_lightgbm_classifier(
        feature_names=FEATURES,
        matrix=MATRIX,
        targets=(False, False, False, False, True, True, True, True),
        sample_ids=SAMPLE_IDS,
        parameters=parameters,
        random_seed=1729,
    )

    scores = artifact.decision_function(FEATURES, MATRIX)
    assert len(scores) == len(MATRIX)
    assert scores[0] < scores[-1]
