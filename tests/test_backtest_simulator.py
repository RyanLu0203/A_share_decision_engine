from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pydantic
import pytest

from ashare_decision_engine.backtest.contracts import (
    MAX_SHARE_QUANTITY,
    BacktestContractError,
    BacktestInputMode,
    BacktestReadiness,
    BacktestRequest,
    BacktestResult,
    BacktestSessionInput,
    CloseOrderIntent,
    FeeScheduleRecord,
    InventoryLot,
    LiquidityCapacityEvidence,
    OpeningExecutionEvidence,
    OrderReason,
    OrderSide,
    OrderStatus,
    PortfolioState,
    ValuationMark,
    canonical_sha256,
)
from ashare_decision_engine.backtest.policy import backtest_policy_from_config
from ashare_decision_engine.backtest.simulator import simulate_daily_backtest
from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.market_data import (
    DailyBarRecord,
    IntradaySuspensionWindow,
    SuspensionRecord,
    SuspensionState,
)
from ashare_decision_engine.data.market_rules import (
    MarketRuleHistoryRecord,
    PriceLimitEventEffect,
    PriceTickRoundingMode,
    SecurityTradingEventRecord,
    SecurityTradingEventType,
)
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.data.trading_calendar import TradingSessionRecord

ROOT = Path(__file__).resolve().parents[1]
SHANGHAI = ZoneInfo("Asia/Shanghai")
D1 = date(2025, 1, 2)
D2 = date(2025, 1, 3)
D3 = date(2025, 1, 6)
D4 = date(2025, 1, 7)
SYMBOL = "600000.SH"


def _utc(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, tzinfo=SHANGHAI).astimezone(UTC)


def _pit(
    *,
    event_time: datetime | None = None,
    available_at: datetime | None = None,
    provider: str = "fixture",
    run_id: str = "run-fixture",
) -> PITMetadata:
    event = event_time or datetime(2020, 1, 1, tzinfo=UTC)
    available = available_at if available_at is not None else event
    return PITMetadata(
        event_time=event,
        available_at=available,
        observed_at=max(event, available),
        ingested_at=max(event, available) + timedelta(minutes=1),
        provider=provider,
        ingestion_run_id=run_id,
    )


def _security(**overrides: Any) -> SecurityMasterRecord:
    values: dict[str, Any] = {
        "symbol": SYMBOL,
        "provider_symbols": (ProviderSymbol(provider="fixture", symbol=SYMBOL),),
        "exchange": Exchange.SSE,
        "board": Board.MAIN,
        "list_date": date(2020, 1, 1),
        "effective_name": "合成股份",
        "listing_status": ListingStatus.LISTED,
        "risk_warning_status": RiskWarningStatus.NORMAL,
        "lot_size": 100,
        "effective_from": date(2020, 1, 1),
        "pit": _pit(run_id="security-run"),
    }
    values.update(overrides)
    return SecurityMasterRecord(**values)


def _calendar(
    day: date,
    *,
    previous_open: date | None,
    next_open: date | None,
) -> TradingSessionRecord:
    return TradingSessionRecord(
        exchange=Exchange.SSE,
        session_date=day,
        is_open=True,
        previous_open_session=previous_open,
        next_open_session=next_open,
        open_time=time(9, 30),
        close_time=time(15),
        rule_version="fixture-calendar.v1",
        pit=_pit(run_id=f"calendar-{day.isoformat()}"),
    )


def _bar(
    day: date,
    *,
    open_price: str = "10.00",
    high: str = "10.50",
    low: str = "9.50",
    close: str = "10.10",
    pre_close: str = "10.00",
    volume: int = 1_000_000,
) -> DailyBarRecord:
    mid_amount = Decimal(open_price) * volume
    return DailyBarRecord(
        symbol=SYMBOL,
        exchange=Exchange.SSE,
        trade_date=day,
        open=Decimal(open_price),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        pre_close=Decimal(pre_close),
        volume_shares=volume,
        amount_cny=mid_amount,
        pit=_pit(
            event_time=_utc(day, time(15)),
            available_at=_utc(day, time(15, 5)),
            provider="tushare",
            run_id=f"bar-{day.isoformat()}",
        ),
    )


def _capacity(
    day: date,
    *,
    as_of_session_date: date,
    amount: str = "10000000",
) -> LiquidityCapacityEvidence:
    return LiquidityCapacityEvidence(
        symbol=SYMBOL,
        execution_session_date=day,
        as_of_session_date=as_of_session_date,
        lookback_sessions=20,
        lagged_median_amount_cny=Decimal(amount),
        annualized_volatility=Decimal("0.20"),
        available_at=_utc(as_of_session_date, time(15)),
        source_reference=f"fixture://capacity/{day.isoformat()}",
        source_content_sha256=canonical_sha256(
            "fixture-capacity.v1",
            {"day": day, "as_of": as_of_session_date, "amount": amount},
        ),
    )


def _opening(day: date, bar: DailyBarRecord) -> OpeningExecutionEvidence:
    return OpeningExecutionEvidence(
        symbol=bar.symbol,
        execution_session_date=day,
        observation_window_start_at=_utc(day, time(9, 15)),
        observation_window_end_at=_utc(day, time(9, 25)),
        benchmark_open_price_cny=bar.open,
        minimum_execution_price_cny=bar.low,
        maximum_execution_price_cny=bar.high,
        buy_available_shares=bar.volume_shares,
        sell_available_shares=bar.volume_shares,
        available_at=_utc(day, time(15, 6)),
        source_reference=f"fixture://opening/{day.isoformat()}",
        source_content_sha256=canonical_sha256(
            "fixture-opening.v1",
            {"day": day, "bar": bar},
        ),
    )


def _session(
    day: date,
    *,
    previous_open: date | None,
    next_open: date | None,
    bar: DailyBarRecord | None = None,
    suspension: SuspensionRecord | None = None,
    capacity_amount: str = "10000000",
    suspension_coverage_complete: bool = True,
    corporate_action_coverage_complete: bool = True,
    unresolved_corporate_action_symbols: tuple[str, ...] = (),
) -> BacktestSessionInput:
    capacity_as_of = previous_open or day - timedelta(days=1)
    return BacktestSessionInput(
        session_date=day,
        calendars=(
            _calendar(day, previous_open=previous_open, next_open=next_open),
        ),
        bars=(() if bar is None else (bar,)),
        suspensions=(() if suspension is None else (suspension,)),
        capacity_evidence=(
            _capacity(
                day,
                as_of_session_date=capacity_as_of,
                amount=capacity_amount,
            ),
        ),
        opening_execution_evidence=(() if bar is None else (_opening(day, bar),)),
        suspension_coverage_complete=suspension_coverage_complete,
        corporate_action_coverage_complete=corporate_action_coverage_complete,
        unresolved_corporate_action_symbols=unresolved_corporate_action_symbols,
    )


def _sessions(
    *,
    d2_bar: DailyBarRecord | None = None,
    d3_bar: DailyBarRecord | None = None,
    d2_suspension: SuspensionRecord | None = None,
    d2_capacity: str = "10000000",
    d2_suspension_coverage: bool = True,
    d2_corporate_coverage: bool = True,
    d2_unresolved: tuple[str, ...] = (),
) -> tuple[BacktestSessionInput, ...]:
    first_bar = _bar(D1, close="10.00")
    second_bar = d2_bar or _bar(D2, pre_close=str(first_bar.close))
    carried_second_mark = (
        d2_suspension is not None
        and d2_suspension.state is SuspensionState.FULL_DAY_SUSPENSION
    ) or second_bar.volume_shares == 0
    second_mark = first_bar.close if carried_second_mark else second_bar.close
    third_bar = d3_bar or _bar(
        D3,
        open_price=str(second_mark),
        high=str(second_mark + Decimal("0.10")),
        low=str(second_mark - Decimal("0.10")),
        close=str(second_mark),
        pre_close=str(second_mark),
    )
    return (
        _session(
            D1,
            previous_open=date(2024, 12, 31),
            next_open=D2,
            bar=first_bar,
        ),
        _session(
            D2,
            previous_open=D1,
            next_open=D3,
            bar=second_bar,
            suspension=d2_suspension,
            capacity_amount=d2_capacity,
            suspension_coverage_complete=d2_suspension_coverage,
            corporate_action_coverage_complete=d2_corporate_coverage,
            unresolved_corporate_action_symbols=d2_unresolved,
        ),
        _session(
            D3,
            previous_open=D2,
            next_open=D4,
            bar=third_bar,
        ),
    )


def _rule(**overrides: Any) -> MarketRuleHistoryRecord:
    values: dict[str, Any] = {
        "exchange": Exchange.SSE,
        "board": Board.MAIN,
        "risk_warning_status": RiskWarningStatus.NORMAL,
        "upper_limit_ratio": Decimal("0.10"),
        "lower_limit_ratio": Decimal("0.10"),
        "tick_size": Decimal("0.01"),
        "minimum_limit_ticks": 1,
        "minimum_price": Decimal("0.01"),
        "rounding_mode": PriceTickRoundingMode.HALF_UP,
        "effective_from": date(2020, 1, 1),
        "source_document_reference": "fixture://official-rule/main",
        "pit": _pit(run_id="market-rule"),
    }
    values.update(overrides)
    return MarketRuleHistoryRecord(**values)


def _fee() -> FeeScheduleRecord:
    return FeeScheduleRecord(
        schedule_id="fixture-fee.v1",
        effective_from=date(2020, 1, 1),
        available_at=datetime(2020, 1, 1, tzinfo=UTC),
        broker_commission_rate=Decimal("0.0003"),
        minimum_broker_commission_cny=Decimal("5.00"),
        buy_transfer_fee_rate=Decimal("0"),
        sell_transfer_fee_rate=Decimal("0.00001"),
        buy_handling_fee_rate=Decimal("0"),
        sell_handling_fee_rate=Decimal("0"),
        buy_stamp_duty_rate=Decimal("0"),
        sell_stamp_duty_rate=Decimal("0.001"),
        broker_policy_reference="fixture://broker-policy",
        statutory_source_reference="fixture://statutory-fees",
    )


def _intent(
    *,
    order_id: str = "order-1",
    signal_id: str = "signal-1",
    side: OrderSide = OrderSide.BUY,
    quantity: int = 100,
    signal_day: date = D1,
) -> CloseOrderIntent:
    return CloseOrderIntent(
        order_id=order_id,
        signal_id=signal_id,
        symbol=SYMBOL,
        side=side,
        quantity_shares=quantity,
        signal_session_date=signal_day,
        generated_at=_utc(signal_day, time(15, 1)),
        source_reference="fixture://research-signal",
    )


def _request(
    *,
    signals: tuple[CloseOrderIntent, ...] = (_intent(),),
    sessions: tuple[BacktestSessionInput, ...] | None = None,
    initial_state: PortfolioState | None = None,
    input_mode: BacktestInputMode = BacktestInputMode.SYNTHETIC_SCENARIO,
    history_coverage_attested: bool = True,
    market_rule_coverage_attested: bool = True,
    security_event_coverage_attested: bool = True,
) -> BacktestRequest:
    settings = load_settings(ROOT / "configs/default.yaml")
    return BacktestRequest(
        input_mode=input_mode,
        policy=backtest_policy_from_config(settings.backtest),
        initial_state=initial_state
        or PortfolioState(
            state_as_of=_utc(date(2024, 12, 31), time(15, 10)),
            cash_cny=Decimal("100000.00"),
        ),
        signals=signals,
        sessions=sessions or _sessions(),
        security_history=(_security(),),
        market_rule_history=(_rule(),),
        security_event_history=(),
        fee_schedule_history=(_fee(),),
        replay_as_of=_utc(D3, time(23)),
        history_coverage_attested=history_coverage_attested,
        market_rule_coverage_attested=market_rule_coverage_attested,
        security_event_coverage_attested=security_event_coverage_attested,
        signal_source_reference="fixture://signal-batch",
        signal_source_content_sha256=canonical_sha256(
            "fixture-signal-batch.v1",
            signals,
        ),
        data_lineage_reference="fixture://closed-synthetic-history",
    )


def _initial_holding(
    *,
    acquired: date = date(2024, 12, 31),
    sellable: date = D1,
    quantity: int = 100,
    cash: str = "90000.00",
    mark_price: str = "10.00",
) -> PortfolioState:
    return PortfolioState(
        state_as_of=_utc(date(2025, 1, 1), time(8)),
        cash_cny=Decimal(cash),
        inventory_lots=(
            InventoryLot(
                lot_id="initial-lot",
                symbol=SYMBOL,
                quantity_shares=quantity,
                acquired_session_date=acquired,
                sellable_from_session_date=sellable,
                book_cost_cny=Decimal("1000.00"),
                source_event_id="initial-state",
            ),
        ),
        valuation_marks=(
            ValuationMark(
                symbol=SYMBOL,
                price_cny=Decimal(mark_price),
                as_of_session_date=date(2024, 12, 31),
                available_at=_utc(date(2024, 12, 31), time(15, 5)),
                source_reference="fixture://initial-mark",
                source_content_sha256="a" * 64,
            ),
        ),
    )


def _two_lot_state_payload(
    first_quantity: int,
    second_quantity: int,
) -> dict[str, Any]:
    return {
        "state_as_of": _utc(date(2025, 1, 1), time(8)),
        "cash_cny": Decimal("100000.00"),
        "inventory_lots": (
            InventoryLot(
                lot_id="aggregate-lot-a",
                symbol=SYMBOL,
                quantity_shares=first_quantity,
                acquired_session_date=date(2024, 12, 30),
                sellable_from_session_date=date(2024, 12, 31),
                book_cost_cny=Decimal("0.00"),
                source_event_id="aggregate-source-a",
            ),
            InventoryLot(
                lot_id="aggregate-lot-b",
                symbol=SYMBOL,
                quantity_shares=second_quantity,
                acquired_session_date=date(2024, 12, 31),
                sellable_from_session_date=D1,
                book_cost_cny=Decimal("0.00"),
                source_event_id="aggregate-source-b",
            ),
        ),
        "valuation_marks": (
            ValuationMark(
                symbol=SYMBOL,
                price_cny=Decimal("10.00"),
                as_of_session_date=date(2024, 12, 31),
                available_at=_utc(date(2024, 12, 31), time(15, 5)),
                source_reference="fixture://aggregate-position-mark",
                source_content_sha256="c" * 64,
            ),
        ),
    }


def _suspension(
    day: date,
    state: SuspensionState,
    *,
    window: IntradaySuspensionWindow | None = None,
) -> SuspensionRecord:
    event_clock = window.start_time if window is not None else time()
    return SuspensionRecord(
        symbol=SYMBOL,
        exchange=Exchange.SSE,
        trade_date=day,
        state=state,
        intraday_window=window,
        suspension_reason="synthetic scenario",
        pit=_pit(
            event_time=_utc(day, event_clock),
            available_at=_utc(day, event_clock),
            provider="tushare",
            run_id=f"suspension-{day.isoformat()}",
        ),
    )


def test_buy_executes_only_at_next_open_and_tracks_cost_capacity_and_t_plus_one() -> None:
    result = simulate_daily_backtest(_request())

    order = result.orders[0]
    assert order.execution_session_date == D2
    assert order.status is OrderStatus.FILLED
    assert order.execution_price_cny == Decimal("10.02")
    assert order.fees.total_cny == Decimal("5.00")
    assert order.participation_rate == Decimal("0.0001002")
    assert result.final_state.inventory_lots[0].sellable_from_session_date == D3
    assert result.summary.total_fees_cny == Decimal("5.00")
    assert result.summary.total_slippage_cost_cny == Decimal("2.00")
    assert result.summary.cumulative_gross_trade_turnover > 0
    assert result.readiness is BacktestReadiness.SYNTHETIC_VALIDATED
    assert result.execution_authorized is False
    assert len(result.result_id) == 64


def test_t_plus_one_blocks_inventory_until_the_next_exchange_open_session() -> None:
    initial = _initial_holding(sellable=D3)
    result = simulate_daily_backtest(
        _request(
            signals=(_intent(side=OrderSide.SELL),),
            initial_state=initial,
        )
    )

    assert result.orders[0].execution_session_date == D2
    assert result.orders[0].status is OrderStatus.NO_FILL
    assert result.orders[0].reasons == (OrderReason.T_PLUS_ONE_UNSELLABLE,)
    assert result.final_state.inventory_lots[0].quantity_shares == 100


def test_inventory_bought_on_friday_is_sellable_on_monday_and_fifo_is_stable() -> None:
    result = simulate_daily_backtest(
        _request(
            signals=(
                _intent(order_id="buy", signal_id="buy-signal"),
                _intent(
                    order_id="sell",
                    signal_id="sell-signal",
                    side=OrderSide.SELL,
                    signal_day=D2,
                ),
            )
        )
    )

    buy, sell = result.orders
    assert buy.execution_session_date == D2
    assert sell.execution_session_date == D3
    assert sell.status is OrderStatus.FILLED
    assert result.final_state.inventory_lots == ()
    assert result.summary.filled_notional_cny > 0


@pytest.mark.parametrize(
    ("side", "bar", "expected_reason"),
    [
        (
            OrderSide.BUY,
            _bar(D2, open_price="11.00", high="11.00", low="11.00", close="11.00"),
            OrderReason.ONE_PRICE_LIMIT,
        ),
        (
            OrderSide.SELL,
            _bar(D2, open_price="9.00", high="9.00", low="9.00", close="9.00"),
            OrderReason.ONE_PRICE_LIMIT,
        ),
        (
            OrderSide.BUY,
            _bar(D2, open_price="11.00", high="11.00", low="10.80", close="10.90"),
            OrderReason.ADVERSE_LIMIT_OPEN_WITHOUT_QUEUE_EVIDENCE,
        ),
    ],
)
def test_adverse_price_limit_conditions_never_create_impossible_fills(
    side: OrderSide,
    bar: DailyBarRecord,
    expected_reason: OrderReason,
) -> None:
    initial = _initial_holding() if side is OrderSide.SELL else None
    result = simulate_daily_backtest(
        _request(
            signals=(_intent(side=side),),
            sessions=_sessions(d2_bar=bar),
            initial_state=initial,
        )
    )

    assert result.orders[0].filled_shares == 0
    assert result.orders[0].reasons == (expected_reason,)


def test_price_limit_in_the_favourable_direction_does_not_symmetrically_block() -> None:
    result = simulate_daily_backtest(
        _request(
            signals=(_intent(side=OrderSide.SELL),),
            sessions=_sessions(
                d2_bar=_bar(
                    D2,
                    open_price="11.00",
                    high="11.00",
                    low="10.50",
                    close="10.80",
                )
            ),
            initial_state=_initial_holding(),
        )
    )

    assert result.orders[0].status is OrderStatus.FILLED


@pytest.mark.parametrize(
    ("session", "reason"),
    [
        (
            _sessions(
                d2_bar=None,
                d2_suspension=_suspension(D2, SuspensionState.FULL_DAY_SUSPENSION),
            ),
            OrderReason.FULL_DAY_SUSPENSION,
        ),
        (
            _sessions(
                d2_suspension=_suspension(
                    D2,
                    SuspensionState.INTRADAY_SUSPENSION,
                    window=IntradaySuspensionWindow(
                        start_time=time(9, 20),
                        end_time=time(10),
                    ),
                ),
            ),
            OrderReason.OPEN_SUSPENSION,
        ),
        (
            _sessions(d2_suspension_coverage=False),
            OrderReason.SUSPENSION_EVIDENCE_UNKNOWN,
        ),
    ],
)
def test_suspension_and_negative_coverage_are_explicit(
    session: tuple[BacktestSessionInput, ...],
    reason: OrderReason,
) -> None:
    # The full-day scenario removes its daily bar after helper construction.
    if reason is OrderReason.FULL_DAY_SUSPENSION:
        session = (
            session[0],
            session[1].model_copy(
                update={"bars": (), "opening_execution_evidence": ()}
            ),
            session[2],
        )
    result = simulate_daily_backtest(_request(sessions=session))

    assert result.orders[0].reasons == (reason,)
    assert result.orders[0].filled_shares == 0


def test_full_day_suspension_carries_only_an_explicit_prior_mark() -> None:
    suspended = _suspension(D2, SuspensionState.FULL_DAY_SUSPENSION)
    sessions = _sessions(d2_suspension=suspended)
    sessions = (
        sessions[0],
        sessions[1].model_copy(
            update={"bars": (), "opening_execution_evidence": ()}
        ),
        sessions[2],
    )
    result = simulate_daily_backtest(
        _request(signals=(), sessions=sessions, initial_state=_initial_holding())
    )

    assert result.daily[1].stale_valuation_symbols == (SYMBOL,)
    assert result.daily[1].positions[0].close_price_cny == Decimal("10.00")


def test_zero_volume_bar_cannot_replace_a_held_positions_prior_mark() -> None:
    zero_volume_bar = _bar(
        D2,
        open_price="30.00",
        high="40.00",
        low="1.00",
        close="35.00",
        pre_close="10.00",
        volume=0,
    )
    sessions = _sessions(d2_bar=zero_volume_bar)[:2]

    result = simulate_daily_backtest(
        _request(signals=(), sessions=sessions, initial_state=_initial_holding())
    )

    assert sessions[1].bars[0].volume_shares == 0
    assert sessions[1].bars[0].amount_cny == Decimal("0")
    assert result.daily[1].positions[0].close_price_cny == Decimal("10.00")
    assert result.daily[1].positions[0].stale_valuation is True
    assert result.daily[1].stale_valuation_symbols == (SYMBOL,)
    assert result.daily[1].nav_cny == Decimal("91000.00")
    assert result.final_state.valuation_marks[0].as_of_session_date == D1


def test_held_position_rejects_unaccounted_pre_close_discontinuity() -> None:
    sessions = _sessions(d2_bar=_bar(D2, pre_close="9.99"))[:2]

    with pytest.raises(BacktestContractError, match="price discontinuity"):
        simulate_daily_backtest(
            _request(signals=(), sessions=sessions, initial_state=_initial_holding())
        )


def test_whole_lot_cash_and_lagged_capacity_constraints_create_auditable_partials() -> None:
    limited_capacity = simulate_daily_backtest(
        _request(
            signals=(_intent(quantity=550),),
            sessions=_sessions(d2_capacity="40000"),
        )
    )
    outcome = limited_capacity.orders[0]
    assert outcome.status is OrderStatus.PARTIAL
    assert outcome.filled_shares == 100
    assert outcome.reasons == (
        OrderReason.INVALID_LOT_SIZE,
        OrderReason.CAPACITY_LIMITED,
    )
    assert limited_capacity.summary.capacity_limited_order_count == 1

    cash_limited = simulate_daily_backtest(
        _request(
            signals=(_intent(quantity=300),),
            initial_state=PortfolioState(
                state_as_of=_utc(date(2024, 12, 31), time(15, 10)),
                cash_cny=Decimal("1200.00"),
            ),
        )
    )
    assert cash_limited.orders[0].status is OrderStatus.PARTIAL
    assert cash_limited.orders[0].filled_shares == 100
    assert OrderReason.INSUFFICIENT_CASH in cash_limited.orders[0].reasons
    assert cash_limited.final_state.cash_cny >= 0


def test_unresolved_corporate_action_blocks_orders_and_held_positions_fail_closed() -> None:
    sessions = _sessions(d2_unresolved=(SYMBOL,))
    result = simulate_daily_backtest(_request(sessions=sessions))
    assert result.orders[0].reasons == (OrderReason.UNSUPPORTED_CORPORATE_ACTION,)
    assert result.readiness is BacktestReadiness.RESEARCH_ONLY_DEGRADED

    with pytest.raises(BacktestContractError, match="corporate action affects held position"):
        simulate_daily_backtest(
            _request(signals=(), sessions=sessions, initial_state=_initial_holding())
        )


def test_missing_price_rule_coverage_is_blocked_not_interpreted_as_unlimited() -> None:
    result = simulate_daily_backtest(
        _request(market_rule_coverage_attested=False)
    )

    assert result.orders[0].reasons == (OrderReason.PRICE_LIMIT_RULE_UNAVAILABLE,)
    assert result.readiness is BacktestReadiness.RESEARCH_ONLY_DEGRADED
    assert "MARKET_RULE_HISTORY_COVERAGE_UNATTESTED" in result.warnings


def test_real_data_modes_cannot_be_promoted_by_caller_assertions_in_v1() -> None:
    result = simulate_daily_backtest(
        _request(input_mode=BacktestInputMode.SYSTEM_AS_OF)
    )

    assert result.readiness is BacktestReadiness.RESEARCH_ONLY_DEGRADED
    assert "REAL_HISTORICAL_EXECUTION_COVERAGE_UNATTESTED" in result.warnings
    assert result.execution_authorized is False


def test_result_hash_is_deterministic_and_revalidated_after_deserialization() -> None:
    first = simulate_daily_backtest(_request())
    second = simulate_daily_backtest(_request())
    assert first == second

    payload = first.model_dump(mode="python")
    payload["result_id"] = "0" * 64
    with pytest.raises(pydantic.ValidationError, match="result_id"):
        BacktestResult.model_validate(payload)


def test_signal_without_a_supplied_next_session_expires_instead_of_rolling() -> None:
    sessions = (_sessions()[0],)
    result = simulate_daily_backtest(_request(sessions=sessions))

    assert result.orders[0].status is OrderStatus.BLOCKED
    assert result.orders[0].reasons == (OrderReason.NO_NEXT_OPEN_SESSION,)
    assert result.orders[0].filled_shares == 0


def test_zero_volume_daily_bar_cannot_authenticate_an_opening_fill() -> None:
    zero_volume_bar = _bar(
        D2,
        open_price="10.00",
        high="10.00",
        low="10.00",
        close="10.00",
        volume=0,
    )

    result = simulate_daily_backtest(
        _request(sessions=_sessions(d2_bar=zero_volume_bar))
    )

    assert result.orders[0].status is OrderStatus.NO_FILL
    assert result.orders[0].reasons == (OrderReason.ZERO_MARKET_VOLUME,)


def test_fill_requires_explicit_opening_execution_evidence() -> None:
    sessions = list(_sessions())
    sessions[1] = sessions[1].model_copy(
        update={"opening_execution_evidence": ()}
    )

    result = simulate_daily_backtest(_request(sessions=tuple(sessions)))

    assert result.orders[0].status is OrderStatus.BLOCKED
    assert result.orders[0].reasons == (
        OrderReason.OPENING_EXECUTION_EVIDENCE_UNKNOWN,
    )


def test_opening_liquidity_and_actual_notional_capacity_bound_partial_fills() -> None:
    opening_limited_sessions = list(_sessions())
    original_opening = opening_limited_sessions[1].opening_execution_evidence[0]
    opening_limited_sessions[1] = opening_limited_sessions[1].model_copy(
        update={
            "opening_execution_evidence": (
                original_opening.model_copy(update={"buy_available_shares": 100}),
            )
        }
    )
    opening_limited = simulate_daily_backtest(
        _request(
            signals=(_intent(quantity=300),),
            sessions=tuple(opening_limited_sessions),
        )
    )
    assert opening_limited.orders[0].filled_shares == 100
    assert opening_limited.orders[0].reasons == (
        OrderReason.OPENING_LIQUIDITY_LIMITED,
    )

    capacity_limited = simulate_daily_backtest(
        _request(
            signals=(_intent(quantity=500),),
            sessions=_sessions(d2_capacity="100000"),
        )
    )
    assert capacity_limited.orders[0].filled_shares == 400
    assert OrderReason.CAPACITY_LIMITED in capacity_limited.orders[0].reasons
    assert (
        capacity_limited.orders[0].participation_rate
        <= capacity_limited.policy.slippage_capacity.maximum_participation_rate
    )


def test_capacity_evidence_must_anchor_to_the_previous_open_session() -> None:
    sessions = list(_sessions())
    capacity = sessions[1].capacity_evidence[0].model_copy(
        update={"as_of_session_date": date(2024, 12, 30)}
    )
    sessions[1] = sessions[1].model_copy(update={"capacity_evidence": (capacity,)})

    result = simulate_daily_backtest(_request(sessions=tuple(sessions)))

    assert result.orders[0].reasons == (OrderReason.MARKET_EVIDENCE_UNKNOWN,)


def test_broken_exchange_calendar_chain_is_rejected_before_scheduling() -> None:
    sessions = list(_sessions())
    broken_calendar = sessions[0].calendars[0].model_copy(
        update={"next_open_session": D3}
    )
    sessions[0] = sessions[0].model_copy(update={"calendars": (broken_calendar,)})

    with pytest.raises(BacktestContractError, match="contiguous chain"):
        simulate_daily_backtest(_request(sessions=tuple(sessions)))


def test_replay_cutoff_rejects_future_daily_bar_versions() -> None:
    sessions = list(_sessions())
    original_bar = sessions[1].bars[0]
    future_pit = _pit(
        event_time=_utc(D2, time(15)),
        available_at=datetime(2099, 1, 1, tzinfo=UTC),
        provider="tushare",
        run_id="future-bar-version",
    )
    future_bar = original_bar.model_copy(update={"pit": future_pit})
    sessions[1] = sessions[1].model_copy(update={"bars": (future_bar,)})

    with pytest.raises(BacktestContractError, match="after replay_as_of"):
        simulate_daily_backtest(_request(sessions=tuple(sessions)))


def test_held_positions_fail_closed_on_conflicting_or_incomplete_evidence() -> None:
    full_day = _suspension(D2, SuspensionState.FULL_DAY_SUSPENSION)
    with pytest.raises(BacktestContractError, match="conflicts with daily bar"):
        simulate_daily_backtest(
            _request(
                signals=(),
                sessions=_sessions(d2_suspension=full_day),
                initial_state=_initial_holding(),
            )
        )

    with pytest.raises(BacktestContractError, match="coverage is incomplete"):
        simulate_daily_backtest(
            _request(
                signals=(),
                sessions=_sessions(d2_corporate_coverage=False),
                initial_state=_initial_holding(),
            )
        )

    invalid_limit_bar = _bar(
        D2,
        open_price="10.00",
        high="12.00",
        low="9.50",
        close="12.00",
    )
    with pytest.raises(BacktestContractError, match="outside its price limit"):
        simulate_daily_backtest(
            _request(
                signals=(),
                sessions=_sessions(d2_bar=invalid_limit_bar),
                initial_state=_initial_holding(),
            )
        )


def test_future_initial_state_and_marks_are_rejected() -> None:
    future_state = PortfolioState(
        state_as_of=_utc(D2, time(8)),
        cash_cny=Decimal("100000.00"),
    )
    with pytest.raises(pydantic.ValidationError, match="predate"):
        _request(initial_state=future_state)

    with pytest.raises(pydantic.ValidationError, match="marks cannot postdate"):
        PortfolioState(
            state_as_of=_utc(date(2025, 1, 1), time(8)),
            cash_cny=Decimal("90000.00"),
            inventory_lots=_initial_holding().inventory_lots,
            valuation_marks=(
                ValuationMark(
                    symbol=SYMBOL,
                    price_cny=Decimal("10.00"),
                    as_of_session_date=D1,
                    available_at=_utc(date(2024, 12, 31), time(15, 5)),
                    source_reference="fixture://impossible-future-mark",
                    source_content_sha256="b" * 64,
                ),
            ),
        )


def test_aggregate_position_above_maximum_is_rejected_at_state_and_request_entry() -> None:
    payload = _two_lot_state_payload(MAX_SHARE_QUANTITY, 1)

    with pytest.raises(
        pydantic.ValidationError,
        match=r"aggregate position.*MAX_SHARE_QUANTITY",
    ):
        PortfolioState.model_validate(payload, strict=True)

    unchecked_state = PortfolioState.model_construct(**payload)
    with pytest.raises(
        pydantic.ValidationError,
        match=r"aggregate position.*MAX_SHARE_QUANTITY",
    ):
        _request(signals=(), initial_state=unchecked_state)


def test_aggregate_position_exactly_at_maximum_is_accepted_at_request_entry() -> None:
    state = PortfolioState.model_validate(
        _two_lot_state_payload(MAX_SHARE_QUANTITY - 1, 1),
        strict=True,
    )

    request = _request(signals=(), initial_state=state)

    assert sum(
        lot.quantity_shares for lot in request.initial_state.inventory_lots
    ) == MAX_SHARE_QUANTITY


def test_arbitrary_cash_quantum_rounds_to_a_true_multiple() -> None:
    request = _request(
        signals=(_intent(quantity=1),),
        initial_state=PortfolioState(
            state_as_of=_utc(date(2024, 12, 31), time(15, 10)),
            cash_cny=Decimal("100.00"),
        ),
    )
    request = request.model_copy(
        update={
            "policy": request.policy.model_copy(
                update={"cash_quantum_cny": Decimal("0.05")}
            ),
            "security_history": (_security(lot_size=1),),
        }
    )

    result = simulate_daily_backtest(request)

    assert result.final_state.cash_cny == Decimal("85.00")
    assert result.final_state.cash_cny % Decimal("0.05") == 0
    assert result.final_state.inventory_lots[0].book_cost_cny == Decimal("15.00")


def test_odd_lot_sale_may_use_portfolio_cash_when_fees_exceed_proceeds() -> None:
    low_price_bar = _bar(
        D2,
        open_price="1.00",
        high="1.10",
        low="0.90",
        close="1.00",
        pre_close="1.00",
    )
    sessions = list(_sessions(d2_bar=low_price_bar))
    prior_low_price_bar = _bar(
        D1,
        open_price="1.00",
        high="1.10",
        low="0.90",
        close="1.00",
        pre_close="1.00",
    )
    sessions[0] = sessions[0].model_copy(
        update={
            "bars": (prior_low_price_bar,),
            "opening_execution_evidence": (_opening(D1, prior_low_price_bar),),
        }
    )
    request = _request(
        signals=(_intent(side=OrderSide.SELL, quantity=1),),
        sessions=tuple(sessions),
        initial_state=_initial_holding(quantity=1, cash="10.00", mark_price="1.00"),
    ).model_copy(update={"security_history": (_security(lot_size=1),)})

    result = simulate_daily_backtest(request)

    assert result.orders[0].status is OrderStatus.FILLED
    assert result.orders[0].filled_notional_cny < result.orders[0].fees.total_cny
    assert result.final_state.cash_cny >= 0
    assert result.final_state.inventory_lots == ()


def test_full_position_odd_lot_sale_uses_raw_share_capacity_before_lot_floor() -> None:
    capacity_amount = Decimal("10000")
    request = _request(
        signals=(_intent(side=OrderSide.SELL, quantity=50),),
        sessions=_sessions(d2_capacity=str(capacity_amount)),
        initial_state=_initial_holding(quantity=50),
    )
    raw_capacity_shares = (
        capacity_amount
        * request.policy.slippage_capacity.maximum_participation_rate
        / Decimal("10.00")
    )

    result = simulate_daily_backtest(request)

    assert raw_capacity_shares == Decimal("50")
    assert result.orders[0].capacity_shares == 50
    assert result.orders[0].status is OrderStatus.FILLED
    assert result.orders[0].filled_shares == 50
    assert result.final_state.inventory_lots == ()


def test_share_and_order_fill_ratios_include_unpriced_blocked_orders() -> None:
    result = simulate_daily_backtest(
        _request(
            signals=(
                _intent(quantity=100),
                _intent(
                    order_id="expires",
                    signal_id="expires-signal",
                    quantity=900,
                    signal_day=D3,
                ),
            )
        )
    )

    assert result.summary.requested_shares == 1000
    assert result.summary.filled_shares == 100
    assert result.summary.fill_ratio == Decimal("0.1")
    assert result.summary.order_fill_ratio == Decimal("0.5")
    assert result.summary.unpriced_requested_order_count == 1


def test_public_boundary_and_result_accounting_resist_model_copy_tampering() -> None:
    tampered_request = _request().model_copy(update={"sessions": ()})
    with pytest.raises(BacktestContractError, match="defensive validation"):
        simulate_daily_backtest(tampered_request)

    result = simulate_daily_backtest(_request())
    payload = result.model_dump(mode="python", exclude_none=False)
    payload["daily"][0]["nav_cny"] += Decimal("1.00")
    unhashed = {key: value for key, value in payload.items() if key != "result_id"}
    payload["result_id"] = canonical_sha256("daily-backtest-result.v1", unhashed)
    with pytest.raises(pydantic.ValidationError, match="daily NAV"):
        BacktestResult.model_validate(payload, strict=True)


def test_request_and_result_hash_bind_all_input_evidence() -> None:
    first_request = _request()
    sessions = list(first_request.sessions)
    opening = sessions[1].opening_execution_evidence[0].model_copy(
        update={"source_reference": "fixture://opening/reconciled-second-source"}
    )
    sessions[1] = sessions[1].model_copy(
        update={"opening_execution_evidence": (opening,)}
    )
    second_request = first_request.model_copy(update={"sessions": tuple(sessions)})

    first = simulate_daily_backtest(first_request)
    second = simulate_daily_backtest(second_request)

    assert first.request_sha256 == first_request.request_sha256
    assert second.request_sha256 == second_request.request_sha256
    assert first.request_sha256 != second.request_sha256
    assert first.result_id != second.result_id


def test_canonical_hash_rejects_non_string_mapping_keys() -> None:
    with pytest.raises(TypeError, match="string keys"):
        canonical_sha256("fixture", {1: "ambiguous"})


def test_request_requires_every_supplied_session_to_close_before_replay() -> None:
    payload = _request().model_dump(mode="python", exclude_none=False)
    payload["replay_as_of"] = _utc(D3, time(14, 59))

    with pytest.raises(pydantic.ValidationError, match="close by replay_as_of"):
        BacktestRequest.model_validate(payload, strict=True)


def test_final_state_uses_the_last_replayed_close_not_the_knowledge_cutoff() -> None:
    replay_cutoff = datetime(2099, 1, 1, tzinfo=UTC)
    request = _request(
        signals=(),
        initial_state=_initial_holding(),
    ).model_copy(update={"replay_as_of": replay_cutoff})

    result = simulate_daily_backtest(request)

    expected_economic_state_time = _utc(D3, time(15))
    assert result.replay_as_of == replay_cutoff
    assert result.final_state.state_as_of == expected_economic_state_time
    assert result.final_state.state_as_of < result.replay_as_of
    assert result.final_state.valuation_marks[0].available_at > (
        result.final_state.state_as_of
    )
    assert result.final_state.valuation_marks[0].available_at <= result.replay_as_of


def test_result_state_time_cannot_exceed_replay_or_change_the_final_local_date() -> None:
    replay_cutoff = _utc(D3, time(15, 30))
    result = simulate_daily_backtest(
        _request(signals=()).model_copy(update={"replay_as_of": replay_cutoff})
    )

    after_replay = result.model_dump(mode="python", exclude_none=False)
    later_same_session_day = _utc(D3, time(16))
    after_replay["daily"][-1]["session_close_at"] = later_same_session_day
    after_replay["final_state"]["state_as_of"] = later_same_session_day
    with pytest.raises(pydantic.ValidationError, match="replay_as_of"):
        BacktestResult.model_validate(after_replay, strict=True)

    wrong_local_date = result.model_dump(mode="python", exclude_none=False)
    next_session_day = _utc(D4, time(15))
    wrong_local_date["daily"][-1]["session_close_at"] = next_session_day
    wrong_local_date["final_state"]["state_as_of"] = next_session_day
    with pytest.raises(pydantic.ValidationError, match="local session_date"):
        BacktestResult.model_validate(wrong_local_date, strict=True)

    mismatched_final_state = result.model_dump(mode="python", exclude_none=False)
    mismatched_final_state["final_state"]["state_as_of"] = later_same_session_day
    with pytest.raises(pydantic.ValidationError, match="final session close"):
        BacktestResult.model_validate(mismatched_final_state, strict=True)


def test_held_position_rejects_security_master_known_only_after_session_open() -> None:
    suspended = _suspension(D2, SuspensionState.FULL_DAY_SUSPENSION)
    sessions = list(_sessions(d2_suspension=suspended))
    sessions[1] = sessions[1].model_copy(
        update={"bars": (), "opening_execution_evidence": ()}
    )
    historical_security = _security(effective_to=D2)
    future_known_security = _security(
        effective_from=D2,
        pit=_pit(
            event_time=_utc(D2, time(9, 31)),
            available_at=_utc(D2, time(10)),
            run_id="security-known-after-open",
        ),
    )
    request = _request(
        signals=(),
        sessions=tuple(sessions),
        initial_state=_initial_holding(),
    ).model_copy(
        update={"security_history": (historical_security, future_known_security)}
    )

    with pytest.raises(BacktestContractError, match="PIT-visible security record"):
        simulate_daily_backtest(request)


def test_opening_observation_must_precede_the_official_open() -> None:
    sessions = list(_sessions())
    opening = sessions[1].opening_execution_evidence[0].model_copy(
        update={
            "observation_window_start_at": _utc(D2, time(9, 31)),
            "observation_window_end_at": _utc(D2, time(9, 35)),
        }
    )
    sessions[1] = sessions[1].model_copy(
        update={"opening_execution_evidence": (opening,)}
    )

    with pytest.raises(BacktestContractError, match="pre-open auction window"):
        simulate_daily_backtest(_request(sessions=tuple(sessions)))


def test_opening_evidence_cannot_be_available_before_observation_ends() -> None:
    opening = _opening(D2, _bar(D2))
    payload = opening.model_dump(mode="python", exclude_none=False)
    payload["available_at"] = _utc(D2, time(9, 24))

    with pytest.raises(pydantic.ValidationError, match="before its window ends"):
        OpeningExecutionEvidence.model_validate(payload, strict=True)


def test_tick_unaligned_bar_and_opening_evidence_fail_closed() -> None:
    unaligned_bar_result = simulate_daily_backtest(
        _request(sessions=_sessions(d2_bar=_bar(D2, open_price="10.001")))
    )
    assert unaligned_bar_result.orders[0].status is OrderStatus.BLOCKED
    assert unaligned_bar_result.orders[0].reasons == (
        OrderReason.MARKET_EVIDENCE_UNKNOWN,
    )

    sessions = list(_sessions())
    opening = sessions[1].opening_execution_evidence[0].model_copy(
        update={"minimum_execution_price_cny": Decimal("9.505")}
    )
    sessions[1] = sessions[1].model_copy(
        update={"opening_execution_evidence": (opening,)}
    )
    unaligned_opening_result = simulate_daily_backtest(
        _request(sessions=tuple(sessions))
    )
    assert unaligned_opening_result.orders[0].status is OrderStatus.BLOCKED
    assert unaligned_opening_result.orders[0].reasons == (
        OrderReason.OPENING_EXECUTION_EVIDENCE_UNKNOWN,
    )


def test_equivalent_decimal_representations_hash_identically() -> None:
    first_request = _request()
    second_request = first_request.model_copy(
        update={
            "initial_state": first_request.initial_state.model_copy(
                update={"cash_cny": Decimal("100000.0000")}
            )
        }
    )

    assert first_request.request_sha256 == second_request.request_sha256
    assert simulate_daily_backtest(first_request).result_id == simulate_daily_backtest(
        second_request
    ).result_id


def test_simulation_is_independent_of_ambient_decimal_precision() -> None:
    request = _request(sessions=_sessions(d2_capacity="12345678"))
    results = []
    for precision in (6, 10, 16, 28, 50):
        with localcontext() as context:
            context.prec = precision
            results.append(simulate_daily_backtest(request))

    assert all(result == results[0] for result in results[1:])
    assert len({result.result_id for result in results}) == 1


def test_no_limit_session_still_enforces_rule_minimum_execution_price() -> None:
    minimum_bar_d1 = _bar(
        D1,
        open_price="0.05",
        high="0.05",
        low="0.05",
        close="0.05",
        pre_close="0.05",
    )
    minimum_bar_d2 = _bar(
        D2,
        open_price="0.05",
        high="0.05",
        low="0.05",
        close="0.05",
        pre_close="0.05",
    )
    minimum_bar_d3 = _bar(
        D3,
        open_price="0.05",
        high="0.05",
        low="0.05",
        close="0.05",
        pre_close="0.05",
    )
    sessions = (
        _session(
            D1,
            previous_open=date(2024, 12, 31),
            next_open=D2,
            bar=minimum_bar_d1,
        ),
        _session(D2, previous_open=D1, next_open=D3, bar=minimum_bar_d2),
        _session(D3, previous_open=D2, next_open=D4, bar=minimum_bar_d3),
    )
    no_limit_event = SecurityTradingEventRecord(
        symbol=SYMBOL,
        event_type=SecurityTradingEventType.RESUMPTION,
        event_date=D2,
        effective_from=D2,
        effective_to=D3,
        price_limit_effect=PriceLimitEventEffect.NO_PRICE_LIMIT,
        source_document_reference="fixture://event/resumption-no-limit",
        pit=_pit(run_id="no-limit-event"),
    )
    request = _request(
        signals=(_intent(side=OrderSide.SELL),),
        sessions=sessions,
        initial_state=_initial_holding(mark_price="0.05"),
    ).model_copy(
        update={
            "market_rule_history": (_rule(minimum_price=Decimal("0.05")),),
            "security_event_history": (no_limit_event,),
        }
    )

    result = simulate_daily_backtest(request)

    assert result.orders[0].status is OrderStatus.NO_FILL
    assert result.orders[0].reasons == (
        OrderReason.MODEL_PRICE_OUTSIDE_PRICE_LIMIT,
    )


def test_portfolio_state_requires_canonical_inventory_lot_order() -> None:
    first = _initial_holding(acquired=date(2024, 12, 30)).inventory_lots[0]
    second = first.model_copy(
        update={
            "lot_id": "later-lot",
            "acquired_session_date": date(2024, 12, 31),
        }
    )
    payload = _initial_holding().model_dump(mode="python", exclude_none=False)
    payload["inventory_lots"] = (second, first)

    with pytest.raises(pydantic.ValidationError, match="canonically sorted"):
        PortfolioState.model_validate(payload, strict=True)


def test_result_rejects_zero_fill_participation_and_forged_sellable_shares() -> None:
    filled = simulate_daily_backtest(_request())
    filled_payload = filled.model_dump(mode="python", exclude_none=False)
    filled_payload["orders"][0]["participation_rate"] = Decimal("0")
    with pytest.raises(pydantic.ValidationError, match="positive participation"):
        BacktestResult.model_validate(filled_payload, strict=True)

    held = simulate_daily_backtest(
        _request(signals=(), initial_state=_initial_holding())
    )
    held_payload = held.model_dump(mode="python", exclude_none=False)
    held_payload["daily"][0]["positions"][0]["sellable_shares"] = 0
    with pytest.raises(pydantic.ValidationError, match="reconcile to inventory lots"):
        BacktestResult.model_validate(held_payload, strict=True)


def test_result_readiness_cannot_diverge_from_coverage_evidence() -> None:
    result = simulate_daily_backtest(_request())
    payload = result.model_dump(mode="python", exclude_none=False)
    payload["history_coverage_attested"] = False

    with pytest.raises(pydantic.ValidationError, match="readiness does not match"):
        BacktestResult.model_validate(payload, strict=True)


def test_cash_quantum_uses_one_settlement_rounding_for_exact_half_quantum() -> None:
    bar = _bar(
        D2,
        open_price="10.025",
        high="10.500",
        low="9.500",
        close="10.100",
        pre_close="10.000",
    )
    request = _request(
        signals=(_intent(quantity=1),),
        sessions=_sessions(d2_bar=bar),
        initial_state=PortfolioState(
            state_as_of=_utc(date(2024, 12, 31), time(15, 10)),
            cash_cny=Decimal("100.00"),
        ),
    )
    zero_slippage = request.policy.slippage_capacity.model_copy(
        update={
            "base_slippage_rate": Decimal("0"),
            "volatility_coefficient": Decimal("0"),
            "participation_coefficient": Decimal("0"),
        }
    )
    no_fee = _fee().model_copy(
        update={
            "broker_commission_rate": Decimal("0"),
            "minimum_broker_commission_cny": Decimal("0"),
            "buy_transfer_fee_rate": Decimal("0"),
            "sell_transfer_fee_rate": Decimal("0"),
            "buy_handling_fee_rate": Decimal("0"),
            "sell_handling_fee_rate": Decimal("0"),
            "buy_stamp_duty_rate": Decimal("0"),
            "sell_stamp_duty_rate": Decimal("0"),
        }
    )
    request = request.model_copy(
        update={
            "policy": request.policy.model_copy(
                update={
                    "cash_quantum_cny": Decimal("0.05"),
                    "slippage_capacity": zero_slippage,
                }
            ),
            "security_history": (_security(lot_size=1),),
            "market_rule_history": (_rule(tick_size=Decimal("0.005")),),
            "fee_schedule_history": (no_fee,),
        }
    )

    result = simulate_daily_backtest(request)

    assert result.orders[0].filled_notional_cny == Decimal("10.025")
    assert result.final_state.cash_cny == Decimal("89.95")
    assert result.final_state.inventory_lots[0].book_cost_cny == Decimal("10.05")
    assert (
        request.initial_state.cash_cny - result.final_state.cash_cny
        == result.final_state.inventory_lots[0].book_cost_cny
    )
