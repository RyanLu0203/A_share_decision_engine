from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ashare_decision_engine.config import (
    OPERATION_STAGE_ORDER,
    OperationsConfig,
)
from ashare_decision_engine.orchestration.scheduler import (
    ScheduledStageWindow,
    render_daily_schedule,
    validate_daily_schedule,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
EOD_TRIGGER_DATE = date(2026, 9, 1)


def test_daily_schedule_renders_the_eight_fixed_shanghai_windows() -> None:
    schedule = render_daily_schedule(
        OperationsConfig(),
        eod_trigger_date=EOD_TRIGGER_DATE,
    )

    assert schedule.policy_version == "daily-operations.v1"
    assert schedule.eod_trigger_date == EOD_TRIGGER_DATE
    assert schedule.timezone == "Asia/Shanghai"
    assert tuple(window.stage for window in schedule.windows) == OPERATION_STAGE_ORDER
    assert tuple((window.start_at.isoformat(), window.end_at.isoformat()) for window in schedule.windows) == (
        ("2026-09-01T15:30:00+08:00", "2026-09-01T17:30:00+08:00"),
        ("2026-09-01T18:00:00+08:00", "2026-09-01T20:00:00+08:00"),
        ("2026-09-01T20:00:00+08:00", "2026-09-01T23:00:00+08:00"),
        ("2026-09-01T23:00:00+08:00", "2026-09-02T02:00:00+08:00"),
        ("2026-09-02T06:00:00+08:00", "2026-09-02T08:25:00+08:00"),
        ("2026-09-02T08:30:00+08:00", "2026-09-02T08:40:00+08:00"),
        ("2026-09-02T08:40:00+08:00", "2026-09-02T09:00:00+08:00"),
        ("2026-09-02T15:00:00+08:00", "2026-09-02T15:30:00+08:00"),
    )
    assert tuple(window.stage for window in schedule.windows if window.crosses_midnight) == (
        "train-or-score",
    )
    assert all(getattr(window.start_at.tzinfo, "key", None) == "Asia/Shanghai" for window in schedule.windows)
    assert all(getattr(window.end_at.tzinfo, "key", None) == "Asia/Shanghai" for window in schedule.windows)


def test_daily_schedule_render_is_deterministic_and_frozen() -> None:
    operations = OperationsConfig()

    first = render_daily_schedule(operations, eod_trigger_date=EOD_TRIGGER_DATE)
    second = render_daily_schedule(operations, eod_trigger_date=EOD_TRIGGER_DATE)

    assert first == second
    with pytest.raises(FrozenInstanceError):
        first.timezone = "UTC"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        first.windows[0].start_at = datetime(2026, 9, 1, 16, tzinfo=SHANGHAI)  # type: ignore[misc]

    tampered = operations.model_copy(update={"timezone": "UTC"})
    with pytest.raises(ValueError):
        render_daily_schedule(tampered, eod_trigger_date=EOD_TRIGGER_DATE)


def test_validate_daily_schedule_rejects_a_render_not_matching_config() -> None:
    operations = OperationsConfig()
    schedule = render_daily_schedule(operations, eod_trigger_date=EOD_TRIGGER_DATE)
    publish = schedule.windows[6]
    changed_publish = replace(
        publish,
        start_at=publish.start_at + timedelta(minutes=1),
    )
    changed_windows = (*schedule.windows[:6], changed_publish, *schedule.windows[7:])
    changed = replace(schedule, windows=changed_windows)

    with pytest.raises(ValueError, match="do not match operations config"):
        validate_daily_schedule(changed, operations=operations)

    changed_version = replace(schedule, policy_version="daily-operations.v2")
    with pytest.raises(ValueError, match="policy version"):
        validate_daily_schedule(changed_version, operations=operations)


def test_schedule_contract_rejects_naive_or_foreign_timezone_windows() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ScheduledStageWindow(
            stage="eod-ingest",
            start_at=datetime(2026, 9, 4, 15, 30),
            end_at=datetime(2026, 9, 4, 17, 30),
        )
    with pytest.raises(ValueError, match="Asia/Shanghai"):
        ScheduledStageWindow(
            stage="eod-ingest",
            start_at=datetime(2026, 9, 4, 15, 30, tzinfo=ZoneInfo("UTC")),
            end_at=datetime(2026, 9, 4, 17, 30, tzinfo=ZoneInfo("UTC")),
        )


def test_render_requires_an_explicit_date_and_handles_calendar_rollover() -> None:
    with pytest.raises(TypeError, match="date, not a datetime"):
        render_daily_schedule(
            OperationsConfig(),
            eod_trigger_date=datetime(2026, 9, 1, tzinfo=SHANGHAI),  # type: ignore[arg-type]
        )

    year_end = render_daily_schedule(
        OperationsConfig(),
        eod_trigger_date=date(2026, 12, 31),
    )
    assert year_end.windows[3].end_at == datetime(2027, 1, 1, 2, tzinfo=SHANGHAI)
    assert year_end.windows[-1].end_at == datetime(2027, 1, 1, 15, 30, tzinfo=SHANGHAI)

    with pytest.raises(ValueError, match="too late"):
        render_daily_schedule(OperationsConfig(), eod_trigger_date=date.max)


def test_renderer_does_not_guess_weekends_or_trading_sessions() -> None:
    friday_trigger = render_daily_schedule(
        OperationsConfig(),
        eod_trigger_date=date(2026, 9, 4),
    )

    assert friday_trigger.windows[4].start_at == datetime(
        2026,
        9,
        5,
        6,
        tzinfo=SHANGHAI,
    )
    assert not hasattr(friday_trigger, "decision_date")


def test_scheduler_module_only_renders_and_validates_static_state() -> None:
    import ashare_decision_engine.orchestration.scheduler as scheduler

    public_names = {name for name in dir(scheduler) if not name.startswith("_")}

    assert scheduler.__all__ == [
        "DailySchedule",
        "ScheduledStageWindow",
        "render_daily_schedule",
        "validate_daily_schedule",
    ]
    assert "install" not in public_names
    assert "subprocess" not in public_names
    assert "render_daily_schedule" in public_names
    assert "validate_daily_schedule" in public_names
