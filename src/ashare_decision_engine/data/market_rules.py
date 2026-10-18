"""Effective-dated, point-in-time-safe daily price-limit resolution.

This module deliberately contains no exchange rule values or effective dates.
Those are reference data and must arrive as source-backed history records.  A
security name is never inspected to infer risk-warning status; the resolver
uses only the explicit effective ``SecurityMasterRecord`` classification.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    ROUND_UP,
    Decimal,
    DecimalException,
)
from enum import StrEnum
from itertools import pairwise
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationInfo,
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
    Board,
    Exchange,
    ListingStatus,
    RiskWarningStatus,
    SecurityMasterRecord,
)

_ZERO = Decimal("0")
_ONE = Decimal("1")


class PriceTickRoundingMode(StrEnum):
    """Explicit Decimal rounding policies for converting a band to a tick."""

    HALF_UP = "HALF_UP"
    HALF_EVEN = "HALF_EVEN"
    DOWN = "DOWN"
    UP = "UP"
    FLOOR = "FLOOR"
    CEILING = "CEILING"


_DECIMAL_ROUNDING = {
    PriceTickRoundingMode.HALF_UP: ROUND_HALF_UP,
    PriceTickRoundingMode.HALF_EVEN: ROUND_HALF_EVEN,
    PriceTickRoundingMode.DOWN: ROUND_DOWN,
    PriceTickRoundingMode.UP: ROUND_UP,
    PriceTickRoundingMode.FLOOR: ROUND_FLOOR,
    PriceTickRoundingMode.CEILING: ROUND_CEILING,
}


class SecurityTradingEventType(StrEnum):
    """Provider-independent reasons for a security-specific rule event."""

    INITIAL_LISTING = "INITIAL_LISTING"
    RELISTING = "RELISTING"
    RESUMPTION = "RESUMPTION"
    EXCHANGE_DESIGNATED = "EXCHANGE_DESIGNATED"


class PriceLimitEventEffect(StrEnum):
    """The explicit effect an accepted security event has on price limits."""

    NO_PRICE_LIMIT = "NO_PRICE_LIMIT"


class MarketRuleHistoryRecord(BaseModel):
    """One source-backed rule for an exact market classification.

    Effective intervals are half-open: ``[effective_from, effective_to)``.
    Ratios are decimal fractions rather than percentage points.  For example,
    a value of ``Decimal("0.1")`` means ten percent; this is an illustration of
    units only, not an embedded exchange rule.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    schema_version: Literal["market_rule_history.v1"] = "market_rule_history.v1"
    exchange: Exchange
    board: Board
    risk_warning_status: RiskWarningStatus
    upper_limit_ratio: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
    lower_limit_ratio: Annotated[
        Decimal,
        Field(gt=_ZERO, lt=_ONE, allow_inf_nan=False),
    ]
    tick_size: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
    minimum_limit_ticks: Annotated[StrictInt, Field(gt=0)]
    minimum_price: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
    rounding_mode: PriceTickRoundingMode
    effective_from: date
    effective_to: date | None = None
    source_document_reference: Annotated[str, Field(min_length=1)]
    pit: PITMetadata

    @field_validator(
        "upper_limit_ratio",
        "lower_limit_ratio",
        "tick_size",
        "minimum_price",
        mode="before",
    )
    @classmethod
    def require_explicit_decimals(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> Decimal:
        return _require_finite_decimal(value, field_name=info.field_name or "decimal field")

    @field_validator("source_document_reference")
    @classmethod
    def normalize_source_reference(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("source_document_reference must not be blank")
        return stripped

    @model_validator(mode="after")
    def validate_rule_shape(self) -> Self:
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be later than effective_from")
        allowed_boards = {
            Exchange.SSE: {Board.MAIN, Board.STAR},
            Exchange.SZSE: {Board.MAIN, Board.SME, Board.CHINEXT},
            Exchange.BSE: {Board.BSE},
        }[self.exchange]
        if self.board not in allowed_boards:
            raise ValueError("board is not valid for exchange")
        if not _is_tick_aligned(self.minimum_price, tick_size=self.tick_size):
            raise ValueError("minimum_price must be aligned to tick_size")
        return self

    @property
    def primary_key(self) -> tuple[Exchange, Board, RiskWarningStatus, date]:
        return (
            self.exchange,
            self.board,
            self.risk_warning_status,
            self.effective_from,
        )

    @property
    def applicability_key(self) -> tuple[Exchange, Board, RiskWarningStatus]:
        return (self.exchange, self.board, self.risk_warning_status)

    def is_effective_on(self, session_date: date) -> bool:
        return self.effective_from <= session_date and (
            self.effective_to is None or session_date < self.effective_to
        )


class SecurityTradingEventRecord(BaseModel):
    """One explicit security event that changes daily price-limit treatment.

    ``event_date`` identifies the underlying event.  The separate half-open
    effective interval states exactly which sessions receive the declared
    ``price_limit_effect``; no behavior is inferred from the event type.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    schema_version: Literal["security_trading_event.v1"] = "security_trading_event.v1"
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    event_type: SecurityTradingEventType
    event_date: date
    effective_from: date
    effective_to: date | None = None
    price_limit_effect: PriceLimitEventEffect
    source_document_reference: Annotated[str, Field(min_length=1)]
    pit: PITMetadata

    @field_validator("source_document_reference")
    @classmethod
    def normalize_source_reference(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("source_document_reference must not be blank")
        return stripped

    @model_validator(mode="after")
    def validate_event_interval(self) -> Self:
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be later than effective_from")
        if self.event_date > self.effective_from:
            raise ValueError("event_date cannot be later than effective_from")
        return self

    @property
    def primary_key(self) -> tuple[str, SecurityTradingEventType, date, date]:
        return (self.symbol, self.event_type, self.event_date, self.effective_from)

    def is_effective_on(self, session_date: date) -> bool:
        return self.effective_from <= session_date and (
            self.effective_to is None or session_date < self.effective_to
        )


class ResolvedDailyPriceLimit(BaseModel):
    """Immutable outcome with the exact rule and optional exemption evidence."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    schema_version: Literal["resolved_daily_price_limit.v1"] = "resolved_daily_price_limit.v1"
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    session_date: date
    reference_price: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
    is_price_limited: StrictBool
    lower_limit_price: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)] | None
    upper_limit_price: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)] | None
    tick_size: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)] | None
    minimum_limit_ticks: Annotated[StrictInt, Field(gt=0)] | None
    minimum_price: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)] | None
    rounding_mode: PriceTickRoundingMode | None
    matched_rule: MarketRuleHistoryRecord
    matched_event: SecurityTradingEventRecord | None = None

    @field_validator(
        "reference_price",
        "lower_limit_price",
        "upper_limit_price",
        "tick_size",
        "minimum_price",
        mode="before",
    )
    @classmethod
    def require_explicit_optional_decimals(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> Decimal | None:
        if value is None:
            return None
        return _require_finite_decimal(value, field_name=info.field_name or "decimal field")

    @model_validator(mode="after")
    def validate_result_consistency(self) -> Self:
        if self.matched_rule.is_effective_on(self.session_date) is False:
            raise ValueError("matched_rule must be effective on session_date")
        if self.is_price_limited:
            if self.matched_event is not None:
                raise ValueError("a price-limited result cannot contain an exempting event")
            if (
                self.lower_limit_price is None
                or self.upper_limit_price is None
                or self.tick_size is None
                or self.minimum_limit_ticks is None
                or self.minimum_price is None
                or self.rounding_mode is None
            ):
                raise ValueError("a price-limited result requires prices and tick policy")
            if self.lower_limit_price > self.upper_limit_price:
                raise ValueError("lower_limit_price cannot exceed upper_limit_price")
            if not self.lower_limit_price <= self.reference_price <= self.upper_limit_price:
                raise ValueError(
                    "a price-limited result must contain its reference_price within the band"
                )
        else:
            if self.matched_event is None:
                raise ValueError("a no-limit result requires explicit event evidence")
            if any(
                value is not None
                for value in (
                    self.lower_limit_price,
                    self.upper_limit_price,
                    self.tick_size,
                    self.minimum_limit_ticks,
                    self.minimum_price,
                    self.rounding_mode,
                )
            ):
                raise ValueError("a no-limit result must not contain limit prices or tick policy")
            if self.matched_event.symbol != self.symbol:
                raise ValueError("matched_event symbol must match result symbol")
            if self.matched_event.is_effective_on(self.session_date) is False:
                raise ValueError("matched_event must be effective on session_date")
        return self


def validate_market_rule_history(
    records: Iterable[MarketRuleHistoryRecord],
) -> QualityReport:
    """Validate keys, PIT evidence, intervals, and applicability uniqueness."""

    materialized = tuple(records)
    issues: list[QualityIssue] = []
    if not materialized:
        issues.append(
            _issue(
                "market_rule.empty_dataset",
                "market rule history must contain at least one source-backed rule",
            )
        )

    seen: set[tuple[Exchange, Board, RiskWarningStatus, date]] = set()
    histories: dict[
        tuple[Exchange, Board, RiskWarningStatus],
        list[MarketRuleHistoryRecord],
    ] = defaultdict(list)
    for record in materialized:
        key = record.primary_key
        if key in seen:
            issues.append(
                _issue(
                    "market_rule.duplicate_primary_key",
                    "duplicate market-rule history key",
                    *_rule_key(record),
                )
            )
        seen.add(key)
        histories[record.applicability_key].append(record)
        if record.pit.available_at is None:
            issues.append(
                _issue(
                    "market_rule.missing_available_at",
                    "market rule has no conservative availability timestamp",
                    *_rule_key(record),
                )
            )
        if not _valid_rule_values(record):
            issues.append(
                _issue(
                    "market_rule.invalid_values_or_interval",
                    "market rule has an invalid ratio, tick size, or effective interval",
                    *_rule_key(record),
                )
            )

    for applicability, history in histories.items():
        ordered = sorted(history, key=lambda item: item.effective_from)
        for current, following in pairwise(ordered):
            if current.effective_to is None or following.effective_from < current.effective_to:
                issues.append(
                    _issue(
                        "market_rule.overlapping_effective_interval",
                        "market-rule applicability has overlapping effective intervals",
                        applicability[0].value,
                        applicability[1].value,
                        applicability[2].value,
                        following.effective_from.isoformat(),
                    )
                )

    return QualityReport(
        dataset=DatasetName.MARKET_RULE,
        row_count=len(materialized),
        issues=tuple(issues),
    )


def validate_security_trading_event_history(
    records: Iterable[SecurityTradingEventRecord],
) -> QualityReport:
    """Validate event keys, PIT evidence, intervals, and per-symbol uniqueness."""

    materialized = tuple(records)
    issues: list[QualityIssue] = []
    seen: set[tuple[str, SecurityTradingEventType, date, date]] = set()
    histories: dict[str, list[SecurityTradingEventRecord]] = defaultdict(list)
    for record in materialized:
        if record.primary_key in seen:
            issues.append(
                _issue(
                    "security_trading_event.duplicate_primary_key",
                    "duplicate security-trading-event history key",
                    *_event_key(record),
                )
            )
        seen.add(record.primary_key)
        histories[record.symbol].append(record)
        if record.pit.available_at is None:
            issues.append(
                _issue(
                    "security_trading_event.missing_available_at",
                    "security trading event has no conservative availability timestamp",
                    *_event_key(record),
                )
            )
        if record.effective_to is not None and record.effective_to <= record.effective_from:
            issues.append(
                _issue(
                    "security_trading_event.invalid_effective_interval",
                    "security trading event has an invalid effective interval",
                    *_event_key(record),
                )
            )

    for symbol, history in histories.items():
        ordered = sorted(history, key=lambda item: item.effective_from)
        for current, following in pairwise(ordered):
            if current.effective_to is None or following.effective_from < current.effective_to:
                issues.append(
                    _issue(
                        "security_trading_event.overlapping_effective_interval",
                        "security trading events overlap for one symbol",
                        symbol,
                        following.effective_from.isoformat(),
                    )
                )

    return QualityReport(
        dataset=DatasetName.SECURITY_TRADING_EVENT,
        row_count=len(materialized),
        issues=tuple(issues),
    )


def resolve_daily_price_limit(
    session_date: date,
    security: SecurityMasterRecord,
    rule_history: Iterable[MarketRuleHistoryRecord],
    event_history: Iterable[SecurityTradingEventRecord],
    decision_time: datetime,
    reference_price: Decimal,
) -> ResolvedDailyPriceLimit:
    """Resolve one daily band from explicit PIT-safe classification evidence.

    The function validates but never mutates its inputs.  Exactly one baseline
    rule must apply even when an explicit event removes the price limit; this
    keeps the ordinary rule and its exception together in the audit result.
    """

    normalized_decision_time = _require_aware_utc(decision_time)
    normalized_reference_price = _require_finite_decimal(
        reference_price,
        field_name="reference_price",
    )
    if normalized_reference_price <= _ZERO:
        raise ValueError("reference_price must be positive")

    rules = tuple(rule_history)
    events = tuple(event_history)
    validate_market_rule_history(rules).raise_for_errors()
    validate_security_trading_event_history(events).raise_for_errors()
    _validate_security_for_resolution(
        security,
        session_date=session_date,
        decision_time=normalized_decision_time,
        row_count=len(rules) + len(events),
    )

    matching_rules = tuple(
        rule
        for rule in rules
        if rule.exchange is security.exchange
        and rule.board is security.board
        and rule.risk_warning_status is security.risk_warning_status
        and rule.is_effective_on(session_date)
    )
    if len(matching_rules) != 1:
        _raise_resolution_error(
            "market_rule.applicable_rule_count",
            f"expected exactly one applicable rule but found {len(matching_rules)}",
            len(rules) + len(events),
            security.symbol,
            session_date.isoformat(),
        )
    rule = matching_rules[0]
    if not rule.pit.is_available_by(normalized_decision_time):
        _raise_resolution_error(
            "market_rule.not_available_at_decision_time",
            "applicable market rule was not legally available at decision time",
            len(rules) + len(events),
            security.symbol,
            session_date.isoformat(),
        )

    matching_events = tuple(
        event
        for event in events
        if event.symbol == security.symbol and event.is_effective_on(session_date)
    )
    if len(matching_events) > 1:
        _raise_resolution_error(
            "security_trading_event.applicable_event_count",
            f"expected at most one applicable event but found {len(matching_events)}",
            len(rules) + len(events),
            security.symbol,
            session_date.isoformat(),
        )
    event = matching_events[0] if matching_events else None
    if event is not None and not event.pit.is_available_by(normalized_decision_time):
        _raise_resolution_error(
            "security_trading_event.not_available_at_decision_time",
            "applicable security event was not legally available at decision time",
            len(rules) + len(events),
            security.symbol,
            session_date.isoformat(),
        )

    if not _is_tick_aligned(normalized_reference_price, tick_size=rule.tick_size):
        _raise_resolution_error(
            "market_rule.reference_price_not_tick_aligned",
            "reference_price is not aligned to the applicable rule tick_size",
            len(rules) + len(events),
            security.symbol,
            session_date.isoformat(),
        )
    if normalized_reference_price < rule.minimum_price:
        _raise_resolution_error(
            "market_rule.reference_price_below_minimum",
            "reference_price is below the applicable rule minimum_price",
            len(rules) + len(events),
            security.symbol,
            session_date.isoformat(),
        )

    if event is not None:
        return ResolvedDailyPriceLimit(
            symbol=security.symbol,
            session_date=session_date,
            reference_price=normalized_reference_price,
            is_price_limited=False,
            lower_limit_price=None,
            upper_limit_price=None,
            tick_size=None,
            minimum_limit_ticks=None,
            minimum_price=None,
            rounding_mode=None,
            matched_rule=rule,
            matched_event=event,
        )

    try:
        upper = _round_to_tick(
            normalized_reference_price * (_ONE + rule.upper_limit_ratio),
            tick_size=rule.tick_size,
            rounding_mode=rule.rounding_mode,
        )
        lower = _round_to_tick(
            normalized_reference_price * (_ONE - rule.lower_limit_ratio),
            tick_size=rule.tick_size,
            rounding_mode=rule.rounding_mode,
        )
        minimum_delta = rule.tick_size * rule.minimum_limit_ticks
        upper = max(upper, normalized_reference_price + minimum_delta)
        lower = min(lower, normalized_reference_price - minimum_delta)
        lower = max(lower, rule.minimum_price)
    except DecimalException:
        _raise_resolution_error(
            "market_rule.price_calculation_failed",
            "the applicable rule could not be evaluated with finite Decimal arithmetic",
            len(rules) + len(events),
            security.symbol,
            session_date.isoformat(),
        )
    if lower <= _ZERO or lower > upper:
        _raise_resolution_error(
            "market_rule.invalid_computed_band",
            "the applicable rule produced a non-positive or inverted price band",
            len(rules) + len(events),
            security.symbol,
            session_date.isoformat(),
        )
    return ResolvedDailyPriceLimit(
        symbol=security.symbol,
        session_date=session_date,
        reference_price=normalized_reference_price,
        is_price_limited=True,
        lower_limit_price=lower,
        upper_limit_price=upper,
        tick_size=rule.tick_size,
        minimum_limit_ticks=rule.minimum_limit_ticks,
        minimum_price=rule.minimum_price,
        rounding_mode=rule.rounding_mode,
        matched_rule=rule,
        matched_event=None,
    )


def _round_to_tick(
    value: Decimal,
    *,
    tick_size: Decimal,
    rounding_mode: PriceTickRoundingMode,
) -> Decimal:
    units = (value / tick_size).to_integral_value(rounding=_DECIMAL_ROUNDING[rounding_mode])
    return units * tick_size


def _is_tick_aligned(value: Decimal, *, tick_size: Decimal) -> bool:
    try:
        return value % tick_size == _ZERO
    except DecimalException:
        return False


def _validate_security_for_resolution(
    security: SecurityMasterRecord,
    *,
    session_date: date,
    decision_time: datetime,
    row_count: int,
) -> None:
    if not security.is_effective_on(session_date):
        _raise_resolution_error(
            "market_rule.security_not_effective",
            "security-master record is not effective on session_date",
            row_count,
            security.symbol,
            session_date.isoformat(),
        )
    if security.listing_status is not ListingStatus.LISTED or not security.is_legally_listed_on(
        session_date
    ):
        _raise_resolution_error(
            "market_rule.security_not_listed",
            "security is not legally listed on session_date",
            row_count,
            security.symbol,
            session_date.isoformat(),
        )
    if not security.pit.is_available_by(decision_time):
        _raise_resolution_error(
            "market_rule.security_not_available_at_decision_time",
            "security classification was not legally available at decision time",
            row_count,
            security.symbol,
            session_date.isoformat(),
        )


def _raise_resolution_error(
    code: str,
    message: str,
    row_count: int,
    *record_key: str,
) -> None:
    QualityReport(
        dataset=DatasetName.DAILY_BAR,
        row_count=row_count,
        issues=(_issue(code, message, *record_key),),
    ).raise_for_errors()
    raise AssertionError("unreachable")


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    return value.astimezone(UTC)


def _require_finite_decimal(value: object, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{field_name} must be an explicit Decimal")
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite")
    return value


def _valid_rule_values(record: MarketRuleHistoryRecord) -> bool:
    decimals = (
        record.upper_limit_ratio,
        record.lower_limit_ratio,
        record.tick_size,
        record.minimum_price,
    )
    if any(not value.is_finite() for value in decimals):
        return False
    if (
        record.upper_limit_ratio <= _ZERO
        or record.lower_limit_ratio <= _ZERO
        or record.lower_limit_ratio >= _ONE
        or record.tick_size <= _ZERO
        or record.minimum_limit_ticks <= 0
        or record.minimum_price <= _ZERO
        or not _is_tick_aligned(record.minimum_price, tick_size=record.tick_size)
    ):
        return False
    return record.effective_to is None or record.effective_to > record.effective_from


def _rule_key(record: MarketRuleHistoryRecord) -> tuple[str, ...]:
    return (
        record.exchange.value,
        record.board.value,
        record.risk_warning_status.value,
        record.effective_from.isoformat(),
    )


def _event_key(record: SecurityTradingEventRecord) -> tuple[str, ...]:
    return (
        record.symbol,
        record.event_type.value,
        record.event_date.isoformat(),
        record.effective_from.isoformat(),
    )


def _issue(code: str, message: str, *record_key: str) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.ERROR,
        message=message,
        record_key=record_key,
    )


__all__ = [
    "MarketRuleHistoryRecord",
    "PriceLimitEventEffect",
    "PriceTickRoundingMode",
    "ResolvedDailyPriceLimit",
    "SecurityTradingEventRecord",
    "SecurityTradingEventType",
    "resolve_daily_price_limit",
    "validate_market_rule_history",
    "validate_security_trading_event_history",
]
