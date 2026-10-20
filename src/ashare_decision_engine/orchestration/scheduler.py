"""Pure rendering and validation for the static P9 daily schedule.

This module deliberately does not install, mutate or inspect operating-system
schedulers.  A future launchd/cron adapter may consume the rendered schedule,
but all schedule dates remain explicit here so tests and replays never consult
the ambient clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from ashare_decision_engine.config import OperationsConfig
from ashare_decision_engine.orchestration.stages import (
    OPERATION_STAGE_ORDER,
    OperationStageName,
)

_MINUTES_PER_DAY = 24 * 60


@dataclass(frozen=True, slots=True)
class ScheduledStageWindow:
    """One concrete half-open stage window in Asia/Shanghai."""

    stage: OperationStageName
    start_at: datetime
    end_at: datetime

    def __post_init__(self) -> None:
        if type(self.stage) is not str or self.stage not in OPERATION_STAGE_ORDER:
            raise TypeError("scheduled stage must be a canonical operation stage string")
        for field_name, value in (("start_at", self.start_at), ("end_at", self.end_at)):
            if not isinstance(value, datetime):
                raise TypeError(f"{field_name} must be a datetime")
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{field_name} must be timezone-aware")
            if getattr(value.tzinfo, "key", None) != "Asia/Shanghai":
                raise ValueError(f"{field_name} must use Asia/Shanghai")
        if self.end_at <= self.start_at:
            raise ValueError("scheduled stage window must have positive duration")
        if self.end_at - self.start_at >= timedelta(days=1):
            raise ValueError("scheduled stage window must be shorter than one day")

    @property
    def crosses_midnight(self) -> bool:
        return self.start_at.date() != self.end_at.date()


@dataclass(frozen=True, slots=True)
class DailySchedule:
    """A deterministic civil-time rendering anchored to an EOD trigger date."""

    policy_version: str
    eod_trigger_date: date
    timezone: str
    windows: tuple[ScheduledStageWindow, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.policy_version, str) or not self.policy_version:
            raise ValueError("daily schedule policy_version must be a non-empty string")
        if type(self.eod_trigger_date) is not date:
            raise TypeError("eod_trigger_date must be a date, not a datetime")
        if self.timezone != "Asia/Shanghai":
            raise ValueError("daily schedule timezone must be Asia/Shanghai")
        if type(self.windows) is not tuple:
            raise TypeError("daily schedule windows must be a tuple")
        if any(not isinstance(window, ScheduledStageWindow) for window in self.windows):
            raise TypeError("daily schedule windows must contain ScheduledStageWindow values")
        if tuple(window.stage for window in self.windows) != OPERATION_STAGE_ORDER:
            raise ValueError("daily schedule must contain the eight canonical stages in order")
        if self.windows[0].start_at.date() != self.eod_trigger_date:
            raise ValueError("eod-ingest must start on the eod_trigger_date")
        for previous, current in pairwise(self.windows):
            if current.start_at < previous.end_at:
                raise ValueError("daily schedule windows must not overlap")


def _parse_local_clock(value: str) -> time:
    hour_text, minute_text = value.split(":", maxsplit=1)
    return time(hour=int(hour_text), minute=int(minute_text))


def _clock_minutes(value: str) -> int:
    parsed = _parse_local_clock(value)
    return parsed.hour * 60 + parsed.minute


def _render_windows(
    operations: OperationsConfig,
    *,
    eod_trigger_date: date,
) -> tuple[ScheduledStageWindow, ...]:
    timezone = ZoneInfo(operations.timezone)
    current_date = eod_trigger_date
    prior_start_clock: int | None = None
    rendered: list[ScheduledStageWindow] = []

    for configured in operations.stage_windows:
        start_clock = _clock_minutes(configured.start_local)
        if prior_start_clock is not None and start_clock < prior_start_clock:
            try:
                current_date += timedelta(days=1)
            except OverflowError as exc:
                raise ValueError("operating_date is too late to render the daily cycle") from exc

        start_at = datetime.combine(
            current_date,
            _parse_local_clock(configured.start_local),
            tzinfo=timezone,
        )
        end_date = current_date
        if configured.crosses_midnight:
            try:
                end_date += timedelta(days=1)
            except OverflowError as exc:
                raise ValueError("operating_date is too late to render the daily cycle") from exc
        end_at = datetime.combine(
            end_date,
            _parse_local_clock(configured.end_local),
            tzinfo=timezone,
        )
        rendered.append(
            ScheduledStageWindow(
                stage=configured.stage,
                start_at=start_at,
                end_at=end_at,
            )
        )
        prior_start_clock = start_clock

    return tuple(rendered)


def render_daily_schedule(
    operations: OperationsConfig,
    *,
    eod_trigger_date: date,
) -> DailySchedule:
    """Render one civil trigger cycle without reading or changing system state.

    ``eod_trigger_date`` is a Shanghai civil date, not a claimed trading or
    decision date.  The runner must independently resolve official sessions and
    skip closed dates.  This renderer only expands the configured repeating
    local clock windows; it never guesses across weekends or exchange holidays.
    The final 15:00 review window is only a close-time checkpoint; downstream
    orchestration must retain an explicit unassessed state until replay-safe P6
    outcome evidence is actually available.
    """

    if not isinstance(operations, OperationsConfig):
        raise TypeError("operations must be an OperationsConfig")
    if type(eod_trigger_date) is not date:
        raise TypeError("eod_trigger_date must be a date, not a datetime")
    validated_operations = OperationsConfig.model_validate(
        operations.model_dump(mode="python")
    )

    schedule = DailySchedule(
        policy_version=validated_operations.policy_version,
        eod_trigger_date=eod_trigger_date,
        timezone=validated_operations.timezone,
        windows=_render_windows(
            validated_operations,
            eod_trigger_date=eod_trigger_date,
        ),
    )
    validate_daily_schedule(schedule, operations=validated_operations)
    return schedule


def validate_daily_schedule(
    schedule: DailySchedule,
    *,
    operations: OperationsConfig,
) -> None:
    """Require a rendered schedule to match its complete static configuration."""

    if not isinstance(schedule, DailySchedule):
        raise TypeError("schedule must be a DailySchedule")
    if not isinstance(operations, OperationsConfig):
        raise TypeError("operations must be an OperationsConfig")
    validated_operations = OperationsConfig.model_validate(
        operations.model_dump(mode="python")
    )
    if schedule.policy_version != validated_operations.policy_version:
        raise ValueError("daily schedule policy version does not match operations config")
    if schedule.timezone != validated_operations.timezone:
        raise ValueError("daily schedule timezone does not match operations config")

    expected = _render_windows(
        validated_operations,
        eod_trigger_date=schedule.eod_trigger_date,
    )
    if schedule.windows != expected:
        raise ValueError("daily schedule windows do not match operations config")

    cycle_start = schedule.windows[0].start_at
    cycle_end = cycle_start + timedelta(minutes=_MINUTES_PER_DAY)
    if schedule.windows[-1].end_at > cycle_end:
        raise ValueError("daily schedule extends into the next operating cycle")


__all__ = [
    "DailySchedule",
    "ScheduledStageWindow",
    "render_daily_schedule",
    "validate_daily_schedule",
]
