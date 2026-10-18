"""Canonical, point-in-time-safe trading-calendar records and reconciliation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)
from ashare_decision_engine.data.security_master import (
    Exchange,
    SecurityMasterRecord,
    listed_universe_at,
)

SHANGHAI_TIMEZONE = "Asia/Shanghai"
_SHANGHAI = ZoneInfo(SHANGHAI_TIMEZONE)


class TradingSessionRecord(BaseModel):
    """One canonical natural-day calendar row for one mainland exchange."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["trading_calendar.v1"] = "trading_calendar.v1"
    exchange: Exchange
    session_date: date
    is_open: StrictBool
    previous_open_session: date | None = None
    next_open_session: date | None = None
    open_time: time | None = None
    close_time: time | None = None
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    special_session_flags: tuple[str, ...] = ()
    rule_version: str = Field(min_length=1)
    pit: PITMetadata

    @field_validator("open_time", "close_time")
    @classmethod
    def require_local_wall_clock(cls, value: time | None) -> time | None:
        """Store session clocks as naive Shanghai wall-clock times."""

        if value is not None and value.tzinfo is not None:
            raise ValueError("session times must be naive local wall-clock times")
        return value

    @field_validator("special_session_flags")
    @classmethod
    def validate_special_session_flags(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(flag.strip() for flag in value)
        if any(not flag for flag in normalized):
            raise ValueError("special_session_flags cannot contain empty values")
        if len(set(normalized)) != len(normalized):
            raise ValueError("special_session_flags must be unique")
        return tuple(sorted(normalized))

    @model_validator(mode="after")
    def validate_session_shape(self) -> TradingSessionRecord:
        if self.is_open:
            if self.open_time is None or self.close_time is None:
                raise ValueError("open sessions require both open_time and close_time")
            if self.close_time <= self.open_time:
                raise ValueError("close_time must be later than open_time")
        elif self.open_time is not None or self.close_time is not None:
            raise ValueError("closed sessions must not define open_time or close_time")

        if (
            self.previous_open_session is not None
            and self.previous_open_session >= self.session_date
        ):
            raise ValueError("previous_open_session must be earlier than session_date")
        if self.next_open_session is not None and self.next_open_session <= self.session_date:
            raise ValueError("next_open_session must be later than session_date")
        return self


class CalendarDifference(BaseModel):
    """One primary/fallback disagreement retained for operator review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    exchange: Exchange
    session_date: date
    primary_is_open: bool
    fallback_is_open: bool


class CalendarReconciliationResult(BaseModel):
    """Immutable reconciled calendar plus all comparison evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    records: tuple[TradingSessionRecord, ...]
    differences: tuple[CalendarDifference, ...]
    report: QualityReport


def derive_open_session_links(
    records: Sequence[TradingSessionRecord],
) -> tuple[TradingSessionRecord, ...]:
    """Deterministically rederive prior/next open dates within each exchange slice."""

    sorted_records = sorted(records, key=_sort_key)
    duplicate_keys = _duplicate_keys(sorted_records)
    if duplicate_keys:
        formatted = ", ".join(
            f"{exchange.value}/{day.isoformat()}" for exchange, day in duplicate_keys
        )
        raise ValueError(f"duplicate trading-calendar primary key(s): {formatted}")

    links: dict[tuple[Exchange, date], tuple[date | None, date | None]] = {}
    by_exchange = _group_by_exchange(sorted_records)
    for exchange_records in by_exchange.values():
        previous: date | None = None
        previous_links: dict[date, date | None] = {}
        for record in exchange_records:
            previous_links[record.session_date] = previous
            if record.is_open:
                previous = record.session_date

        following: date | None = None
        next_links: dict[date, date | None] = {}
        for record in reversed(exchange_records):
            next_links[record.session_date] = following
            if record.is_open:
                following = record.session_date

        for record in exchange_records:
            links[(record.exchange, record.session_date)] = (
                previous_links[record.session_date],
                next_links[record.session_date],
            )

    return tuple(
        record.model_copy(
            update={
                "previous_open_session": links[(record.exchange, record.session_date)][0],
                "next_open_session": links[(record.exchange, record.session_date)][1],
            }
        )
        for record in sorted_records
    )


def validate_calendar_coverage(
    records: Sequence[TradingSessionRecord],
    *,
    start_date: date,
    end_date: date,
    exchanges: Iterable[Exchange],
) -> QualityReport:
    """Validate keys, complete natural-day coverage, PIT, and derived links."""

    if start_date > end_date:
        raise ValueError("start_date cannot be later than end_date")
    requested_exchanges = _normalize_exchanges(exchanges)
    requested_set = set(requested_exchanges)
    scoped_records = tuple(
        record
        for record in records
        if record.exchange in requested_set and start_date <= record.session_date <= end_date
    )
    issues: list[QualityIssue] = []

    counts = Counter((record.exchange, record.session_date) for record in scoped_records)
    for exchange, session_date in sorted(counts, key=_calendar_key):
        if counts[(exchange, session_date)] > 1:
            issues.append(
                _issue(
                    code="calendar.duplicate_primary_key",
                    message=(f"Expected one row but found {counts[(exchange, session_date)]} rows"),
                    exchange=exchange,
                    session_date=session_date,
                )
            )

    records_by_key: dict[tuple[Exchange, date], TradingSessionRecord] = {}
    for record in sorted(records, key=_sort_key):
        if record.exchange in requested_set:
            records_by_key.setdefault((record.exchange, record.session_date), record)

    for exchange in requested_exchanges:
        for session_date in _date_range(start_date, end_date):
            if (exchange, session_date) not in records_by_key:
                issues.append(
                    _issue(
                        code="calendar.missing_natural_day",
                        message="No calendar row exists for this natural day",
                        exchange=exchange,
                        session_date=session_date,
                    )
                )

    for record in scoped_records:
        if record.pit.available_at is None:
            issues.append(
                _issue(
                    code="calendar.missing_available_at",
                    message="Calendar row has no point-in-time availability timestamp",
                    exchange=record.exchange,
                    session_date=record.session_date,
                )
            )

    unique_records = tuple(records_by_key.values())
    expected_links = {
        (record.exchange, record.session_date): (
            record.previous_open_session,
            record.next_open_session,
        )
        for record in derive_open_session_links(unique_records)
    }
    for record in scoped_records:
        expected_previous, expected_next = expected_links[(record.exchange, record.session_date)]
        if (
            record.previous_open_session != expected_previous
            or record.next_open_session != expected_next
        ):
            issues.append(
                _issue(
                    code="calendar.open_session_link_mismatch",
                    message=(
                        "Stored previous/next open-session links do not match the "
                        "coordinated open/closed sequence"
                    ),
                    exchange=record.exchange,
                    session_date=record.session_date,
                )
            )

    return QualityReport(
        dataset=DatasetName.TRADING_CALENDAR,
        row_count=len(scoped_records),
        issues=tuple(issues),
    )


def reconcile_trading_calendars(
    primary: Sequence[TradingSessionRecord],
    fallback: Sequence[TradingSessionRecord] | None,
    *,
    start_date: date,
    end_date: date,
    exchanges: Iterable[Exchange],
) -> CalendarReconciliationResult:
    """Reconcile complete primary rows against an optional secondary source.

    Primary incompleteness is an immediate hard gate. A complete fallback is
    comparison evidence only: the accepted open/closed state remains primary,
    while disagreements are explicit RED issues that block downstream promotion.
    """

    requested_exchanges = _normalize_exchanges(exchanges)
    primary_report = validate_calendar_coverage(
        primary,
        start_date=start_date,
        end_date=end_date,
        exchanges=requested_exchanges,
    )
    primary_report.raise_for_errors()

    requested_set = set(requested_exchanges)
    accepted = tuple(
        record
        for record in primary
        if record.exchange in requested_set and start_date <= record.session_date <= end_date
    )
    reconciled = derive_open_session_links(accepted)
    issues = list(primary_report.issues)
    differences: list[CalendarDifference] = []

    if not fallback:
        issues.append(
            QualityIssue(
                code="calendar.fallback_unavailable",
                severity=QualitySeverity.WARNING,
                message="Fallback calendar was unavailable; no two-source comparison was possible",
            )
        )
    else:
        fallback_report = validate_calendar_coverage(
            fallback,
            start_date=start_date,
            end_date=end_date,
            exchanges=requested_exchanges,
        )
        issues.extend(fallback_report.issues)
        fallback_by_key = {
            (record.exchange, record.session_date): record
            for record in fallback
            if record.exchange in requested_set and start_date <= record.session_date <= end_date
        }
        for primary_record in reconciled:
            fallback_record = fallback_by_key.get(
                (primary_record.exchange, primary_record.session_date)
            )
            if fallback_record is None or primary_record.is_open == fallback_record.is_open:
                continue
            difference = CalendarDifference(
                exchange=primary_record.exchange,
                session_date=primary_record.session_date,
                primary_is_open=primary_record.is_open,
                fallback_is_open=fallback_record.is_open,
            )
            differences.append(difference)
            issues.append(
                _issue(
                    code="calendar.is_open_conflict",
                    message=(
                        "Primary and fallback providers disagree on whether the exchange is open"
                    ),
                    exchange=primary_record.exchange,
                    session_date=primary_record.session_date,
                )
            )

    report = QualityReport(
        dataset=DatasetName.TRADING_CALENDAR,
        row_count=len(reconciled),
        issues=tuple(issues),
    )
    return CalendarReconciliationResult(
        records=reconciled,
        differences=tuple(sorted(differences, key=_difference_sort_key)),
        report=report,
    )


def open_exchanges_at(
    records: Sequence[TradingSessionRecord],
    decision_time: datetime,
    *,
    exchanges: Iterable[Exchange] | None = None,
) -> tuple[Exchange, ...]:
    """Return exchanges open on the Shanghai natural date at a legal as-of time.

    No rolling occurs: a closed Saturday remains closed. Missing, duplicate, or
    not-yet-available target rows fail closed instead of looking at another day.
    """

    session_date = _decision_date(decision_time)
    requested_exchanges = (
        _normalize_exchanges(exchanges)
        if exchanges is not None
        else tuple(sorted({record.exchange for record in records}, key=lambda item: item.value))
    )
    requested_set = set(requested_exchanges)
    matches = tuple(
        record
        for record in records
        if record.exchange in requested_set and record.session_date == session_date
    )
    issues: list[QualityIssue] = []
    by_exchange: dict[Exchange, list[TradingSessionRecord]] = {
        exchange: [] for exchange in requested_exchanges
    }
    for record in matches:
        by_exchange[record.exchange].append(record)

    for exchange, exchange_records in by_exchange.items():
        if len(exchange_records) != 1:
            issues.append(
                _issue(
                    code=(
                        "calendar.missing_decision_date"
                        if not exchange_records
                        else "calendar.duplicate_primary_key"
                    ),
                    message=(
                        "No calendar row is available for the decision date"
                        if not exchange_records
                        else f"Expected one row but found {len(exchange_records)} rows"
                    ),
                    exchange=exchange,
                    session_date=session_date,
                )
            )
            continue
        record = exchange_records[0]
        if not record.pit.is_available_by(decision_time):
            issues.append(
                _issue(
                    code="calendar.not_available_at_decision_time",
                    message="Calendar row was not legally available at the decision time",
                    exchange=exchange,
                    session_date=session_date,
                )
            )

    report = QualityReport(
        dataset=DatasetName.TRADING_CALENDAR,
        row_count=len(matches),
        issues=tuple(issues),
    )
    report.raise_for_errors()
    return tuple(exchange for exchange in requested_exchanges if by_exchange[exchange][0].is_open)


def expected_market_universe(
    security_records: Iterable[SecurityMasterRecord],
    calendar_records: Sequence[TradingSessionRecord],
    decision_time: datetime,
    *,
    exchanges: Iterable[Exchange] | None = None,
) -> tuple[SecurityMasterRecord, ...]:
    """Return the PIT-safe legal universe only for exchanges open that day.

    The calendar is checked before the security query. Therefore a missing or
    not-yet-available target calendar row is a hard failure, while an explicit
    closed day returns no securities for that exchange without date rolling.
    """

    materialized_securities = tuple(security_records)
    requested_exchanges = (
        _normalize_exchanges(exchanges)
        if exchanges is not None
        else tuple(
            sorted(
                {record.exchange for record in materialized_securities},
                key=lambda exchange: exchange.value,
            )
        )
    )
    if not requested_exchanges:
        return ()
    open_exchanges = open_exchanges_at(
        calendar_records,
        decision_time,
        exchanges=requested_exchanges,
    )
    return listed_universe_at(
        materialized_securities,
        decision_time,
        exchanges=open_exchanges,
    )


def _decision_date(decision_time: datetime) -> date:
    if decision_time.tzinfo is None or decision_time.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    return decision_time.astimezone(_SHANGHAI).date()


def _normalize_exchanges(exchanges: Iterable[Exchange]) -> tuple[Exchange, ...]:
    normalized = tuple(sorted(set(exchanges), key=lambda exchange: exchange.value))
    if not normalized:
        raise ValueError("exchanges must contain at least one exchange")
    return normalized


def _group_by_exchange(
    records: Sequence[TradingSessionRecord],
) -> dict[Exchange, list[TradingSessionRecord]]:
    grouped: dict[Exchange, list[TradingSessionRecord]] = {}
    for record in records:
        grouped.setdefault(record.exchange, []).append(record)
    return grouped


def _duplicate_keys(
    records: Sequence[TradingSessionRecord],
) -> tuple[tuple[Exchange, date], ...]:
    counts = Counter((record.exchange, record.session_date) for record in records)
    return tuple(sorted((key for key, count in counts.items() if count > 1), key=_calendar_key))


def _date_range(start_date: date, end_date: date) -> Iterable[date]:
    current = start_date
    while current <= end_date:
        yield current
        current += timedelta(days=1)


def _issue(
    *,
    code: str,
    message: str,
    exchange: Exchange,
    session_date: date,
) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.ERROR,
        message=message,
        record_key=(exchange.value, session_date.isoformat()),
    )


def _sort_key(record: TradingSessionRecord) -> tuple[str, date]:
    return record.exchange.value, record.session_date


def _calendar_key(value: tuple[Exchange, date]) -> tuple[str, date]:
    return value[0].value, value[1]


def _difference_sort_key(difference: CalendarDifference) -> tuple[str, date]:
    return difference.exchange.value, difference.session_date


__all__ = [
    "CalendarDifference",
    "CalendarReconciliationResult",
    "TradingSessionRecord",
    "derive_open_session_links",
    "expected_market_universe",
    "open_exchanges_at",
    "reconcile_trading_calendars",
    "validate_calendar_coverage",
]
