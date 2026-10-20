from collections.abc import Callable
from datetime import date
from typing import Any

import pydantic
import pytest

from ashare_decision_engine.forecast.metrics import (
    ForecastEventTarget,
    ForecastMetricError,
    ProbabilityMetricSummary,
    ProbabilityOutcome,
    evaluate_probability_outcomes,
)


def _row(
    identifier: str,
    session: date,
    symbol: str,
    probability: float,
    outcome: bool,
    excess_return: float,
    *,
    target: ForecastEventTarget = ForecastEventTarget.UPSIDE,
    expected_excess_return: float | None = None,
) -> ProbabilityOutcome:
    return ProbabilityOutcome(
        prediction_id=identifier,
        fold_id="fold-1",
        session_date=session,
        symbol=symbol,
        target=target,
        calibrated_probability=probability,
        naive_train_probability=0.5,
        expected_excess_return=(
            excess_return
            if expected_excess_return is None
            else expected_excess_return
        ),
        outcome=outcome,
        realized_excess_return=excess_return,
    )


def test_probability_metrics_are_reconstructable_and_cost_aware() -> None:
    rows = (
        _row("p1", date(2025, 1, 2), "000001.SZ", 0.9, True, 0.04),
        _row("p2", date(2025, 1, 2), "000002.SZ", 0.6, True, 0.02),
        _row("p3", date(2025, 1, 2), "000003.SZ", 0.1, False, -0.03),
        _row("p4", date(2025, 1, 3), "000001.SZ", 0.8, True, 0.03),
        _row("p5", date(2025, 1, 3), "000002.SZ", 0.4, False, -0.01),
        _row("p6", date(2025, 1, 3), "000003.SZ", 0.2, False, -0.02),
    )

    summary = evaluate_probability_outcomes(
        rows,
        bin_count=5,
        top_k=1,
        estimated_round_trip_cost_bps=20.0,
    )

    assert summary.row_count == 6
    assert summary.positive_count == 3
    assert sum(item.count for item in summary.reliability_bins) == 6
    assert summary.brier_score == pytest.approx((0.01 + 0.16 + 0.01 + 0.04 + 0.16 + 0.04) / 6)
    assert summary.naive_brier_score == 0.25
    assert summary.brier_improvement > 0
    assert summary.log_loss_improvement > 0
    assert summary.precision_at_k == 1.0
    assert summary.precision_lift_at_k == pytest.approx(2.0)
    assert summary.mean_daily_rank_ic > 0.9
    assert summary.mean_cost_adjusted_top_k_excess_return == pytest.approx(0.033)


def test_downside_event_probability_is_separate_from_long_ridge_ranking() -> None:
    rows = (
        _row(
            "p1",
            date(2025, 1, 2),
            "000001.SZ",
            0.9,
            True,
            -0.04,
            target=ForecastEventTarget.DOWNSIDE,
            expected_excess_return=-0.04,
        ),
        _row(
            "p2",
            date(2025, 1, 2),
            "000002.SZ",
            0.1,
            False,
            0.03,
            target=ForecastEventTarget.DOWNSIDE,
            expected_excess_return=0.03,
        ),
        _row(
            "p3",
            date(2025, 1, 2),
            "000003.SZ",
            0.2,
            False,
            0.01,
            target=ForecastEventTarget.DOWNSIDE,
            expected_excess_return=0.01,
        ),
    )

    summary = evaluate_probability_outcomes(
        rows,
        bin_count=2,
        top_k=1,
        estimated_round_trip_cost_bps=20.0,
    )

    assert summary.target == ForecastEventTarget.DOWNSIDE
    assert summary.precision_at_k == 1.0
    assert summary.mean_daily_rank_ic == pytest.approx(1.0)
    assert summary.mean_cost_adjusted_top_k_excess_return == pytest.approx(0.028)


def test_probability_metrics_reject_duplicate_prediction_identity() -> None:
    rows = (
        _row("same", date(2025, 1, 2), "000001.SZ", 0.9, True, 0.04),
        _row("same", date(2025, 1, 3), "000002.SZ", 0.1, False, -0.03),
    )
    with pytest.raises(ForecastMetricError, match="must be unique"):
        evaluate_probability_outcomes(
            rows,
            bin_count=5,
            top_k=1,
            estimated_round_trip_cost_bps=0.0,
        )


def test_probability_metrics_reject_duplicate_semantic_oos_identity() -> None:
    rows = (
        _row("p1", date(2025, 1, 2), "000001.SZ", 0.9, True, 0.04),
        _row("p2", date(2025, 1, 2), "000001.SZ", 0.1, False, -0.03),
    )
    with pytest.raises(ForecastMetricError, match="fold/session/symbol"):
        evaluate_probability_outcomes(
            rows,
            bin_count=5,
            top_k=1,
            estimated_round_trip_cost_bps=0.0,
        )


def test_probability_metrics_reject_mixed_event_targets() -> None:
    rows = (
        _row("p1", date(2025, 1, 2), "000001.SZ", 0.9, True, 0.04),
        _row(
            "p2",
            date(2025, 1, 2),
            "000002.SZ",
            0.9,
            True,
            -0.04,
            target=ForecastEventTarget.DOWNSIDE,
        ),
    )
    with pytest.raises(ForecastMetricError, match="one independent event target"):
        evaluate_probability_outcomes(
            rows,
            bin_count=5,
            top_k=1,
            estimated_round_trip_cost_bps=0.0,
        )


@pytest.mark.parametrize(
    ("mutator", "message"),
    (
        (
            lambda raw: raw.__setitem__(
                "brier_improvement",
                raw["brier_improvement"] + 0.01,
            ),
            "brier improvement",
        ),
        (
            lambda raw: raw.__setitem__(
                "log_loss_improvement",
                raw["log_loss_improvement"] + 0.01,
            ),
            "log-loss improvement",
        ),
        (
            lambda raw: raw.__setitem__(
                "expected_calibration_error",
                raw["expected_calibration_error"] + 0.01,
            ),
            "ECE",
        ),
        (
            lambda raw: raw.__setitem__(
                "maximum_calibration_error",
                raw["maximum_calibration_error"] + 0.01,
            ),
            "maximum calibration error",
        ),
        (
            lambda raw: raw["reliability_bins"][0].__setitem__(
                "upper_bound",
                raw["reliability_bins"][0]["upper_bound"] - 0.01,
            ),
            "fixed-width boundaries",
        ),
        (
            lambda raw: raw["reliability_bins"][0].__setitem__(
                "includes_upper_bound",
                True,
            ),
            "only the final reliability bin",
        ),
        (
            lambda raw: raw["reliability_bins"][0].__setitem__(
                "absolute_gap",
                raw["reliability_bins"][0]["absolute_gap"] + 0.01,
            ),
            "gap must reconstruct",
        ),
    ),
)
def test_probability_summary_revalidates_reconstructable_arithmetic(
    mutator: Callable[[dict[str, Any]], None],
    message: str,
) -> None:
    summary = evaluate_probability_outcomes(
        (
            _row("p1", date(2025, 1, 2), "000001.SZ", 0.9, True, 0.04),
            _row("p2", date(2025, 1, 2), "000002.SZ", 0.1, False, -0.03),
        ),
        bin_count=2,
        top_k=1,
        estimated_round_trip_cost_bps=20.0,
    )
    raw = summary.model_dump(mode="python")
    mutator(raw)

    with pytest.raises(pydantic.ValidationError, match=message):
        ProbabilityMetricSummary.model_validate(raw)


def test_probability_metrics_defensively_revalidate_model_copy() -> None:
    valid = _row("p1", date(2025, 1, 2), "000001.SZ", 0.9, True, 0.04)
    forged = valid.model_copy(update={"calibrated_probability": 2.0})

    with pytest.raises(ForecastMetricError, match="defensive validation"):
        evaluate_probability_outcomes(
            (forged,),
            bin_count=2,
            top_k=1,
            estimated_round_trip_cost_bps=0.0,
        )


@pytest.mark.parametrize(
    ("bin_count", "top_k", "cost_bps"),
    [(1, 1, 0.0), (5, 0, 0.0), (5, 1, -1.0)],
)
def test_probability_metric_policy_is_explicitly_bounded(
    bin_count: int,
    top_k: int,
    cost_bps: float,
) -> None:
    rows = (_row("p1", date(2025, 1, 2), "000001.SZ", 0.9, True, 0.04),)
    with pytest.raises(ForecastMetricError):
        evaluate_probability_outcomes(
            rows,
            bin_count=bin_count,
            top_k=top_k,
            estimated_round_trip_cost_bps=cost_bps,
        )
