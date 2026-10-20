from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal, getcontext

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.forecast.contracts import (
    ForecastContractError,
    ForecastFeaturePanel,
    ForecastFeatureValue,
    ForecastInputMode,
    ForecastLabelPanel,
    ForecastLabelStatus,
    ForecastOpenSessionSequence,
    ForecastReturnObservation,
    ForecastReturnSeriesKind,
    create_forecast_feature_panel,
    create_forecast_feature_row,
    create_forecast_feature_schema,
    create_forecast_label_row,
    create_forecast_open_session_sequence,
    create_forecast_return_observation,
    create_forecast_source_gate,
)
from ashare_decision_engine.forecast.labels import build_forecast_label_panel

_DISCOVERY = "3" * 64
_BENCHMARK = "equal_weight_effective_universe_daily.v1"


def _feature_panel(
    *,
    decision_time: datetime | None = None,
) -> ForecastFeaturePanel:
    schema = create_forecast_feature_schema(
        feature_set_version="forecast-features.v1",
        feature_names=("momentum",),
    )
    gate = create_forecast_source_gate(
        input_mode=ForecastInputMode.SYNTHETIC_CLOSED,
        source_ids=(_DISCOVERY,),
        historical_universe_coverage_attested=True,
        historical_session_calendar_attested=True,
        benchmark_history_attested=True,
        corporate_action_reconciliation_attested=True,
    )
    row = create_forecast_feature_row(
        policy_version="forecast-policy.v1",
        feature_set_version="forecast-features.v1",
        decision_snapshot_id="1" * 64,
        market_sector_baseline_id="2" * 64,
        stock_discovery_baseline_id=_DISCOVERY,
        decision_time=decision_time or datetime(2024, 1, 3, 0, 30, tzinfo=UTC),
        as_of_date=date(2024, 1, 2),
        symbol="600000.SH",
        exchange=Exchange.SSE,
        quality_status=QualityStatus.GREEN,
        candidate_eligible=True,
        features=(ForecastFeatureValue(name="momentum", value=Decimal("0.2")),),
    )
    return create_forecast_feature_panel(
        policy_version="forecast-policy.v1",
        schema=schema,
        source_gate=gate,
        rows=(row,),
    )


def _calendar(*, available_at: datetime | None = None) -> ForecastOpenSessionSequence:
    return create_forecast_open_session_sequence(
        exchange=Exchange.SSE,
        start_date=date(2024, 1, 2),
        end_date=date(2024, 1, 5),
        open_sessions=(
            date(2024, 1, 2),
            date(2024, 1, 3),
            date(2024, 1, 4),
            date(2024, 1, 5),
        ),
        available_at=available_at or datetime(2024, 1, 1, tzinfo=UTC),
        source_reference="synthetic://calendar/sse",
        source_content_sha256="4" * 64,
    )


def _observation(
    kind: ForecastReturnSeriesKind,
    session_date: date,
    previous_session_date: date,
    value: str,
    *,
    available_at: datetime | None = None,
) -> ForecastReturnObservation:
    series_id = "600000.SH" if kind is ForecastReturnSeriesKind.STOCK else _BENCHMARK
    close_at = datetime(
        session_date.year,
        session_date.month,
        session_date.day,
        7,
        tzinfo=UTC,
    )
    return create_forecast_return_observation(
        series_kind=kind,
        series_id=series_id,
        session_date=session_date,
        previous_session_date=previous_session_date,
        session_close_at=close_at,
        available_at=available_at or close_at,
        return_value=Decimal(value),
        source_reference=f"synthetic://return/{kind.value.lower()}/{session_date.isoformat()}",
        source_content_sha256="5" * 64,
    )


def _complete_observations() -> tuple[ForecastReturnObservation, ...]:
    return (
        _observation(
            ForecastReturnSeriesKind.STOCK,
            date(2024, 1, 3),
            date(2024, 1, 2),
            "0.10",
        ),
        _observation(
            ForecastReturnSeriesKind.STOCK,
            date(2024, 1, 4),
            date(2024, 1, 3),
            "-0.10",
        ),
        _observation(
            ForecastReturnSeriesKind.BENCHMARK,
            date(2024, 1, 3),
            date(2024, 1, 2),
            "0",
        ),
        _observation(
            ForecastReturnSeriesKind.BENCHMARK,
            date(2024, 1, 4),
            date(2024, 1, 3),
            "0",
        ),
    )


def test_labels_compound_independent_paths_and_threshold_equality_is_neutral() -> None:
    observations = _complete_observations()
    panel = build_forecast_label_panel(
        _feature_panel(),
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        horizons=(2, 1),
        upside_thresholds={1: Decimal("0.10"), 2: Decimal("0.50")},
        downside_thresholds={1: Decimal("-0.50"), 2: Decimal("-0.01")},
        benchmark_id=_BENCHMARK,
        label_as_of=datetime(2024, 1, 5, tzinfo=UTC),
        calendar_sequences=(_calendar(),),
        return_observations=tuple(reversed(observations)),
    )
    replay = build_forecast_label_panel(
        _feature_panel(),
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        horizons=(1, 2),
        upside_thresholds={2: Decimal("0.50"), 1: Decimal("0.10")},
        downside_thresholds={2: Decimal("-0.01"), 1: Decimal("-0.50")},
        benchmark_id=_BENCHMARK,
        label_as_of=datetime(2024, 1, 5, tzinfo=UTC),
        calendar_sequences=(_calendar(),),
        return_observations=observations,
    )

    one_day, two_day = panel.rows
    assert panel.panel_id == replay.panel_id
    assert one_day.label_end_session_date == date(2024, 1, 3)
    assert one_day.stock_forward_return == Decimal("0.100000000000")
    assert one_day.benchmark_forward_return == Decimal("0E-12")
    assert one_day.upside_target is False
    assert two_day.label_end_session_date == date(2024, 1, 4)
    assert two_day.stock_forward_return == Decimal("-0.010000000000")
    assert two_day.downside_target is False


def test_missing_endpoint_path_is_unavailable_and_never_rolled() -> None:
    observations = (
        _complete_observations()[0],
        _complete_observations()[2],
        _complete_observations()[3],
        _observation(
            ForecastReturnSeriesKind.STOCK,
            date(2024, 1, 5),
            date(2024, 1, 4),
            "0.20",
        ),
    )
    panel = build_forecast_label_panel(
        _feature_panel(),
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        horizons=(2,),
        upside_thresholds={2: Decimal("0.02")},
        downside_thresholds={2: Decimal("-0.02")},
        benchmark_id=_BENCHMARK,
        label_as_of=datetime(2024, 1, 6, tzinfo=UTC),
        calendar_sequences=(_calendar(),),
        return_observations=observations,
    )

    label = panel.rows[0]
    assert label.status is ForecastLabelStatus.STOCK_RETURN_PATH_UNAVAILABLE
    assert label.label_end_session_date == date(2024, 1, 4)
    assert label.available_at is None
    assert label.excess_return is None


def test_calendar_and_return_availability_clocks_are_strict() -> None:
    late_calendar_panel = build_forecast_label_panel(
        _feature_panel(),
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        horizons=(1,),
        upside_thresholds={1: Decimal("0.01")},
        downside_thresholds={1: Decimal("-0.01")},
        benchmark_id=_BENCHMARK,
        label_as_of=datetime(2024, 1, 5, tzinfo=UTC),
        calendar_sequences=(
            _calendar(available_at=datetime(2024, 1, 3, 2, tzinfo=UTC)),
        ),
        return_observations=_complete_observations(),
    )
    late_stock = _observation(
        ForecastReturnSeriesKind.STOCK,
        date(2024, 1, 3),
        date(2024, 1, 2),
        "0.10",
        available_at=datetime(2024, 1, 6, tzinfo=UTC),
    )
    cutoff_panel = build_forecast_label_panel(
        _feature_panel(),
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        horizons=(1,),
        upside_thresholds={1: Decimal("0.01")},
        downside_thresholds={1: Decimal("-0.01")},
        benchmark_id=_BENCHMARK,
        label_as_of=datetime(2024, 1, 5, tzinfo=UTC),
        calendar_sequences=(_calendar(),),
        return_observations=(late_stock, _complete_observations()[2]),
    )

    assert (
        late_calendar_panel.rows[0].status
        is ForecastLabelStatus.CALENDAR_NOT_AVAILABLE_AT_ORIGIN
    )
    assert (
        cutoff_panel.rows[0].status
        is ForecastLabelStatus.RETURN_EVIDENCE_AFTER_CUTOFF
    )


def test_return_observation_requires_the_exact_regular_session_close() -> None:
    with pytest.raises(ValidationError, match="exactly 15:00"):
        create_forecast_return_observation(
            series_kind=ForecastReturnSeriesKind.STOCK,
            series_id="600000.SH",
            session_date=date(2024, 1, 3),
            previous_session_date=date(2024, 1, 2),
            session_close_at=datetime(2024, 1, 3, 1, 1, tzinfo=UTC),
            available_at=datetime(2024, 1, 3, 1, 1, tzinfo=UTC),
            return_value=Decimal("0.01"),
            source_reference="synthetic://return/stock/early-close",
            source_content_sha256="5" * 64,
        )


def test_label_arithmetic_and_identity_ignore_ambient_decimal_precision() -> None:
    observations = (
        _observation(
            ForecastReturnSeriesKind.STOCK,
            date(2024, 1, 3),
            date(2024, 1, 2),
            "0.010000000001",
        ),
        _observation(
            ForecastReturnSeriesKind.BENCHMARK,
            date(2024, 1, 3),
            date(2024, 1, 2),
            "0",
        ),
    )

    def build() -> ForecastLabelPanel:
        return build_forecast_label_panel(
            _feature_panel(),
            label_version="forecast-labels.v1",
            policy_version="forecast-policy.v1",
            horizons=(1,),
            upside_thresholds={1: Decimal("0.01")},
            downside_thresholds={1: Decimal("-0.01")},
            benchmark_id=_BENCHMARK,
            label_as_of=datetime(2024, 1, 5, tzinfo=UTC),
            calendar_sequences=(_calendar(),),
            return_observations=observations,
        )

    previous_precision = getcontext().prec
    try:
        getcontext().prec = 3
        low_precision = build()
        getcontext().prec = 50
        high_precision = build()
    finally:
        getcontext().prec = previous_precision

    assert low_precision == high_precision
    assert low_precision.rows[0].excess_return == Decimal("0.010000000001")
    assert low_precision.rows[0].upside_target is True


def test_label_requires_decision_date_to_be_the_next_official_session() -> None:
    panel = build_forecast_label_panel(
        _feature_panel(decision_time=datetime(2024, 1, 4, 0, 30, tzinfo=UTC)),
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        horizons=(1,),
        upside_thresholds={1: Decimal("0.01")},
        downside_thresholds={1: Decimal("-0.01")},
        benchmark_id=_BENCHMARK,
        label_as_of=datetime(2024, 1, 5, tzinfo=UTC),
        calendar_sequences=(_calendar(),),
        return_observations=_complete_observations(),
    )

    assert (
        panel.rows[0].status
        is ForecastLabelStatus.DECISION_SESSION_NOT_NEXT_OPEN_SESSION
    )


def test_trailing_zero_quantum_is_canonicalized_before_calculation() -> None:
    panel = build_forecast_label_panel(
        _feature_panel(),
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        horizons=(1,),
        upside_thresholds={1: Decimal("0.01")},
        downside_thresholds={1: Decimal("-0.01")},
        benchmark_id=_BENCHMARK,
        label_as_of=datetime(2024, 1, 5, tzinfo=UTC),
        calendar_sequences=(_calendar(),),
        return_observations=_complete_observations(),
        return_quantum=Decimal("0.0000000000010"),
    )

    assert panel.return_quantum.as_tuple().exponent == -12
    assert panel.rows[0].return_quantum.as_tuple().exponent == -12
    assert panel.rows[0].stock_forward_return == Decimal("0.100000000000")


def test_label_contract_rejects_same_day_origin_and_non_premarket_clock() -> None:
    panel = build_forecast_label_panel(
        _feature_panel(),
        label_version="forecast-labels.v1",
        policy_version="forecast-policy.v1",
        horizons=(1,),
        upside_thresholds={1: Decimal("0.01")},
        downside_thresholds={1: Decimal("-0.01")},
        benchmark_id=_BENCHMARK,
        label_as_of=datetime(2024, 1, 5, tzinfo=UTC),
        calendar_sequences=(_calendar(),),
        return_observations=_complete_observations(),
    )
    fields = panel.rows[0].model_dump(mode="python", exclude={"label_id"})

    same_day = {**fields, "origin_as_of_date": fields["origin_decision_date"]}
    with pytest.raises(ValidationError, match="must precede its decision date"):
        create_forecast_label_row(**same_day)

    late_clock = {
        **fields,
        "origin_decision_time": datetime(2024, 1, 3, 6, 59, tzinfo=UTC),
    }
    with pytest.raises(ValidationError, match="exactly 08:30"):
        create_forecast_label_row(**late_clock)


def test_label_builder_rejects_stale_model_copy_inputs() -> None:
    feature_panel = _feature_panel()
    stale_feature_row = feature_panel.rows[0].model_copy(
        update={"decision_time": datetime(2024, 1, 3)},
    )
    stale_feature_panel = feature_panel.model_copy(update={"rows": (stale_feature_row,)})
    calendar = _calendar()
    stale_calendar = calendar.model_copy(
        update={
            "open_sessions": (
                date(2024, 1, 3),
                date(2024, 1, 2),
                date(2024, 1, 4),
                date(2024, 1, 5),
            )
        }
    )
    observation = _complete_observations()[0]
    stale_observation = observation.model_copy(
        update={"available_at": datetime(2024, 1, 3, 6, tzinfo=UTC)},
    )

    common = {
        "label_version": "forecast-labels.v1",
        "policy_version": "forecast-policy.v1",
        "horizons": (1,),
        "upside_thresholds": {1: Decimal("0.01")},
        "downside_thresholds": {1: Decimal("-0.01")},
        "benchmark_id": _BENCHMARK,
        "label_as_of": datetime(2024, 1, 5, tzinfo=UTC),
    }
    with pytest.raises(ForecastContractError, match="feature panel"):
        build_forecast_label_panel(
            stale_feature_panel,
            calendar_sequences=(calendar,),
            return_observations=_complete_observations(),
            **common,  # type: ignore[arg-type]
        )
    with pytest.raises(ForecastContractError, match="calendar sequence"):
        build_forecast_label_panel(
            feature_panel,
            calendar_sequences=(stale_calendar,),
            return_observations=_complete_observations(),
            **common,  # type: ignore[arg-type]
        )
    with pytest.raises(ForecastContractError, match="return observation"):
        build_forecast_label_panel(
            feature_panel,
            calendar_sequences=(calendar,),
            return_observations=(stale_observation, _complete_observations()[2]),
            **common,  # type: ignore[arg-type]
        )
