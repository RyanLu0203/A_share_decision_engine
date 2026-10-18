"""Deterministic event-driven daily simulator for A-share execution research."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_HALF_UP,
    Decimal,
    DecimalException,
    localcontext,
)
from itertools import pairwise
from typing import Final
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from ashare_decision_engine.backtest.contracts import (
    BACKTEST_DECIMAL_CONTEXT,
    BacktestContractError,
    BacktestInputMode,
    BacktestReadiness,
    BacktestRequest,
    BacktestResult,
    BacktestSessionInput,
    BacktestSummary,
    CloseOrderIntent,
    DailyPortfolioSnapshot,
    FeeBreakdown,
    FeeScheduleRecord,
    InventoryLot,
    LiquidityCapacityEvidence,
    OpeningExecutionEvidence,
    OrderOutcome,
    OrderReason,
    OrderSide,
    OrderStatus,
    PortfolioState,
    PositionSnapshot,
    ReasonCount,
    ValuationMark,
    canonical_sha256,
)
from ashare_decision_engine.backtest.execution import (
    calculate_capacity_share_limit,
    calculate_fees,
    calculate_slippage_price,
    resolve_fee_schedule,
)
from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.market_data import (
    DailyBarRecord,
    SuspensionRecord,
    SuspensionState,
)
from ashare_decision_engine.data.market_rules import (
    ResolvedDailyPriceLimit,
    resolve_daily_price_limit,
    validate_market_rule_history,
    validate_security_trading_event_history,
)
from ashare_decision_engine.data.quality import DataQualityError
from ashare_decision_engine.data.security_master import (
    ListingStatus,
    SecurityMasterRecord,
    validate_security_master_history,
)
from ashare_decision_engine.data.trading_calendar import TradingSessionRecord

_ZERO: Final = Decimal("0")
_ONE: Final = Decimal("1")
_PARTICIPATION_QUANTUM: Final = Decimal("1e-24")
_SHANGHAI: Final = ZoneInfo("Asia/Shanghai")


@dataclass
class _MutableLot:
    lot_id: str
    symbol: str
    quantity_shares: int
    acquired_session_date: date
    sellable_from_session_date: date
    book_cost_cny: Decimal
    source_event_id: str

    @classmethod
    def from_contract(cls, lot: InventoryLot) -> _MutableLot:
        return cls(
            lot_id=lot.lot_id,
            symbol=lot.symbol,
            quantity_shares=lot.quantity_shares,
            acquired_session_date=lot.acquired_session_date,
            sellable_from_session_date=lot.sellable_from_session_date,
            book_cost_cny=lot.book_cost_cny,
            source_event_id=lot.source_event_id,
        )

    def to_contract(self) -> InventoryLot:
        return InventoryLot(
            lot_id=self.lot_id,
            symbol=self.symbol,
            quantity_shares=self.quantity_shares,
            acquired_session_date=self.acquired_session_date,
            sellable_from_session_date=self.sellable_from_session_date,
            book_cost_cny=self.book_cost_cny,
            source_event_id=self.source_event_id,
        )


@dataclass
class _State:
    cash_cny: Decimal
    lots: list[_MutableLot]
    marks: dict[str, ValuationMark]


def simulate_daily_backtest(request: BacktestRequest) -> BacktestResult:
    """Run one pure close-signal/next-open simulation with deterministic ordering.

    The function performs no I/O and never fetches missing evidence.  Real-data
    modes are intentionally research-only in v1 even when a caller supplies all
    mechanics, because repository-wide historical coverage and corporate-action
    accounting are not yet independently attested.
    """

    try:
        with localcontext(BACKTEST_DECIMAL_CONTEXT):
            return _simulate_daily_backtest_fixed(request)
    except DecimalException as error:
        raise BacktestContractError(
            "backtest arithmetic exceeded the deterministic Decimal context"
        ) from error
    except ValidationError as error:
        raise BacktestContractError(
            "backtest produced an invalid internal contract"
        ) from error


def _simulate_daily_backtest_fixed(request: BacktestRequest) -> BacktestResult:
    request = _canonical_request(request)
    _validate_reference_histories(request)
    state = _initial_state(request)
    initial_nav = _initial_nav(state)
    scheduled, early_outcomes = _schedule_signals(request)
    outcomes: list[OrderOutcome] = list(early_outcomes)
    daily: list[DailyPortfolioSnapshot] = []

    for session in request.sessions:
        session_orders = sorted(
            scheduled.get(session.session_date, ()),
            key=lambda item: (
                0 if item.side is OrderSide.SELL else 1,
                item.symbol,
                item.order_id,
            ),
        )
        pretrade_nav = _pretrade_nav(request, state, session)
        first_outcome_index = len(outcomes)
        for intent in session_orders:
            outcome = _execute_order(request, session, intent, state)
            outcomes.append(outcome)

        session_outcomes = tuple(outcomes[first_outcome_index:])
        daily.append(
            _close_session(
                request,
                state,
                session,
                session_outcomes,
                pretrade_nav=pretrade_nav,
            )
        )

    ordered_outcomes = tuple(
        sorted(
            outcomes,
            key=lambda item: (
                item.execution_session_date or date.max,
                0 if item.side is OrderSide.SELL else 1,
                item.symbol,
                item.order_id,
                item.signal_session_date,
            ),
        )
    )
    final_state = _final_state(state, state_as_of=daily[-1].session_close_at)
    summary = _summarize(
        initial_nav=initial_nav,
        daily=tuple(daily),
        outcomes=ordered_outcomes,
    )
    readiness, warnings = _readiness(request)
    session_negative_coverage_complete = _session_negative_coverage_complete(request)
    payload = {
        "schema_version": "daily-backtest-result.v1",
        "engine_version": "a-share-daily-event-simulator.v1",
        "execution_semantics": "RESEARCH_SIMULATION_NO_ORDER_AUTHORITY",
        "execution_authorized": False,
        "request_sha256": request.request_sha256,
        "replay_as_of": request.replay_as_of,
        "policy": request.policy,
        "policy_sha256": request.policy.policy_sha256,
        "input_mode": request.input_mode,
        "history_coverage_attested": request.history_coverage_attested,
        "market_rule_coverage_attested": request.market_rule_coverage_attested,
        "security_event_coverage_attested": request.security_event_coverage_attested,
        "session_negative_coverage_complete": session_negative_coverage_complete,
        "readiness": readiness,
        "warnings": warnings,
        "orders": ordered_outcomes,
        "daily": tuple(daily),
        "summary": summary,
        "final_state": final_state,
        "data_lineage_reference": request.data_lineage_reference,
    }
    result_id = canonical_sha256("daily-backtest-result.v1", payload)
    return BacktestResult(
        result_id=result_id,
        request_sha256=request.request_sha256,
        replay_as_of=request.replay_as_of,
        policy=request.policy,
        policy_sha256=request.policy.policy_sha256,
        input_mode=request.input_mode,
        history_coverage_attested=request.history_coverage_attested,
        market_rule_coverage_attested=request.market_rule_coverage_attested,
        security_event_coverage_attested=request.security_event_coverage_attested,
        session_negative_coverage_complete=session_negative_coverage_complete,
        readiness=readiness,
        warnings=warnings,
        orders=ordered_outcomes,
        daily=tuple(daily),
        summary=summary,
        final_state=final_state,
        data_lineage_reference=request.data_lineage_reference,
    )


def _canonical_request(value: object) -> BacktestRequest:
    if type(value) is not BacktestRequest:
        raise TypeError("request must be a BacktestRequest")
    try:
        return BacktestRequest.model_validate(
            value.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as error:
        raise BacktestContractError("backtest request failed defensive validation") from error


def _validate_reference_histories(request: BacktestRequest) -> None:
    validate_security_master_history(request.security_history).raise_for_errors()
    if request.market_rule_history:
        validate_market_rule_history(request.market_rule_history).raise_for_errors()
    if request.security_event_history:
        validate_security_trading_event_history(
            request.security_event_history
        ).raise_for_errors()

    for index, security_record in enumerate(request.security_history):
        _require_pit_within_replay(
            f"security_history[{index}]",
            security_record.pit,
            request.replay_as_of,
        )
    for index, rule_record in enumerate(request.market_rule_history):
        _require_pit_within_replay(
            f"market_rule_history[{index}]",
            rule_record.pit,
            request.replay_as_of,
        )
    for index, event_record in enumerate(request.security_event_history):
        _require_pit_within_replay(
            f"security_event_history[{index}]",
            event_record.pit,
            request.replay_as_of,
        )
    if any(item.generated_at > request.replay_as_of for item in request.signals):
        raise BacktestContractError("signals cannot be generated after replay_as_of")

    ordered_fees = sorted(
        request.fee_schedule_history,
        key=lambda item: (item.effective_from, item.schedule_id),
    )
    for index, current in enumerate(ordered_fees):
        if current.available_at > request.replay_as_of:
            raise BacktestContractError("fee schedules must be available by replay_as_of")
        for following in ordered_fees[index + 1 :]:
            if current.effective_to is None or following.effective_from < current.effective_to:
                raise BacktestContractError("fee schedule effective intervals must not overlap")
            break

    calendars_by_exchange: dict[object, list[TradingSessionRecord]] = defaultdict(list)
    for session in request.sessions:
        suspensions = {item.symbol: item for item in session.suspensions}
        bars = {item.symbol: item for item in session.bars}

        for session_calendar in session.calendars:
            _require_pit_within_replay(
                f"calendar {session_calendar.exchange.value}/{session_calendar.session_date}",
                session_calendar.pit,
                request.replay_as_of,
            )
            if session_calendar.is_open:
                if session_calendar.open_time is None:
                    raise BacktestContractError("open calendar rows require open_time")
                session_open = _session_timestamp(
                    session_calendar.session_date,
                    session_calendar.open_time,
                )
                if not session_calendar.pit.is_available_by(session_open):
                    raise BacktestContractError(
                        "open-session calendar evidence must be available by the open"
                    )
                calendars_by_exchange[session_calendar.exchange].append(session_calendar)

        for daily_bar in session.bars:
            _require_pit_within_replay(
                f"daily bar {daily_bar.symbol}/{daily_bar.trade_date}",
                daily_bar.pit,
                request.replay_as_of,
            )
            bar_calendar = _calendar_for_exchange(session, daily_bar.exchange)
            if bar_calendar is None or not bar_calendar.is_open:
                raise BacktestContractError(
                    f"daily bar {daily_bar.symbol}/{daily_bar.trade_date} lacks an open exchange calendar"
                )
            bar_suspension = suspensions.get(daily_bar.symbol)
            if (
                bar_suspension is not None
                and bar_suspension.state is SuspensionState.FULL_DAY_SUSPENSION
            ):
                raise BacktestContractError(
                    f"full-day suspension conflicts with daily bar for {daily_bar.symbol}"
                )

        for suspension_record in session.suspensions:
            _require_pit_within_replay(
                f"suspension {suspension_record.symbol}/{suspension_record.trade_date}",
                suspension_record.pit,
                request.replay_as_of,
            )

        for capacity_record in session.capacity_evidence:
            if capacity_record.available_at > request.replay_as_of:
                raise BacktestContractError(
                    "capacity evidence must be available by replay_as_of"
                )

        for opening_record in session.opening_execution_evidence:
            if opening_record.available_at > request.replay_as_of:
                raise BacktestContractError(
                    "opening execution evidence must be available by replay_as_of"
                )
            opening_bar = bars.get(opening_record.symbol)
            if opening_bar is None:
                raise BacktestContractError(
                    "opening execution evidence requires a matching daily bar"
                )
            if opening_record.benchmark_open_price_cny != opening_bar.open:
                raise BacktestContractError(
                    "opening execution benchmark must equal the canonical daily open"
                )
            opening_calendar = _calendar_for_exchange(
                session,
                opening_bar.exchange,
            )
            if (
                opening_calendar is None
                or not opening_calendar.is_open
                or opening_calendar.open_time is None
            ):
                raise BacktestContractError(
                    "opening execution evidence requires an open exchange calendar"
                )
            official_open = _session_timestamp(
                session.session_date,
                opening_calendar.open_time,
            )
            if (
                opening_record.observation_window_end_at > official_open
                or opening_record.observation_window_start_at
                < official_open - timedelta(minutes=30)
            ):
                raise BacktestContractError(
                    "opening execution evidence must lie in the pre-open auction window"
                )
            if (
                opening_record.minimum_execution_price_cny < opening_bar.low
                or opening_record.maximum_execution_price_cny > opening_bar.high
            ):
                raise BacktestContractError(
                    "opening execution envelope must lie inside the daily price range"
                )
            if (
                opening_record.buy_available_shares > opening_bar.volume_shares
                or opening_record.sell_available_shares > opening_bar.volume_shares
            ):
                raise BacktestContractError(
                    "opening executable shares cannot exceed full-day market volume"
                )

    for exchange_calendars in calendars_by_exchange.values():
        ordered_calendars = sorted(
            exchange_calendars,
            key=lambda item: item.session_date,
        )
        for previous_calendar, current_calendar in pairwise(ordered_calendars):
            if (
                previous_calendar.next_open_session != current_calendar.session_date
                or current_calendar.previous_open_session
                != previous_calendar.session_date
            ):
                raise BacktestContractError(
                    "supplied open-session calendar links are not a contiguous chain"
                )


def _require_pit_within_replay(
    label: str,
    pit: PITMetadata,
    replay_as_of: datetime,
) -> None:
    if pit.available_at is None:
        raise BacktestContractError(f"{label} has no conservative available_at")
    clocks = (
        pit.event_time,
        pit.available_at,
        pit.observed_at,
        pit.ingested_at,
        pit.source_updated_at,
    )
    if any(value is not None and value > replay_as_of for value in clocks):
        raise BacktestContractError(f"{label} contains evidence after replay_as_of")


def _session_timestamp(session_date: date, clock: time) -> datetime:
    return datetime.combine(session_date, clock, tzinfo=_SHANGHAI).astimezone(UTC)


def _initial_state(request: BacktestRequest) -> _State:
    return _State(
        cash_cny=request.initial_state.cash_cny,
        lots=[_MutableLot.from_contract(item) for item in request.initial_state.inventory_lots],
        marks={item.symbol: item for item in request.initial_state.valuation_marks},
    )


def _initial_nav(state: _State) -> Decimal:
    total = state.cash_cny
    quantities = _position_quantities(state)
    for symbol, quantity in quantities.items():
        mark = state.marks.get(symbol)
        if mark is None:
            raise BacktestContractError(
                f"initial position {symbol} requires an explicit valuation mark"
            )
        total += mark.price_cny * quantity
    return total


def _schedule_signals(
    request: BacktestRequest,
) -> tuple[dict[date, list[CloseOrderIntent]], tuple[OrderOutcome, ...]]:
    sessions_by_date = {item.session_date: item for item in request.sessions}
    scheduled: dict[date, list[CloseOrderIntent]] = defaultdict(list)
    early: list[OrderOutcome] = []
    for intent in request.signals:
        signal_session = sessions_by_date.get(intent.signal_session_date)
        if signal_session is None:
            early.append(_empty_outcome(intent, None, OrderReason.NO_NEXT_OPEN_SESSION))
            continue
        try:
            security = _security_at(
                request.security_history,
                symbol=intent.symbol,
                session_date=intent.signal_session_date,
                decision_time=intent.generated_at,
            )
        except BacktestContractError:
            early.append(_empty_outcome(intent, None, OrderReason.SECURITY_NOT_TRADABLE))
            continue
        calendar = _calendar_for_exchange(signal_session, security.exchange)
        if calendar is None or not calendar.is_open or calendar.next_open_session is None:
            early.append(_empty_outcome(intent, None, OrderReason.NO_NEXT_OPEN_SESSION))
            continue
        if calendar.close_time is None:
            early.append(_empty_outcome(intent, None, OrderReason.INVALID_SIGNAL_TIME))
            continue
        close_time = datetime.combine(
            intent.signal_session_date,
            calendar.close_time,
            tzinfo=_SHANGHAI,
        ).astimezone(UTC)
        if intent.generated_at < close_time:
            early.append(_empty_outcome(intent, None, OrderReason.INVALID_SIGNAL_TIME))
            continue
        if calendar.next_open_session not in sessions_by_date:
            early.append(
                _empty_outcome(intent, calendar.next_open_session, OrderReason.NO_NEXT_OPEN_SESSION)
            )
            continue
        scheduled[calendar.next_open_session].append(intent)
    return scheduled, tuple(early)


def _execute_order(
    request: BacktestRequest,
    session: BacktestSessionInput,
    intent: CloseOrderIntent,
    state: _State,
) -> OrderOutcome:
    session_date = session.session_date
    try:
        signal_security = _security_at(
            request.security_history,
            symbol=intent.symbol,
            session_date=intent.signal_session_date,
            decision_time=intent.generated_at,
        )
    except BacktestContractError:
        return _empty_outcome(intent, session_date, OrderReason.SECURITY_NOT_TRADABLE)
    calendar = _calendar_for_exchange(session, signal_security.exchange)
    if calendar is None or not calendar.is_open or calendar.open_time is None:
        return _empty_outcome(intent, session_date, OrderReason.MARKET_EVIDENCE_UNKNOWN)
    execution_time = datetime.combine(
        session_date,
        calendar.open_time,
        tzinfo=_SHANGHAI,
    ).astimezone(UTC)
    try:
        security = _security_at(
            request.security_history,
            symbol=intent.symbol,
            session_date=session_date,
            decision_time=execution_time,
        )
    except BacktestContractError:
        return _empty_outcome(intent, session_date, OrderReason.SECURITY_NOT_TRADABLE)
    if security.exchange is not signal_security.exchange:
        return _empty_outcome(intent, session_date, OrderReason.SECURITY_NOT_TRADABLE)

    if not session.corporate_action_coverage_complete:
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.CORPORATE_ACTION_EVIDENCE_UNKNOWN,
        )
    if intent.symbol in session.unresolved_corporate_action_symbols:
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.UNSUPPORTED_CORPORATE_ACTION,
        )
    if not session.suspension_coverage_complete:
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.SUSPENSION_EVIDENCE_UNKNOWN,
        )
    suspension = _suspension_for_symbol(session, intent.symbol)
    if suspension is not None:
        if suspension.state is SuspensionState.FULL_DAY_SUSPENSION:
            if not suspension.pit.is_available_by(execution_time):
                return _empty_outcome(
                    intent,
                    session_date,
                    OrderReason.SUSPENSION_EVIDENCE_UNKNOWN,
                )
            return _empty_outcome(intent, session_date, OrderReason.FULL_DAY_SUSPENSION)
        if (
            suspension.state is SuspensionState.INTRADAY_SUSPENSION
            and suspension.intraday_window is not None
            and suspension.intraday_window.start_time <= calendar.open_time
            < suspension.intraday_window.end_time
        ):
            if not suspension.pit.is_available_by(execution_time):
                return _empty_outcome(
                    intent,
                    session_date,
                    OrderReason.SUSPENSION_EVIDENCE_UNKNOWN,
                )
            return _empty_outcome(intent, session_date, OrderReason.OPEN_SUSPENSION)

    bar = _bar_for_symbol(session, intent.symbol)
    if bar is None:
        return _empty_outcome(intent, session_date, OrderReason.MARKET_EVIDENCE_UNKNOWN)
    if bar.volume_shares == 0:
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.ZERO_MARKET_VOLUME,
            benchmark=bar.open,
        )
    capacity = _capacity_for_symbol(session, intent.symbol)
    prior_close = _prior_exchange_close(request, calendar)
    if capacity is None or (
        capacity.lookback_sessions
        != request.policy.slippage_capacity.capacity_lookback_sessions
        or capacity.as_of_session_date != calendar.previous_open_session
        or prior_close is None
        or capacity.available_at < prior_close
        or capacity.available_at > intent.generated_at
    ):
        return _empty_outcome(intent, session_date, OrderReason.MARKET_EVIDENCE_UNKNOWN)
    opening_evidence = _opening_evidence_for_symbol(session, intent.symbol)
    if opening_evidence is None:
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.OPENING_EXECUTION_EVIDENCE_UNKNOWN,
            benchmark=bar.open,
        )
    opening_available_shares = (
        opening_evidence.buy_available_shares
        if intent.side is OrderSide.BUY
        else opening_evidence.sell_available_shares
    )
    if opening_available_shares == 0:
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.OPENING_LIQUIDITY_LIMITED,
            benchmark=bar.open,
            opening_available=0,
        )
    if not request.market_rule_coverage_attested or not (
        request.security_event_coverage_attested
    ):
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.PRICE_LIMIT_RULE_UNAVAILABLE,
        )
    try:
        price_limit = resolve_daily_price_limit(
            session_date,
            security,
            request.market_rule_history,
            request.security_event_history,
            execution_time,
            bar.pre_close,
        )
    except (DataQualityError, ValueError):
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.PRICE_LIMIT_RULE_UNAVAILABLE,
        )
    if not _bar_within_price_limit(bar, price_limit):
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.MARKET_EVIDENCE_UNKNOWN,
            benchmark=bar.open,
        )
    if not all(
        _is_tick_aligned(price, price_limit.matched_rule.tick_size)
        for price in (
            opening_evidence.benchmark_open_price_cny,
            opening_evidence.minimum_execution_price_cny,
            opening_evidence.maximum_execution_price_cny,
        )
    ):
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.OPENING_EXECUTION_EVIDENCE_UNKNOWN,
            benchmark=bar.open,
        )
    adverse_reason = _adverse_limit_reason(intent.side, bar, price_limit)
    if adverse_reason is not None:
        return _empty_outcome(
            intent,
            session_date,
            adverse_reason,
            benchmark=bar.open,
        )
    try:
        fees = resolve_fee_schedule(
            request.fee_schedule_history,
            session_date,
            execution_time,
        )
    except BacktestContractError:
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.FEE_SCHEDULE_UNAVAILABLE,
            benchmark=bar.open,
        )

    capacity_shares = calculate_capacity_share_limit(
        capacity,
        bar.open,
        request.policy.slippage_capacity,
    )
    total_position = _total_position(state, intent.symbol)
    sellable = _sellable_position(state, intent.symbol, session_date)
    eligible, reasons = _eligible_quantity(
            intent,
            lot_size=security.lot_size,
            total_position=total_position,
            sellable_position=sellable,
            capacity_shares=capacity_shares,
            opening_available_shares=opening_available_shares,
            odd_lot_full_position=(
            request.policy.odd_lot_sell_policy.value == "FULL_POSITION_ONLY"
        ),
    )
    if eligible == 0:
        reason = reasons[0] if reasons else OrderReason.CAPACITY_LIMITED
        return _empty_outcome(
            intent,
            session_date,
            reason,
            benchmark=bar.open,
            sellable=sellable,
            capacity=capacity_shares,
            opening_available=opening_available_shares,
        )

    fitted_capacity = _fit_to_actual_capacity(
        eligible,
        lot_size=security.lot_size,
        benchmark=bar.open,
        side=intent.side,
        capacity=capacity,
        tick_size=price_limit.matched_rule.tick_size,
        minimum_price=price_limit.matched_rule.minimum_price,
        request=request,
    )
    if fitted_capacity < eligible:
        reasons.append(OrderReason.CAPACITY_LIMITED)
        eligible = fitted_capacity
    if eligible == 0:
        probe_shares = (
            min(intent.quantity_shares, security.lot_size)
            if intent.quantity_shares % security.lot_size == 0
            else intent.quantity_shares
        )
        try:
            probe_price = calculate_slippage_price(
                bar.open,
                intent.side,
                capacity,
                _participation_rate(
                    probe_shares,
                    bar.open,
                    capacity.lagged_median_amount_cny,
                ),
                price_limit.matched_rule.tick_size,
                request.policy.slippage_capacity,
            )
        except BacktestContractError:
            probe_price = _ZERO
        reason = (
            OrderReason.MODEL_PRICE_OUTSIDE_PRICE_LIMIT
            if probe_price < price_limit.matched_rule.minimum_price
            else OrderReason.CAPACITY_LIMITED
        )
        return _empty_outcome(
            intent,
            session_date,
            reason,
            benchmark=bar.open,
            sellable=sellable,
            capacity=capacity_shares,
            opening_available=opening_available_shares,
        )

    if intent.side is OrderSide.BUY:
        before_cash_fit = eligible
        eligible = _fit_buy_to_cash(
            eligible,
            lot_size=security.lot_size,
            cash_cny=state.cash_cny,
            benchmark=bar.open,
            capacity=capacity,
            tick_size=price_limit.matched_rule.tick_size,
            request=request,
            fee_schedule=fees,
        )
        if eligible == 0:
            return _empty_outcome(
                intent,
                session_date,
                OrderReason.INSUFFICIENT_CASH,
                benchmark=bar.open,
                sellable=sellable,
                capacity=capacity_shares,
                opening_available=opening_available_shares,
            )
        if eligible < before_cash_fit:
            reasons.append(OrderReason.INSUFFICIENT_CASH)

    model_participation = _participation_rate(
        eligible,
        bar.open,
        capacity.lagged_median_amount_cny,
    )
    try:
        execution_price = calculate_slippage_price(
            bar.open,
            intent.side,
            capacity,
            model_participation,
            price_limit.matched_rule.tick_size,
            request.policy.slippage_capacity,
        )
    except BacktestContractError:
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.MODEL_PRICE_OUTSIDE_PRICE_LIMIT,
            benchmark=bar.open,
            eligible=eligible,
            sellable=sellable,
            capacity=capacity_shares,
            opening_available=opening_available_shares,
        )
    legal_execution_price = (
        execution_price >= price_limit.matched_rule.minimum_price
        and (
            not price_limit.is_price_limited
            or (
                price_limit.lower_limit_price is not None
                and price_limit.upper_limit_price is not None
                and price_limit.lower_limit_price
                <= execution_price
                <= price_limit.upper_limit_price
            )
        )
    )
    if not legal_execution_price:
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.MODEL_PRICE_OUTSIDE_PRICE_LIMIT,
            benchmark=bar.open,
            eligible=eligible,
            sellable=sellable,
            capacity=capacity_shares,
            opening_available=opening_available_shares,
        )
    if not (
        opening_evidence.minimum_execution_price_cny
        <= execution_price
        <= opening_evidence.maximum_execution_price_cny
    ):
        return _empty_outcome(
            intent,
            session_date,
            OrderReason.MODEL_PRICE_OUTSIDE_OPENING_EVIDENCE,
            benchmark=bar.open,
            eligible=eligible,
            sellable=sellable,
            capacity=capacity_shares,
            opening_available=opening_available_shares,
        )

    notional = execution_price * eligible
    participation = _participation_rate(
        eligible,
        execution_price,
        capacity.lagged_median_amount_cny,
    )
    if participation > request.policy.slippage_capacity.maximum_participation_rate:
        raise BacktestContractError("fill exceeds the maximum actual participation rate")
    fee_breakdown = calculate_fees(
        notional,
        intent.side,
        fees,
        request.policy.cash_quantum_cny,
    )
    if intent.side is OrderSide.BUY:
        settlement_cash = _money(
            notional + fee_breakdown.total_cny,
            request.policy.cash_quantum_cny,
        )
        if settlement_cash > state.cash_cny:  # defensive after the monotone cash fit
            raise BacktestContractError("buy fill would create negative cash")
        state.cash_cny -= settlement_cash
        if calendar.next_open_session is None:
            raise BacktestContractError("a buy fill requires the next open session for T+1")
        state.lots.append(
            _MutableLot(
                lot_id=canonical_sha256(
                    "backtest-inventory-lot.v1",
                    {
                        "order_id": intent.order_id,
                        "session_date": session_date,
                        "shares": eligible,
                    },
                ),
                symbol=intent.symbol,
                quantity_shares=eligible,
                acquired_session_date=session_date,
                sellable_from_session_date=calendar.next_open_session,
                book_cost_cny=settlement_cash,
                source_event_id=intent.order_id,
            )
        )
    else:
        settlement_proceeds = _money(
            notional - fee_breakdown.total_cny,
            request.policy.cash_quantum_cny,
        )
        post_trade_cash = state.cash_cny + settlement_proceeds
        if post_trade_cash < _ZERO:
            return _empty_outcome(
                intent,
                session_date,
                OrderReason.INSUFFICIENT_CASH,
                benchmark=bar.open,
                eligible=eligible,
                sellable=sellable,
                capacity=capacity_shares,
                opening_available=opening_available_shares,
            )
        state.cash_cny = post_trade_cash
        _consume_sellable_fifo(
            state,
            intent.symbol,
            eligible,
            session_date,
            cash_quantum=request.policy.cash_quantum_cny,
        )

    slippage_cost = abs(execution_price - bar.open) * eligible
    status = (
        OrderStatus.FILLED
        if eligible == intent.quantity_shares
        else OrderStatus.PARTIAL
    )
    if status is OrderStatus.FILLED:
        reasons = [OrderReason.EXECUTED]
    elif not reasons:
        reasons = [OrderReason.CAPACITY_LIMITED]
    return OrderOutcome(
        order_id=intent.order_id,
        signal_id=intent.signal_id,
        symbol=intent.symbol,
        side=intent.side,
        signal_session_date=intent.signal_session_date,
        execution_session_date=session_date,
        inventory_sellable_from_session_date=(
            calendar.next_open_session if intent.side is OrderSide.BUY else None
        ),
        status=status,
        reasons=tuple(dict.fromkeys(reasons)),
        requested_shares=intent.quantity_shares,
        eligible_shares=eligible,
        filled_shares=eligible,
        sellable_shares_before=sellable,
        capacity_shares=capacity_shares,
        opening_available_shares=opening_available_shares,
        benchmark_open_price_cny=bar.open,
        execution_price_cny=execution_price,
        filled_notional_cny=notional,
        fees=fee_breakdown,
        slippage_cost_cny=slippage_cost,
        participation_rate=participation,
    )


def _eligible_quantity(
    intent: CloseOrderIntent,
    *,
    lot_size: int,
    total_position: int,
    sellable_position: int,
    capacity_shares: int,
    opening_available_shares: int,
    odd_lot_full_position: bool,
) -> tuple[int, list[OrderReason]]:
    reasons: list[OrderReason] = []
    requested = intent.quantity_shares
    if intent.side is OrderSide.BUY:
        lot_eligible = requested // lot_size * lot_size
        if lot_eligible < requested:
            reasons.append(OrderReason.INVALID_LOT_SIZE)
    else:
        is_full_position = requested == total_position
        if is_full_position and odd_lot_full_position:
            lot_eligible = requested
        else:
            lot_eligible = requested // lot_size * lot_size
            if lot_eligible < requested:
                reasons.append(OrderReason.INVALID_LOT_SIZE)
        if sellable_position < lot_eligible:
            reasons.append(OrderReason.T_PLUS_ONE_UNSELLABLE)
            if sellable_position == total_position and is_full_position and odd_lot_full_position:
                lot_eligible = sellable_position
            else:
                lot_eligible = sellable_position // lot_size * lot_size
    if capacity_shares < lot_eligible:
        reasons.append(OrderReason.CAPACITY_LIMITED)
        if (
            intent.side is OrderSide.SELL
            and capacity_shares >= total_position
            and requested == total_position
            and odd_lot_full_position
        ):
            lot_eligible = total_position
        else:
            lot_eligible = capacity_shares // lot_size * lot_size
    if opening_available_shares < lot_eligible:
        reasons.append(OrderReason.OPENING_LIQUIDITY_LIMITED)
        if (
            intent.side is OrderSide.SELL
            and opening_available_shares >= total_position
            and requested == total_position
            and odd_lot_full_position
        ):
            lot_eligible = total_position
        else:
            lot_eligible = opening_available_shares // lot_size * lot_size
    return max(lot_eligible, 0), reasons


def _fit_to_actual_capacity(
    eligible: int,
    *,
    lot_size: int,
    benchmark: Decimal,
    side: OrderSide,
    capacity: LiquidityCapacityEvidence,
    tick_size: Decimal,
    minimum_price: Decimal,
    request: BacktestRequest,
) -> int:
    """Fit to execution-price notional, not only benchmark-price capacity."""

    maximum_rate = request.policy.slippage_capacity.maximum_participation_rate

    def is_admissible(shares: int) -> bool:
        model_participation = _participation_rate(
            shares,
            benchmark,
            capacity.lagged_median_amount_cny,
        )
        try:
            price = calculate_slippage_price(
                benchmark,
                side,
                capacity,
                model_participation,
                tick_size,
                request.policy.slippage_capacity,
            )
        except BacktestContractError:
            return False
        if price < minimum_price:
            return False
        actual_participation = _participation_rate(
            shares,
            price,
            capacity.lagged_median_amount_cny,
        )
        return actual_participation <= maximum_rate

    if is_admissible(eligible):
        return eligible
    if eligible % lot_size:
        # The only supported non-lot execution is a full-position odd-lot sale;
        # splitting that position would violate the declared sell policy.
        return 0

    low = 0
    high = eligible // lot_size
    while low < high:
        middle = (low + high + 1) // 2
        if is_admissible(middle * lot_size):
            low = middle
        else:
            high = middle - 1
    return low * lot_size


def _fit_buy_to_cash(
    eligible: int,
    *,
    lot_size: int,
    cash_cny: Decimal,
    benchmark: Decimal,
    capacity: LiquidityCapacityEvidence,
    tick_size: Decimal,
    request: BacktestRequest,
    fee_schedule: FeeScheduleRecord,
) -> int:
    # Both price impact and fees are monotone in the number of lots, so a binary
    # search finds the largest affordable whole-lot order without linearly
    # iterating over a large portfolio.
    low = 0
    high = eligible // lot_size
    while low < high:
        middle = (low + high + 1) // 2
        shares = middle * lot_size
        participation = _participation_rate(
            shares,
            benchmark,
            capacity.lagged_median_amount_cny,
        )
        price = calculate_slippage_price(
            benchmark,
            OrderSide.BUY,
            capacity,
            participation,
            tick_size,
            request.policy.slippage_capacity,
        )
        notional = price * shares
        fees = calculate_fees(
            notional,
            OrderSide.BUY,
            fee_schedule,
            request.policy.cash_quantum_cny,
        )
        settlement_cash = _money(
            notional + fees.total_cny,
            request.policy.cash_quantum_cny,
        )
        if settlement_cash <= cash_cny:
            low = middle
        else:
            high = middle - 1
    return low * lot_size


def _bar_within_price_limit(
    bar: DailyBarRecord,
    price_limit: ResolvedDailyPriceLimit,
) -> bool:
    if not all(
        _is_tick_aligned(price, price_limit.matched_rule.tick_size)
        for price in (bar.open, bar.high, bar.low, bar.close, bar.pre_close)
    ):
        return False
    if any(
        price < price_limit.matched_rule.minimum_price
        for price in (bar.open, bar.high, bar.low, bar.close)
    ):
        return False
    if not price_limit.is_price_limited:
        return True
    lower = price_limit.lower_limit_price
    upper = price_limit.upper_limit_price
    return lower is not None and upper is not None and lower <= bar.low <= bar.high <= upper


def _is_tick_aligned(price: Decimal, tick_size: Decimal) -> bool:
    return price % tick_size == _ZERO


def _adverse_limit_reason(
    side: OrderSide,
    bar: DailyBarRecord,
    price_limit: ResolvedDailyPriceLimit,
) -> OrderReason | None:
    if not price_limit.is_price_limited:
        return None
    adverse = (
        price_limit.upper_limit_price
        if side is OrderSide.BUY
        else price_limit.lower_limit_price
    )
    if adverse is None or bar.open != adverse:
        return None
    if bar.open == bar.high == bar.low == adverse:
        return OrderReason.ONE_PRICE_LIMIT
    return OrderReason.ADVERSE_LIMIT_OPEN_WITHOUT_QUEUE_EVIDENCE


def _security_at(
    history: tuple[SecurityMasterRecord, ...],
    *,
    symbol: str,
    session_date: date,
    decision_time: datetime,
) -> SecurityMasterRecord:
    matches = tuple(
        item
        for item in history
        if item.symbol == symbol
        and item.is_effective_on(session_date)
        and item.pit.is_available_by(decision_time)
    )
    if len(matches) != 1:
        raise BacktestContractError(
            f"expected one PIT-visible security record for {symbol}/{session_date}"
        )
    security = matches[0]
    if (
        security.listing_status is not ListingStatus.LISTED
        or not security.is_legally_listed_on(session_date)
    ):
        raise BacktestContractError(f"security is not legally tradable: {symbol}")
    return security


def _calendar_for_exchange(
    session: BacktestSessionInput,
    exchange: object,
) -> TradingSessionRecord | None:
    matches = tuple(item for item in session.calendars if item.exchange == exchange)
    return matches[0] if len(matches) == 1 else None


def _prior_exchange_close(
    request: BacktestRequest,
    execution_calendar: TradingSessionRecord,
) -> datetime | None:
    previous_date = execution_calendar.previous_open_session
    if previous_date is None:
        return None
    previous_session = next(
        (
            item
            for item in request.sessions
            if item.session_date == previous_date
        ),
        None,
    )
    if previous_session is None:
        return None
    previous_calendar = _calendar_for_exchange(
        previous_session,
        execution_calendar.exchange,
    )
    if (
        previous_calendar is None
        or not previous_calendar.is_open
        or previous_calendar.close_time is None
    ):
        return None
    return _session_timestamp(previous_date, previous_calendar.close_time)


def _bar_for_symbol(
    session: BacktestSessionInput,
    symbol: str,
) -> DailyBarRecord | None:
    matches = tuple(item for item in session.bars if item.symbol == symbol)
    return matches[0] if len(matches) == 1 else None


def _capacity_for_symbol(
    session: BacktestSessionInput,
    symbol: str,
) -> LiquidityCapacityEvidence | None:
    matches = tuple(item for item in session.capacity_evidence if item.symbol == symbol)
    return matches[0] if len(matches) == 1 else None


def _opening_evidence_for_symbol(
    session: BacktestSessionInput,
    symbol: str,
) -> OpeningExecutionEvidence | None:
    matches = tuple(
        item for item in session.opening_execution_evidence if item.symbol == symbol
    )
    return matches[0] if len(matches) == 1 else None


def _suspension_for_symbol(
    session: BacktestSessionInput,
    symbol: str,
) -> SuspensionRecord | None:
    matches = tuple(item for item in session.suspensions if item.symbol == symbol)
    if len(matches) > 1:
        raise BacktestContractError(
            f"ambiguous suspension evidence for {symbol}/{session.session_date}"
        )
    return matches[0] if matches else None


def _position_quantities(state: _State) -> dict[str, int]:
    quantities: dict[str, int] = defaultdict(int)
    for lot in state.lots:
        quantities[lot.symbol] += lot.quantity_shares
    return dict(quantities)


def _total_position(state: _State, symbol: str) -> int:
    return sum(lot.quantity_shares for lot in state.lots if lot.symbol == symbol)


def _sellable_position(state: _State, symbol: str, session_date: date) -> int:
    return sum(
        lot.quantity_shares
        for lot in state.lots
        if lot.symbol == symbol and lot.sellable_from_session_date <= session_date
    )


def _consume_sellable_fifo(
    state: _State,
    symbol: str,
    shares: int,
    session_date: date,
    *,
    cash_quantum: Decimal,
) -> None:
    remaining = shares
    for lot in sorted(
        state.lots,
        key=lambda item: (item.acquired_session_date, item.lot_id),
    ):
        if (
            remaining == 0
            or lot.symbol != symbol
            or lot.sellable_from_session_date > session_date
        ):
            continue
        consumed = min(remaining, lot.quantity_shares)
        old_quantity = lot.quantity_shares
        lot.quantity_shares -= consumed
        lot.book_cost_cny = _money(
            (
                _ZERO
                if lot.quantity_shares == 0
                else lot.book_cost_cny * lot.quantity_shares / old_quantity
            ),
            cash_quantum,
        )
        remaining -= consumed
    if remaining:
        raise BacktestContractError("sell fill exceeded T+1 sellable inventory")
    state.lots = [lot for lot in state.lots if lot.quantity_shares > 0]


def _pretrade_nav(
    request: BacktestRequest,
    state: _State,
    session: BacktestSessionInput,
) -> Decimal:
    total = state.cash_cny
    for symbol, quantity in _position_quantities(state).items():
        price, _ = _held_position_price(
            request,
            state,
            session,
            symbol,
            closing=False,
        )
        total += price * quantity
    return total


def _close_session(
    request: BacktestRequest,
    state: _State,
    session: BacktestSessionInput,
    outcomes: tuple[OrderOutcome, ...],
    *,
    pretrade_nav: Decimal,
) -> DailyPortfolioSnapshot:
    positions: list[PositionSnapshot] = []
    market_value = _ZERO
    for symbol, quantity in sorted(_position_quantities(state).items()):
        price, stale = _held_position_price(
            request,
            state,
            session,
            symbol,
            closing=True,
        )
        if not stale:
            bar = _bar_for_symbol(session, symbol)
            if bar is None or bar.pit.available_at is None:
                raise BacktestContractError("closing bar lacks immutable PIT lineage")
            state.marks[symbol] = ValuationMark(
                symbol=symbol,
                price_cny=price,
                as_of_session_date=session.session_date,
                available_at=bar.pit.available_at,
                source_reference=_bar_source_reference(bar),
                source_content_sha256=canonical_sha256("daily-bar-record.v1", bar),
            )
        value = price * quantity
        market_value += value
        positions.append(
            PositionSnapshot(
                symbol=symbol,
                total_shares=quantity,
                sellable_shares=_sellable_position(state, symbol, session.session_date),
                close_price_cny=price,
                market_value_cny=value,
                stale_valuation=stale,
            )
        )
    active_symbols = set(_position_quantities(state))
    state.marks = {
        symbol: mark for symbol, mark in state.marks.items() if symbol in active_symbols
    }
    gross_notional = sum((item.filled_notional_cny for item in outcomes), start=_ZERO)
    fees = sum((item.fees.total_cny for item in outcomes), start=_ZERO)
    slippage = sum((item.slippage_cost_cny for item in outcomes), start=_ZERO)
    turnover = _ZERO if pretrade_nav == _ZERO else gross_notional / pretrade_nav
    stale_symbols = tuple(item.symbol for item in positions if item.stale_valuation)
    return DailyPortfolioSnapshot(
        session_date=session.session_date,
        session_close_at=_session_close_at(session),
        cash_cny=state.cash_cny,
        positions=tuple(positions),
        inventory_lots=tuple(
            item.to_contract()
            for item in sorted(
                state.lots,
                key=lambda lot: (
                    lot.symbol,
                    lot.acquired_session_date,
                    lot.lot_id,
                ),
            )
        ),
        market_value_cny=market_value,
        nav_cny=state.cash_cny + market_value,
        pretrade_nav_cny=pretrade_nav,
        gross_trade_notional_cny=gross_notional,
        gross_trade_turnover_rate=turnover,
        fees_cny=fees,
        slippage_cost_cny=slippage,
        stale_valuation_symbols=stale_symbols,
    )


def _held_position_price(
    request: BacktestRequest,
    state: _State,
    session: BacktestSessionInput,
    symbol: str,
    *,
    closing: bool,
) -> tuple[Decimal, bool]:
    if not session.corporate_action_coverage_complete:
        raise BacktestContractError(
            f"corporate-action coverage is incomplete for held position {symbol}"
        )
    if symbol in session.unresolved_corporate_action_symbols:
        raise BacktestContractError(
            f"unsupported corporate action affects held position {symbol}"
        )
    if not session.suspension_coverage_complete:
        raise BacktestContractError(
            f"suspension coverage is incomplete for held position {symbol}"
        )

    provisional_security = _security_at(
        request.security_history,
        symbol=symbol,
        session_date=session.session_date,
        decision_time=request.replay_as_of,
    )
    calendar = _calendar_for_exchange(session, provisional_security.exchange)
    if calendar is None or not calendar.is_open or calendar.open_time is None:
        raise BacktestContractError(
            f"held position {symbol} lacks an open exchange calendar"
        )
    session_open = _session_timestamp(session.session_date, calendar.open_time)
    security = _security_at(
        request.security_history,
        symbol=symbol,
        session_date=session.session_date,
        decision_time=session_open,
    )
    if security.exchange is not provisional_security.exchange:
        raise BacktestContractError(
            f"held position {symbol} changes exchange within the replay boundary"
        )
    suspension = _suspension_for_symbol(session, symbol)
    full_day = (
        suspension is not None
        and suspension.state is SuspensionState.FULL_DAY_SUSPENSION
    )
    suspended_at_open = (
        suspension is not None
        and suspension.state is SuspensionState.INTRADAY_SUSPENSION
        and suspension.intraday_window is not None
        and suspension.intraday_window.start_time <= calendar.open_time
        < suspension.intraday_window.end_time
    )
    if full_day or (suspended_at_open and not closing):
        if suspension is None or not suspension.pit.is_available_by(session_open):
            raise BacktestContractError(
                f"held position {symbol} lacks PIT-visible suspension evidence"
            )
        mark = state.marks.get(symbol)
        if mark is None:
            raise BacktestContractError(
                f"held position {symbol} requires a prior valuation mark"
            )
        return mark.price_cny, True

    bar = _bar_for_symbol(session, symbol)
    if bar is None:
        boundary = "closing" if closing else "opening"
        raise BacktestContractError(
            f"held position {symbol} has no {boundary} valuation evidence"
        )
    prior_mark = state.marks.get(symbol)
    if prior_mark is not None and bar.pre_close != prior_mark.price_cny:
        raise BacktestContractError(
            f"held position {symbol} has an unsupported corporate-action price discontinuity"
        )
    if bar.volume_shares == 0:
        if prior_mark is None:
            raise BacktestContractError(
                f"held position {symbol} has no prior mark for a zero-volume session"
            )
        return prior_mark.price_cny, True
    _validate_held_bar(request, session, security, bar, session_open)
    return (bar.close if closing else bar.open), False


def _validate_held_bar(
    request: BacktestRequest,
    session: BacktestSessionInput,
    security: SecurityMasterRecord,
    bar: DailyBarRecord,
    session_open: datetime,
) -> None:
    if not (
        request.market_rule_coverage_attested
        and request.security_event_coverage_attested
    ):
        raise BacktestContractError(
            f"held position {bar.symbol} lacks attested price-limit coverage"
        )
    try:
        price_limit = resolve_daily_price_limit(
            session.session_date,
            security,
            request.market_rule_history,
            request.security_event_history,
            session_open,
            bar.pre_close,
        )
    except (DataQualityError, ValueError) as error:
        raise BacktestContractError(
            f"held position {bar.symbol} has unresolved price-limit evidence"
        ) from error
    if not _bar_within_price_limit(bar, price_limit):
        raise BacktestContractError(
            f"held position {bar.symbol} has a bar outside its price limit"
        )


def _bar_source_reference(bar: DailyBarRecord) -> str:
    source_id = bar.pit.source_record_id or "no-source-record-id"
    return (
        f"{bar.pit.provider}://daily-bar/{bar.pit.ingestion_run_id}/"
        f"{source_id}/{bar.symbol}/{bar.trade_date.isoformat()}"
    )


def _summarize(
    *,
    initial_nav: Decimal,
    daily: tuple[DailyPortfolioSnapshot, ...],
    outcomes: tuple[OrderOutcome, ...],
) -> BacktestSummary:
    final_nav = daily[-1].nav_cny if daily else initial_nav
    net_return = _ZERO if initial_nav == _ZERO else final_nav / initial_nav - _ONE
    peak = initial_nav
    maximum_drawdown = _ZERO
    for snapshot in daily:
        peak = max(peak, snapshot.nav_cny)
        drawdown = _ZERO if peak == _ZERO else snapshot.nav_cny / peak - _ONE
        maximum_drawdown = min(maximum_drawdown, drawdown)
    cumulative_turnover = sum(
        (item.gross_trade_turnover_rate for item in daily),
        start=_ZERO,
    )
    requested_notional = sum(
        (
            (item.benchmark_open_price_cny or _ZERO) * item.requested_shares
            for item in outcomes
        ),
        start=_ZERO,
    )
    filled_notional = sum((item.filled_notional_cny for item in outcomes), start=_ZERO)
    total_fees = sum((item.fees.total_cny for item in outcomes), start=_ZERO)
    total_slippage = sum((item.slippage_cost_cny for item in outcomes), start=_ZERO)
    requested_shares = sum(item.requested_shares for item in outcomes)
    filled_shares = sum(item.filled_shares for item in outcomes)
    fill_ratio = (
        _ZERO
        if requested_shares == 0
        else Decimal(filled_shares) / Decimal(requested_shares)
    )
    order_fill_ratio = (
        _ZERO
        if not outcomes
        else Decimal(sum(item.filled_shares > 0 for item in outcomes))
        / Decimal(len(outcomes))
    )
    reason_counter = Counter(reason for item in outcomes for reason in item.reasons)
    maximum_participation = max(
        (item.participation_rate for item in outcomes),
        default=_ZERO,
    )
    return BacktestSummary(
        initial_nav_cny=initial_nav,
        final_nav_cny=final_nav,
        net_return=net_return,
        maximum_drawdown=maximum_drawdown,
        cumulative_gross_trade_turnover=cumulative_turnover,
        cumulative_one_way_turnover=cumulative_turnover / Decimal("2"),
        requested_notional_cny=requested_notional,
        filled_notional_cny=filled_notional,
        requested_shares=requested_shares,
        filled_shares=filled_shares,
        fill_ratio=fill_ratio,
        order_fill_ratio=order_fill_ratio,
        unpriced_requested_order_count=sum(
            item.benchmark_open_price_cny is None for item in outcomes
        ),
        total_fees_cny=total_fees,
        total_slippage_cost_cny=total_slippage,
        capacity_limited_order_count=sum(
            OrderReason.CAPACITY_LIMITED in item.reasons for item in outcomes
        ),
        maximum_participation_rate=maximum_participation,
        reason_counts=tuple(
            ReasonCount(reason=reason, count=count)
            for reason, count in sorted(reason_counter.items(), key=lambda item: item[0].value)
        ),
    )


def _final_state(state: _State, *, state_as_of: datetime) -> PortfolioState:
    return PortfolioState(
        state_as_of=state_as_of,
        cash_cny=state.cash_cny,
        inventory_lots=tuple(
            item.to_contract()
            for item in sorted(
                state.lots,
                key=lambda lot: (lot.symbol, lot.acquired_session_date, lot.lot_id),
            )
        ),
        valuation_marks=tuple(state.marks[symbol] for symbol in sorted(state.marks)),
    )


def _session_close_at(session: BacktestSessionInput) -> datetime:
    closes = tuple(
        _session_timestamp(calendar.session_date, calendar.close_time)
        for calendar in session.calendars
        if calendar.is_open and calendar.close_time is not None
    )
    if not closes:
        raise BacktestContractError("backtest session requires an official open-session close")
    return max(closes)


def _readiness(request: BacktestRequest) -> tuple[BacktestReadiness, tuple[str, ...]]:
    warnings = ["EXECUTION_AUTHORITY_FORBIDDEN"]
    complete_session_coverage = _session_negative_coverage_complete(request)
    complete = (
        request.history_coverage_attested
        and request.market_rule_coverage_attested
        and request.security_event_coverage_attested
        and complete_session_coverage
    )
    if request.input_mode is BacktestInputMode.SYNTHETIC_SCENARIO and complete:
        warnings.append("SYNTHETIC_EVIDENCE_ONLY")
        return BacktestReadiness.SYNTHETIC_VALIDATED, tuple(warnings)
    warnings.extend(
        (
            "REAL_HISTORICAL_EXECUTION_COVERAGE_UNATTESTED",
            "CORPORATE_ACTION_ACCOUNTING_NOT_PROMOTABLE_FROM_P3_V1",
        )
    )
    if not request.market_rule_coverage_attested:
        warnings.append("MARKET_RULE_HISTORY_COVERAGE_UNATTESTED")
    if not request.security_event_coverage_attested:
        warnings.append("SECURITY_EVENT_HISTORY_COVERAGE_UNATTESTED")
    if not request.history_coverage_attested:
        warnings.append("HISTORY_COVERAGE_UNATTESTED")
    if not complete_session_coverage:
        warnings.append("SESSION_NEGATIVE_COVERAGE_INCOMPLETE")
    return BacktestReadiness.RESEARCH_ONLY_DEGRADED, tuple(warnings)


def _session_negative_coverage_complete(request: BacktestRequest) -> bool:
    return all(
        item.suspension_coverage_complete
        and item.corporate_action_coverage_complete
        and not item.unresolved_corporate_action_symbols
        for item in request.sessions
    )


def _empty_outcome(
    intent: CloseOrderIntent,
    execution_session_date: date | None,
    reason: OrderReason,
    *,
    benchmark: Decimal | None = None,
    eligible: int = 0,
    sellable: int = 0,
    capacity: int = 0,
    opening_available: int = 0,
) -> OrderOutcome:
    status = (
        OrderStatus.NO_FILL
        if reason
        in {
            OrderReason.FULL_DAY_SUSPENSION,
            OrderReason.OPEN_SUSPENSION,
            OrderReason.ONE_PRICE_LIMIT,
            OrderReason.ADVERSE_LIMIT_OPEN_WITHOUT_QUEUE_EVIDENCE,
            OrderReason.INVALID_LOT_SIZE,
            OrderReason.T_PLUS_ONE_UNSELLABLE,
            OrderReason.CAPACITY_LIMITED,
            OrderReason.INSUFFICIENT_CASH,
            OrderReason.ZERO_MARKET_VOLUME,
            OrderReason.OPENING_LIQUIDITY_LIMITED,
            OrderReason.MODEL_PRICE_OUTSIDE_BAR,
            OrderReason.MODEL_PRICE_OUTSIDE_OPENING_EVIDENCE,
            OrderReason.MODEL_PRICE_OUTSIDE_PRICE_LIMIT,
        }
        else OrderStatus.BLOCKED
    )
    return OrderOutcome(
        order_id=intent.order_id,
        signal_id=intent.signal_id,
        symbol=intent.symbol,
        side=intent.side,
        signal_session_date=intent.signal_session_date,
        execution_session_date=execution_session_date,
        inventory_sellable_from_session_date=None,
        status=status,
        reasons=(reason,),
        requested_shares=intent.quantity_shares,
        eligible_shares=eligible,
        filled_shares=0,
        sellable_shares_before=sellable,
        capacity_shares=capacity,
        opening_available_shares=opening_available,
        benchmark_open_price_cny=benchmark,
        execution_price_cny=None,
        filled_notional_cny=_ZERO,
        fees=_zero_fees(),
        slippage_cost_cny=_ZERO,
        participation_rate=_ZERO,
    )


def _zero_fees() -> FeeBreakdown:
    return FeeBreakdown(
        broker_commission_cny=_ZERO,
        transfer_fee_cny=_ZERO,
        handling_fee_cny=_ZERO,
        stamp_duty_cny=_ZERO,
        total_cny=_ZERO,
    )


def _participation_rate(
    shares: int,
    price: Decimal,
    lagged_median_amount: Decimal,
) -> Decimal:
    return (price * shares / lagged_median_amount).quantize(
        _PARTICIPATION_QUANTUM,
        rounding=ROUND_CEILING,
    )


def _money(value: Decimal, quantum: Decimal) -> Decimal:
    units = (value / quantum).to_integral_value(rounding=ROUND_HALF_UP)
    rounded = units * quantum
    return _ZERO if rounded == _ZERO else rounded


def floor_to_lot(shares: Decimal, lot_size: int) -> int:
    """Return a nonnegative share amount floored to a whole trading lot."""

    whole_shares = int(shares.to_integral_value(rounding=ROUND_DOWN))
    return max(whole_shares // lot_size * lot_size, 0)


__all__ = ["floor_to_lot", "simulate_daily_backtest"]
