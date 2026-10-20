"""Point-in-time-safe forward-return labels over official open sessions.

The builder never rolls a missing endpoint to a later date.  It compounds the
stock and benchmark paths independently from the feature row's origin close,
then applies strict excess-return thresholds; equality is neutral.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from typing import Final

from pydantic import BaseModel, ValidationError

from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.forecast.contracts import (
    FORECAST_DECIMAL_CONTEXT,
    ForecastContractError,
    ForecastFeaturePanel,
    ForecastFeatureRow,
    ForecastLabelPanel,
    ForecastLabelRow,
    ForecastLabelStatus,
    ForecastOpenSessionSequence,
    ForecastReturnObservation,
    ForecastReturnSeriesKind,
    canonical_forecast_sha256,
    create_forecast_label_panel,
    create_forecast_label_row,
)

FORECAST_LABEL_SOURCE_FORMAT_VERSION: Final = "forecast-label-source.v1"
_ONE: Final = Decimal(1)
_ZERO: Final = Decimal(0)


def build_forecast_label_panel(
    feature_panel: ForecastFeaturePanel,
    *,
    label_version: str,
    policy_version: str,
    horizons: Sequence[int],
    upside_thresholds: Mapping[int, Decimal],
    downside_thresholds: Mapping[int, Decimal],
    benchmark_id: str,
    label_as_of: datetime,
    calendar_sequences: Sequence[ForecastOpenSessionSequence],
    return_observations: Sequence[ForecastReturnObservation],
    return_quantum: Decimal = Decimal("0.000000000001"),
) -> ForecastLabelPanel:
    """Build a complete sample-by-horizon label panel without temporal rolling.

    ``origin_as_of_date`` is the origin close.  Horizon ``h`` ends at the
    ``h``-th official open session after that close.  Missing sessions, either
    return path, or cutoff-safe evidence produce an explicit unavailable row.
    """

    if type(feature_panel) is not ForecastFeaturePanel:
        raise TypeError("feature_panel must be a ForecastFeaturePanel")
    feature_panel = _defensively_revalidate(
        feature_panel,
        ForecastFeaturePanel,
        name="feature panel",
    )
    calendar_sequences = tuple(
        _defensively_revalidate(
            item,
            ForecastOpenSessionSequence,
            name="calendar sequence",
        )
        for item in calendar_sequences
    )
    return_observations = tuple(
        _defensively_revalidate(
            item,
            ForecastReturnObservation,
            name="return observation",
        )
        for item in return_observations
    )
    if policy_version != feature_panel.policy_version:
        raise ForecastContractError("label policy_version must match the feature panel")
    normalized_as_of = _aware_utc(label_as_of, field_name="label_as_of")
    if normalized_as_of < max(row.decision_time for row in feature_panel.rows):
        raise ForecastContractError("label_as_of cannot precede a feature decision time")

    canonical_horizons = _canonical_horizons(horizons)
    canonical_upside = _threshold_mapping(
        upside_thresholds,
        horizons=canonical_horizons,
        field_name="upside_thresholds",
        require_positive=True,
    )
    canonical_downside = _threshold_mapping(
        downside_thresholds,
        horizons=canonical_horizons,
        field_name="downside_thresholds",
        require_positive=False,
    )
    return_quantum = _canonical_quantum(return_quantum)

    calendars = _calendar_index(calendar_sequences)
    observations = _observation_index(
        return_observations,
        benchmark_id=benchmark_id,
        expected_symbols={row.symbol for row in feature_panel.rows},
    )
    canonical_calendars = tuple(
        sorted(calendar_sequences, key=lambda item: item.exchange.value)
    )
    canonical_observations = tuple(
        sorted(
            return_observations,
            key=lambda item: (
                item.series_kind.value,
                item.series_id,
                item.session_date,
                item.observation_id,
            ),
        )
    )
    label_source_sha256 = canonical_forecast_sha256(
        FORECAST_LABEL_SOURCE_FORMAT_VERSION,
        {
            "benchmark_id": benchmark_id,
            "calendar_sequences": canonical_calendars,
            "label_as_of": normalized_as_of,
            "return_observations": canonical_observations,
        },
    )

    rows = tuple(
        _build_label_row(
            feature_row=feature_row,
            horizon=horizon,
            label_version=label_version,
            policy_version=policy_version,
            label_source_sha256=label_source_sha256,
            benchmark_id=benchmark_id,
            label_as_of=normalized_as_of,
            calendar=calendars.get(feature_row.exchange),
            observations=observations,
            return_quantum=return_quantum,
            upside_threshold=canonical_upside[horizon],
            downside_threshold=canonical_downside[horizon],
        )
        for feature_row in feature_panel.rows
        for horizon in canonical_horizons
    )
    return create_forecast_label_panel(
        label_version=label_version,
        policy_version=policy_version,
        feature_panel_id=feature_panel.panel_id,
        label_source_sha256=label_source_sha256,
        benchmark_id=benchmark_id,
        label_as_of=normalized_as_of,
        return_quantum=return_quantum,
        horizons=canonical_horizons,
        rows=rows,
        readiness=feature_panel.readiness,
        policy_use_authorized=False,
    )


def _build_label_row(
    *,
    feature_row: ForecastFeatureRow,
    horizon: int,
    label_version: str,
    policy_version: str,
    label_source_sha256: str,
    benchmark_id: str,
    label_as_of: datetime,
    calendar: ForecastOpenSessionSequence | None,
    observations: Mapping[
        tuple[ForecastReturnSeriesKind, str, date],
        ForecastReturnObservation,
    ],
    return_quantum: Decimal,
    upside_threshold: Decimal,
    downside_threshold: Decimal,
) -> ForecastLabelRow:
    common: dict[str, object] = {
        "label_version": label_version,
        "policy_version": policy_version,
        "label_source_sha256": label_source_sha256,
        "sample_id": feature_row.sample_id,
        "symbol": feature_row.symbol,
        "exchange": feature_row.exchange,
        "origin_decision_time": feature_row.decision_time,
        "origin_decision_date": feature_row.decision_date,
        "origin_as_of_date": feature_row.as_of_date,
        "horizon_sessions": horizon,
        "return_quantum": return_quantum,
        "upside_threshold": upside_threshold,
        "downside_threshold": downside_threshold,
    }
    if calendar is None:
        return _unavailable(common, ForecastLabelStatus.CALENDAR_SEQUENCE_UNAVAILABLE)
    if calendar.available_at > feature_row.decision_time:
        return _unavailable(
            common,
            ForecastLabelStatus.CALENDAR_NOT_AVAILABLE_AT_ORIGIN,
        )

    try:
        origin_index = calendar.open_sessions.index(feature_row.as_of_date)
    except ValueError:
        return _unavailable(common, ForecastLabelStatus.ORIGIN_SESSION_UNAVAILABLE)
    next_session_index = origin_index + 1
    if next_session_index >= len(calendar.open_sessions):
        return _unavailable(common, ForecastLabelStatus.HORIZON_UNAVAILABLE)
    if calendar.open_sessions[next_session_index] != feature_row.decision_date:
        return _unavailable(
            common,
            ForecastLabelStatus.DECISION_SESSION_NOT_NEXT_OPEN_SESSION,
        )
    endpoint_index = origin_index + horizon
    if endpoint_index >= len(calendar.open_sessions):
        return _unavailable(common, ForecastLabelStatus.HORIZON_UNAVAILABLE)

    path_dates = calendar.open_sessions[origin_index + 1 : endpoint_index + 1]
    endpoint = path_dates[-1]
    stock_path = _return_path(
        observations,
        kind=ForecastReturnSeriesKind.STOCK,
        series_id=feature_row.symbol,
        dates=path_dates,
    )
    if stock_path is None:
        return _unavailable(
            common,
            ForecastLabelStatus.STOCK_RETURN_PATH_UNAVAILABLE,
            endpoint=endpoint,
        )
    benchmark_path = _return_path(
        observations,
        kind=ForecastReturnSeriesKind.BENCHMARK,
        series_id=benchmark_id,
        dates=path_dates,
    )
    if benchmark_path is None:
        return _unavailable(
            common,
            ForecastLabelStatus.BENCHMARK_RETURN_PATH_UNAVAILABLE,
            endpoint=endpoint,
        )
    if not _is_contiguous(stock_path, origin=feature_row.as_of_date, dates=path_dates):
        return _unavailable(
            common,
            ForecastLabelStatus.RETURN_PATH_DISCONTINUITY,
            endpoint=endpoint,
        )
    if not _is_contiguous(
        benchmark_path,
        origin=feature_row.as_of_date,
        dates=path_dates,
    ):
        return _unavailable(
            common,
            ForecastLabelStatus.RETURN_PATH_DISCONTINUITY,
            endpoint=endpoint,
        )
    outcome_path = stock_path + benchmark_path
    if any(
        observation.session_close_at <= feature_row.decision_time
        or observation.available_at <= feature_row.decision_time
        for observation in outcome_path
    ):
        return _unavailable(
            common,
            ForecastLabelStatus.RETURN_PATH_NOT_FORWARD_OF_DECISION,
            endpoint=endpoint,
        )
    available_at = max(observation.available_at for observation in outcome_path)
    if available_at > label_as_of:
        return _unavailable(
            common,
            ForecastLabelStatus.RETURN_EVIDENCE_AFTER_CUTOFF,
            endpoint=endpoint,
        )

    stock_forward_return = _compound(stock_path, quantum=return_quantum)
    benchmark_forward_return = _compound(benchmark_path, quantum=return_quantum)
    excess_return = _quantized_excess_return(
        stock_forward_return,
        benchmark_forward_return,
        quantum=return_quantum,
    )
    return create_forecast_label_row(
        **common,
        label_end_session_date=endpoint,
        available_at=available_at,
        stock_forward_return=stock_forward_return,
        benchmark_forward_return=benchmark_forward_return,
        excess_return=excess_return,
        upside_target=excess_return > upside_threshold,
        downside_target=excess_return < downside_threshold,
        status=ForecastLabelStatus.AVAILABLE,
    )


def _unavailable(
    common: Mapping[str, object],
    status: ForecastLabelStatus,
    *,
    endpoint: date | None = None,
) -> ForecastLabelRow:
    return create_forecast_label_row(
        **common,
        label_end_session_date=endpoint,
        available_at=None,
        stock_forward_return=None,
        benchmark_forward_return=None,
        excess_return=None,
        upside_target=None,
        downside_target=None,
        status=status,
    )


def _return_path(
    observations: Mapping[
        tuple[ForecastReturnSeriesKind, str, date],
        ForecastReturnObservation,
    ],
    *,
    kind: ForecastReturnSeriesKind,
    series_id: str,
    dates: tuple[date, ...],
) -> tuple[ForecastReturnObservation, ...] | None:
    path: list[ForecastReturnObservation] = []
    for session_date in dates:
        observation = observations.get((kind, series_id, session_date))
        if observation is None:
            return None
        path.append(observation)
    return tuple(path)


def _is_contiguous(
    path: tuple[ForecastReturnObservation, ...],
    *,
    origin: date,
    dates: tuple[date, ...],
) -> bool:
    previous = origin
    for observation, expected_date in zip(path, dates, strict=True):
        if (
            observation.session_date != expected_date
            or observation.previous_session_date != previous
        ):
            return False
        previous = expected_date
    return True


def _compound(
    path: tuple[ForecastReturnObservation, ...],
    *,
    quantum: Decimal,
) -> Decimal:
    try:
        with localcontext(FORECAST_DECIMAL_CONTEXT):
            gross = _ONE
            for observation in path:
                gross *= _ONE + observation.return_value
            return (gross - _ONE).quantize(quantum, rounding=ROUND_HALF_EVEN)
    except DecimalException as exc:
        raise ForecastContractError("return path cannot be compounded deterministically") from exc


def _quantized_excess_return(
    stock_return: Decimal,
    benchmark_return: Decimal,
    *,
    quantum: Decimal,
) -> Decimal:
    try:
        with localcontext(FORECAST_DECIMAL_CONTEXT):
            return (stock_return - benchmark_return).quantize(
                quantum,
                rounding=ROUND_HALF_EVEN,
            )
    except DecimalException as exc:
        raise ForecastContractError(
            "excess return cannot be calculated deterministically"
        ) from exc


def _calendar_index(
    sequences: Sequence[ForecastOpenSessionSequence],
) -> dict[Exchange, ForecastOpenSessionSequence]:
    index: dict[Exchange, ForecastOpenSessionSequence] = {}
    for sequence in sequences:
        if not isinstance(sequence, ForecastOpenSessionSequence):
            raise TypeError("calendar_sequences must contain ForecastOpenSessionSequence")
        if sequence.exchange in index:
            raise ForecastContractError("calendar exchange sequences must be unique")
        index[sequence.exchange] = sequence
    return index


def _observation_index(
    observations: Sequence[ForecastReturnObservation],
    *,
    benchmark_id: str,
    expected_symbols: set[str],
) -> dict[tuple[ForecastReturnSeriesKind, str, date], ForecastReturnObservation]:
    index: dict[
        tuple[ForecastReturnSeriesKind, str, date],
        ForecastReturnObservation,
    ] = {}
    for observation in observations:
        if not isinstance(observation, ForecastReturnObservation):
            raise TypeError("return_observations must contain ForecastReturnObservation")
        if (
            observation.series_kind is ForecastReturnSeriesKind.BENCHMARK
            and observation.series_id != benchmark_id
        ):
            raise ForecastContractError("benchmark observations differ from benchmark_id")
        if (
            observation.series_kind is ForecastReturnSeriesKind.STOCK
            and observation.series_id not in expected_symbols
        ):
            raise ForecastContractError("stock observations escape the feature-panel universe")
        key = (
            observation.series_kind,
            observation.series_id,
            observation.session_date,
        )
        if key in index:
            raise ForecastContractError("return observation keys must be unique")
        index[key] = observation
    return index


def _canonical_horizons(horizons: Sequence[int]) -> tuple[int, ...]:
    values = tuple(horizons)
    if not values or any(type(value) is not int or value <= 0 for value in values):
        raise ForecastContractError("forecast horizons must be non-empty positive integers")
    if len(values) != len(set(values)):
        raise ForecastContractError("forecast horizons must be unique")
    return tuple(sorted(values))


def _threshold_mapping(
    thresholds: Mapping[int, Decimal],
    *,
    horizons: tuple[int, ...],
    field_name: str,
    require_positive: bool,
) -> dict[int, Decimal]:
    if set(thresholds) != set(horizons):
        raise ForecastContractError(f"{field_name} keys must exactly match horizons")
    result: dict[int, Decimal] = {}
    for horizon in horizons:
        value = thresholds[horizon]
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ForecastContractError(f"{field_name} values must be finite Decimals")
        if require_positive and value <= _ZERO:
            raise ForecastContractError(f"{field_name} values must be positive")
        if not require_positive and not -_ONE <= value < _ZERO:
            raise ForecastContractError(
                f"{field_name} values must be negative and no smaller than -1"
            )
        result[horizon] = value
    return result


def _canonical_quantum(value: Decimal) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= _ZERO:
        raise ForecastContractError("return_quantum must be a positive finite Decimal")
    sign, digit_tuple, exponent = value.as_tuple()
    digits = list(digit_tuple)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        if not isinstance(exponent, int):
            raise ForecastContractError("return_quantum has an invalid exponent")
        exponent += 1
    if (
        sign != 0
        or tuple(digits) != (1,)
        or not isinstance(exponent, int)
        or not -18 <= exponent <= 0
    ):
        raise ForecastContractError(
            "return_quantum must be a power of ten from 1e-18 through 1"
        )
    return Decimal((0, (1,), exponent))


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ForecastContractError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _defensively_revalidate[ModelT: BaseModel](
    value: ModelT,
    model_type: type[ModelT],
    *,
    name: str,
) -> ModelT:
    if type(value) is not model_type:
        raise TypeError(f"{name} must be an exact {model_type.__name__}")
    try:
        replay = model_type.model_validate(
            value.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as exc:
        raise ForecastContractError(f"{name} failed defensive validation") from exc
    if replay != value:
        raise ForecastContractError(f"{name} is not canonical")
    return replay


__all__ = [
    "FORECAST_LABEL_SOURCE_FORMAT_VERSION",
    "build_forecast_label_panel",
]
