"""Strict canonical contracts for daily A-share market facts."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, time
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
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
from ashare_decision_engine.data.security_master import Exchange

_CANONICAL_SYMBOL = re.compile(r"^(?P<code>\d{6})\.(?P<suffix>SH|SZ|BJ)$")
_MARKET_TIMEZONE = ZoneInfo("Asia/Shanghai")
_SUFFIX_BY_EXCHANGE = {
    Exchange.SSE: "SH",
    Exchange.SZSE: "SZ",
    Exchange.BSE: "BJ",
}

PositiveDecimal = Annotated[
    Decimal,
    Field(gt=Decimal("0"), allow_inf_nan=False),
]
NonNegativeDecimal = Annotated[
    Decimal,
    Field(ge=Decimal("0"), allow_inf_nan=False),
]
FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False)]
NonNegativeShares = Annotated[StrictInt, Field(ge=0)]

# ``daily_bar.v1`` uses one absolute CNY allowance when checking that turnover
# falls inside the price-times-shares interval.  This only absorbs source
# rounding after conversion to canonical CNY; it is not a relative tolerance or
# a liquidity threshold.
DAILY_BAR_V1_AMOUNT_CNY_ROUNDING_TOLERANCE = Decimal("10")


class SuspensionState(StrEnum):
    """Provider-independent daily trading-interruption semantics."""

    FULL_DAY_SUSPENSION = "full_day_suspension"
    INTRADAY_SUSPENSION = "intraday_suspension"
    RESUMPTION = "resumption"


class IntradaySuspensionWindow(BaseModel):
    """One same-day suspension window in the China-market wall clock."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    schema_version: Literal["intraday_suspension_window.v1"] = "intraday_suspension_window.v1"
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    start_time: time
    end_time: time

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def require_minute_wall_clock(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> time:
        if type(value) is not time:
            raise ValueError(f"{info.field_name} must be an explicit time")
        if value.tzinfo is not None:
            raise ValueError(f"{info.field_name} must be a naive Shanghai wall time")
        if value.second != 0 or value.microsecond != 0 or value.fold != 0:
            raise ValueError(f"{info.field_name} must have exact minute precision")
        return value

    @model_validator(mode="after")
    def validate_window(self) -> IntradaySuspensionWindow:
        if self.start_time >= self.end_time:
            raise ValueError("intraday suspension start_time must precede end_time")
        return self


def _require_finite_decimal(value: object, *, field_name: str) -> Decimal:
    """Accept only an explicit finite Decimal, never bool or lossy coercions."""

    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{field_name} must be an explicit Decimal")
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite")
    return value


def _require_exact_event_time(
    pit: PITMetadata,
    *,
    expected_time: time,
    record_name: str,
) -> None:
    local_event_time = pit.event_time.astimezone(_MARKET_TIMEZONE)
    if local_event_time.time() != expected_time:
        raise ValueError(
            f"{record_name} pit.event_time must be exactly "
            f"{expected_time.isoformat(timespec='minutes')} in Asia/Shanghai"
        )
    if pit.available_at is not None and pit.available_at < pit.event_time:
        raise ValueError(f"{record_name} pit.available_at cannot precede its event_time")


class _DatedMarketRecord(BaseModel):
    """Shared symbol, exchange and point-in-time invariants."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    dataset_name: ClassVar[DatasetName]

    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    exchange: Exchange
    trade_date: date
    pit: PITMetadata

    @model_validator(mode="after")
    def validate_symbol_and_event_date(self) -> Self:
        match = _CANONICAL_SYMBOL.fullmatch(self.symbol)
        if match is None:  # defensive; the field pattern handles ordinary failures
            raise ValueError("symbol must use canonical dddddd.SH/SZ/BJ format")
        if match.group("suffix") != _SUFFIX_BY_EXCHANGE[self.exchange]:
            raise ValueError("canonical symbol suffix does not match exchange")

        event_date = self.pit.event_time.astimezone(_MARKET_TIMEZONE).date()
        if event_date != self.trade_date:
            raise ValueError("pit.event_time must fall on trade_date in Asia/Shanghai")
        return self

    @property
    def primary_key(self) -> tuple[str | date, ...]:
        """Canonical accepted-projection key."""

        return (self.symbol, self.trade_date)


class DailyBarRecord(_DatedMarketRecord):
    """One unadjusted daily OHLCV observation.

    Provider remains part of the daily-bar key so a later reconciliation step
    can retain source comparisons without pretending conflicting prices agree.
    ``pre_close`` is the provider/exchange reference prior close and may reflect
    ex-rights treatment; it is not a substitute for the prior raw close when
    computing total returns.
    """

    dataset_name: ClassVar[DatasetName] = DatasetName.DAILY_BAR

    schema_version: Literal["daily_bar.v1"] = "daily_bar.v1"
    price_adjustment: Literal["unadjusted"] = "unadjusted"
    open: PositiveDecimal
    high: PositiveDecimal
    low: PositiveDecimal
    close: PositiveDecimal
    pre_close: PositiveDecimal
    volume_shares: NonNegativeShares
    amount_cny: NonNegativeDecimal

    @field_validator(
        "open",
        "high",
        "low",
        "close",
        "pre_close",
        "amount_cny",
        mode="before",
    )
    @classmethod
    def require_explicit_decimals(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> Decimal:
        return _require_finite_decimal(
            value,
            field_name=info.field_name or "decimal field",
        )

    @model_validator(mode="after")
    def validate_ohlc_and_turnover_accounting(self) -> DailyBarRecord:
        _require_exact_event_time(
            self.pit,
            expected_time=time(15),
            record_name="daily bar",
        )
        if self.low > self.high:
            raise ValueError("low cannot be greater than high")
        if not self.low <= self.open <= self.high:
            raise ValueError("open must be between low and high")
        if not self.low <= self.close <= self.high:
            raise ValueError("close must be between low and high")

        volume_is_zero = self.volume_shares == 0
        amount_is_zero = self.amount_cny == 0
        if volume_is_zero != amount_is_zero:
            raise ValueError(
                "volume_shares and amount_cny must either both be zero or both be positive"
            )

        if self.volume_shares > 0:
            minimum_amount = (
                self.low * self.volume_shares - DAILY_BAR_V1_AMOUNT_CNY_ROUNDING_TOLERANCE
            )
            maximum_amount = (
                self.high * self.volume_shares + DAILY_BAR_V1_AMOUNT_CNY_ROUNDING_TOLERANCE
            )
            if not minimum_amount <= self.amount_cny <= maximum_amount:
                raise ValueError(
                    "amount_cny must be within the daily low/high price-times-shares "
                    "bounds using the daily_bar.v1 absolute CNY rounding tolerance"
                )
        return self

    @property
    def primary_key(self) -> tuple[str | date, ...]:
        return (self.symbol, self.trade_date, self.pit.provider)


class AdjustmentFactorRecord(_DatedMarketRecord):
    """One strictly positive provider adjustment factor for a trade date."""

    dataset_name: ClassVar[DatasetName] = DatasetName.ADJUSTMENT_FACTOR

    schema_version: Literal["adjustment_factor.v1"] = "adjustment_factor.v1"
    adjustment_factor: PositiveDecimal

    @field_validator("adjustment_factor", mode="before")
    @classmethod
    def require_explicit_factor(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> Decimal:
        return _require_finite_decimal(
            value,
            field_name=info.field_name or "adjustment_factor",
        )

    @model_validator(mode="after")
    def validate_effective_time(self) -> AdjustmentFactorRecord:
        _require_exact_event_time(
            self.pit,
            expected_time=time(),
            record_name="adjustment factor",
        )
        return self

    @property
    def primary_key(self) -> tuple[str | date, ...]:
        return (self.symbol, self.trade_date, self.pit.provider)


class DailyIndicatorRecord(_DatedMarketRecord):
    """Nullable daily liquidity, capitalization and valuation facts.

    Fields ending in ``_pct`` use percentage points, not decimal fractions.
    ``circulating`` means exchange-listed circulating shares/capitalization;
    ``free_float`` is the narrower freely tradable share count.
    """

    dataset_name: ClassVar[DatasetName] = DatasetName.DAILY_INDICATOR

    schema_version: Literal["daily_indicator.v1"] = "daily_indicator.v1"
    turnover_rate_pct: NonNegativeDecimal | None = None
    free_float_turnover_rate_pct: NonNegativeDecimal | None = None
    volume_ratio: NonNegativeDecimal | None = None
    total_market_cap_cny: NonNegativeDecimal | None = None
    circulating_market_cap_cny: NonNegativeDecimal | None = None
    total_shares: NonNegativeShares | None = None
    circulating_shares: NonNegativeShares | None = None
    free_float_shares: NonNegativeShares | None = None
    pe_ttm: FiniteDecimal | None = None
    pb: FiniteDecimal | None = None
    ps_ttm: FiniteDecimal | None = None
    dividend_yield_ttm_pct: NonNegativeDecimal | None = None

    @field_validator(
        "turnover_rate_pct",
        "free_float_turnover_rate_pct",
        "volume_ratio",
        "total_market_cap_cny",
        "circulating_market_cap_cny",
        "pe_ttm",
        "pb",
        "ps_ttm",
        "dividend_yield_ttm_pct",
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
        return _require_finite_decimal(
            value,
            field_name=info.field_name or "decimal field",
        )

    @model_validator(mode="after")
    def validate_float_components(self) -> DailyIndicatorRecord:
        _require_exact_event_time(
            self.pit,
            expected_time=time(15),
            record_name="daily indicator",
        )
        if (
            self.total_shares is not None
            and self.circulating_shares is not None
            and self.circulating_shares > self.total_shares
        ):
            raise ValueError("circulating_shares cannot exceed total_shares")
        if (
            self.circulating_shares is not None
            and self.free_float_shares is not None
            and self.free_float_shares > self.circulating_shares
        ):
            raise ValueError("free_float_shares cannot exceed circulating_shares")
        if (
            self.total_shares is not None
            and self.free_float_shares is not None
            and self.free_float_shares > self.total_shares
        ):
            raise ValueError("free_float_shares cannot exceed total_shares")
        if (
            self.total_market_cap_cny is not None
            and self.circulating_market_cap_cny is not None
            and self.circulating_market_cap_cny > self.total_market_cap_cny
        ):
            raise ValueError("circulating_market_cap_cny cannot exceed total_market_cap_cny")
        return self

    @property
    def primary_key(self) -> tuple[str | date, ...]:
        return (self.symbol, self.trade_date, self.pit.provider)


class SuspensionRecord(_DatedMarketRecord):
    """One provider-attributed suspension or resumption observation."""

    dataset_name: ClassVar[DatasetName] = DatasetName.SUSPENSION

    schema_version: Literal["suspension.v2"] = "suspension.v2"
    state: SuspensionState
    intraday_window: IntradaySuspensionWindow | None = None
    suspension_reason: str | None = None

    @field_validator("suspension_reason")
    @classmethod
    def normalize_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("suspension_reason must not be blank")
        return stripped

    @model_validator(mode="after")
    def validate_state_window(self) -> SuspensionRecord:
        if self.state is SuspensionState.INTRADAY_SUSPENSION:
            if self.intraday_window is None:
                raise ValueError("intraday suspension requires one explicit intraday_window")
            expected_event_time = self.intraday_window.start_time
        elif self.intraday_window is not None:
            raise ValueError("only intraday suspension may carry an intraday_window")
        else:
            expected_event_time = time()

        local_event_time = self.pit.event_time.astimezone(_MARKET_TIMEZONE).time()
        if local_event_time != expected_event_time:
            raise ValueError(
                "suspension pit.event_time must equal the canonical state "
                "effective time in Asia/Shanghai"
            )
        return self

    @property
    def is_suspended(self) -> bool:
        """Return whether trading is interrupted for any part of the day."""

        return self.state in {
            SuspensionState.FULL_DAY_SUSPENSION,
            SuspensionState.INTRADAY_SUSPENSION,
        }

    @property
    def explains_missing_daily_bar(self) -> bool:
        """Only a full-day interruption can explain an absent daily bar."""

        return self.state is SuspensionState.FULL_DAY_SUSPENSION

    @property
    def primary_key(self) -> tuple[str | date, ...]:
        return (
            self.symbol,
            self.trade_date,
            self.pit.provider,
            self.state.value,
        )


def validate_daily_bars(records: Iterable[DailyBarRecord]) -> QualityReport:
    """Apply canonical batch gates to daily bars."""

    return _validate_batch(records, dataset=DatasetName.DAILY_BAR)


def validate_adjustment_factors(
    records: Iterable[AdjustmentFactorRecord],
) -> QualityReport:
    """Apply canonical batch gates to adjustment factors."""

    return _validate_batch(records, dataset=DatasetName.ADJUSTMENT_FACTOR)


def validate_daily_indicators(
    records: Iterable[DailyIndicatorRecord],
) -> QualityReport:
    """Apply canonical batch gates to daily indicators."""

    return _validate_batch(records, dataset=DatasetName.DAILY_INDICATOR)


def validate_suspensions(records: Iterable[SuspensionRecord]) -> QualityReport:
    """Apply canonical batch gates to suspension observations."""

    return _validate_batch(
        records,
        dataset=DatasetName.SUSPENSION,
        allow_empty=True,
    )


def _validate_batch[RecordT: _DatedMarketRecord](
    records: Iterable[RecordT],
    *,
    dataset: DatasetName,
    allow_empty: bool = False,
) -> QualityReport:
    materialized = tuple(records)
    issues: list[QualityIssue] = []
    if not materialized and not allow_empty:
        issues.append(
            _issue(
                "EMPTY_DATASET",
                f"{dataset.value} must contain at least one canonical record",
            )
        )

    seen: set[tuple[str | date, ...]] = set()
    for record in materialized:
        if record.dataset_name is not dataset:
            issues.append(
                _issue(
                    "WRONG_DATASET_RECORD",
                    f"record belongs to {record.dataset_name.value}, not {dataset.value}",
                    *_record_key(record),
                )
            )
            continue
        if record.primary_key in seen:
            issues.append(
                _issue(
                    "DUPLICATE_PRIMARY_KEY",
                    f"duplicate {dataset.value} primary key",
                    *_record_key(record),
                )
            )
        seen.add(record.primary_key)
        if record.pit.available_at is None:
            issues.append(
                _issue(
                    "MISSING_AVAILABLE_AT",
                    "canonical market fact has no conservative availability timestamp",
                    *_record_key(record),
                )
            )

    return QualityReport(
        dataset=dataset,
        row_count=len(materialized),
        issues=tuple(sorted(issues, key=_issue_sort_key)),
    )


def _record_key(record: _DatedMarketRecord) -> tuple[str, ...]:
    return tuple(
        value.isoformat() if isinstance(value, date) else value for value in record.primary_key
    )


def _issue_sort_key(issue: QualityIssue) -> tuple[str, tuple[str, ...], str]:
    return (issue.code, issue.record_key, issue.message)


def _issue(code: str, message: str, *record_key: str) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.ERROR,
        message=message,
        record_key=record_key,
    )


__all__ = [
    "DAILY_BAR_V1_AMOUNT_CNY_ROUNDING_TOLERANCE",
    "AdjustmentFactorRecord",
    "DailyBarRecord",
    "DailyIndicatorRecord",
    "IntradaySuspensionWindow",
    "SuspensionRecord",
    "SuspensionState",
    "validate_adjustment_factors",
    "validate_daily_bars",
    "validate_daily_indicators",
    "validate_suspensions",
]
