from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any

import pydantic
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
    expected_market_universe,
    open_exchanges_at,
    reconcile_trading_calendars,
    validate_calendar_coverage,
)

SHANGHAI = timezone(timedelta(hours=8))


def pit_for(
    session_date: date,
    *,
    provider: str = "primary",
    available_at: datetime | object | None = ...,  # sentinel permits explicit None
) -> PITMetadata:
    event_time = datetime.combine(session_date, time(), tzinfo=SHANGHAI).astimezone(UTC)
    actual_available_at = event_time - timedelta(days=7) if available_at is ... else available_at
    assert actual_available_at is None or isinstance(actual_available_at, datetime)
    observed_at = actual_available_at or event_time - timedelta(days=6)
    return PITMetadata(
        event_time=event_time,
        available_at=actual_available_at,
        observed_at=observed_at,
        ingested_at=observed_at + timedelta(minutes=1),
        provider=provider,
        ingestion_run_id=f"{provider}-{session_date.isoformat()}",
    )


def session(
    session_date: date,
    *,
    is_open: bool,
    exchange: Exchange = Exchange.SSE,
    provider: str = "primary",
    available_at: datetime | object | None = ...,
    previous: date | None = None,
    following: date | None = None,
    flags: tuple[str, ...] = (),
) -> TradingSessionRecord:
    return TradingSessionRecord(
        exchange=exchange,
        session_date=session_date,
        is_open=is_open,
        previous_open_session=previous,
        next_open_session=following,
        open_time=time(9, 30) if is_open else None,
        close_time=time(15) if is_open else None,
        special_session_flags=flags,
        rule_version="cn-cash-v1",
        pit=pit_for(
            session_date,
            provider=provider,
            available_at=available_at,
        ),
    )


def calendar_slice(
    *,
    exchange: Exchange = Exchange.SSE,
    provider: str = "primary",
) -> tuple[TradingSessionRecord, ...]:
    rows = (
        session(date(2026, 10, 2), is_open=True, exchange=exchange, provider=provider),
        session(date(2026, 10, 3), is_open=False, exchange=exchange, provider=provider),
        session(date(2026, 10, 4), is_open=False, exchange=exchange, provider=provider),
        session(
            date(2026, 10, 5),
            is_open=False,
            exchange=exchange,
            provider=provider,
            flags=("national_day_holiday",),
        ),
        session(date(2026, 10, 6), is_open=True, exchange=exchange, provider=provider),
        session(date(2026, 10, 7), is_open=True, exchange=exchange, provider=provider),
    )
    return derive_open_session_links(rows)


def test_trading_session_record_is_strict_frozen_and_extra_forbid() -> None:
    record = session(date(2026, 10, 6), is_open=True)

    with pytest.raises(pydantic.ValidationError, match="Extra inputs are not permitted"):
        TradingSessionRecord(**record.model_dump(), unexpected=True)  # type: ignore[call-arg]
    with pytest.raises(pydantic.ValidationError, match="frozen"):
        record.is_open = False


@pytest.mark.parametrize(
    "values",
    [
        {"is_open": True, "open_time": None, "close_time": time(15)},
        {"is_open": True, "open_time": time(15), "close_time": time(9, 30)},
        {"is_open": False, "open_time": time(9, 30), "close_time": time(15)},
        {
            "is_open": True,
            "open_time": time(9, 30, tzinfo=UTC),
            "close_time": time(15),
        },
    ],
)
def test_trading_session_record_rejects_invalid_session_times(
    values: dict[str, Any],
) -> None:
    base = session(date(2026, 10, 6), is_open=True).model_dump()
    base.update(values)

    with pytest.raises(pydantic.ValidationError):
        TradingSessionRecord(**base)


def test_trading_session_record_rejects_bad_links_and_duplicate_flags() -> None:
    day = date(2026, 10, 6)

    with pytest.raises(pydantic.ValidationError, match="previous_open_session"):
        session(day, is_open=True, previous=day)
    with pytest.raises(pydantic.ValidationError, match="next_open_session"):
        session(day, is_open=True, following=day)
    with pytest.raises(pydantic.ValidationError, match="must be unique"):
        session(day, is_open=True, flags=("half_day", "half_day"))

    normalized = session(day, is_open=True, flags=("late_close", "early_open"))
    assert normalized.special_session_flags == ("early_open", "late_close")


def test_trading_session_record_rejects_coerced_open_flag() -> None:
    values = session(date(2026, 10, 6), is_open=True).model_dump()
    values["is_open"] = "1"

    with pytest.raises(pydantic.ValidationError):
        TradingSessionRecord(**values)


def test_derive_open_session_links_spans_weekend_and_holiday_per_exchange() -> None:
    sse = calendar_slice()
    szse = calendar_slice(exchange=Exchange.SZSE)

    derived = derive_open_session_links(tuple(reversed(sse + szse)))
    keyed = {(row.exchange, row.session_date): row for row in derived}

    assert keyed[(Exchange.SSE, date(2026, 10, 2))].previous_open_session is None
    assert keyed[(Exchange.SSE, date(2026, 10, 2))].next_open_session == date(2026, 10, 6)
    assert keyed[(Exchange.SSE, date(2026, 10, 5))].previous_open_session == date(2026, 10, 2)
    assert keyed[(Exchange.SSE, date(2026, 10, 5))].next_open_session == date(2026, 10, 6)
    assert keyed[(Exchange.SSE, date(2026, 10, 6))].previous_open_session == date(2026, 10, 2)
    assert keyed[(Exchange.SSE, date(2026, 10, 6))].next_open_session == date(2026, 10, 7)
    assert keyed[(Exchange.SSE, date(2026, 10, 7))].next_open_session is None
    assert keyed[(Exchange.SZSE, date(2026, 10, 5))].next_open_session == date(2026, 10, 6)


def test_derive_open_session_links_rejects_duplicate_primary_key() -> None:
    row = session(date(2026, 10, 6), is_open=True)

    with pytest.raises(ValueError, match="duplicate trading-calendar primary key"):
        derive_open_session_links((row, row))


def test_validate_calendar_coverage_accepts_complete_derived_natural_days() -> None:
    records = calendar_slice()

    report = validate_calendar_coverage(
        records,
        start_date=date(2026, 10, 2),
        end_date=date(2026, 10, 7),
        exchanges=(Exchange.SSE,),
    )

    assert report.status is QualityStatus.GREEN
    assert report.row_count == 6


def test_validate_calendar_coverage_reports_all_hard_failures() -> None:
    records = list(calendar_slice())
    missing_availability = session(
        date(2026, 10, 4),
        is_open=False,
        available_at=None,
    )
    records[2] = missing_availability.model_copy(
        update={
            "previous_open_session": date(2026, 10, 2),
            "next_open_session": date(2026, 10, 6),
        }
    )
    records.pop(3)
    records.append(records[0])
    records[0] = records[0].model_copy(update={"next_open_session": date(2026, 10, 7)})

    report = validate_calendar_coverage(
        records,
        start_date=date(2026, 10, 2),
        end_date=date(2026, 10, 7),
        exchanges=(Exchange.SSE,),
    )

    assert report.status is QualityStatus.RED
    codes = {issue.code for issue in report.issues}
    assert codes == {
        "calendar.duplicate_primary_key",
        "calendar.missing_natural_day",
        "calendar.missing_available_at",
        "calendar.open_session_link_mismatch",
    }


def test_reconciliation_hard_gates_incomplete_primary() -> None:
    incomplete = calendar_slice()[:-1]

    with pytest.raises(DataQualityError) as error:
        reconcile_trading_calendars(
            incomplete,
            None,
            start_date=date(2026, 10, 2),
            end_date=date(2026, 10, 7),
            exchanges=(Exchange.SSE,),
        )

    assert "calendar.missing_natural_day" in str(error.value)


def test_reconciliation_warns_when_fallback_is_entirely_unavailable() -> None:
    primary = calendar_slice()

    result = reconcile_trading_calendars(
        primary,
        None,
        start_date=date(2026, 10, 2),
        end_date=date(2026, 10, 7),
        exchanges=(Exchange.SSE,),
    )

    assert result.report.status is QualityStatus.AMBER
    assert [issue.code for issue in result.report.issues] == ["calendar.fallback_unavailable"]
    assert result.differences == ()
    assert result.records == primary


def test_reconciliation_retains_primary_and_marks_is_open_conflict_red() -> None:
    primary = calendar_slice()
    fallback_rows = [
        row.model_copy(update={"pit": pit_for(row.session_date, provider="fallback")})
        for row in primary
    ]
    conflict_index = 3
    conflict = fallback_rows[conflict_index]
    fallback_rows[conflict_index] = conflict.model_copy(
        update={
            "is_open": True,
            "open_time": time(9, 30),
            "close_time": time(15),
        }
    )
    fallback = derive_open_session_links(fallback_rows)

    result = reconcile_trading_calendars(
        primary,
        fallback,
        start_date=date(2026, 10, 2),
        end_date=date(2026, 10, 7),
        exchanges=(Exchange.SSE,),
    )

    assert result.report.status is QualityStatus.RED
    assert len(result.differences) == 1
    assert result.differences[0].session_date == date(2026, 10, 5)
    assert result.records[3].is_open is False
    assert result.records[3].next_open_session == date(2026, 10, 6)


def test_open_exchanges_uses_shanghai_date_across_utc_boundary() -> None:
    row = session(
        date(2026, 9, 2),
        is_open=True,
        available_at=datetime(2026, 9, 1, 15, 0, tzinfo=UTC),
    )
    decision_time = datetime(2026, 9, 1, 16, 30, tzinfo=UTC)

    assert open_exchanges_at(
        (row,),
        decision_time,
        exchanges=(Exchange.SSE,),
    ) == (Exchange.SSE,)


def test_open_exchanges_does_not_roll_closed_weekend() -> None:
    friday = session(date(2026, 9, 4), is_open=True)
    saturday = session(date(2026, 9, 5), is_open=False)
    decision_time = datetime(2026, 9, 5, 10, 0, tzinfo=SHANGHAI)

    assert (
        open_exchanges_at(
            (friday, saturday),
            decision_time,
            exchanges=(Exchange.SSE,),
        )
        == ()
    )


def test_open_exchanges_fails_closed_for_missing_or_unavailable_row() -> None:
    day = date(2026, 9, 2)
    decision_time = datetime(2026, 9, 2, 8, 30, tzinfo=SHANGHAI)
    unavailable = session(
        day,
        is_open=True,
        available_at=decision_time + timedelta(minutes=1),
    )

    with pytest.raises(DataQualityError, match="not_available_at_decision_time"):
        open_exchanges_at((unavailable,), decision_time, exchanges=(Exchange.SSE,))
    with pytest.raises(DataQualityError, match="missing_decision_date"):
        open_exchanges_at((), decision_time, exchanges=(Exchange.SSE,))


def test_open_exchanges_rejects_naive_decision_time() -> None:
    with pytest.raises(ValueError, match="decision_time must be timezone-aware"):
        open_exchanges_at((), datetime(2026, 9, 2, 8, 30), exchanges=(Exchange.SSE,))


def test_expected_market_universe_excludes_closed_exchange_and_fails_on_missing_calendar() -> None:
    security = SecurityMasterRecord(
        symbol="600000.SH",
        provider_symbols=(ProviderSymbol(provider="tushare", symbol="600000.SH"),),
        exchange=Exchange.SSE,
        board=Board.MAIN,
        list_date=date(1999, 11, 10),
        effective_name="浦发银行",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=RiskWarningStatus.NORMAL,
        lot_size=100,
        effective_from=date(1999, 11, 10),
        pit=pit_for(date(1999, 11, 10), provider="tushare"),
    )
    saturday = session(date(2026, 9, 5), is_open=False)
    decision_time = datetime(2026, 9, 5, 10, 0, tzinfo=SHANGHAI)

    assert expected_market_universe((security,), (saturday,), decision_time) == ()
    with pytest.raises(DataQualityError, match="missing_decision_date"):
        expected_market_universe((security,), (), decision_time)
