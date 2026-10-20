from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

import pytest

from ashare_decision_engine.config import (
    ForecastCalibrationConfig,
    ForecastConfig,
    ForecastLabelConfig,
    ForecastLightGBMConfig,
    ForecastModelConfig,
    ForecastPromotionConfig,
    ForecastWalkForwardConfig,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.forecast.contracts import (
    ForecastFeaturePanel,
    ForecastFeatureValue,
    ForecastInputMode,
    ForecastLabelPanel,
    ForecastReturnSeriesKind,
    create_forecast_feature_panel,
    create_forecast_feature_row,
    create_forecast_feature_schema,
    create_forecast_label_panel,
    create_forecast_label_row,
    create_forecast_open_session_sequence,
    create_forecast_return_observation,
    create_forecast_source_gate,
)
from ashare_decision_engine.forecast.experiment import (
    ChallengerCapabilityStatus,
    ForecastBinaryTarget,
    publish_forecast_experiment_artifacts,
    run_logistic_ridge_walk_forward,
)
from ashare_decision_engine.forecast.labels import build_forecast_label_panel
from ashare_decision_engine.forecast.promotion import ForecastRegistryStatus
from ashare_decision_engine.forecast.registry import load_forecast_artifact
from ashare_decision_engine.forecast.splits import (
    ForecastPurgedWalkForwardPlan,
    build_purged_walk_forward_plan,
)

_BENCHMARK = "equal_weight_effective_universe_daily.v1"
_DISCOVERY_ID = "3" * 64
_SYMBOLS = ("000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ")


def _config() -> ForecastConfig:
    return ForecastConfig(
        horizons_trading_days=(3, 5, 10, 20),
        labels=ForecastLabelConfig(
            upside_excess_return_thresholds=(0.005, 0.0075, 0.0125, 0.020),
            downside_excess_return_thresholds=(-0.005, -0.0075, -0.0125, -0.020),
        ),
        walk_forward=ForecastWalkForwardConfig(
            minimum_train_sessions=41,
            calibration_sessions=80,
            test_sessions=20,
            step_sessions=20,
            embargo_sessions=20,
            minimum_train_rows=8,
            minimum_calibration_rows=16,
            minimum_test_rows=8,
            minimum_class_rows=2,
        ),
        models=ForecastModelConfig(
            seed=1729,
            logistic_c=1.0,
            logistic_max_iterations=2_000,
            ridge_alpha=1.0,
            lightgbm=ForecastLightGBMConfig(enabled=False),
        ),
        calibration=ForecastCalibrationConfig(
            fit_fraction=0.5,
            minimum_samples_per_partition=4,
            reliability_bins=4,
            log_loss_epsilon=1e-12,
        ),
        promotion=ForecastPromotionConfig(
            minimum_folds=2,
            minimum_oos_rows=16,
            minimum_label_coverage=0.9,
            minimum_brier_improvement=1e-9,
            minimum_log_loss_improvement=1e-9,
            maximum_expected_calibration_error=1.0,
            minimum_winning_fold_fraction=0.75,
            maximum_single_fold_improvement_share=0.99,
            precision_at_k=1,
            assumed_round_trip_cost_rate=0.002,
            minimum_top_k_cost_adjusted_excess_return=0.0,
            require_cost_aware_backtest=True,
        ),
    )


def _panels(config: ForecastConfig) -> tuple[ForecastFeaturePanel, ForecastLabelPanel]:
    start = date(2024, 1, 1)
    sessions = tuple(start + timedelta(days=index) for index in range(242))
    schema = create_forecast_feature_schema(
        feature_set_version=config.feature_set_version,
        feature_names=("signal", "quality"),
    )
    gate = create_forecast_source_gate(
        input_mode=ForecastInputMode.SYNTHETIC_CLOSED,
        source_ids=(_DISCOVERY_ID,),
        historical_universe_coverage_attested=True,
        historical_session_calendar_attested=True,
        benchmark_history_attested=True,
        corporate_action_reconciliation_attested=True,
    )
    signal_by_symbol = {
        "000001.SZ": Decimal("-1.5"),
        "000002.SZ": Decimal("-0.5"),
        "000003.SZ": Decimal("0.5"),
        "000004.SZ": Decimal("1.5"),
    }
    feature_rows = tuple(
        create_forecast_feature_row(
            policy_version=config.policy_version,
            feature_set_version=config.feature_set_version,
            decision_snapshot_id="1" * 64,
            market_sector_baseline_id="2" * 64,
            stock_discovery_baseline_id=_DISCOVERY_ID,
            decision_time=datetime.combine(decision_date, datetime.min.time(), UTC)
            + timedelta(minutes=30),
            as_of_date=as_of_date,
            symbol=symbol,
            exchange=Exchange.SZSE,
            quality_status=QualityStatus.GREEN,
            candidate_eligible=True,
            features=(
                ForecastFeatureValue(name="signal", value=signal_by_symbol[symbol]),
                ForecastFeatureValue(name="quality", value=Decimal("0.8")),
            ),
        )
        for as_of_date, decision_date in pairwise(sessions[:222])
        for symbol in _SYMBOLS
    )
    feature_panel = create_forecast_feature_panel(
        policy_version=config.policy_version,
        schema=schema,
        source_gate=gate,
        rows=tuple(reversed(feature_rows)),
    )
    calendar = create_forecast_open_session_sequence(
        exchange=Exchange.SZSE,
        start_date=sessions[0],
        end_date=sessions[-1],
        open_sessions=sessions,
        available_at=datetime(2023, 12, 31, tzinfo=UTC),
        source_reference="synthetic://calendar/szse",
        source_content_sha256="4" * 64,
    )
    return_by_symbol = {
        "000001.SZ": Decimal("-0.020"),
        "000002.SZ": Decimal("-0.010"),
        "000003.SZ": Decimal("0.010"),
        "000004.SZ": Decimal("0.020"),
    }
    observations = []
    for previous, current in pairwise(sessions):
        close_at = datetime.combine(current, datetime.min.time(), UTC) + timedelta(hours=7)
        observations.append(
            create_forecast_return_observation(
                series_kind=ForecastReturnSeriesKind.BENCHMARK,
                series_id=_BENCHMARK,
                session_date=current,
                previous_session_date=previous,
                session_close_at=close_at,
                available_at=close_at,
                return_value=Decimal("0"),
                source_reference=f"synthetic://benchmark/{current.isoformat()}",
                source_content_sha256="5" * 64,
            )
        )
        observations.extend(
            create_forecast_return_observation(
                series_kind=ForecastReturnSeriesKind.STOCK,
                series_id=symbol,
                session_date=current,
                previous_session_date=previous,
                session_close_at=close_at,
                available_at=close_at,
                return_value=return_by_symbol[symbol],
                source_reference=f"synthetic://stock/{symbol}/{current.isoformat()}",
                source_content_sha256="6" * 64,
            )
            for symbol in _SYMBOLS
        )
    label_panel = build_forecast_label_panel(
        feature_panel,
        label_version=config.label_version,
        policy_version=config.policy_version,
        horizons=config.horizons_trading_days,
        upside_thresholds={
            3: Decimal("0.005"),
            5: Decimal("0.0075"),
            10: Decimal("0.0125"),
            20: Decimal("0.020"),
        },
        downside_thresholds={
            3: Decimal("-0.005"),
            5: Decimal("-0.0075"),
            10: Decimal("-0.0125"),
            20: Decimal("-0.020"),
        },
        benchmark_id=config.benchmark,
        label_as_of=datetime(2025, 1, 1, tzinfo=UTC),
        calendar_sequences=(calendar,),
        return_observations=tuple(reversed(observations)),
        return_quantum=Decimal(str(config.labels.return_quantum)),
    )
    return feature_panel, label_panel


def _plan(
    config: ForecastConfig,
    label_panel: ForecastLabelPanel,
) -> ForecastPurgedWalkForwardPlan:
    fit_dates = int(
        config.walk_forward.calibration_sessions * config.calibration.fit_fraction
    )
    return build_purged_walk_forward_plan(
        label_panel,
        policy_version=config.policy_version,
        minimum_train_decision_dates=config.walk_forward.minimum_train_sessions,
        calibration_fit_decision_dates=fit_dates,
        calibration_select_decision_dates=(
            config.walk_forward.calibration_sessions - fit_dates
        ),
        test_decision_dates=config.walk_forward.test_sessions,
        step_decision_dates=config.walk_forward.step_sessions,
        embargo_decision_dates=config.walk_forward.embargo_sessions,
    )


def test_offline_walk_forward_emits_calibrated_oos_and_immutable_artifacts(
    tmp_path: Path,
) -> None:
    config = _config()
    feature_panel, label_panel = _panels(config)
    plan = _plan(config, label_panel)

    first = run_logistic_ridge_walk_forward(
        feature_panel,
        label_panel,
        plan,
        horizon_sessions=3,
        target=ForecastBinaryTarget.UPSIDE,
        config=config,
    )
    replay = run_logistic_ridge_walk_forward(
        feature_panel,
        label_panel,
        plan,
        horizon_sessions=3,
        target=ForecastBinaryTarget.UPSIDE,
        config=config,
    )

    assert first == replay
    assert len(first.fold_runs) == 2
    assert first.pooled_metrics.row_count == 160
    assert first.label_coverage == 1.0
    assert first.promotion_assessment.statistical_eligible is False
    assert "COST_AWARE_BACKTEST_UNAVAILABLE" in first.promotion_assessment.blockers
    assert first.promotion_assessment.effective_status is ForecastRegistryStatus.DISABLED
    assert first.policy_use_authorized is False
    assert first.execution_authorized is False
    assert first.challenger_capability.status is ChallengerCapabilityStatus.DISABLED_BY_CONFIG
    assert all(
        row.is_oos and 0.0 <= row.calibrated_probability <= 1.0
        for fold in first.fold_runs
        for row in fold.predictions
    )

    root = tmp_path / "forecast-artifacts"
    bundle = publish_forecast_experiment_artifacts(
        root,
        feature_panel=feature_panel,
        label_panel=label_panel,
        split_plan=plan,
        result=first,
    )
    repeated = publish_forecast_experiment_artifacts(
        root,
        feature_panel=feature_panel,
        label_panel=label_panel,
        split_plan=plan,
        result=first,
    )

    assert bundle == repeated
    stored = load_forecast_artifact(root, bundle.experiment)
    assert stored["artifact_role"] == "forecast_experiment_with_oos_predictions"
    assert stored["content"]["experiment_id"] == first.experiment_id
    assert len(bundle.models) == 4
    assert len(bundle.calibrations) == 2
    assert first.config == config

    stale_result = first.model_copy(update={"label_coverage": 0.5})
    with pytest.raises(ValueError, match="defensive contract revalidation"):
        publish_forecast_experiment_artifacts(
            root,
            feature_panel=feature_panel,
            label_panel=label_panel,
            split_plan=plan,
            result=stale_result,
        )


def test_experiment_rejects_same_policy_config_drift_and_stale_model_copies() -> None:
    config = _config()
    feature_panel, label_panel = _panels(config)
    plan = _plan(config, label_panel)

    drifted = config.model_copy(update={"label_version": "different-labels.v1"})
    with pytest.raises(ValueError, match="label version differs"):
        run_logistic_ridge_walk_forward(
            feature_panel,
            label_panel,
            plan,
            horizon_sessions=3,
            target=ForecastBinaryTarget.UPSIDE,
            config=drifted,
        )

    stale_row = label_panel.rows[0].model_copy(
        update={"upside_target": not label_panel.rows[0].upside_target}
    )
    stale_panel = label_panel.model_copy(
        update={"rows": (stale_row, *label_panel.rows[1:])}
    )
    with pytest.raises(ValueError, match="defensive contract revalidation"):
        run_logistic_ridge_walk_forward(
            feature_panel,
            stale_panel,
            plan,
            horizon_sessions=3,
            target=ForecastBinaryTarget.UPSIDE,
            config=config,
        )


def test_experiment_requires_exact_feature_label_sample_closure_and_identity() -> None:
    config = _config()
    feature_panel, label_panel = _panels(config)
    omitted_sample = feature_panel.rows[0].sample_id
    panel_fields = label_panel.model_dump(
        mode="python",
        exclude={"format_version", "panel_id"},
    )
    panel_fields["rows"] = tuple(
        row for row in label_panel.rows if row.sample_id != omitted_sample
    )
    omitted_panel = create_forecast_label_panel(**panel_fields)
    with pytest.raises(ValueError, match="exactly cover"):
        run_logistic_ridge_walk_forward(
            feature_panel,
            omitted_panel,
            _plan(config, omitted_panel),
            horizon_sessions=3,
            target=ForecastBinaryTarget.UPSIDE,
            config=config,
        )

    spliced_rows = []
    for row in label_panel.rows:
        if row.sample_id != omitted_sample:
            spliced_rows.append(row)
            continue
        row_fields = row.model_dump(
            mode="python",
            exclude={"format_version", "label_id"},
        )
        row_fields.update(symbol="600001.SH", exchange=Exchange.SSE)
        spliced_rows.append(create_forecast_label_row(**row_fields))
    panel_fields["rows"] = tuple(spliced_rows)
    spliced_panel = create_forecast_label_panel(**panel_fields)
    with pytest.raises(ValueError, match="identity differs"):
        run_logistic_ridge_walk_forward(
            feature_panel,
            spliced_panel,
            _plan(config, spliced_panel),
            horizon_sessions=3,
            target=ForecastBinaryTarget.UPSIDE,
            config=config,
        )


def test_experiment_replays_exact_split_config_and_rejects_single_class_test() -> None:
    config = _config()
    feature_panel, label_panel = _panels(config)
    alternate_plan = build_purged_walk_forward_plan(
        label_panel,
        policy_version=config.policy_version,
        minimum_train_decision_dates=config.walk_forward.minimum_train_sessions - 1,
        calibration_fit_decision_dates=40,
        calibration_select_decision_dates=40,
        test_decision_dates=config.walk_forward.test_sessions,
        step_decision_dates=config.walk_forward.step_sessions,
        embargo_decision_dates=config.walk_forward.embargo_sessions,
    )
    with pytest.raises(ValueError, match="exact deterministic replay"):
        run_logistic_ridge_walk_forward(
            feature_panel,
            label_panel,
            alternate_plan,
            horizon_sessions=3,
            target=ForecastBinaryTarget.UPSIDE,
            config=config,
        )

    plan = _plan(config, label_panel)
    test_dates = {
        item for fold in plan.folds for item in fold.test_decision_dates
    }
    one_class_rows = []
    for row in label_panel.rows:
        if row.horizon_sessions != 3 or row.origin_decision_date not in test_dates:
            one_class_rows.append(row)
            continue
        row_fields = row.model_dump(
            mode="python",
            exclude={"format_version", "label_id"},
        )
        row_fields.update(
            stock_forward_return=Decimal("-0.010000000000"),
            benchmark_forward_return=Decimal("0.000000000000"),
            excess_return=Decimal("-0.010000000000"),
            upside_target=False,
            downside_target=True,
        )
        one_class_rows.append(create_forecast_label_row(**row_fields))
    panel_fields = label_panel.model_dump(
        mode="python",
        exclude={"format_version", "panel_id"},
    )
    panel_fields["rows"] = tuple(one_class_rows)
    one_class_panel = create_forecast_label_panel(**panel_fields)
    with pytest.raises(ValueError, match="test partition lacks"):
        run_logistic_ridge_walk_forward(
            feature_panel,
            one_class_panel,
            _plan(config, one_class_panel),
            horizon_sessions=3,
            target=ForecastBinaryTarget.UPSIDE,
            config=config,
        )
