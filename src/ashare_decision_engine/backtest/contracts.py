"""Strict contracts for the deterministic A-share daily backtest engine.

The contracts separate *simulation mechanics* from claims about historical data
coverage.  A synthetic scenario can prove that the mechanics behave as designed;
it cannot, by itself, prove that a real historical corpus is complete.  Real-data
results therefore remain research-only in the v1 boundary.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Context, Decimal, localcontext
from enum import StrEnum
from typing import Annotated, Any, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    StrictBool,
    StrictInt,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.market_data import DailyBarRecord, SuspensionRecord
from ashare_decision_engine.data.market_rules import (
    MarketRuleHistoryRecord,
    SecurityTradingEventRecord,
)
from ashare_decision_engine.data.security_master import SecurityMasterRecord
from ashare_decision_engine.data.trading_calendar import TradingSessionRecord

_ZERO = Decimal("0")
_ONE = Decimal("1")
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_DECIMAL_DIGITS = 256
_MAX_DECIMAL_EXPONENT = 1024
_MAX_INPUT_DECIMAL_DIGITS = 128
MAX_SHARE_QUANTITY = 2**63 - 1
BACKTEST_DECIMAL_CONTEXT = Context(
    prec=256,
    rounding=ROUND_HALF_EVEN,
    Emin=-999999,
    Emax=999999,
)

PositiveDecimal = Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
NonNegativeDecimal = Annotated[Decimal, Field(ge=_ZERO, allow_inf_nan=False)]
Fraction = Annotated[Decimal, Field(ge=_ZERO, le=_ONE, allow_inf_nan=False)]
PositiveShares = Annotated[StrictInt, Field(gt=0, le=MAX_SHARE_QUANTITY)]
NonNegativeShares = Annotated[StrictInt, Field(ge=0, le=MAX_SHARE_QUANTITY)]


class BacktestContractError(ValueError):
    """Raised when a backtest request cannot be interpreted deterministically."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )

    @model_validator(mode="wrap")
    @classmethod
    def use_deterministic_decimal_context(
        cls,
        value: Any,
        handler: ModelWrapValidatorHandler[Self],
    ) -> Self:
        with localcontext(BACKTEST_DECIMAL_CONTEXT):
            return handler(value)


def _explicit_decimal(value: object, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{field_name} must be an explicit Decimal")
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite")
    _, digits, exponent = value.as_tuple()
    if len(digits) > _MAX_DECIMAL_DIGITS:
        raise ValueError(
            f"{field_name} cannot exceed {_MAX_DECIMAL_DIGITS} significant digits"
        )
    if not isinstance(exponent, int) or abs(exponent) > _MAX_DECIMAL_EXPONENT:
        raise ValueError(
            f"{field_name} exponent must be within +/-{_MAX_DECIMAL_EXPONENT}"
        )
    return value


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def require_backtest_input_decimal_bounds(
    value: object,
    *,
    field_name: str = "backtest input",
) -> None:
    """Reject input coefficients too wide for exact fixed-context mechanics."""

    if isinstance(value, Decimal):
        if not value.is_finite():
            raise BacktestContractError(f"{field_name} decimals must be finite")
        _, digits, exponent = value.as_tuple()
        if len(digits) > _MAX_INPUT_DECIMAL_DIGITS:
            raise BacktestContractError(
                f"{field_name} decimals cannot exceed "
                f"{_MAX_INPUT_DECIMAL_DIGITS} significant digits"
            )
        if not isinstance(exponent, int) or abs(exponent) > _MAX_DECIMAL_EXPONENT:
            raise BacktestContractError(
                f"{field_name} decimal exponent must be within "
                f"+/-{_MAX_DECIMAL_EXPONENT}"
            )
        return
    if isinstance(value, BaseModel):
        require_backtest_input_decimal_bounds(
            value.model_dump(mode="python", exclude_none=False),
            field_name=field_name,
        )
        return
    if isinstance(value, dict):
        for item in value.values():
            require_backtest_input_decimal_bounds(item, field_name=field_name)
        return
    if isinstance(value, (tuple, list)):
        for item in value:
            require_backtest_input_decimal_bounds(item, field_name=field_name)


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(StrEnum):
    FILLED = "FILLED"
    PARTIAL = "PARTIAL"
    NO_FILL = "NO_FILL"
    BLOCKED = "BLOCKED"


class OrderReason(StrEnum):
    """Stable machine-readable execution outcomes and constraint reasons."""

    EXECUTED = "EXECUTED"
    NO_NEXT_OPEN_SESSION = "NO_NEXT_OPEN_SESSION"
    INVALID_SIGNAL_TIME = "INVALID_SIGNAL_TIME"
    SECURITY_NOT_TRADABLE = "SECURITY_NOT_TRADABLE"
    MARKET_EVIDENCE_UNKNOWN = "MARKET_EVIDENCE_UNKNOWN"
    SUSPENSION_EVIDENCE_UNKNOWN = "SUSPENSION_EVIDENCE_UNKNOWN"
    FULL_DAY_SUSPENSION = "FULL_DAY_SUSPENSION"
    OPEN_SUSPENSION = "OPEN_SUSPENSION"
    PRICE_LIMIT_RULE_UNAVAILABLE = "PRICE_LIMIT_RULE_UNAVAILABLE"
    ONE_PRICE_LIMIT = "ONE_PRICE_LIMIT"
    ADVERSE_LIMIT_OPEN_WITHOUT_QUEUE_EVIDENCE = (
        "ADVERSE_LIMIT_OPEN_WITHOUT_QUEUE_EVIDENCE"
    )
    INVALID_LOT_SIZE = "INVALID_LOT_SIZE"
    T_PLUS_ONE_UNSELLABLE = "T_PLUS_ONE_UNSELLABLE"
    CAPACITY_LIMITED = "CAPACITY_LIMITED"
    INSUFFICIENT_CASH = "INSUFFICIENT_CASH"
    ZERO_MARKET_VOLUME = "ZERO_MARKET_VOLUME"
    OPENING_EXECUTION_EVIDENCE_UNKNOWN = "OPENING_EXECUTION_EVIDENCE_UNKNOWN"
    OPENING_LIQUIDITY_LIMITED = "OPENING_LIQUIDITY_LIMITED"
    MODEL_PRICE_OUTSIDE_OPENING_EVIDENCE = (
        "MODEL_PRICE_OUTSIDE_OPENING_EVIDENCE"
    )
    MODEL_PRICE_OUTSIDE_BAR = "MODEL_PRICE_OUTSIDE_BAR"
    MODEL_PRICE_OUTSIDE_PRICE_LIMIT = "MODEL_PRICE_OUTSIDE_PRICE_LIMIT"
    FEE_SCHEDULE_UNAVAILABLE = "FEE_SCHEDULE_UNAVAILABLE"
    CORPORATE_ACTION_EVIDENCE_UNKNOWN = "CORPORATE_ACTION_EVIDENCE_UNKNOWN"
    UNSUPPORTED_CORPORATE_ACTION = "UNSUPPORTED_CORPORATE_ACTION"


class BacktestInputMode(StrEnum):
    SYNTHETIC_SCENARIO = "SYNTHETIC_SCENARIO"
    SYSTEM_AS_OF = "SYSTEM_AS_OF"
    RECONSTRUCTED_PIT = "RECONSTRUCTED_PIT"


class BacktestReadiness(StrEnum):
    SYNTHETIC_VALIDATED = "SYNTHETIC_VALIDATED"
    RESEARCH_ONLY_DEGRADED = "RESEARCH_ONLY_DEGRADED"


class OddLotSellPolicy(StrEnum):
    REJECT = "REJECT"
    FULL_POSITION_ONLY = "FULL_POSITION_ONLY"


class SlippageCapacityPolicy(_StrictModel):
    schema_version: Literal["slippage-capacity-policy.v1"] = (
        "slippage-capacity-policy.v1"
    )
    capacity_lookback_sessions: Annotated[StrictInt, Field(gt=0)]
    maximum_participation_rate: Annotated[
        Decimal,
        Field(gt=_ZERO, le=_ONE, allow_inf_nan=False),
    ]
    base_slippage_rate: Fraction
    volatility_coefficient: NonNegativeDecimal
    participation_coefficient: NonNegativeDecimal
    maximum_slippage_rate: Annotated[
        Decimal,
        Field(gt=_ZERO, lt=_ONE, allow_inf_nan=False),
    ]

    @field_validator(
        "maximum_participation_rate",
        "base_slippage_rate",
        "volatility_coefficient",
        "participation_coefficient",
        "maximum_slippage_rate",
        mode="before",
    )
    @classmethod
    def require_decimals(cls, value: object, info: ValidationInfo) -> Decimal:
        return _explicit_decimal(value, field_name=info.field_name or "decimal field")

    @model_validator(mode="after")
    def validate_slippage_bounds(self) -> Self:
        if self.base_slippage_rate > self.maximum_slippage_rate:
            raise ValueError("base_slippage_rate cannot exceed maximum_slippage_rate")
        return self


class BacktestPolicy(_StrictModel):
    """Versioned mechanics only; fee law remains separate effective-dated data."""

    schema_version: Literal["backtest-policy.v1"] = "backtest-policy.v1"
    policy_version: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
    execution_timing: Literal["SIGNAL_AT_CLOSE_NEXT_SESSION_OPEN"] = (
        "SIGNAL_AT_CLOSE_NEXT_SESSION_OPEN"
    )
    order_sequence: Literal["SELLS_THEN_BUYS_SYMBOL_ASC"] = (
        "SELLS_THEN_BUYS_SYMBOL_ASC"
    )
    day_order_expiry: Literal["NEXT_OPEN_ATTEMPT_ONLY"] = "NEXT_OPEN_ATTEMPT_ONLY"
    inventory_settlement: Literal["T_PLUS_ONE_NEXT_OPEN_SESSION"] = (
        "T_PLUS_ONE_NEXT_OPEN_SESSION"
    )
    odd_lot_sell_policy: OddLotSellPolicy = OddLotSellPolicy.FULL_POSITION_ONLY
    adverse_open_limit_policy: Literal["NO_FILL_WITHOUT_QUEUE_EVIDENCE"] = (
        "NO_FILL_WITHOUT_QUEUE_EVIDENCE"
    )
    unsupported_corporate_action_policy: Literal["FAIL_CLOSED"] = "FAIL_CLOSED"
    cash_quantum_cny: PositiveDecimal
    slippage_capacity: SlippageCapacityPolicy

    @field_validator("cash_quantum_cny", mode="before")
    @classmethod
    def require_cash_quantum(cls, value: object) -> Decimal:
        return _explicit_decimal(value, field_name="cash_quantum_cny")

    @property
    def policy_sha256(self) -> str:
        return canonical_sha256("backtest-policy.v1", self)


class FeeScheduleRecord(_StrictModel):
    """One PIT-visible effective fee/tax schedule.

    Statutory charges and the broker commission policy retain independent source
    references.  No current fee or tax rate is hard-coded into the engine.
    """

    schema_version: Literal["a-share-fee-schedule.v1"] = "a-share-fee-schedule.v1"
    schedule_id: Annotated[str, Field(min_length=1)]
    effective_from: date
    effective_to: date | None = None
    available_at: datetime
    broker_commission_rate: Fraction
    minimum_broker_commission_cny: NonNegativeDecimal
    buy_transfer_fee_rate: Fraction
    sell_transfer_fee_rate: Fraction
    buy_handling_fee_rate: Fraction
    sell_handling_fee_rate: Fraction
    buy_stamp_duty_rate: Fraction
    sell_stamp_duty_rate: Fraction
    broker_policy_reference: Annotated[str, Field(min_length=1)]
    statutory_source_reference: Annotated[str, Field(min_length=1)]

    @field_validator(
        "broker_commission_rate",
        "minimum_broker_commission_cny",
        "buy_transfer_fee_rate",
        "sell_transfer_fee_rate",
        "buy_handling_fee_rate",
        "sell_handling_fee_rate",
        "buy_stamp_duty_rate",
        "sell_stamp_duty_rate",
        mode="before",
    )
    @classmethod
    def require_decimals(cls, value: object, info: ValidationInfo) -> Decimal:
        return _explicit_decimal(value, field_name=info.field_name or "decimal field")

    @field_validator("available_at", mode="before")
    @classmethod
    def normalize_available_at(cls, value: object) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError("available_at must be an explicit datetime")
        return _aware_utc(value, field_name="available_at")

    @field_validator("schedule_id", "broker_policy_reference", "statutory_source_reference")
    @classmethod
    def normalize_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("fee schedule text fields must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be later than effective_from")
        return self

    def is_effective_on(self, session_date: date) -> bool:
        return self.effective_from <= session_date and (
            self.effective_to is None or session_date < self.effective_to
        )


class LiquidityCapacityEvidence(_StrictModel):
    schema_version: Literal["lagged-liquidity-capacity.v1"] = (
        "lagged-liquidity-capacity.v1"
    )
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    execution_session_date: date
    as_of_session_date: date
    lookback_sessions: Annotated[StrictInt, Field(gt=0)]
    lagged_median_amount_cny: PositiveDecimal
    annualized_volatility: NonNegativeDecimal
    available_at: datetime
    source_reference: Annotated[str, Field(min_length=1)]
    source_content_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]

    @field_validator("lagged_median_amount_cny", "annualized_volatility", mode="before")
    @classmethod
    def require_decimals(cls, value: object, info: ValidationInfo) -> Decimal:
        return _explicit_decimal(value, field_name=info.field_name or "decimal field")

    @field_validator("available_at", mode="before")
    @classmethod
    def normalize_available_at(cls, value: object) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError("available_at must be an explicit datetime")
        return _aware_utc(value, field_name="available_at")

    @field_validator("source_reference")
    @classmethod
    def normalize_source_reference(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("source_reference must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_lookback(self) -> Self:
        if self.as_of_session_date >= self.execution_session_date:
            raise ValueError("capacity evidence must predate the execution session")
        return self


class OpeningExecutionEvidence(_StrictModel):
    """Observed opening-liquidity envelope used to justify an opening fill.

    This is outcome evidence, not a signal feature.  Its availability is bounded
    by the request replay cutoff and it must never flow back into signal creation.
    """

    schema_version: Literal["opening-execution-evidence.v1"] = (
        "opening-execution-evidence.v1"
    )
    source_semantics: Literal[
        "DEDICATED_OPENING_AUCTION_OBSERVATION_NOT_DAILY_BAR_DERIVATION"
    ] = "DEDICATED_OPENING_AUCTION_OBSERVATION_NOT_DAILY_BAR_DERIVATION"
    auction_phase: Literal["OPENING_CALL_AUCTION"] = "OPENING_CALL_AUCTION"
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    execution_session_date: date
    observation_window_start_at: datetime
    observation_window_end_at: datetime
    benchmark_open_price_cny: PositiveDecimal
    minimum_execution_price_cny: PositiveDecimal
    maximum_execution_price_cny: PositiveDecimal
    buy_available_shares: NonNegativeShares
    sell_available_shares: NonNegativeShares
    available_at: datetime
    source_reference: Annotated[str, Field(min_length=1)]
    source_content_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]

    @field_validator(
        "benchmark_open_price_cny",
        "minimum_execution_price_cny",
        "maximum_execution_price_cny",
        mode="before",
    )
    @classmethod
    def require_prices(cls, value: object, info: ValidationInfo) -> Decimal:
        return _explicit_decimal(value, field_name=info.field_name or "price")

    @field_validator(
        "observation_window_start_at",
        "observation_window_end_at",
        "available_at",
        mode="before",
    )
    @classmethod
    def normalize_timestamps(cls, value: object, info: ValidationInfo) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError(f"{info.field_name} must be an explicit datetime")
        return _aware_utc(value, field_name=info.field_name or "timestamp")

    @model_validator(mode="after")
    def validate_price_envelope(self) -> Self:
        start = self.observation_window_start_at
        end = self.observation_window_end_at
        if start >= end:
            raise ValueError("opening observation window start must precede its end")
        if end - start > timedelta(hours=1):
            raise ValueError("opening observation window cannot exceed one hour")
        local_dates = {
            start.astimezone(_SHANGHAI).date(),
            end.astimezone(_SHANGHAI).date(),
        }
        if local_dates != {self.execution_session_date}:
            raise ValueError("opening observation window must fall on execution_session_date")
        if self.available_at < end:
            raise ValueError("opening evidence cannot be available before its window ends")
        if not (
            self.minimum_execution_price_cny
            <= self.benchmark_open_price_cny
            <= self.maximum_execution_price_cny
        ):
            raise ValueError("opening benchmark must be inside its executable price envelope")
        return self

    @field_validator("source_reference")
    @classmethod
    def normalize_source_reference(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("source_reference must not be blank")
        return normalized


class CloseOrderIntent(_StrictModel):
    schema_version: Literal["close-order-intent.v1"] = "close-order-intent.v1"
    order_id: Annotated[str, Field(min_length=1)]
    signal_id: Annotated[str, Field(min_length=1)]
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    side: OrderSide
    quantity_shares: PositiveShares
    signal_session_date: date
    generated_at: datetime
    source_reference: Annotated[str, Field(min_length=1)]

    @field_validator("generated_at", mode="before")
    @classmethod
    def normalize_generated_at(cls, value: object) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError("generated_at must be an explicit datetime")
        return _aware_utc(value, field_name="generated_at")

    @field_validator("order_id", "signal_id", "source_reference")
    @classmethod
    def normalize_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("order intent text fields must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_close_timing(self) -> Self:
        local = self.generated_at.astimezone(_SHANGHAI)
        if local.date() != self.signal_session_date or local.hour < 15:
            raise ValueError(
                "generated_at must be on signal_session_date at or after 15:00 Asia/Shanghai"
            )
        return self


class InventoryLot(_StrictModel):
    schema_version: Literal["inventory-lot.v1"] = "inventory-lot.v1"
    lot_id: Annotated[str, Field(min_length=1)]
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    quantity_shares: PositiveShares
    acquired_session_date: date
    sellable_from_session_date: date
    book_cost_cny: NonNegativeDecimal
    source_event_id: Annotated[str, Field(min_length=1)]

    @field_validator("book_cost_cny", mode="before")
    @classmethod
    def require_book_cost(cls, value: object) -> Decimal:
        return _explicit_decimal(value, field_name="book_cost_cny")

    @model_validator(mode="after")
    def validate_settlement(self) -> Self:
        if self.sellable_from_session_date < self.acquired_session_date:
            raise ValueError("sellable date cannot precede acquisition date")
        return self


class ValuationMark(_StrictModel):
    schema_version: Literal["valuation-mark.v1"] = "valuation-mark.v1"
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    price_cny: PositiveDecimal
    as_of_session_date: date
    available_at: datetime
    source_reference: Annotated[str, Field(min_length=1)]
    source_content_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]

    @field_validator("price_cny", mode="before")
    @classmethod
    def require_price(cls, value: object) -> Decimal:
        return _explicit_decimal(value, field_name="price_cny")

    @field_validator("available_at", mode="before")
    @classmethod
    def normalize_available_at(cls, value: object) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError("available_at must be an explicit datetime")
        return _aware_utc(value, field_name="available_at")

    @field_validator("source_reference")
    @classmethod
    def normalize_source_reference(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("source_reference must not be blank")
        return normalized


class PortfolioState(_StrictModel):
    schema_version: Literal["backtest-portfolio-state.v1"] = (
        "backtest-portfolio-state.v1"
    )
    state_as_of: datetime
    cash_cny: NonNegativeDecimal
    inventory_lots: tuple[InventoryLot, ...] = ()
    valuation_marks: tuple[ValuationMark, ...] = ()

    @field_validator("cash_cny", mode="before")
    @classmethod
    def require_cash(cls, value: object) -> Decimal:
        return _explicit_decimal(value, field_name="cash_cny")

    @field_validator("state_as_of", mode="before")
    @classmethod
    def normalize_state_as_of(cls, value: object) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError("state_as_of must be an explicit datetime")
        return _aware_utc(value, field_name="state_as_of")

    @model_validator(mode="after")
    def validate_unique_ids_and_marks(self) -> Self:
        lot_ids = tuple(item.lot_id for item in self.inventory_lots)
        if len(lot_ids) != len(set(lot_ids)):
            raise ValueError("inventory lot IDs must be unique")
        aggregate_positions: dict[str, int] = {}
        for lot in self.inventory_lots:
            aggregate_positions[lot.symbol] = (
                aggregate_positions.get(lot.symbol, 0) + lot.quantity_shares
            )
        if any(
            quantity > MAX_SHARE_QUANTITY
            for quantity in aggregate_positions.values()
        ):
            raise ValueError(
                "aggregate position cannot exceed MAX_SHARE_QUANTITY for one symbol"
            )
        expected_lot_order = tuple(
            sorted(
                self.inventory_lots,
                key=lambda item: (
                    item.symbol,
                    item.acquired_session_date,
                    item.lot_id,
                ),
            )
        )
        if self.inventory_lots != expected_lot_order:
            raise ValueError("portfolio inventory lots must be canonically sorted")
        symbols = tuple(item.symbol for item in self.valuation_marks)
        if len(symbols) != len(set(symbols)):
            raise ValueError("valuation marks must be unique by symbol")
        position_symbols = {item.symbol for item in self.inventory_lots}
        if set(symbols) != position_symbols:
            raise ValueError("every and only held symbols require one valuation mark")
        state_date = self.state_as_of.astimezone(_SHANGHAI).date()
        if any(
            item.as_of_session_date > state_date for item in self.valuation_marks
        ):
            raise ValueError("valuation marks cannot postdate the portfolio state")
        return self


class BacktestSessionInput(_StrictModel):
    """All ex-post market outcomes and explicit negative-coverage flags for one date."""

    schema_version: Literal["backtest-session-input.v1"] = (
        "backtest-session-input.v1"
    )
    session_date: date
    calendars: Annotated[tuple[TradingSessionRecord, ...], Field(min_length=1)]
    bars: tuple[DailyBarRecord, ...]
    suspensions: tuple[SuspensionRecord, ...] = ()
    capacity_evidence: tuple[LiquidityCapacityEvidence, ...] = ()
    opening_execution_evidence: tuple[OpeningExecutionEvidence, ...] = ()
    suspension_coverage_complete: StrictBool
    corporate_action_coverage_complete: StrictBool
    unresolved_corporate_action_symbols: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_session_scope(self) -> Self:
        if any(item.session_date != self.session_date for item in self.calendars):
            raise ValueError("calendar rows must match session_date")
        if not any(item.is_open for item in self.calendars):
            raise ValueError("backtest session input requires at least one open exchange")
        if any(item.trade_date != self.session_date for item in self.bars):
            raise ValueError("daily bars must match session_date")
        if any(item.trade_date != self.session_date for item in self.suspensions):
            raise ValueError("suspension rows must match session_date")
        if any(
            item.execution_session_date != self.session_date
            for item in self.capacity_evidence
        ):
            raise ValueError("capacity evidence must match session_date")
        if any(
            item.execution_session_date != self.session_date
            for item in self.opening_execution_evidence
        ):
            raise ValueError("opening execution evidence must match session_date")
        calendar_keys = tuple(item.exchange for item in self.calendars)
        if len(calendar_keys) != len(set(calendar_keys)):
            raise ValueError("calendars must be unique within one session")
        bar_keys = tuple(item.symbol for item in self.bars)
        if len(bar_keys) != len(set(bar_keys)):
            raise ValueError("bars must be unique within one session")
        capacity_keys = tuple(item.symbol for item in self.capacity_evidence)
        if len(capacity_keys) != len(set(capacity_keys)):
            raise ValueError("capacity_evidence must be unique within one session")
        opening_keys = tuple(item.symbol for item in self.opening_execution_evidence)
        if len(opening_keys) != len(set(opening_keys)):
            raise ValueError("opening_execution_evidence must be unique within one session")
        suspension_keys = tuple(item.symbol for item in self.suspensions)
        if len(suspension_keys) != len(set(suspension_keys)):
            raise ValueError("suspensions must be unique by symbol within one session")
        if len(self.unresolved_corporate_action_symbols) != len(
            set(self.unresolved_corporate_action_symbols)
        ):
            raise ValueError("unresolved corporate-action symbols must be unique")
        if tuple(sorted(self.unresolved_corporate_action_symbols)) != (
            self.unresolved_corporate_action_symbols
        ):
            raise ValueError("unresolved corporate-action symbols must be sorted")
        if any(
            re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", symbol) is None
            for symbol in self.unresolved_corporate_action_symbols
        ):
            raise ValueError("unresolved corporate-action symbols must be canonical")
        return self


class BacktestRequest(_StrictModel):
    schema_version: Literal["daily-backtest-request.v1"] = "daily-backtest-request.v1"
    input_mode: BacktestInputMode
    policy: BacktestPolicy
    initial_state: PortfolioState
    signals: tuple[CloseOrderIntent, ...]
    sessions: Annotated[tuple[BacktestSessionInput, ...], Field(min_length=1)]
    security_history: Annotated[tuple[SecurityMasterRecord, ...], Field(min_length=1)]
    market_rule_history: tuple[MarketRuleHistoryRecord, ...]
    security_event_history: tuple[SecurityTradingEventRecord, ...] = ()
    fee_schedule_history: Annotated[tuple[FeeScheduleRecord, ...], Field(min_length=1)]
    replay_as_of: datetime
    history_coverage_attested: StrictBool
    market_rule_coverage_attested: StrictBool
    security_event_coverage_attested: StrictBool
    signal_source_reference: Annotated[str, Field(min_length=1)]
    signal_source_content_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]
    data_lineage_reference: Annotated[str, Field(min_length=1)]

    @field_validator("replay_as_of", mode="before")
    @classmethod
    def normalize_replay_as_of(cls, value: object) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError("replay_as_of must be an explicit datetime")
        return _aware_utc(value, field_name="replay_as_of")

    @field_validator("data_lineage_reference", "signal_source_reference")
    @classmethod
    def normalize_lineage_reference(cls, value: str, info: ValidationInfo) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError(f"{info.field_name} must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_request_order_and_identity(self) -> Self:
        require_backtest_input_decimal_bounds(self, field_name="backtest request")
        session_dates = tuple(item.session_date for item in self.sessions)
        if session_dates != tuple(sorted(session_dates)) or len(session_dates) != len(
            set(session_dates)
        ):
            raise ValueError("backtest sessions must be strictly increasing and unique")
        order_ids = tuple(item.order_id for item in self.signals)
        if len(order_ids) != len(set(order_ids)):
            raise ValueError("order IDs must be unique")
        signal_keys = tuple(
            (item.signal_session_date, item.symbol) for item in self.signals
        )
        if len(signal_keys) != len(set(signal_keys)):
            raise ValueError("at most one intent is allowed per signal date and symbol")
        first_session_date = self.sessions[0].session_date
        state_date = self.initial_state.state_as_of.astimezone(_SHANGHAI).date()
        if state_date >= first_session_date:
            raise ValueError("initial state_as_of must predate the first backtest session")
        if any(
            item.acquired_session_date >= state_date
            for item in self.initial_state.inventory_lots
        ):
            raise ValueError("initial inventory must predate the state_as_of local date")
        if any(
            item.as_of_session_date >= state_date
            for item in self.initial_state.valuation_marks
        ):
            raise ValueError("initial valuation marks must predate the state_as_of local date")
        quantum = self.policy.cash_quantum_cny
        monetary_values = (
            self.initial_state.cash_cny,
            *(item.book_cost_cny for item in self.initial_state.inventory_lots),
        )
        if any(not _is_quantum_aligned(item, quantum) for item in monetary_values):
            raise ValueError("initial cash and book costs must align to cash_quantum_cny")
        if self.market_rule_coverage_attested and not self.market_rule_history:
            raise ValueError("attested market-rule coverage requires rule history")
        if self.initial_state.state_as_of > self.replay_as_of:
            raise ValueError("initial state cannot be later than replay_as_of")
        if any(
            item.available_at > self.replay_as_of
            for item in self.initial_state.valuation_marks
        ):
            raise ValueError("initial valuation marks must be available by replay_as_of")
        for session in self.sessions:
            for calendar in session.calendars:
                if not calendar.is_open:
                    continue
                if calendar.close_time is None:
                    raise ValueError("open calendar rows require close_time")
                session_close = datetime.combine(
                    calendar.session_date,
                    calendar.close_time,
                    tzinfo=_SHANGHAI,
                ).astimezone(UTC)
                if session_close > self.replay_as_of:
                    raise ValueError(
                        "every supplied open session must close by replay_as_of"
                    )
        return self

    @property
    def request_sha256(self) -> str:
        try:
            canonical = BacktestRequest.model_validate(
                self.model_dump(mode="python", exclude_none=False),
                strict=True,
            )
        except (TypeError, ValueError) as error:
            raise BacktestContractError(
                "cannot hash an invalid backtest request"
            ) from error
        return canonical_sha256("daily-backtest-request.v1", canonical)


class FeeBreakdown(_StrictModel):
    schema_version: Literal["fee-breakdown.v1"] = "fee-breakdown.v1"
    broker_commission_cny: NonNegativeDecimal
    transfer_fee_cny: NonNegativeDecimal
    handling_fee_cny: NonNegativeDecimal
    stamp_duty_cny: NonNegativeDecimal
    total_cny: NonNegativeDecimal

    @field_validator(
        "broker_commission_cny",
        "transfer_fee_cny",
        "handling_fee_cny",
        "stamp_duty_cny",
        "total_cny",
        mode="before",
    )
    @classmethod
    def require_decimals(cls, value: object, info: ValidationInfo) -> Decimal:
        return _explicit_decimal(value, field_name=info.field_name or "fee")

    @model_validator(mode="after")
    def validate_total(self) -> Self:
        expected = (
            self.broker_commission_cny
            + self.transfer_fee_cny
            + self.handling_fee_cny
            + self.stamp_duty_cny
        )
        if self.total_cny != expected:
            raise ValueError("fee total must equal its components")
        return self


class OrderOutcome(_StrictModel):
    schema_version: Literal["backtest-order-outcome.v1"] = (
        "backtest-order-outcome.v1"
    )
    order_id: Annotated[str, Field(min_length=1)]
    signal_id: Annotated[str, Field(min_length=1)]
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    side: OrderSide
    signal_session_date: date
    execution_session_date: date | None
    inventory_sellable_from_session_date: date | None
    status: OrderStatus
    reasons: Annotated[tuple[OrderReason, ...], Field(min_length=1)]
    requested_shares: PositiveShares
    eligible_shares: NonNegativeShares
    filled_shares: NonNegativeShares
    sellable_shares_before: NonNegativeShares
    capacity_shares: NonNegativeShares
    opening_available_shares: NonNegativeShares
    benchmark_open_price_cny: PositiveDecimal | None
    execution_price_cny: PositiveDecimal | None
    filled_notional_cny: NonNegativeDecimal
    fees: FeeBreakdown
    slippage_cost_cny: NonNegativeDecimal
    participation_rate: Fraction

    @field_validator(
        "benchmark_open_price_cny",
        "execution_price_cny",
        "filled_notional_cny",
        "slippage_cost_cny",
        "participation_rate",
        mode="before",
    )
    @classmethod
    def require_optional_decimals(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> Decimal | None:
        if value is None:
            return None
        return _explicit_decimal(value, field_name=info.field_name or "decimal field")

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if len(self.reasons) != len(set(self.reasons)):
            raise ValueError("order reasons must be unique")
        if self.eligible_shares > self.requested_shares:
            raise ValueError("eligible shares cannot exceed requested shares")
        if self.filled_shares > self.eligible_shares:
            raise ValueError("filled shares cannot exceed eligible shares")
        if (
            self.execution_session_date is not None
            and self.execution_session_date <= self.signal_session_date
        ):
            raise ValueError("execution session must follow the signal session")
        if self.filled_shares > self.capacity_shares:
            raise ValueError("filled shares cannot exceed lagged-liquidity capacity")
        if self.filled_shares > self.opening_available_shares:
            raise ValueError("filled shares cannot exceed observed opening liquidity")
        if self.side is OrderSide.SELL and self.filled_shares > self.sellable_shares_before:
            raise ValueError("sell fills cannot exceed pre-trade sellable shares")
        if self.status in {OrderStatus.FILLED, OrderStatus.PARTIAL}:
            if self.filled_shares <= 0:
                raise ValueError("filled/partial outcomes require positive filled shares")
            if self.execution_session_date is None or self.execution_price_cny is None:
                raise ValueError("filled outcomes require execution date and price")
            if self.filled_notional_cny != self.execution_price_cny * self.filled_shares:
                raise ValueError("filled notional must equal execution price times shares")
            if self.benchmark_open_price_cny is None:
                raise ValueError("filled outcomes require an opening benchmark")
            if self.participation_rate <= _ZERO:
                raise ValueError("filled outcomes require positive participation")
            if self.side is OrderSide.BUY:
                if (
                    self.inventory_sellable_from_session_date is None
                    or self.inventory_sellable_from_session_date
                    <= self.execution_session_date
                ):
                    raise ValueError(
                        "buy fills require a later inventory sellable session"
                    )
            elif self.inventory_sellable_from_session_date is not None:
                raise ValueError("sell fills cannot create a sellable inventory date")
            if self.side is OrderSide.BUY and (
                self.execution_price_cny < self.benchmark_open_price_cny
            ):
                raise ValueError("buy execution cannot improve on its opening benchmark")
            if self.side is OrderSide.SELL and (
                self.execution_price_cny > self.benchmark_open_price_cny
            ):
                raise ValueError("sell execution cannot improve on its opening benchmark")
            expected_slippage = (
                abs(self.execution_price_cny - self.benchmark_open_price_cny)
                * self.filled_shares
            )
            if self.slippage_cost_cny != expected_slippage:
                raise ValueError("slippage cost must reconcile to price impact times shares")
            if self.status is OrderStatus.FILLED:
                if self.filled_shares != self.requested_shares:
                    raise ValueError("FILLED requires all requested shares")
                if self.reasons != (OrderReason.EXECUTED,):
                    raise ValueError("FILLED requires the sole EXECUTED reason")
            elif self.filled_shares >= self.requested_shares:
                raise ValueError("PARTIAL requires fewer shares than requested")
            elif OrderReason.EXECUTED in self.reasons:
                raise ValueError("PARTIAL cannot carry the EXECUTED reason")
        else:
            if self.filled_shares != 0 or self.filled_notional_cny != _ZERO:
                raise ValueError("no-fill/blocked outcomes cannot contain a fill")
            if self.execution_price_cny is not None:
                raise ValueError("no-fill/blocked outcomes cannot contain an execution price")
            if self.fees.total_cny != _ZERO or self.slippage_cost_cny != _ZERO:
                raise ValueError("no-fill/blocked outcomes cannot contain costs")
            if self.participation_rate != _ZERO:
                raise ValueError("no-fill/blocked outcomes require zero participation")
            if OrderReason.EXECUTED in self.reasons:
                raise ValueError("no-fill/blocked outcomes cannot carry EXECUTED")
            if self.inventory_sellable_from_session_date is not None:
                raise ValueError("no-fill/blocked outcomes cannot create inventory")
        return self


class PositionSnapshot(_StrictModel):
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    total_shares: PositiveShares
    sellable_shares: NonNegativeShares
    close_price_cny: PositiveDecimal
    market_value_cny: NonNegativeDecimal
    stale_valuation: StrictBool

    @field_validator(
        "close_price_cny",
        "market_value_cny",
        mode="before",
    )
    @classmethod
    def require_decimals(cls, value: object, info: ValidationInfo) -> Decimal:
        return _explicit_decimal(value, field_name=info.field_name or "decimal field")

    @model_validator(mode="after")
    def validate_position_accounting(self) -> Self:
        if self.sellable_shares > self.total_shares:
            raise ValueError("sellable shares cannot exceed total shares")
        if self.market_value_cny != self.close_price_cny * self.total_shares:
            raise ValueError("position market value must equal price times shares")
        return self


class DailyPortfolioSnapshot(_StrictModel):
    schema_version: Literal["daily-portfolio-snapshot.v1"] = (
        "daily-portfolio-snapshot.v1"
    )
    session_date: date
    session_close_at: datetime
    cash_cny: NonNegativeDecimal
    positions: tuple[PositionSnapshot, ...]
    inventory_lots: tuple[InventoryLot, ...]
    market_value_cny: NonNegativeDecimal
    nav_cny: NonNegativeDecimal
    pretrade_nav_cny: NonNegativeDecimal
    gross_trade_notional_cny: NonNegativeDecimal
    gross_trade_turnover_rate: NonNegativeDecimal
    fees_cny: NonNegativeDecimal
    slippage_cost_cny: NonNegativeDecimal
    stale_valuation_symbols: tuple[str, ...]

    @field_validator("session_close_at", mode="before")
    @classmethod
    def normalize_session_close_at(cls, value: object) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError("session_close_at must be an explicit datetime")
        return _aware_utc(value, field_name="session_close_at")

    @field_validator(
        "cash_cny",
        "market_value_cny",
        "nav_cny",
        "pretrade_nav_cny",
        "gross_trade_notional_cny",
        "gross_trade_turnover_rate",
        "fees_cny",
        "slippage_cost_cny",
        mode="before",
    )
    @classmethod
    def require_decimals(cls, value: object, info: ValidationInfo) -> Decimal:
        return _explicit_decimal(value, field_name=info.field_name or "decimal field")

    @model_validator(mode="after")
    def validate_daily_accounting(self) -> Self:
        if self.session_close_at.astimezone(_SHANGHAI).date() != self.session_date:
            raise ValueError("session_close_at must fall on the local session_date")
        symbols = tuple(item.symbol for item in self.positions)
        if symbols != tuple(sorted(symbols)) or len(symbols) != len(set(symbols)):
            raise ValueError("daily positions must be sorted and unique by symbol")
        expected_market_value = sum(
            (item.market_value_cny for item in self.positions),
            start=_ZERO,
        )
        if self.market_value_cny != expected_market_value:
            raise ValueError("daily market value must equal the position sum")
        if self.nav_cny != self.cash_cny + self.market_value_cny:
            raise ValueError("daily NAV must equal cash plus market value")
        lot_ids = tuple(item.lot_id for item in self.inventory_lots)
        if len(lot_ids) != len(set(lot_ids)):
            raise ValueError("daily inventory lot IDs must be unique")
        expected_lot_order = tuple(
            sorted(
                self.inventory_lots,
                key=lambda item: (
                    item.symbol,
                    item.acquired_session_date,
                    item.lot_id,
                ),
            )
        )
        if self.inventory_lots != expected_lot_order:
            raise ValueError("daily inventory lots must be canonically sorted")
        lot_totals: dict[str, int] = {}
        sellable_totals: dict[str, int] = {}
        for lot in self.inventory_lots:
            if lot.acquired_session_date > self.session_date:
                raise ValueError("daily inventory cannot contain a future acquisition")
            lot_totals[lot.symbol] = lot_totals.get(lot.symbol, 0) + lot.quantity_shares
            if lot.sellable_from_session_date <= self.session_date:
                sellable_totals[lot.symbol] = (
                    sellable_totals.get(lot.symbol, 0) + lot.quantity_shares
                )
        position_totals = {item.symbol: item.total_shares for item in self.positions}
        position_sellable = {
            item.symbol: item.sellable_shares for item in self.positions
        }
        if lot_totals != position_totals:
            raise ValueError("daily inventory lots must reconcile to positions")
        if any(
            position_sellable[symbol] != sellable_totals.get(symbol, 0)
            for symbol in position_totals
        ):
            raise ValueError("daily sellable shares must reconcile to inventory lots")
        expected_turnover = (
            _ZERO
            if self.pretrade_nav_cny == _ZERO
            else self.gross_trade_notional_cny / self.pretrade_nav_cny
        )
        if self.gross_trade_turnover_rate != expected_turnover:
            raise ValueError("daily turnover must reconcile to pre-trade NAV")
        expected_stale = tuple(
            item.symbol for item in self.positions if item.stale_valuation
        )
        if self.stale_valuation_symbols != expected_stale:
            raise ValueError("stale valuation symbols must match stale positions")
        return self


class ReasonCount(_StrictModel):
    reason: OrderReason
    count: NonNegativeShares


class BacktestSummary(_StrictModel):
    schema_version: Literal["backtest-summary.v1"] = "backtest-summary.v1"
    initial_nav_cny: NonNegativeDecimal
    final_nav_cny: NonNegativeDecimal
    net_return: Decimal
    maximum_drawdown: Decimal
    cumulative_gross_trade_turnover: NonNegativeDecimal
    cumulative_one_way_turnover: NonNegativeDecimal
    requested_notional_cny: NonNegativeDecimal
    filled_notional_cny: NonNegativeDecimal
    requested_shares: NonNegativeShares
    filled_shares: NonNegativeShares
    fill_ratio: Fraction
    order_fill_ratio: Fraction
    unpriced_requested_order_count: NonNegativeShares
    total_fees_cny: NonNegativeDecimal
    total_slippage_cost_cny: NonNegativeDecimal
    capacity_limited_order_count: NonNegativeShares
    maximum_participation_rate: Fraction
    reason_counts: tuple[ReasonCount, ...]

    @field_validator(
        "initial_nav_cny",
        "final_nav_cny",
        "net_return",
        "maximum_drawdown",
        "cumulative_gross_trade_turnover",
        "cumulative_one_way_turnover",
        "requested_notional_cny",
        "filled_notional_cny",
        "fill_ratio",
        "order_fill_ratio",
        "total_fees_cny",
        "total_slippage_cost_cny",
        "maximum_participation_rate",
        mode="before",
    )
    @classmethod
    def require_decimals(cls, value: object, info: ValidationInfo) -> Decimal:
        return _explicit_decimal(value, field_name=info.field_name or "decimal field")

    @model_validator(mode="after")
    def validate_summary_identities(self) -> Self:
        if self.filled_shares > self.requested_shares:
            raise ValueError("filled shares cannot exceed requested shares")
        expected_fill = (
            _ZERO
            if self.requested_shares == 0
            else Decimal(self.filled_shares) / Decimal(self.requested_shares)
        )
        if self.fill_ratio != expected_fill:
            raise ValueError("fill_ratio must be the all-order share fill ratio")
        if self.cumulative_one_way_turnover != (
            self.cumulative_gross_trade_turnover / Decimal("2")
        ):
            raise ValueError("one-way turnover must equal half gross turnover")
        if self.maximum_drawdown > _ZERO:
            raise ValueError("maximum_drawdown cannot be positive")
        reasons = tuple(item.reason for item in self.reason_counts)
        if reasons != tuple(sorted(reasons, key=lambda item: item.value)):
            raise ValueError("reason_counts must be uniquely sorted by reason")
        if len(reasons) != len(set(reasons)):
            raise ValueError("reason_counts must contain unique reasons")
        return self


class BacktestResult(_StrictModel):
    schema_version: Literal["daily-backtest-result.v1"] = "daily-backtest-result.v1"
    engine_version: Literal["a-share-daily-event-simulator.v1"] = (
        "a-share-daily-event-simulator.v1"
    )
    execution_semantics: Literal["RESEARCH_SIMULATION_NO_ORDER_AUTHORITY"] = (
        "RESEARCH_SIMULATION_NO_ORDER_AUTHORITY"
    )
    execution_authorized: Literal[False] = False
    result_id: Annotated[str, Field(pattern=_SHA256.pattern)]
    request_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]
    replay_as_of: datetime
    policy: BacktestPolicy
    policy_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]
    input_mode: BacktestInputMode
    history_coverage_attested: StrictBool
    market_rule_coverage_attested: StrictBool
    security_event_coverage_attested: StrictBool
    session_negative_coverage_complete: StrictBool
    readiness: BacktestReadiness
    warnings: tuple[str, ...]
    orders: tuple[OrderOutcome, ...]
    daily: tuple[DailyPortfolioSnapshot, ...]
    summary: BacktestSummary
    final_state: PortfolioState
    data_lineage_reference: Annotated[str, Field(min_length=1)]

    @field_validator("replay_as_of", mode="before")
    @classmethod
    def normalize_replay_as_of(cls, value: object) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError("replay_as_of must be an explicit datetime")
        return _aware_utc(value, field_name="replay_as_of")

    @field_validator("data_lineage_reference")
    @classmethod
    def normalize_lineage_reference(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("data_lineage_reference must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_hashes(self) -> Self:
        if self.daily and self.final_state.state_as_of != self.daily[-1].session_close_at:
            raise ValueError("final state_as_of must equal the final session close")
        if self.final_state.state_as_of > self.replay_as_of:
            raise ValueError("final state_as_of cannot exceed result replay_as_of")
        if any(
            item.available_at > self.replay_as_of
            for item in self.final_state.valuation_marks
        ):
            raise ValueError("final valuation marks must be available by replay_as_of")
        if self.policy_sha256 != self.policy.policy_sha256:
            raise ValueError("policy_sha256 does not match policy")
        complete = (
            self.history_coverage_attested
            and self.market_rule_coverage_attested
            and self.security_event_coverage_attested
            and self.session_negative_coverage_complete
        )
        expected_readiness = (
            BacktestReadiness.SYNTHETIC_VALIDATED
            if self.input_mode is BacktestInputMode.SYNTHETIC_SCENARIO and complete
            else BacktestReadiness.RESEARCH_ONLY_DEGRADED
        )
        if self.readiness is not expected_readiness:
            raise ValueError("readiness does not match input mode and coverage evidence")
        expected_warnings = ["EXECUTION_AUTHORITY_FORBIDDEN"]
        if expected_readiness is BacktestReadiness.SYNTHETIC_VALIDATED:
            expected_warnings.append("SYNTHETIC_EVIDENCE_ONLY")
        else:
            expected_warnings.extend(
                (
                    "REAL_HISTORICAL_EXECUTION_COVERAGE_UNATTESTED",
                    "CORPORATE_ACTION_ACCOUNTING_NOT_PROMOTABLE_FROM_P3_V1",
                )
            )
            if not self.market_rule_coverage_attested:
                expected_warnings.append("MARKET_RULE_HISTORY_COVERAGE_UNATTESTED")
            if not self.security_event_coverage_attested:
                expected_warnings.append("SECURITY_EVENT_HISTORY_COVERAGE_UNATTESTED")
            if not self.history_coverage_attested:
                expected_warnings.append("HISTORY_COVERAGE_UNATTESTED")
            if not self.session_negative_coverage_complete:
                expected_warnings.append("SESSION_NEGATIVE_COVERAGE_INCOMPLETE")
        if self.warnings != tuple(expected_warnings):
            raise ValueError("warnings do not match readiness evidence")
        payload = self.model_dump(mode="python", exclude={"result_id"})
        if self.result_id != canonical_sha256("daily-backtest-result.v1", payload):
            raise ValueError("result_id does not match canonical result content")
        _validate_result_accounting(self)
        return self


def canonical_sha256(domain: str, value: object) -> str:
    """Hash one deterministic JSON value under an explicit domain separator."""

    payload = json.dumps(
        _canonical_json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(domain.encode("utf-8") + b"\0" + payload).hexdigest()


def _canonical_json_value(value: object) -> Any:
    if isinstance(value, BaseModel):
        return _canonical_json_value(value.model_dump(mode="python", exclude_none=False))
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("canonical JSON mappings require string keys")
        return {
            key: _canonical_json_value(item)
            for key, item in sorted(value.items())
        }
    if isinstance(value, (tuple, list)):
        return [_canonical_json_value(item) for item in value]
    if isinstance(value, Decimal):
        return _canonical_decimal_text(value)
    if isinstance(value, datetime):
        return _aware_utc(value, field_name="datetime").isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        if value.tzinfo is not None:
            raise TypeError("canonical JSON wall-clock times must be naive")
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise TypeError(f"unsupported canonical JSON value: {type(value).__name__}")


def _canonical_decimal_text(value: Decimal) -> str:
    """Return a context-free normalized coefficient/exponent representation."""

    if not value.is_finite():
        raise TypeError("canonical JSON decimals must be finite")
    sign, digit_tuple, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise TypeError("canonical JSON decimals require a finite exponent")
    digits = list(digit_tuple)
    if not digits or all(digit == 0 for digit in digits):
        return "0"
    while digits[-1] == 0:
        digits.pop()
        exponent += 1
    coefficient = "".join(str(digit) for digit in digits)
    prefix = "-" if sign else ""
    return f"{prefix}{coefficient}e{exponent}"


def _is_quantum_aligned(value: Decimal, quantum: Decimal) -> bool:
    with localcontext(BACKTEST_DECIMAL_CONTEXT):
        return value % quantum == _ZERO


def _round_to_quantum(value: Decimal, quantum: Decimal) -> Decimal:
    with localcontext(BACKTEST_DECIMAL_CONTEXT):
        units = (value / quantum).to_integral_value(rounding=ROUND_HALF_UP)
        rounded = units * quantum
        return _ZERO if rounded == _ZERO else rounded


def _replay_inventory_lots(
    prior_lots: tuple[InventoryLot, ...],
    outcomes: tuple[OrderOutcome, ...],
    *,
    session_date: date,
    quantum: Decimal,
) -> tuple[InventoryLot, ...]:
    """Apply the declared fills to immutable lots using the simulator's FIFO rules."""

    lots = list(prior_lots)
    for outcome in outcomes:
        sellable_before = sum(
            lot.quantity_shares
            for lot in lots
            if lot.symbol == outcome.symbol
            and lot.sellable_from_session_date <= session_date
        )
        if (
            outcome.filled_shares > 0
            and outcome.sellable_shares_before != sellable_before
        ):
            raise ValueError("order sellable-shares evidence does not reconcile to lots")
        if outcome.filled_shares == 0:
            continue
        if outcome.side is OrderSide.BUY:
            sellable_from = outcome.inventory_sellable_from_session_date
            if sellable_from is None:
                raise ValueError("buy fill lacks its inventory sellable session")
            lots.append(
                InventoryLot(
                    lot_id=canonical_sha256(
                        "backtest-inventory-lot.v1",
                        {
                            "order_id": outcome.order_id,
                            "session_date": session_date,
                            "shares": outcome.filled_shares,
                        },
                    ),
                    symbol=outcome.symbol,
                    quantity_shares=outcome.filled_shares,
                    acquired_session_date=session_date,
                    sellable_from_session_date=sellable_from,
                    book_cost_cny=_round_to_quantum(
                        outcome.filled_notional_cny + outcome.fees.total_cny,
                        quantum,
                    ),
                    source_event_id=outcome.order_id,
                )
            )
            continue

        remaining = outcome.filled_shares
        updated_lots: list[InventoryLot] = []
        for lot in sorted(
            lots,
            key=lambda item: (item.acquired_session_date, item.lot_id),
        ):
            if (
                remaining == 0
                or lot.symbol != outcome.symbol
                or lot.sellable_from_session_date > session_date
            ):
                updated_lots.append(lot)
                continue
            consumed = min(remaining, lot.quantity_shares)
            remaining_quantity = lot.quantity_shares - consumed
            remaining_cost = _round_to_quantum(
                (
                    _ZERO
                    if remaining_quantity == 0
                    else lot.book_cost_cny
                    * remaining_quantity
                    / lot.quantity_shares
                ),
                quantum,
            )
            if remaining_quantity > 0:
                updated_lots.append(
                    InventoryLot(
                    lot_id=lot.lot_id,
                    symbol=lot.symbol,
                    quantity_shares=remaining_quantity,
                    acquired_session_date=lot.acquired_session_date,
                    sellable_from_session_date=lot.sellable_from_session_date,
                    book_cost_cny=remaining_cost,
                    source_event_id=lot.source_event_id,
                    )
                )
            remaining -= consumed
        if remaining:
            raise ValueError("sell fill exceeds replayed T+1 inventory")
        lots = updated_lots

    return tuple(
        sorted(
            lots,
            key=lambda lot: (lot.symbol, lot.acquired_session_date, lot.lot_id),
        )
    )


def _validate_result_accounting(result: BacktestResult) -> None:
    with localcontext(BACKTEST_DECIMAL_CONTEXT):
        _validate_result_accounting_fixed(result)


def _validate_result_accounting_fixed(result: BacktestResult) -> None:
    """Recompute all result-level identities from the immutable detail rows."""

    daily_dates = tuple(item.session_date for item in result.daily)
    if not daily_dates or daily_dates != tuple(sorted(daily_dates)):
        raise ValueError("daily snapshots must be non-empty and strictly increasing")
    if len(daily_dates) != len(set(daily_dates)):
        raise ValueError("daily snapshots must be unique by session date")

    order_ids = tuple(item.order_id for item in result.orders)
    if len(order_ids) != len(set(order_ids)):
        raise ValueError("result order IDs must be unique")
    expected_ordering = tuple(
        sorted(
            result.orders,
            key=lambda item: (
                item.execution_session_date or date.max,
                0 if item.side is OrderSide.SELL else 1,
                item.symbol,
                item.order_id,
                item.signal_session_date,
            ),
        )
    )
    if result.orders != expected_ordering:
        raise ValueError("result orders must follow canonical execution order")
    if len(result.warnings) != len(set(result.warnings)):
        raise ValueError("result warnings must be unique")
    daily_date_set = set(daily_dates)
    if any(
        item.filled_shares > 0
        and item.execution_session_date not in daily_date_set
        for item in result.orders
    ):
        raise ValueError("every fill must reconcile to a daily snapshot")

    prior_cash: Decimal | None = None
    prior_positions: dict[str, int] | None = None
    prior_lots: tuple[InventoryLot, ...] | None = None
    quantum = result.policy.cash_quantum_cny
    for snapshot in result.daily:
        session_orders = tuple(
            item
            for item in result.orders
            if item.execution_session_date == snapshot.session_date
        )
        expected_notional = sum(
            (item.filled_notional_cny for item in session_orders),
            start=_ZERO,
        )
        expected_fees = sum(
            (item.fees.total_cny for item in session_orders),
            start=_ZERO,
        )
        expected_slippage = sum(
            (item.slippage_cost_cny for item in session_orders),
            start=_ZERO,
        )
        if snapshot.gross_trade_notional_cny != expected_notional:
            raise ValueError("daily trade notional does not reconcile to orders")
        if snapshot.fees_cny != expected_fees:
            raise ValueError("daily fees do not reconcile to orders")
        if snapshot.slippage_cost_cny != expected_slippage:
            raise ValueError("daily slippage does not reconcile to orders")

        observed_positions = {
            item.symbol: item.total_shares for item in snapshot.positions
        }
        if prior_cash is None or prior_positions is None or prior_lots is None:
            if any(item.filled_shares > 0 for item in session_orders):
                raise ValueError("the first supplied session cannot contain a fill")
        else:
            expected_cash = prior_cash
            expected_positions = dict(prior_positions)
            for outcome in session_orders:
                if outcome.filled_shares == 0:
                    continue
                if outcome.side is OrderSide.BUY:
                    expected_cash -= _round_to_quantum(
                        outcome.filled_notional_cny + outcome.fees.total_cny,
                        quantum,
                    )
                    expected_positions[outcome.symbol] = (
                        expected_positions.get(outcome.symbol, 0)
                        + outcome.filled_shares
                    )
                else:
                    expected_cash += _round_to_quantum(
                        outcome.filled_notional_cny - outcome.fees.total_cny,
                        quantum,
                    )
                    remaining = (
                        expected_positions.get(outcome.symbol, 0)
                        - outcome.filled_shares
                    )
                    if remaining < 0:
                        raise ValueError("sell fills create negative inventory")
                    if remaining == 0:
                        expected_positions.pop(outcome.symbol, None)
                    else:
                        expected_positions[outcome.symbol] = remaining
            if snapshot.cash_cny != expected_cash:
                raise ValueError("daily cash does not reconcile to filled orders")
            if observed_positions != expected_positions:
                raise ValueError("daily positions do not reconcile to filled orders")
            expected_lots = _replay_inventory_lots(
                prior_lots,
                session_orders,
                session_date=snapshot.session_date,
                quantum=quantum,
            )
            if snapshot.inventory_lots != expected_lots:
                raise ValueError("daily inventory lots do not reconcile to filled orders")
        if not _is_quantum_aligned(snapshot.cash_cny, quantum):
            raise ValueError("daily cash must align to the policy cash quantum")
        if any(
            not _is_quantum_aligned(item.book_cost_cny, quantum)
            for item in snapshot.inventory_lots
        ):
            raise ValueError("daily lot book costs must align to the policy cash quantum")
        prior_cash = snapshot.cash_cny
        prior_positions = observed_positions
        prior_lots = snapshot.inventory_lots

    summary = result.summary
    if summary.final_nav_cny != result.daily[-1].nav_cny:
        raise ValueError("summary final NAV must equal the final daily NAV")
    expected_return = (
        _ZERO
        if summary.initial_nav_cny == _ZERO
        else summary.final_nav_cny / summary.initial_nav_cny - _ONE
    )
    if summary.net_return != expected_return:
        raise ValueError("net return does not reconcile to initial and final NAV")
    peak = summary.initial_nav_cny
    expected_drawdown = _ZERO
    for snapshot in result.daily:
        peak = max(peak, snapshot.nav_cny)
        drawdown = _ZERO if peak == _ZERO else snapshot.nav_cny / peak - _ONE
        expected_drawdown = min(expected_drawdown, drawdown)
    if summary.maximum_drawdown != expected_drawdown:
        raise ValueError("maximum drawdown does not reconcile to the NAV path")

    requested_shares = sum(item.requested_shares for item in result.orders)
    filled_shares = sum(item.filled_shares for item in result.orders)
    if summary.requested_shares != requested_shares:
        raise ValueError("summary requested shares do not reconcile to orders")
    if summary.filled_shares != filled_shares:
        raise ValueError("summary filled shares do not reconcile to orders")
    expected_order_fill = (
        _ZERO
        if not result.orders
        else Decimal(sum(item.filled_shares > 0 for item in result.orders))
        / Decimal(len(result.orders))
    )
    if summary.order_fill_ratio != expected_order_fill:
        raise ValueError("order fill ratio does not reconcile to orders")
    unpriced = sum(item.benchmark_open_price_cny is None for item in result.orders)
    if summary.unpriced_requested_order_count != unpriced:
        raise ValueError("unpriced order count does not reconcile to orders")

    requested_notional = sum(
        (
            (item.benchmark_open_price_cny or _ZERO) * item.requested_shares
            for item in result.orders
        ),
        start=_ZERO,
    )
    filled_notional = sum(
        (item.filled_notional_cny for item in result.orders),
        start=_ZERO,
    )
    total_fees = sum(
        (item.fees.total_cny for item in result.orders),
        start=_ZERO,
    )
    total_slippage = sum(
        (item.slippage_cost_cny for item in result.orders),
        start=_ZERO,
    )
    if summary.requested_notional_cny != requested_notional:
        raise ValueError("summary requested notional does not reconcile to priced orders")
    if summary.filled_notional_cny != filled_notional:
        raise ValueError("summary filled notional does not reconcile to orders")
    if summary.total_fees_cny != total_fees:
        raise ValueError("summary fees do not reconcile to orders")
    if summary.total_slippage_cost_cny != total_slippage:
        raise ValueError("summary slippage does not reconcile to orders")

    expected_turnover = sum(
        (item.gross_trade_turnover_rate for item in result.daily),
        start=_ZERO,
    )
    if summary.cumulative_gross_trade_turnover != expected_turnover:
        raise ValueError("summary turnover does not reconcile to daily snapshots")
    expected_capacity_count = sum(
        OrderReason.CAPACITY_LIMITED in item.reasons for item in result.orders
    )
    if summary.capacity_limited_order_count != expected_capacity_count:
        raise ValueError("capacity-limited order count does not reconcile")
    expected_max_participation = max(
        (item.participation_rate for item in result.orders),
        default=_ZERO,
    )
    if summary.maximum_participation_rate != expected_max_participation:
        raise ValueError("maximum participation does not reconcile to orders")
    if expected_max_participation > result.policy.slippage_capacity.maximum_participation_rate:
        raise ValueError("a fill exceeds the policy maximum participation rate")

    reason_counts: dict[OrderReason, int] = {}
    for outcome in result.orders:
        for reason in outcome.reasons:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
    expected_reasons = tuple(
        ReasonCount(reason=reason, count=count)
        for reason, count in sorted(reason_counts.items(), key=lambda item: item[0].value)
    )
    if summary.reason_counts != expected_reasons:
        raise ValueError("reason counts do not reconcile to orders")

    if result.final_state.cash_cny != result.daily[-1].cash_cny:
        raise ValueError("final-state cash must equal final daily cash")
    if result.final_state.inventory_lots != result.daily[-1].inventory_lots:
        raise ValueError("final-state lots must equal final daily inventory lots")
    if not _is_quantum_aligned(result.final_state.cash_cny, quantum):
        raise ValueError("final-state cash must align to the policy cash quantum")
    if any(
        not _is_quantum_aligned(item.book_cost_cny, quantum)
        for item in result.final_state.inventory_lots
    ):
        raise ValueError("final-state book costs must align to the policy cash quantum")
    for outcome in result.orders:
        fee_components = (
            outcome.fees.broker_commission_cny,
            outcome.fees.transfer_fee_cny,
            outcome.fees.handling_fee_cny,
            outcome.fees.stamp_duty_cny,
        )
        if any(not _is_quantum_aligned(item, quantum) for item in fee_components):
            raise ValueError("fee components must align to the policy cash quantum")
    lot_quantities: dict[str, int] = {}
    for lot in result.final_state.inventory_lots:
        lot_quantities[lot.symbol] = lot_quantities.get(lot.symbol, 0) + lot.quantity_shares
    final_positions = {item.symbol: item for item in result.daily[-1].positions}
    if set(lot_quantities) != set(final_positions):
        raise ValueError("final-state symbols must equal final daily positions")
    if any(
        final_positions[symbol].total_shares != quantity
        for symbol, quantity in lot_quantities.items()
    ):
        raise ValueError("final-state quantities must equal final daily positions")
    marks = {item.symbol: item for item in result.final_state.valuation_marks}
    if any(
        marks[symbol].price_cny != position.close_price_cny
        for symbol, position in final_positions.items()
    ):
        raise ValueError("final-state marks must equal final daily close prices")


__all__ = [
    "BACKTEST_DECIMAL_CONTEXT",
    "MAX_SHARE_QUANTITY",
    "BacktestContractError",
    "BacktestInputMode",
    "BacktestPolicy",
    "BacktestReadiness",
    "BacktestRequest",
    "BacktestResult",
    "BacktestSessionInput",
    "BacktestSummary",
    "CloseOrderIntent",
    "DailyPortfolioSnapshot",
    "FeeBreakdown",
    "FeeScheduleRecord",
    "InventoryLot",
    "LiquidityCapacityEvidence",
    "OddLotSellPolicy",
    "OpeningExecutionEvidence",
    "OrderOutcome",
    "OrderReason",
    "OrderSide",
    "OrderStatus",
    "PortfolioState",
    "PositionSnapshot",
    "ReasonCount",
    "SlippageCapacityPolicy",
    "ValuationMark",
    "canonical_sha256",
    "require_backtest_input_decimal_bounds",
]
