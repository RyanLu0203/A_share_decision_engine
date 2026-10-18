"""Pure Decimal execution mathematics for the daily A-share simulator.

This module performs no I/O and never reads current-session liquidity when
estimating capacity or slippage.  Callers must provide the exact effective fee
history and a :class:`LiquidityCapacityEvidence` value whose as-of session
strictly predates the execution session.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_UP,
    Decimal,
    DecimalException,
    localcontext,
)
from functools import wraps

from pydantic import ValidationError

from ashare_decision_engine.backtest.contracts import (
    BACKTEST_DECIMAL_CONTEXT,
    MAX_SHARE_QUANTITY,
    BacktestContractError,
    FeeBreakdown,
    FeeScheduleRecord,
    LiquidityCapacityEvidence,
    OrderSide,
    SlippageCapacityPolicy,
    require_backtest_input_decimal_bounds,
)

_ZERO = Decimal("0")
_ONE = Decimal("1")


def _deterministic_decimal[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            with localcontext(BACKTEST_DECIMAL_CONTEXT):
                return function(*args, **kwargs)
        except DecimalException as error:
            raise BacktestContractError(
                "execution arithmetic exceeded the deterministic Decimal context"
            ) from error

    return wrapped


@_deterministic_decimal
def resolve_fee_schedule(
    history: Iterable[FeeScheduleRecord],
    session_date: date,
    decision_time: datetime,
) -> FeeScheduleRecord:
    """Resolve exactly one effective fee schedule visible at ``decision_time``.

    Effective intervals are half-open.  A future-known schedule is not allowed
    to leak into an earlier simulation cutoff; overlapping visible schedules
    are ambiguous and therefore fail closed.
    """

    if isinstance(history, (str, bytes)):
        raise BacktestContractError("fee schedule history must be an iterable of records")
    if type(session_date) is not date:
        raise BacktestContractError("session_date must be an exact date")
    cutoff = _aware_utc(decision_time, field_name="decision_time")
    try:
        materialized = tuple(history)
    except TypeError as error:
        raise BacktestContractError("fee schedule history must be iterable") from error

    canonical = tuple(_canonical_fee_schedule(record) for record in materialized)
    require_backtest_input_decimal_bounds(
        canonical,
        field_name="fee schedule history",
    )
    matches = tuple(
        record
        for record in canonical
        if record.is_effective_on(session_date) and record.available_at <= cutoff
    )
    if len(matches) != 1:
        raise BacktestContractError(
            "expected exactly one effective PIT-visible fee schedule for the session; "
            f"found {len(matches)}"
        )
    return matches[0]


@_deterministic_decimal
def calculate_fees(
    notional: Decimal,
    side: OrderSide,
    schedule: FeeScheduleRecord,
    cash_quantum: Decimal,
) -> FeeBreakdown:
    """Calculate and independently round every fee component.

    Positive trades apply the broker minimum after computing the proportional
    commission.  A zero-notional outcome incurs no fee, including no minimum
    commission.  Each component is rounded to an exact multiple of
    ``cash_quantum`` using ``ROUND_HALF_UP`` before the total is formed.
    """

    amount = _nonnegative_decimal(notional, field_name="notional")
    normalized_side = _order_side(side)
    canonical_schedule = _canonical_fee_schedule(schedule)
    quantum = _positive_decimal(cash_quantum, field_name="cash_quantum")
    require_backtest_input_decimal_bounds(
        (amount, canonical_schedule, quantum),
        field_name="fee policy input",
    )

    if amount == _ZERO:
        commission_raw = _ZERO
    else:
        commission_raw = max(
            amount * canonical_schedule.broker_commission_rate,
            canonical_schedule.minimum_broker_commission_cny,
        )

    if normalized_side is OrderSide.BUY:
        transfer_rate = canonical_schedule.buy_transfer_fee_rate
        handling_rate = canonical_schedule.buy_handling_fee_rate
        stamp_duty_rate = canonical_schedule.buy_stamp_duty_rate
    else:
        transfer_rate = canonical_schedule.sell_transfer_fee_rate
        handling_rate = canonical_schedule.sell_handling_fee_rate
        stamp_duty_rate = canonical_schedule.sell_stamp_duty_rate

    try:
        commission = _round_to_quantum(commission_raw, quantum=quantum)
        transfer = _round_to_quantum(amount * transfer_rate, quantum=quantum)
        handling = _round_to_quantum(amount * handling_rate, quantum=quantum)
        stamp_duty = _round_to_quantum(amount * stamp_duty_rate, quantum=quantum)
    except (DecimalException, OverflowError) as error:
        raise BacktestContractError("fee calculation exceeds the Decimal policy") from error

    return FeeBreakdown(
        broker_commission_cny=commission,
        transfer_fee_cny=transfer,
        handling_fee_cny=handling,
        stamp_duty_cny=stamp_duty,
        total_cny=commission + transfer + handling + stamp_duty,
    )


@_deterministic_decimal
def calculate_capacity_share_limit(
    evidence: LiquidityCapacityEvidence,
    benchmark_price: Decimal,
    policy: SlippageCapacityPolicy,
) -> int:
    """Return the lagged-amount capacity, floored to a whole share.

    Lot policy is intentionally applied by the caller.  Keeping this raw share
    ceiling preserves a legal full-position odd-lot sale without relaxing the
    whole-lot requirement for buys and ordinary sells.
    """

    canonical_evidence = _canonical_capacity_evidence(evidence)
    canonical_policy = _canonical_slippage_policy(policy)
    price = _positive_decimal(benchmark_price, field_name="benchmark_price")
    require_backtest_input_decimal_bounds(
        (canonical_evidence, canonical_policy, price),
        field_name="capacity input",
    )
    _require_matching_lookback(canonical_evidence, canonical_policy)

    try:
        with localcontext(BACKTEST_DECIMAL_CONTEXT):
            capacity_notional = (
                canonical_evidence.lagged_median_amount_cny
                * canonical_policy.maximum_participation_rate
            )
            raw_shares = capacity_notional / price
            capacity = raw_shares.to_integral_value(rounding=ROUND_FLOOR)
    except (DecimalException, OverflowError) as error:
        raise BacktestContractError("capacity calculation exceeds the Decimal policy") from error
    if not capacity.is_finite() or capacity < _ZERO:
        raise BacktestContractError("capacity calculation produced an invalid share quantity")
    if capacity > MAX_SHARE_QUANTITY:
        raise BacktestContractError("capacity exceeds the supported share quantity")
    try:
        return int(capacity)
    except (OverflowError, ValueError) as error:
        raise BacktestContractError("capacity cannot be represented as an integer") from error


@_deterministic_decimal
def calculate_capacity_shares(
    evidence: LiquidityCapacityEvidence,
    benchmark_price: Decimal,
    lot_size: int,
    policy: SlippageCapacityPolicy,
) -> int:
    """Return the lagged-amount capacity, floored to a whole trading lot."""

    normalized_lot_size = _positive_int(lot_size, field_name="lot_size")
    share_limit = calculate_capacity_share_limit(evidence, benchmark_price, policy)
    return share_limit // normalized_lot_size * normalized_lot_size


@_deterministic_decimal
def calculate_slippage_price(
    benchmark_price: Decimal,
    side: OrderSide,
    evidence: LiquidityCapacityEvidence,
    participation_rate: Decimal,
    tick_size: Decimal,
    policy: SlippageCapacityPolicy,
) -> Decimal:
    """Apply capped lagged-evidence slippage and adverse-direction tick rounding.

    Buys round upward to the next tick and sells round downward.  The function
    rejects participation above the policy maximum instead of silently clipping
    it, because clipping would conceal an invalid execution request.
    """

    price = _positive_decimal(benchmark_price, field_name="benchmark_price")
    normalized_side = _order_side(side)
    canonical_evidence = _canonical_capacity_evidence(evidence)
    participation = _fraction(participation_rate, field_name="participation_rate")
    tick = _positive_decimal(tick_size, field_name="tick_size")
    canonical_policy = _canonical_slippage_policy(policy)
    require_backtest_input_decimal_bounds(
        (price, canonical_evidence, participation, tick, canonical_policy),
        field_name="slippage input",
    )
    _require_matching_lookback(canonical_evidence, canonical_policy)
    if participation > canonical_policy.maximum_participation_rate:
        raise BacktestContractError(
            "participation_rate cannot exceed policy maximum_participation_rate"
        )

    try:
        with localcontext(BACKTEST_DECIMAL_CONTEXT):
            raw_rate = (
                canonical_policy.base_slippage_rate
                + canonical_policy.volatility_coefficient
                * canonical_evidence.annualized_volatility
                + canonical_policy.participation_coefficient * participation
            )
            slippage_rate = min(raw_rate, canonical_policy.maximum_slippage_rate)
            multiplier = (
                _ONE + slippage_rate
                if normalized_side is OrderSide.BUY
                else _ONE - slippage_rate
            )
            raw_price = price * multiplier
            rounded_price = _round_to_tick(
                raw_price,
                tick_size=tick,
                rounding=(
                    ROUND_CEILING if normalized_side is OrderSide.BUY else ROUND_FLOOR
                ),
            )
    except (DecimalException, OverflowError) as error:
        raise BacktestContractError("slippage calculation exceeds the Decimal policy") from error
    if not rounded_price.is_finite() or rounded_price <= _ZERO:
        raise BacktestContractError("slippage calculation produced a non-positive price")
    return rounded_price


def _canonical_fee_schedule(value: object) -> FeeScheduleRecord:
    if type(value) is not FeeScheduleRecord:
        raise BacktestContractError("fee schedule history contains a non-canonical record")
    try:
        return FeeScheduleRecord.model_validate(
            value.model_dump(mode="python", exclude_none=False, warnings=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as error:
        raise BacktestContractError("fee schedule failed defensive validation") from error


def _canonical_capacity_evidence(value: object) -> LiquidityCapacityEvidence:
    if type(value) is not LiquidityCapacityEvidence:
        raise BacktestContractError("evidence must be LiquidityCapacityEvidence")
    try:
        return LiquidityCapacityEvidence.model_validate(
            value.model_dump(mode="python", exclude_none=False, warnings=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as error:
        raise BacktestContractError("capacity evidence failed defensive validation") from error


def _canonical_slippage_policy(value: object) -> SlippageCapacityPolicy:
    if type(value) is not SlippageCapacityPolicy:
        raise BacktestContractError("policy must be SlippageCapacityPolicy")
    try:
        return SlippageCapacityPolicy.model_validate(
            value.model_dump(mode="python", exclude_none=False, warnings=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as error:
        raise BacktestContractError("slippage/capacity policy failed defensive validation") from error


def _require_matching_lookback(
    evidence: LiquidityCapacityEvidence,
    policy: SlippageCapacityPolicy,
) -> None:
    if evidence.lookback_sessions != policy.capacity_lookback_sessions:
        raise BacktestContractError(
            "capacity evidence lookback_sessions must match the policy"
        )


def _aware_utc(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise BacktestContractError(f"{field_name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _order_side(value: object) -> OrderSide:
    if type(value) is not OrderSide:
        raise BacktestContractError("side must be an OrderSide")
    return value


def _positive_int(value: object, *, field_name: str) -> int:
    if type(value) is not int or value <= 0:
        raise BacktestContractError(f"{field_name} must be a strict positive integer")
    return value


def _positive_decimal(value: object, *, field_name: str) -> Decimal:
    normalized = _finite_decimal(value, field_name=field_name)
    if normalized <= _ZERO:
        raise BacktestContractError(f"{field_name} must be positive")
    return normalized


def _nonnegative_decimal(value: object, *, field_name: str) -> Decimal:
    normalized = _finite_decimal(value, field_name=field_name)
    if normalized < _ZERO:
        raise BacktestContractError(f"{field_name} must be non-negative")
    return normalized


def _fraction(value: object, *, field_name: str) -> Decimal:
    normalized = _finite_decimal(value, field_name=field_name)
    if not _ZERO <= normalized <= _ONE:
        raise BacktestContractError(f"{field_name} must be between zero and one")
    return normalized


def _finite_decimal(value: object, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise BacktestContractError(f"{field_name} must be an explicit Decimal")
    if not value.is_finite():
        raise BacktestContractError(f"{field_name} must be finite")
    return value


def _round_to_quantum(value: Decimal, *, quantum: Decimal) -> Decimal:
    with localcontext(BACKTEST_DECIMAL_CONTEXT):
        units = (value / quantum).to_integral_value(rounding=ROUND_HALF_UP)
        rounded = units * quantum
    return _ZERO if rounded == _ZERO else rounded


def _round_to_tick(
    value: Decimal,
    *,
    tick_size: Decimal,
    rounding: str,
) -> Decimal:
    units = (value / tick_size).to_integral_value(rounding=rounding)
    return units * tick_size


__all__ = [
    "calculate_capacity_share_limit",
    "calculate_capacity_shares",
    "calculate_fees",
    "calculate_slippage_price",
    "resolve_fee_schedule",
]
