from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.forecast.contracts import (
    ForecastLabelPanel,
    ForecastLabelStatus,
    ForecastReadiness,
    canonical_forecast_sha256,
    create_forecast_label_panel,
    create_forecast_label_row,
)
from ashare_decision_engine.forecast.splits import (
    FORECAST_EMBARGO_POLICY_VERSION,
    FORECAST_PURGED_FOLD_FORMAT_VERSION,
    FORECAST_WALK_FORWARD_PLAN_FORMAT_VERSION,
    FORECAST_WALK_FORWARD_PROFILE_VERSION,
    ForecastPurgedWalkForwardPlan,
    ForecastSplitError,
    build_purged_walk_forward_plan,
)


def _label_panel(
    count: int,
    *,
    delayed_indices: frozenset[int] = frozenset(),
    reverse_input: bool = False,
) -> ForecastLabelPanel:
    start = date(2024, 1, 1)
    rows = []
    for index in range(count):
        decision_date = start + timedelta(days=index)
        endpoint = decision_date + timedelta(days=1)
        normal_available_at = datetime(
            endpoint.year,
            endpoint.month,
            endpoint.day,
            8,
            tzinfo=UTC,
        )
        available_at = (
            datetime(2024, 2, 15, 8, tzinfo=UTC)
            if index in delayed_indices
            else normal_available_at
        )
        for symbol, exchange in (
            ("000001.SZ", Exchange.SZSE),
            ("600000.SH", Exchange.SSE),
        ):
            sample_id = canonical_forecast_sha256(
                "forecast-test-sample.v1",
                {"date": decision_date, "symbol": symbol},
            )
            rows.append(
                create_forecast_label_row(
                    label_version="forecast-labels.v1",
                    policy_version="forecast-policy.v1",
                    label_source_sha256="7" * 64,
                    sample_id=sample_id,
                    symbol=symbol,
                    exchange=exchange,
                    origin_decision_time=datetime(
                        decision_date.year,
                        decision_date.month,
                        decision_date.day,
                        0,
                        30,
                        tzinfo=UTC,
                    ),
                    origin_decision_date=decision_date,
                    origin_as_of_date=decision_date - timedelta(days=1),
                    horizon_sessions=1,
                    label_end_session_date=endpoint,
                    available_at=available_at,
                    stock_forward_return=Decimal("0"),
                    benchmark_forward_return=Decimal("0"),
                    excess_return=Decimal("0"),
                    return_quantum=Decimal("0.000000000001"),
                    upside_threshold=Decimal("0.01"),
                    downside_threshold=Decimal("-0.01"),
                    upside_target=False,
                    downside_target=False,
                    status=ForecastLabelStatus.AVAILABLE,
                )
            )
    input_rows = tuple(reversed(rows)) if reverse_input else tuple(rows)
    return create_forecast_label_panel(
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        feature_panel_id="6" * 64,
        label_source_sha256="7" * 64,
        benchmark_id="equal_weight_effective_universe_daily.v1",
        label_as_of=datetime(2024, 3, 1, tzinfo=UTC),
        return_quantum=Decimal("0.000000000001"),
        horizons=(1,),
        rows=input_rows,
        readiness=ForecastReadiness.SYNTHETIC_VALIDATED,
        policy_use_authorized=False,
    )


def _plan(panel: ForecastLabelPanel) -> ForecastPurgedWalkForwardPlan:
    return build_purged_walk_forward_plan(
        panel,
        policy_version="forecast-policy.v1",
        minimum_train_decision_dates=2,
        calibration_fit_decision_dates=4,
        calibration_select_decision_dates=4,
        test_decision_dates=2,
        step_decision_dates=2,
        embargo_decision_dates=1,
    )


def test_walk_forward_is_deterministic_expanding_and_test_blocks_do_not_overlap() -> None:
    plan = _plan(_label_panel(24))
    replay = _plan(_label_panel(24, reverse_input=True))

    assert plan.plan_id == replay.plan_id
    assert plan.profile_version == FORECAST_WALK_FORWARD_PROFILE_VERSION
    assert plan.embargo_policy_version == FORECAST_EMBARGO_POLICY_VERSION
    assert plan.policy_use_authorized is False
    test_sets = [set(fold.test_decision_dates) for fold in plan.folds]
    assert all(
        left.isdisjoint(right)
        for index, left in enumerate(test_sets)
        for right in test_sets[index + 1 :]
    )
    assert all(
        set(previous.train_decision_dates).issubset(current.train_decision_dates)
        for previous, current in pairwise(plan.folds)
    )


def test_purge_uses_actual_endpoint_and_availability_time_for_whole_dates() -> None:
    panel = _label_panel(24, delayed_indices=frozenset({0}))
    plan = _plan(panel)
    first = plan.folds[0]
    start = date(2024, 1, 1)

    assert start in first.purged_decision_dates
    assert start not in first.train_decision_dates
    assert all(
        sum(row.origin_decision_date == decision_date for row in panel.rows) == 2
        for decision_date in (
            first.train_decision_dates
            + first.calibration_fit_decision_dates
            + first.calibration_select_decision_dates
            + first.test_decision_dates
        )
    )


def test_walk_forward_rejects_history_without_one_complete_safe_fold() -> None:
    with pytest.raises(ForecastSplitError, match="insufficient"):
        _plan(_label_panel(10))


def test_walk_forward_rejects_embargo_shorter_than_longest_horizon() -> None:
    with pytest.raises(ForecastSplitError, match="longest label horizon"):
        build_purged_walk_forward_plan(
            _label_panel(24),
            policy_version="forecast-policy.v1",
            minimum_train_decision_dates=2,
            calibration_fit_decision_dates=4,
            calibration_select_decision_dates=4,
            test_decision_dates=2,
            step_decision_dates=2,
            embargo_decision_dates=0,
        )


def test_purge_never_silently_shrinks_calibration_session_blocks() -> None:
    baseline = _plan(_label_panel(30))
    delayed = _plan(_label_panel(30, delayed_indices=frozenset({4})))

    assert delayed.folds[0].test_decision_dates[0] > baseline.folds[0].test_decision_dates[0]
    assert all(
        len(fold.calibration_fit_decision_dates)
        == delayed.calibration_fit_decision_dates
        and len(fold.calibration_select_decision_dates)
        == delayed.calibration_select_decision_dates
        for fold in delayed.folds
    )


def test_every_fold_has_one_complete_embargo_segment_at_each_boundary() -> None:
    plan = _plan(_label_panel(30))

    for fold in plan.folds:
        boundaries = (
            (fold.train_decision_dates[-1], fold.calibration_fit_decision_dates[0]),
            (
                fold.calibration_fit_decision_dates[-1],
                fold.calibration_select_decision_dates[0],
            ),
            (fold.calibration_select_decision_dates[-1], fold.test_decision_dates[0]),
        )
        assert all(
            sum(left < item < right for item in fold.embargo_decision_dates)
            == plan.embargo_decision_dates
            for left, right in boundaries
        )


def test_plan_validator_rejects_declared_calibration_length_mismatch() -> None:
    plan = _plan(_label_panel(30))
    fields = plan.model_dump(mode="python", exclude={"plan_id"})
    folds = list(fields["folds"])
    first = dict(folds[0])
    first["calibration_fit_decision_dates"] = first[
        "calibration_fit_decision_dates"
    ][:-1]
    fold_payload = {key: value for key, value in first.items() if key != "fold_id"}
    first["fold_id"] = canonical_forecast_sha256(
        FORECAST_PURGED_FOLD_FORMAT_VERSION,
        fold_payload,
    )
    folds[0] = first
    fields["folds"] = tuple(folds)

    with pytest.raises(ValidationError, match="wrong calibration-fit length"):
        ForecastPurgedWalkForwardPlan(
            plan_id=canonical_forecast_sha256(
                FORECAST_WALK_FORWARD_PLAN_FORMAT_VERSION,
                fields,
            ),
            **fields,  # type: ignore[arg-type]
        )


def test_plan_validator_rejects_missing_boundary_embargo_date() -> None:
    plan = _plan(_label_panel(30))
    fields = plan.model_dump(mode="python", exclude={"plan_id"})
    folds = list(fields["folds"])
    first = dict(folds[0])
    first["embargo_decision_dates"] = first["embargo_decision_dates"][1:]
    fold_payload = {key: value for key, value in first.items() if key != "fold_id"}
    first["fold_id"] = canonical_forecast_sha256(
        FORECAST_PURGED_FOLD_FORMAT_VERSION,
        fold_payload,
    )
    folds[0] = first
    fields["folds"] = tuple(folds)

    with pytest.raises(ValidationError, match="one complete segment"):
        ForecastPurgedWalkForwardPlan(
            plan_id=canonical_forecast_sha256(
                FORECAST_WALK_FORWARD_PLAN_FORMAT_VERSION,
                fields,
            ),
            **fields,  # type: ignore[arg-type]
        )


def test_all_unavailable_signal_dates_do_not_count_as_split_sessions() -> None:
    rows = tuple(
        create_forecast_label_row(
            label_version=row.label_version,
            policy_version=row.policy_version,
            label_source_sha256=row.label_source_sha256,
            sample_id=row.sample_id,
            symbol=row.symbol,
            exchange=row.exchange,
            origin_decision_time=row.origin_decision_time,
            origin_decision_date=row.origin_decision_date,
            origin_as_of_date=row.origin_as_of_date,
            horizon_sessions=row.horizon_sessions,
            label_end_session_date=None,
            available_at=None,
            stock_forward_return=None,
            benchmark_forward_return=None,
            excess_return=None,
            return_quantum=row.return_quantum,
            upside_threshold=row.upside_threshold,
            downside_threshold=row.downside_threshold,
            upside_target=None,
            downside_target=None,
            status=ForecastLabelStatus.HORIZON_UNAVAILABLE,
        )
        for row in _label_panel(24).rows
    )
    unavailable_panel = create_forecast_label_panel(
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        feature_panel_id="6" * 64,
        label_source_sha256="7" * 64,
        benchmark_id="equal_weight_effective_universe_daily.v1",
        label_as_of=datetime(2024, 3, 1, tzinfo=UTC),
        return_quantum=Decimal("0.000000000001"),
        horizons=(1,),
        rows=rows,
        readiness=ForecastReadiness.SYNTHETIC_VALIDATED,
        policy_use_authorized=False,
    )

    with pytest.raises(ForecastSplitError, match="insufficient"):
        _plan(unavailable_panel)


def test_split_builder_rejects_stale_model_copy_label_panel() -> None:
    panel = _label_panel(24, delayed_indices=frozenset({0}))
    first_date = panel.rows[0].origin_decision_date
    stale_rows = tuple(
        row.model_copy(
            update={
                "available_at": datetime(2024, 1, 2, 8, tzinfo=UTC),
            }
        )
        if row.origin_decision_date == first_date
        else row
        for row in panel.rows
    )
    stale_panel = panel.model_copy(update={"rows": stale_rows})

    with pytest.raises(ForecastSplitError, match="defensive validation"):
        _plan(stale_panel)
