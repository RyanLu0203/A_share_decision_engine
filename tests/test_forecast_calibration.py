import pydantic
import pytest

from ashare_decision_engine.forecast.calibration import (
    CalibrationArtifact,
    CalibrationError,
    CalibrationMethod,
    select_and_fit_calibrator,
)


def _calibrator(*, allow_isotonic: bool = False) -> CalibrationArtifact:
    fit_scores = (-3.0, -2.0, -1.0, -0.5, 0.5, 1.0, 2.0, 3.0)
    fit_targets = (False, False, False, True, False, True, True, True)
    select_scores = (-2.5, -1.5, -0.8, -0.2, 0.2, 0.8, 1.5, 2.5)
    select_targets = (False, False, False, False, True, True, True, True)
    return select_and_fit_calibrator(
        base_model_id="a" * 64,
        fit_scores=fit_scores,
        fit_targets=fit_targets,
        fit_sample_ids=tuple(f"fit-{index}" for index in range(len(fit_scores))),
        select_scores=select_scores,
        select_targets=select_targets,
        select_sample_ids=tuple(f"select-{index}" for index in range(len(select_scores))),
        allow_isotonic=allow_isotonic,
        minimum_isotonic_rows=8,
        minimum_isotonic_class_rows=3,
        random_seed=1729,
    )


def test_platt_calibration_is_validation_only_deterministic_and_bounded() -> None:
    first = _calibrator()
    second = _calibrator()

    assert first == second
    assert first.method is CalibrationMethod.PLATT
    assert first.fit_sample_ids_sha256 != first.final_fit_sample_ids_sha256
    assert first.log_loss_epsilon == 1e-15
    assert tuple(item.method for item in first.candidate_scores) == (CalibrationMethod.PLATT,)
    probabilities = first.calibrate((-100.0, -1.0, 0.0, 1.0, 100.0))
    assert probabilities == tuple(sorted(probabilities))
    assert all(0.0 <= value <= 1.0 for value in probabilities)


def test_isotonic_is_considered_only_when_versioned_minimums_pass() -> None:
    artifact = _calibrator(allow_isotonic=True)
    assert {item.method for item in artifact.candidate_scores} == {
        CalibrationMethod.PLATT,
        CalibrationMethod.ISOTONIC,
    }


def test_calibration_rejects_overlap_and_single_class() -> None:
    with pytest.raises(CalibrationError, match="disjoint"):
        select_and_fit_calibrator(
            base_model_id="a" * 64,
            fit_scores=(-1.0, 1.0),
            fit_targets=(False, True),
            fit_sample_ids=("same", "fit"),
            select_scores=(-1.0, 1.0),
            select_targets=(False, True),
            select_sample_ids=("same", "select"),
            allow_isotonic=False,
            minimum_isotonic_rows=100,
            minimum_isotonic_class_rows=10,
            random_seed=1,
        )

    with pytest.raises(CalibrationError, match="both outcome classes"):
        select_and_fit_calibrator(
            base_model_id="a" * 64,
            fit_scores=(-1.0, 1.0),
            fit_targets=(False, True),
            fit_sample_ids=("fit-1", "fit-2"),
            select_scores=(-1.0, 1.0),
            select_targets=(True, True),
            select_sample_ids=("select-1", "select-2"),
            allow_isotonic=False,
            minimum_isotonic_rows=100,
            minimum_isotonic_class_rows=10,
            random_seed=1,
        )


def test_calibration_parameters_are_tamper_evident() -> None:
    artifact = _calibrator()
    tampered = artifact.model_dump(mode="python")
    tampered["platt_intercept"] += 0.1
    with pytest.raises(pydantic.ValidationError, match="calibration_id"):
        CalibrationArtifact.model_validate(tampered)

    stale = artifact.model_copy(
        update={"platt_intercept": artifact.platt_intercept + 0.1},  # type: ignore[operator]
    )
    with pytest.raises(CalibrationError, match="defensive validation"):
        stale.calibrate((0.0,))


def test_platt_fails_closed_when_optimizer_does_not_converge() -> None:
    with pytest.raises(CalibrationError, match="did not converge"):
        select_and_fit_calibrator(
            base_model_id="a" * 64,
            fit_scores=(-100.0, -2.0, -1.0, 1.0, 2.0, 100.0),
            fit_targets=(False, True, False, True, False, True),
            fit_sample_ids=tuple(f"fit-{index}" for index in range(6)),
            select_scores=(-3.0, -2.0, -1.0, 1.0, 2.0, 3.0),
            select_targets=(False, False, True, False, True, True),
            select_sample_ids=tuple(f"select-{index}" for index in range(6)),
            allow_isotonic=False,
            minimum_isotonic_rows=6,
            minimum_isotonic_class_rows=2,
            random_seed=1,
            platt_max_iterations=1,
        )
