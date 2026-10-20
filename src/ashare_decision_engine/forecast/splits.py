"""Deterministic expanding, purged walk-forward partitions for Forecast V1."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Annotated, Final, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from ashare_decision_engine.forecast.contracts import (
    ForecastContractError,
    ForecastLabelPanel,
    ForecastLabelRow,
    ForecastLabelStatus,
    ForecastReadiness,
    canonical_forecast_sha256,
)

FORECAST_PURGED_FOLD_FORMAT_VERSION: Final = "forecast-purged-fold.v1"
FORECAST_WALK_FORWARD_PLAN_FORMAT_VERSION: Final = "forecast-walk-forward-plan.v1"
FORECAST_WALK_FORWARD_PROFILE_VERSION: Final = "expanding-purged-four-block.v1"
FORECAST_EMBARGO_POLICY_VERSION: Final = "label-end-and-availability-three-boundary.v1"

_SHA256_PATTERN: Final = r"^[0-9a-f]{64}$"
_VERSION_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$"
_SHANGHAI: Final = ZoneInfo("Asia/Shanghai")


class ForecastSplitError(ForecastContractError):
    """Raised when a chronological split cannot be constructed safely."""


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        revalidate_instances="always",
    )


class ForecastPurgedFold(_StrictFrozenModel):
    """One four-block fold represented by complete decision-date groups."""

    format_version: Literal["forecast-purged-fold.v1"] = (
        FORECAST_PURGED_FOLD_FORMAT_VERSION
    )
    fold_id: Annotated[str, Field(pattern=_SHA256_PATTERN)]
    fold_index: Annotated[StrictInt, Field(ge=0)]
    train_decision_dates: Annotated[tuple[date, ...], Field(min_length=1)]
    calibration_fit_decision_dates: Annotated[
        tuple[date, ...],
        Field(min_length=1),
    ]
    calibration_select_decision_dates: Annotated[
        tuple[date, ...],
        Field(min_length=1),
    ]
    test_decision_dates: Annotated[tuple[date, ...], Field(min_length=1)]
    embargo_decision_dates: tuple[date, ...]
    purged_decision_dates: tuple[date, ...]
    calibration_fit_start_time: datetime
    calibration_select_start_time: datetime
    test_start_time: datetime

    @field_validator(
        "calibration_fit_start_time",
        "calibration_select_start_time",
        "test_start_time",
    )
    @classmethod
    def normalize_boundary_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("forecast fold boundary times must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator(
        "train_decision_dates",
        "calibration_fit_decision_dates",
        "calibration_select_decision_dates",
        "test_decision_dates",
        "embargo_decision_dates",
        "purged_decision_dates",
    )
    @classmethod
    def validate_date_sequence(cls, value: tuple[date, ...]) -> tuple[date, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("forecast fold date sets must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_fold(self) -> Self:
        blocks = (
            self.train_decision_dates,
            self.calibration_fit_decision_dates,
            self.calibration_select_decision_dates,
            self.test_decision_dates,
            self.embargo_decision_dates,
            self.purged_decision_dates,
        )
        seen: set[date] = set()
        for block in blocks:
            overlap = seen.intersection(block)
            if overlap:
                raise ValueError("forecast fold date groups must be disjoint")
            seen.update(block)
        if not (
            self.train_decision_dates[-1] < self.calibration_fit_decision_dates[0]
            and self.calibration_fit_decision_dates[-1]
            < self.calibration_select_decision_dates[0]
            and self.calibration_select_decision_dates[-1] < self.test_decision_dates[0]
        ):
            raise ValueError(
                "forecast fold order must be train, calibration fit, "
                "calibration select, test"
            )
        boundary_pairs = (
            (self.calibration_fit_start_time, self.calibration_fit_decision_dates[0]),
            (
                self.calibration_select_start_time,
                self.calibration_select_decision_dates[0],
            ),
            (self.test_start_time, self.test_decision_dates[0]),
        )
        if any(
            boundary_time.astimezone(_SHANGHAI).date() != boundary_date
            for boundary_time, boundary_date in boundary_pairs
        ):
            raise ValueError("forecast fold boundary times must match their decision dates")
        payload = self.model_dump(mode="python", exclude={"fold_id"})
        if self.fold_id != canonical_forecast_sha256(
            FORECAST_PURGED_FOLD_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("forecast fold ID does not match canonical content")
        return self


class ForecastPurgedWalkForwardPlan(_StrictFrozenModel):
    """Content-addressed collection of non-overlapping chronological test folds."""

    format_version: Literal["forecast-walk-forward-plan.v1"] = (
        FORECAST_WALK_FORWARD_PLAN_FORMAT_VERSION
    )
    plan_id: Annotated[str, Field(pattern=_SHA256_PATTERN)]
    profile_version: Literal["expanding-purged-four-block.v1"] = (
        FORECAST_WALK_FORWARD_PROFILE_VERSION
    )
    embargo_policy_version: Literal[
        "label-end-and-availability-three-boundary.v1"
    ] = FORECAST_EMBARGO_POLICY_VERSION
    policy_version: Annotated[
        str,
        Field(min_length=1, max_length=128, pattern=_VERSION_PATTERN),
    ]
    label_panel_id: Annotated[str, Field(pattern=_SHA256_PATTERN)]
    horizons: Annotated[tuple[Annotated[StrictInt, Field(gt=0)], ...], Field(min_length=1)]
    minimum_train_decision_dates: Annotated[StrictInt, Field(gt=0)]
    calibration_fit_decision_dates: Annotated[StrictInt, Field(gt=0)]
    calibration_select_decision_dates: Annotated[StrictInt, Field(gt=0)]
    test_decision_dates: Annotated[StrictInt, Field(gt=0)]
    step_decision_dates: Annotated[StrictInt, Field(gt=0)]
    embargo_decision_dates: Annotated[StrictInt, Field(ge=0)]
    folds: Annotated[tuple[ForecastPurgedFold, ...], Field(min_length=1)]
    readiness: ForecastReadiness
    policy_use_authorized: Literal[False] = False

    @field_validator("horizons")
    @classmethod
    def validate_horizons(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("walk-forward horizons must be sorted and unique")
        return value

    @field_validator("folds")
    @classmethod
    def validate_fold_order(
        cls,
        value: tuple[ForecastPurgedFold, ...],
    ) -> tuple[ForecastPurgedFold, ...]:
        if tuple(fold.fold_index for fold in value) != tuple(range(len(value))):
            raise ValueError("walk-forward folds must have contiguous ordered indexes")
        return value

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        if self.step_decision_dates < self.test_decision_dates:
            raise ValueError("walk-forward step cannot be shorter than its test block")
        if self.embargo_decision_dates < max(self.horizons):
            raise ValueError("walk-forward embargo cannot be shorter than its longest horizon")
        seen_test_dates: set[date] = set()
        previous_test_start: date | None = None
        previous_train_dates: set[date] | None = None
        for fold in self.folds:
            if len(fold.train_decision_dates) < self.minimum_train_decision_dates:
                raise ValueError("walk-forward fold is shorter than minimum train length")
            if len(fold.test_decision_dates) != self.test_decision_dates:
                raise ValueError("walk-forward fold has the wrong test length")
            if (
                len(fold.calibration_fit_decision_dates)
                != self.calibration_fit_decision_dates
            ):
                raise ValueError("walk-forward fold has the wrong calibration-fit length")
            if (
                len(fold.calibration_select_decision_dates)
                != self.calibration_select_decision_dates
            ):
                raise ValueError("walk-forward fold has the wrong calibration-select length")
            _validate_embargo_segments(
                fold,
                expected_segment_length=self.embargo_decision_dates,
            )
            if seen_test_dates.intersection(fold.test_decision_dates):
                raise ValueError("walk-forward test blocks must not overlap")
            if (
                previous_test_start is not None
                and fold.test_decision_dates[0] <= previous_test_start
            ):
                raise ValueError("walk-forward test blocks must move forward")
            train_dates = set(fold.train_decision_dates)
            if previous_train_dates is not None and not previous_train_dates.issubset(
                train_dates
            ):
                raise ValueError("walk-forward train blocks must expand monotonically")
            seen_test_dates.update(fold.test_decision_dates)
            previous_test_start = fold.test_decision_dates[0]
            previous_train_dates = train_dates
        payload = self.model_dump(mode="python", exclude={"plan_id"})
        if self.plan_id != canonical_forecast_sha256(
            FORECAST_WALK_FORWARD_PLAN_FORMAT_VERSION,
            payload,
        ):
            raise ValueError("walk-forward plan ID does not match canonical content")
        return self


def build_purged_walk_forward_plan(
    label_panel: ForecastLabelPanel,
    *,
    policy_version: str,
    minimum_train_decision_dates: int,
    calibration_fit_decision_dates: int,
    calibration_select_decision_dates: int,
    test_decision_dates: int,
    step_decision_dates: int | None = None,
    embargo_decision_dates: int = 0,
) -> ForecastPurgedWalkForwardPlan:
    """Build expanding four-block folds and purge by actual label evidence time."""

    if type(label_panel) is not ForecastLabelPanel:
        raise TypeError("label_panel must be a ForecastLabelPanel")
    try:
        replayed_label_panel = ForecastLabelPanel.model_validate(
            label_panel.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as exc:
        raise ForecastSplitError(
            "label panel failed defensive validation"
        ) from exc
    if replayed_label_panel != label_panel:
        raise ForecastSplitError("label panel is not canonical")
    label_panel = replayed_label_panel
    if policy_version != label_panel.policy_version:
        raise ForecastSplitError("split policy_version must match the label panel")
    sizes = {
        "minimum_train_decision_dates": minimum_train_decision_dates,
        "calibration_fit_decision_dates": calibration_fit_decision_dates,
        "calibration_select_decision_dates": calibration_select_decision_dates,
        "test_decision_dates": test_decision_dates,
    }
    for name, value in sizes.items():
        if type(value) is not int or value <= 0:
            raise ForecastSplitError(f"{name} must be a positive integer")
    if type(embargo_decision_dates) is not int or embargo_decision_dates < 0:
        raise ForecastSplitError("embargo_decision_dates must be a nonnegative integer")
    if embargo_decision_dates < max(label_panel.horizons):
        raise ForecastSplitError(
            "embargo_decision_dates cannot be shorter than the longest label horizon"
        )
    effective_step = test_decision_dates if step_decision_dates is None else step_decision_dates
    if type(effective_step) is not int or effective_step < test_decision_dates:
        raise ForecastSplitError("step_decision_dates must be at least the test length")

    rows_by_date, decision_times = _index_label_dates(label_panel.rows)
    dates = tuple(sorted(rows_by_date))
    first_test_index = (
        minimum_train_decision_dates
        + calibration_fit_decision_dates
        + calibration_select_decision_dates
        + 3 * embargo_decision_dates
    )
    folds: list[ForecastPurgedFold] = []
    test_start = first_test_index
    while test_start + test_decision_dates <= len(dates):
        raw = _raw_blocks(
            dates,
            test_start=test_start,
            calibration_fit_size=calibration_fit_decision_dates,
            calibration_select_size=calibration_select_decision_dates,
            embargo_size=embargo_decision_dates,
            test_size=test_decision_dates,
        )
        train, train_purged = _purge_before(
            raw.train,
            boundary_date=raw.calibration_fit[0],
            boundary_time=decision_times[raw.calibration_fit[0]],
            rows_by_date=rows_by_date,
        )
        calibration_fit, fit_purged = _purge_before(
            raw.calibration_fit,
            boundary_date=raw.calibration_select[0],
            boundary_time=decision_times[raw.calibration_select[0]],
            rows_by_date=rows_by_date,
        )
        calibration_select, select_purged = _purge_before(
            raw.calibration_select,
            boundary_date=raw.test[0],
            boundary_time=decision_times[raw.test[0]],
            rows_by_date=rows_by_date,
        )
        if (
            len(train) >= minimum_train_decision_dates
            and len(calibration_fit) == calibration_fit_decision_dates
            and len(calibration_select) == calibration_select_decision_dates
        ):
            purged = tuple(sorted(train_purged + fit_purged + select_purged))
            fields: dict[str, object] = {
                "format_version": FORECAST_PURGED_FOLD_FORMAT_VERSION,
                "fold_index": len(folds),
                "train_decision_dates": train,
                "calibration_fit_decision_dates": calibration_fit,
                "calibration_select_decision_dates": calibration_select,
                "test_decision_dates": raw.test,
                "embargo_decision_dates": raw.embargo,
                "purged_decision_dates": purged,
                "calibration_fit_start_time": decision_times[raw.calibration_fit[0]],
                "calibration_select_start_time": decision_times[
                    raw.calibration_select[0]
                ],
                "test_start_time": decision_times[raw.test[0]],
            }
            folds.append(
                ForecastPurgedFold(
                    fold_id=canonical_forecast_sha256(
                        FORECAST_PURGED_FOLD_FORMAT_VERSION,
                        fields,
                    ),
                    **fields,  # type: ignore[arg-type]
                )
            )
        test_start += effective_step

    if not folds:
        raise ForecastSplitError(
            "history is insufficient for one complete purged four-block fold"
        )
    plan_fields: dict[str, object] = {
        "format_version": FORECAST_WALK_FORWARD_PLAN_FORMAT_VERSION,
        "profile_version": FORECAST_WALK_FORWARD_PROFILE_VERSION,
        "embargo_policy_version": FORECAST_EMBARGO_POLICY_VERSION,
        "policy_version": policy_version,
        "label_panel_id": label_panel.panel_id,
        "horizons": label_panel.horizons,
        "minimum_train_decision_dates": minimum_train_decision_dates,
        "calibration_fit_decision_dates": calibration_fit_decision_dates,
        "calibration_select_decision_dates": calibration_select_decision_dates,
        "test_decision_dates": test_decision_dates,
        "step_decision_dates": effective_step,
        "embargo_decision_dates": embargo_decision_dates,
        "folds": tuple(folds),
        "readiness": label_panel.readiness,
        "policy_use_authorized": False,
    }
    return ForecastPurgedWalkForwardPlan(
        plan_id=canonical_forecast_sha256(
            FORECAST_WALK_FORWARD_PLAN_FORMAT_VERSION,
            plan_fields,
        ),
        **plan_fields,  # type: ignore[arg-type]
    )


class _RawBlocks:
    def __init__(
        self,
        *,
        train: tuple[date, ...],
        calibration_fit: tuple[date, ...],
        calibration_select: tuple[date, ...],
        test: tuple[date, ...],
        embargo: tuple[date, ...],
    ) -> None:
        self.train = train
        self.calibration_fit = calibration_fit
        self.calibration_select = calibration_select
        self.test = test
        self.embargo = embargo


def _raw_blocks(
    dates: tuple[date, ...],
    *,
    test_start: int,
    calibration_fit_size: int,
    calibration_select_size: int,
    embargo_size: int,
    test_size: int,
) -> _RawBlocks:
    select_end = test_start - embargo_size
    select_start = select_end - calibration_select_size
    fit_end = select_start - embargo_size
    fit_start = fit_end - calibration_fit_size
    train_end = fit_start - embargo_size
    embargo = (
        dates[train_end:fit_start]
        + dates[fit_end:select_start]
        + dates[select_end:test_start]
    )
    return _RawBlocks(
        train=dates[:train_end],
        calibration_fit=dates[fit_start:fit_end],
        calibration_select=dates[select_start:select_end],
        test=dates[test_start : test_start + test_size],
        embargo=tuple(sorted(embargo)),
    )


def _index_label_dates(
    rows: tuple[ForecastLabelRow, ...],
) -> tuple[dict[date, tuple[ForecastLabelRow, ...]], dict[date, datetime]]:
    grouped: dict[date, list[ForecastLabelRow]] = {}
    times: dict[date, datetime] = {}
    for row in rows:
        grouped.setdefault(row.origin_decision_date, []).append(row)
        prior = times.setdefault(row.origin_decision_date, row.origin_decision_time)
        if prior != row.origin_decision_time:
            raise ForecastSplitError("one decision date must have one exact decision time")
    available_grouped = {
        key: tuple(value)
        for key, value in grouped.items()
        if any(row.status is ForecastLabelStatus.AVAILABLE for row in value)
    }
    return available_grouped, {key: times[key] for key in available_grouped}


def _purge_before(
    dates: tuple[date, ...],
    *,
    boundary_date: date,
    boundary_time: datetime,
    rows_by_date: Mapping[date, tuple[ForecastLabelRow, ...]],
) -> tuple[tuple[date, ...], tuple[date, ...]]:
    retained: list[date] = []
    purged: list[date] = []
    for decision_date in dates:
        available_rows = tuple(
            row
            for row in rows_by_date[decision_date]
            if row.status is ForecastLabelStatus.AVAILABLE
        )
        safe = bool(available_rows) and all(
            row.label_end_session_date is not None
            and row.available_at is not None
            and row.label_end_session_date < boundary_date
            and row.available_at <= boundary_time
            for row in available_rows
        )
        (retained if safe else purged).append(decision_date)
    return tuple(retained), tuple(purged)


def _validate_embargo_segments(
    fold: ForecastPurgedFold,
    *,
    expected_segment_length: int,
) -> None:
    boundaries = (
        (fold.train_decision_dates[-1], fold.calibration_fit_decision_dates[0]),
        (
            fold.calibration_fit_decision_dates[-1],
            fold.calibration_select_decision_dates[0],
        ),
        (fold.calibration_select_decision_dates[-1], fold.test_decision_dates[0]),
    )
    segments = tuple(
        tuple(
            decision_date
            for decision_date in fold.embargo_decision_dates
            if left < decision_date < right
        )
        for left, right in boundaries
    )
    if any(len(segment) != expected_segment_length for segment in segments) or sum(
        len(segment) for segment in segments
    ) != len(fold.embargo_decision_dates):
        raise ValueError(
            "walk-forward fold embargo must contain one complete segment at each boundary"
        )


__all__ = [
    "FORECAST_EMBARGO_POLICY_VERSION",
    "FORECAST_PURGED_FOLD_FORMAT_VERSION",
    "FORECAST_WALK_FORWARD_PLAN_FORMAT_VERSION",
    "FORECAST_WALK_FORWARD_PROFILE_VERSION",
    "ForecastPurgedFold",
    "ForecastPurgedWalkForwardPlan",
    "ForecastSplitError",
    "build_purged_walk_forward_plan",
]
