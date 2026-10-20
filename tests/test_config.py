import hashlib
import json
from pathlib import Path

import pydantic
import pytest
import yaml

from ashare_decision_engine.config import (
    OPERATION_STAGE_ORDER,
    AppConfig,
    ForecastCalibrationConfig,
    ForecastConfig,
    ForecastLabelConfig,
    ForecastLightGBMConfig,
    ForecastPromotionConfig,
    ForecastWalkForwardConfig,
    IfindProviderConfig,
    MarketRegimeConfidenceConfig,
    MarketRegimeExposureBandsConfig,
    MarketRegimeFormulaConfig,
    MarketRegimeThresholdsConfig,
    MarketRegimeWeightsConfig,
    MarketRegimeWindowsConfig,
    OperationsConfig,
    OperationsLeaseConfig,
    OperationsRetryConfig,
    OperationsStalenessConfig,
    OperationStageWindowConfig,
    PortfolioPolicyConfig,
    PrimaryFallbackCrossCheckProviderConfig,
    PrimaryFallbackProviderConfig,
    ProjectSettings,
    SectorRotationHorizonConfig,
    UniverseConfig,
    load_settings,
    settings_sha256,
)

ROOT = Path(__file__).resolve().parents[1]


def test_default_yaml_is_fully_typed_without_changing_policy_values() -> None:
    settings = load_settings(ROOT / "configs/default.yaml")

    assert settings.schema_version == 1
    assert settings.providers.daily_bar.cross_check == "baostock"
    assert settings.universe.markets == ("SSE", "SZSE", "BSE")
    assert settings.feature_policy.winsorize_quantiles == (0.01, 0.99)
    assert settings.market_regime.version == "regime_baseline.v1"
    assert settings.market_regime.windows.trend_long_sessions == 120
    assert settings.market_regime.weights.trend == 0.25
    assert settings.market_regime.formula.trend_weights.long == 0.50
    assert settings.market_regime.minimums.minimum_horizon_symbol_coverage == 0.60
    assert settings.market_regime.minimums.minimum_historical_daily_coverage == 0.60
    assert settings.market_regime.hysteresis.maximum_prior_gap_days == 7
    assert settings.market_regime.confidence.quality_amber_multiplier == 0.80
    assert settings.market_regime.thresholds.risk_on_min == 0.45
    assert settings.market_regime.exposure_bands.risk_on == (0.70, 0.90)
    assert settings.sector_rotation.weights.relative_strength == 0.30
    assert settings.sector_rotation.version == "sector_baseline.v1"
    assert settings.sector_rotation.horizons.sessions == (20, 60, 120)
    assert settings.stock_discovery.version == "stock_discovery.v1"
    assert settings.stock_discovery.formula_version == "stock-opportunity-score.v1"
    assert settings.stock_discovery.horizons.sessions == (20, 60, 120)
    assert settings.stock_discovery.hard_filters.minimum_history_sessions == 120
    assert settings.universe.minimum_median_amount_cny_20_observations == 30_000_000
    assert settings.stock_discovery.falling_knife.veto_trigger_count == 2
    assert settings.stock_discovery.falling_knife.score_cap == 0.25
    assert settings.stock_discovery.top_k_for_daily_report == 10
    assert settings.portfolio_policy.minimum_cash_buffer == 0.10
    assert settings.portfolio_policy.minimum_nav_history_observations == 60
    assert settings.portfolio_policy.minimum_nav_history_span_days == 90
    assert settings.portfolio_policy.maximum_nav_history_gap_days == 14
    assert settings.portfolio_policy.incomplete_nav_history_exposure_multiplier == 0.35
    assert settings.forecast.policy_version == "forecast-policy.v1"
    assert settings.forecast.feature_set_version == "forecast-p5-core-feature-set.v1"
    assert settings.forecast.label_version == "forecast-excess-return-labels.v1"
    assert settings.forecast.feature_decision_time_local == "08:30"
    assert settings.forecast.regular_session_close_time_local == "15:00"
    assert settings.forecast.horizons_trading_days == (3, 5, 10, 20)
    assert settings.forecast.benchmark == "equal_weight_effective_universe_daily.v1"
    assert settings.forecast.labels.upside_excess_return_thresholds == (
        0.010,
        0.015,
        0.025,
        0.040,
    )
    assert settings.forecast.labels.downside_excess_return_thresholds == (
        -0.010,
        -0.015,
        -0.025,
        -0.040,
    )
    assert settings.forecast.walk_forward.minimum_train_sessions == 960
    assert settings.forecast.walk_forward.embargo_sessions == 20
    assert settings.forecast.models.logistic_c == 1.0
    assert settings.forecast.models.ridge_alpha == 1.0
    assert settings.forecast.models.lightgbm.deterministic is True
    assert settings.forecast.calibration.method_selection == (
        "validation_only_platt_or_isotonic"
    )
    assert settings.forecast.promotion.minimum_folds == 4
    assert settings.forecast.promotion.require_cost_aware_backtest is True
    assert settings.operations.policy_version == "daily-operations.v1"
    assert settings.operations.timezone == "Asia/Shanghai"
    assert tuple(window.stage for window in settings.operations.stage_windows) == (
        OPERATION_STAGE_ORDER
    )
    assert settings.operations.stage_windows[3].stage == "train-or-score"
    assert settings.operations.stage_windows[3].start_local == "23:00"
    assert settings.operations.stage_windows[3].end_local == "02:00"
    assert settings.operations.stage_windows[3].crosses_midnight is True
    assert settings.operations.stage_windows[-1].start_local == "15:00"
    assert settings.operations.stage_windows[-1].end_local == "15:30"
    assert settings.operations.retry.maximum_attempts == 3
    assert settings.operations.retry.initial_backoff_seconds == 1.0
    assert settings.operations.retry.maximum_backoff_seconds == 30.0
    assert settings.operations.staleness.maximum_canonical_data_age_sessions == 1
    assert settings.operations.staleness.maximum_fallback_data_age_sessions == 2
    assert settings.operations.staleness.maximum_ledger_age_minutes == 15
    assert settings.operations.lease.timeout_seconds == 1800
    assert settings.operations.lease.heartbeat_seconds == 60
    assert settings.reporting.formats == ("json", "markdown")
    raw = yaml.safe_load((ROOT / "configs/default.yaml").read_text(encoding="utf-8"))
    assert settings.model_dump(mode="json", by_alias=True) == raw


@pytest.mark.parametrize(
    "timezone",
    ["Mars/Olympus", "", "/usr/share/zoneinfo/Asia/Shanghai"],
)
def test_app_config_rejects_non_iana_timezone(timezone: str) -> None:
    with pytest.raises(pydantic.ValidationError, match="IANA timezone"):
        AppConfig(timezone=timezone)


@pytest.mark.parametrize("decision_time", ["8:30", "24:00", "08:60", "08:30:00"])
def test_app_config_requires_zero_padded_hh_mm(decision_time: str) -> None:
    with pytest.raises(pydantic.ValidationError, match="HH:MM"):
        AppConfig(decision_time=decision_time)


def test_unknown_root_and_nested_keys_are_forbidden() -> None:
    with pytest.raises(pydantic.ValidationError, match="extra_forbidden"):
        ProjectSettings.model_validate({"unknown_section": {}})

    with pytest.raises(pydantic.ValidationError, match="extra_forbidden"):
        ProjectSettings.model_validate({"app": {"unknown_setting": True}})


def test_missing_configuration_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "missing.yaml"

    with pytest.raises(FileNotFoundError, match="Configuration file does not exist"):
        load_settings(missing)

    monkeypatch.chdir(tmp_path)
    with pytest.raises(FileNotFoundError, match="Configuration file does not exist"):
        load_settings()


@pytest.mark.parametrize("contents", ["", "null\n", "false\n", "0\n", "[]\n", "{}\n"])
def test_empty_or_non_mapping_configuration_is_rejected(tmp_path: Path, contents: str) -> None:
    config_path = tmp_path / "invalid.yaml"
    config_path.write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match="non-empty mapping"):
        load_settings(config_path)


@pytest.mark.parametrize(
    "contents",
    [
        "schema_version: 1\nschema_version: 1\n",
        "app:\n  timezone: Asia/Shanghai\n  timezone: UTC\n",
    ],
)
def test_duplicate_yaml_keys_are_rejected(tmp_path: Path, contents: str) -> None:
    config_path = tmp_path / "duplicate.yaml"
    config_path.write_text(contents, encoding="utf-8")

    with pytest.raises(yaml.constructor.ConstructorError, match="duplicate key"):
        load_settings(config_path)


@pytest.mark.parametrize(
    "contents",
    [
        "schema_version: 1\n",
        "schema_version: 1\napp:\n  timezone: Asia/Shanghai\n",
    ],
)
def test_partial_versioned_configuration_is_rejected(tmp_path: Path, contents: str) -> None:
    config_path = tmp_path / "partial.yaml"
    config_path.write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match="explicitly define every versioned setting"):
        load_settings(config_path)


def test_weight_groups_must_be_unit_bounded_and_sum_to_one() -> None:
    with pytest.raises(pydantic.ValidationError, match=r"sum to 1\.0"):
        MarketRegimeWeightsConfig(trend=0.24)

    with pytest.raises(pydantic.ValidationError):
        MarketRegimeWeightsConfig(trend=-0.01)


def test_nonnegative_and_ratio_constraints_are_enforced() -> None:
    with pytest.raises(pydantic.ValidationError):
        UniverseConfig(minimum_median_amount_cny_20_observations=-1)

    with pytest.raises(pydantic.ValidationError):
        PortfolioPolicyConfig(max_single_stock_weight=1.01)

    with pytest.raises(pydantic.ValidationError):
        PortfolioPolicyConfig(target_annualized_volatility=-0.01)


def test_more_severe_drawdown_cannot_increase_exposure() -> None:
    with pytest.raises(pydantic.ValidationError, match="must not rise"):
        PortfolioPolicyConfig(
            drawdown_de_risk_levels=[
                {"threshold": -0.08, "exposure_multiplier": 0.50},
                {"threshold": -0.12, "exposure_multiplier": 0.60},
            ]
        )

    with pytest.raises(pydantic.ValidationError, match="incomplete NAV-history"):
        PortfolioPolicyConfig(incomplete_nav_history_exposure_multiplier=0.50)


def test_provider_roles_must_be_distinct() -> None:
    with pytest.raises(pydantic.ValidationError, match="fallback must differ"):
        PrimaryFallbackProviderConfig(primary="tushare", fallback="tushare")

    with pytest.raises(pydantic.ValidationError, match="cross_check must differ"):
        PrimaryFallbackCrossCheckProviderConfig(
            primary="tushare",
            fallback="akshare",
            cross_check="akshare",
        )


def test_required_optional_provider_must_be_enabled() -> None:
    with pytest.raises(pydantic.ValidationError, match="must be enabled"):
        IfindProviderConfig(enabled=False, required_for_mvp=True)


def test_market_regime_exposure_bands_must_follow_risk_order() -> None:
    with pytest.raises(pydantic.ValidationError, match="must be below"):
        MarketRegimeExposureBandsConfig(
            RISK_ON=(0.00, 0.10),
            SELECTIVE_RISK_ON=(0.20, 0.30),
            NEUTRAL=(0.40, 0.50),
            RISK_OFF=(0.60, 0.70),
            STRESS=(0.80, 0.90),
        )


def test_market_regime_windows_thresholds_and_confidence_are_closed() -> None:
    with pytest.raises(pydantic.ValidationError, match="strictly increasing"):
        MarketRegimeWindowsConfig(
            trend_short_sessions=61,
            trend_medium_sessions=60,
        )
    with pytest.raises(pydantic.ValidationError, match="liquidity short window"):
        MarketRegimeWindowsConfig(
            liquidity_short_sessions=21,
            liquidity_baseline_sessions=20,
        )

    with pytest.raises(pydantic.ValidationError, match="strictly descending"):
        MarketRegimeThresholdsConfig(
            risk_on_min=0.10,
            selective_risk_on_min=0.20,
        )

    with pytest.raises(pydantic.ValidationError, match=r"sum to 1\.0"):
        MarketRegimeConfidenceConfig(boundary_distance_weight=0.20)

    with pytest.raises(pydantic.ValidationError, match=r"sum to 1\.0"):
        MarketRegimeFormulaConfig(
            trend_weights={"short": 0.10, "medium": 0.30, "long": 0.50}
        )

    with pytest.raises(pydantic.ValidationError):
        MarketRegimeConfidenceConfig(quality_amber_multiplier=0.0)


def test_sector_horizons_are_ordered_aligned_and_unit_weighted() -> None:
    with pytest.raises(pydantic.ValidationError, match="strictly increasing"):
        SectorRotationHorizonConfig(sessions=(60, 20), weights=(0.5, 0.5))
    with pytest.raises(pydantic.ValidationError, match="equal length"):
        SectorRotationHorizonConfig(sessions=(20, 60), weights=(1.0,))
    with pytest.raises(pydantic.ValidationError, match=r"sum to 1\.0"):
        SectorRotationHorizonConfig(sessions=(20, 60), weights=(0.4, 0.5))
    with pytest.raises(pydantic.ValidationError, match="at least twice"):
        SectorRotationHorizonConfig(sessions=(20, 30), weights=(0.5, 0.5))


def test_backtest_config_maps_exact_decimal_policy_values() -> None:
    from decimal import Decimal

    from ashare_decision_engine.backtest.policy import backtest_policy_from_config

    settings = load_settings(ROOT / "configs/default.yaml")
    policy = backtest_policy_from_config(settings.backtest)

    assert policy.policy_version == "a-share-backtest-policy.v1"
    assert policy.cash_quantum_cny == Decimal("0.01")
    assert policy.slippage_capacity.capacity_lookback_sessions == 20
    assert policy.slippage_capacity.maximum_participation_rate == Decimal("0.05")
    assert policy.slippage_capacity.base_slippage_rate == Decimal("0.0005")
    assert policy.slippage_capacity.volatility_coefficient == Decimal("0.005")
    assert policy.slippage_capacity.participation_coefficient == Decimal("0.01")
    assert policy.slippage_capacity.maximum_slippage_rate == Decimal("0.02")
    assert policy.policy_sha256 == backtest_policy_from_config(
        settings.backtest
    ).policy_sha256


def test_backtest_config_rejects_invalid_capacity_and_slippage_bounds() -> None:
    from ashare_decision_engine.config import BacktestSlippageCapacityConfig

    with pytest.raises(pydantic.ValidationError):
        BacktestSlippageCapacityConfig(maximum_participation_rate=0.0)
    with pytest.raises(pydantic.ValidationError, match="cannot exceed"):
        BacktestSlippageCapacityConfig(
            base_slippage_rate=0.03,
            maximum_slippage_rate=0.02,
        )


def test_backtest_versioned_fields_must_be_explicit_in_yaml(tmp_path: Path) -> None:
    raw = yaml.safe_load((ROOT / "configs/default.yaml").read_text(encoding="utf-8"))
    del raw["backtest"]["slippage_capacity"]["maximum_slippage_rate"]
    config_path = tmp_path / "missing-backtest-field.yaml"
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    with pytest.raises(
        ValueError,
        match=r"backtest\.slippage_capacity\.maximum_slippage_rate",
    ):
        load_settings(config_path)


def test_forecast_thresholds_are_ordered_and_align_with_horizons() -> None:
    with pytest.raises(pydantic.ValidationError):
        ForecastConfig(feature_decision_time_local="09:00")  # type: ignore[arg-type]
    with pytest.raises(pydantic.ValidationError):
        ForecastConfig(regular_session_close_time_local="15:01")  # type: ignore[arg-type]
    with pytest.raises(pydantic.ValidationError, match="fixed to the canonical"):
        ForecastConfig(
            horizons_trading_days=(1,),
            labels={
                "upside_excess_return_thresholds": (0.01,),
                "downside_excess_return_thresholds": (-0.01,),
            },
        )
    with pytest.raises(pydantic.ValidationError, match="nondecreasing"):
        ForecastLabelConfig(
            upside_excess_return_thresholds=(0.02, 0.01),
            downside_excess_return_thresholds=(-0.01, -0.02),
        )
    with pytest.raises(pydantic.ValidationError, match="nonincreasing"):
        ForecastLabelConfig(
            upside_excess_return_thresholds=(0.01, 0.02),
            downside_excess_return_thresholds=(-0.02, -0.01),
        )
    with pytest.raises(pydantic.ValidationError, match="threshold counts"):
        ForecastConfig(
            labels={
                "upside_excess_return_thresholds": (0.01, 0.02),
                "downside_excess_return_thresholds": (-0.01, -0.02),
            }
        )
    with pytest.raises(pydantic.ValidationError, match="power of ten"):
        ForecastLabelConfig(return_quantum=0.003)


def test_forecast_walk_forward_windows_and_sample_counts_are_closed() -> None:
    with pytest.raises(pydantic.ValidationError, match="step_sessions"):
        ForecastWalkForwardConfig(test_sessions=60, step_sessions=59)
    with pytest.raises(pydantic.ValidationError, match="both minimum class counts"):
        ForecastWalkForwardConfig(
            minimum_train_rows=99,
            minimum_class_rows=50,
        )
    with pytest.raises(pydantic.ValidationError, match="horizon plus embargo"):
        ForecastConfig(
            walk_forward={
                "minimum_train_sessions": 40,
            }
        )
    with pytest.raises(pydantic.ValidationError, match="two horizon blocks"):
        ForecastConfig(
            walk_forward={
                "calibration_sessions": 59,
            }
        )
    with pytest.raises(pydantic.ValidationError, match="longest forecast horizon"):
        ForecastConfig(
            walk_forward={
                "test_sessions": 19,
                "step_sessions": 60,
            }
        )


def test_forecast_calibration_and_promotion_bounds_are_jointly_feasible() -> None:
    with pytest.raises(pydantic.ValidationError):
        ForecastCalibrationConfig(fit_fraction=1.0)
    with pytest.raises(pydantic.ValidationError, match="horizon and embargo"):
        ForecastConfig(
            calibration={"fit_fraction": 0.20},
        )
    with pytest.raises(pydantic.ValidationError, match="both calibration partitions"):
        ForecastConfig(
            walk_forward={"minimum_calibration_rows": 199},
        )
    with pytest.raises(pydantic.ValidationError, match="cover every required fold"):
        ForecastConfig(
            promotion={"minimum_oos_rows": 1_599},
        )
    with pytest.raises(pydantic.ValidationError, match="precision_at_k"):
        ForecastConfig(
            promotion={"precision_at_k": 401},
        )
    with pytest.raises(pydantic.ValidationError, match="dominance cap"):
        ForecastConfig(
            promotion={"maximum_single_fold_improvement_share": 0.20},
        )
    with pytest.raises(pydantic.ValidationError, match="configured cost floor"):
        ForecastConfig(
            promotion={"assumed_round_trip_cost_rate": 0.02},
        )
    with pytest.raises(pydantic.ValidationError):
        ForecastPromotionConfig(assumed_round_trip_cost_rate=0.0)


def test_forecast_linear_and_lightgbm_parameters_are_strict_and_deterministic() -> None:
    with pytest.raises(pydantic.ValidationError):
        ForecastConfig(models={"logistic_c": 0.0})
    with pytest.raises(pydantic.ValidationError):
        ForecastConfig(models={"ridge_alpha": float("inf")})
    with pytest.raises(pydantic.ValidationError, match=r"2\*\*max_depth"):
        ForecastLightGBMConfig(num_leaves=9, max_depth=3)
    with pytest.raises(pydantic.ValidationError, match="disables stochastic"):
        ForecastLightGBMConfig(feature_fraction=0.8)
    with pytest.raises(pydantic.ValidationError):
        ForecastLightGBMConfig(deterministic=False)


def test_forecast_promotion_metrics_must_require_real_improvement() -> None:
    with pytest.raises(pydantic.ValidationError):
        ForecastPromotionConfig(minimum_brier_improvement=0.0)
    with pytest.raises(pydantic.ValidationError):
        ForecastPromotionConfig(minimum_log_loss_improvement=-0.001)
    with pytest.raises(pydantic.ValidationError):
        ForecastPromotionConfig(minimum_winning_fold_fraction=0.50)


def test_forecast_versioned_fields_must_be_explicit_in_yaml(tmp_path: Path) -> None:
    raw = yaml.safe_load((ROOT / "configs/default.yaml").read_text(encoding="utf-8"))
    del raw["forecast"]["models"]["lightgbm"]["force_col_wise"]
    config_path = tmp_path / "missing-forecast-field.yaml"
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    with pytest.raises(
        ValueError,
        match=r"forecast\.models\.lightgbm\.force_col_wise",
    ):
        load_settings(config_path)


def test_operation_stage_windows_are_explicit_ordered_and_non_overlapping() -> None:
    defaults = OperationsConfig()
    raw_windows = [
        window.model_dump(mode="json") for window in defaults.stage_windows
    ]

    swapped = raw_windows.copy()
    swapped[0], swapped[1] = swapped[1], swapped[0]
    with pytest.raises(pydantic.ValidationError, match="eight canonical stages in order"):
        OperationsConfig(stage_windows=tuple(swapped))

    overlapping = raw_windows.copy()
    overlapping[1] = {**overlapping[1], "start_local": "17:00"}
    with pytest.raises(pydantic.ValidationError, match="ordered and non-overlapping"):
        OperationsConfig(stage_windows=tuple(overlapping))

    early_review = raw_windows.copy()
    early_review[-1] = {
        **early_review[-1],
        "start_local": "14:30",
        "end_local": "15:00",
    }
    with pytest.raises(pydantic.ValidationError, match="at or after the Shanghai close"):
        OperationsConfig(stage_windows=tuple(early_review))

    pre_close_eod = raw_windows.copy()
    pre_close_eod[0] = {
        **pre_close_eod[0],
        "start_local": "14:30",
        "end_local": "17:30",
    }
    with pytest.raises(pydantic.ValidationError, match="eod-ingest must start"):
        OperationsConfig(stage_windows=tuple(pre_close_eod))


def test_operation_stage_window_requires_explicit_valid_cross_midnight_flag() -> None:
    with pytest.raises(pydantic.ValidationError, match="HH:MM"):
        OperationStageWindowConfig(
            stage="eod-ingest",
            start_local="5:30",
            end_local="17:30",
        )
    with pytest.raises(pydantic.ValidationError, match="positive duration"):
        OperationStageWindowConfig(
            stage="eod-ingest",
            start_local="15:30",
            end_local="15:30",
        )
    with pytest.raises(pydantic.ValidationError, match="same date"):
        OperationStageWindowConfig(
            stage="train-or-score",
            start_local="23:00",
            end_local="02:00",
            crosses_midnight=False,
        )
    with pytest.raises(pydantic.ValidationError, match="end earlier"):
        OperationStageWindowConfig(
            stage="train-or-score",
            start_local="02:00",
            end_local="23:00",
            crosses_midnight=True,
        )


def test_operation_retry_staleness_and_lease_values_are_closed() -> None:
    with pytest.raises(pydantic.ValidationError):
        OperationsRetryConfig(maximum_attempts=0)
    with pytest.raises(pydantic.ValidationError, match="below initial backoff"):
        OperationsRetryConfig(
            initial_backoff_seconds=2.0,
            maximum_backoff_seconds=1.0,
        )
    with pytest.raises(pydantic.ValidationError):
        OperationsRetryConfig(backoff_multiplier=0.99)

    with pytest.raises(pydantic.ValidationError):
        OperationsStalenessConfig(maximum_ledger_age_minutes=0)
    with pytest.raises(pydantic.ValidationError, match="below canonical"):
        OperationsStalenessConfig(
            maximum_canonical_data_age_sessions=2,
            maximum_fallback_data_age_sessions=1,
        )

    with pytest.raises(pydantic.ValidationError):
        OperationsLeaseConfig(timeout_seconds=0)
    with pytest.raises(pydantic.ValidationError, match="shorter than"):
        OperationsLeaseConfig(timeout_seconds=60, heartbeat_seconds=60)


def test_project_settings_bind_operations_to_the_application_clock() -> None:
    with pytest.raises(pydantic.ValidationError, match="timezones must match"):
        ProjectSettings(app={"timezone": "UTC"})  # type: ignore[arg-type]

    operations = OperationsConfig()
    raw_windows = [
        window.model_dump(mode="json") for window in operations.stage_windows
    ]
    raw_windows[5] = {**raw_windows[5], "start_local": "08:31"}
    changed_operations = OperationsConfig(stage_windows=tuple(raw_windows))
    with pytest.raises(pydantic.ValidationError, match="configured decision time"):
        ProjectSettings(operations=changed_operations)

    raw_windows[5] = {
        **raw_windows[5],
        "start_local": "09:00",
        "end_local": "09:10",
    }
    raw_windows[6] = {
        **raw_windows[6],
        "start_local": "09:10",
        "end_local": "09:30",
    }
    nine_o_clock_operations = OperationsConfig(stage_windows=tuple(raw_windows))
    with pytest.raises(pydantic.ValidationError, match="forecast decision times must match"):
        ProjectSettings(
            app={"decision_time": "09:00"},  # type: ignore[arg-type]
            operations=nine_o_clock_operations,
        )


def test_operations_versioned_fields_must_be_explicit_in_yaml(tmp_path: Path) -> None:
    raw = yaml.safe_load((ROOT / "configs/default.yaml").read_text(encoding="utf-8"))
    del raw["operations"]["lease"]["heartbeat_seconds"]
    config_path = tmp_path / "missing-operations-field.yaml"
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    with pytest.raises(
        ValueError,
        match=r"operations\.lease\.heartbeat_seconds",
    ):
        load_settings(config_path)


def test_settings_sha256_uses_stable_canonical_json() -> None:
    settings = load_settings(ROOT / "configs/default.yaml")
    canonical = json.dumps(
        settings.model_dump(mode="json", by_alias=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    digest = settings_sha256(settings)

    assert digest == hashlib.sha256(canonical).hexdigest()
    assert digest == "1cf6e704b4c13caf81f35dbf32b1c7a395de4abecb88ad5fa7c4df0aa86664e8"
    assert len(digest) == 64
    assert digest == digest.lower()

    raw = settings.model_dump(mode="json", by_alias=True)
    reordered = dict(reversed(tuple(raw.items())))
    assert settings_sha256(ProjectSettings.model_validate(reordered)) == digest

    raw["reporting"]["include_data_health"] = False
    changed = ProjectSettings.model_validate(raw)
    assert settings_sha256(changed) != digest

    tampered_operations = settings.operations.model_copy(update={"timezone": "UTC"})
    tampered = settings.model_copy(update={"operations": tampered_operations})
    with pytest.raises(pydantic.ValidationError):
        settings_sha256(tampered)
