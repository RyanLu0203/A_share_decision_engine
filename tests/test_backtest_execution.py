from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest

from ashare_decision_engine.backtest.contracts import (
    BacktestContractError,
    FeeScheduleRecord,
    LiquidityCapacityEvidence,
    OrderSide,
    SlippageCapacityPolicy,
)
from ashare_decision_engine.backtest.execution import (
    calculate_capacity_share_limit,
    calculate_capacity_shares,
    calculate_fees,
    calculate_slippage_price,
    resolve_fee_schedule,
)


def _fee_schedule(
    schedule_id: str = "fees-2025",
    *,
    effective_from: date = date(2025, 1, 1),
    effective_to: date | None = None,
    available_at: datetime = datetime(2024, 12, 20, tzinfo=UTC),
    broker_commission_rate: str = "0.0003",
    minimum_broker_commission_cny: str = "5",
) -> FeeScheduleRecord:
    return FeeScheduleRecord(
        schedule_id=schedule_id,
        effective_from=effective_from,
        effective_to=effective_to,
        available_at=available_at,
        broker_commission_rate=Decimal(broker_commission_rate),
        minimum_broker_commission_cny=Decimal(minimum_broker_commission_cny),
        buy_transfer_fee_rate=Decimal("0.00001"),
        sell_transfer_fee_rate=Decimal("0.00002"),
        buy_handling_fee_rate=Decimal("0.00002"),
        sell_handling_fee_rate=Decimal("0.00003"),
        buy_stamp_duty_rate=Decimal("0"),
        sell_stamp_duty_rate=Decimal("0.0005"),
        broker_policy_reference=f"broker:{schedule_id}",
        statutory_source_reference=f"statutory:{schedule_id}",
    )


def _policy(
    *,
    capacity_lookback_sessions: int = 20,
    maximum_participation_rate: str = "0.10",
    base_slippage_rate: str = "0.001",
    volatility_coefficient: str = "0.01",
    participation_coefficient: str = "0.02",
    maximum_slippage_rate: str = "0.05",
) -> SlippageCapacityPolicy:
    return SlippageCapacityPolicy(
        capacity_lookback_sessions=capacity_lookback_sessions,
        maximum_participation_rate=Decimal(maximum_participation_rate),
        base_slippage_rate=Decimal(base_slippage_rate),
        volatility_coefficient=Decimal(volatility_coefficient),
        participation_coefficient=Decimal(participation_coefficient),
        maximum_slippage_rate=Decimal(maximum_slippage_rate),
    )


def _capacity_evidence(
    *,
    lookback_sessions: int = 20,
    lagged_median_amount_cny: str = "1000500",
    annualized_volatility: str = "0.123",
    available_at: datetime = datetime(2025, 1, 3, 15, tzinfo=UTC),
    source_content_sha256: str = "a" * 64,
) -> LiquidityCapacityEvidence:
    return LiquidityCapacityEvidence(
        symbol="600000.SH",
        execution_session_date=date(2025, 1, 6),
        as_of_session_date=date(2025, 1, 3),
        lookback_sessions=lookback_sessions,
        lagged_median_amount_cny=Decimal(lagged_median_amount_cny),
        annualized_volatility=Decimal(annualized_volatility),
        available_at=available_at,
        source_reference="lagged-liquidity:600000.SH:2025-01-03",
        source_content_sha256=source_content_sha256,
    )


def test_capacity_evidence_normalizes_pit_clock_and_retains_source_digest() -> None:
    china_standard_time = timezone(timedelta(hours=8))
    evidence = _capacity_evidence(
        available_at=datetime(2025, 1, 3, 15, tzinfo=china_standard_time),
        source_content_sha256="1" * 64,
    )

    assert evidence.available_at == datetime(2025, 1, 3, 7, tzinfo=UTC)
    assert evidence.source_content_sha256 == "1" * 64


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"available_at": datetime(2025, 1, 3, 15)}, "timezone-aware"),
        ({"available_at": "2025-01-03T15:00:00Z"}, "explicit datetime"),
        ({"source_content_sha256": "a" * 63}, "source_content_sha256"),
        ({"source_content_sha256": "A" * 64}, "source_content_sha256"),
    ],
)
def test_capacity_evidence_rejects_invalid_pit_or_source_digest(
    updates: dict[str, object],
    message: str,
) -> None:
    payload = _capacity_evidence().model_dump(mode="python")
    payload.update(updates)

    with pytest.raises(ValueError, match=message):
        LiquidityCapacityEvidence.model_validate(payload, strict=True)


def test_fee_schedule_resolution_uses_half_open_effective_intervals_and_pit() -> None:
    old = _fee_schedule(
        "fees-2024",
        effective_from=date(2024, 1, 1),
        effective_to=date(2025, 1, 1),
        available_at=datetime(2023, 12, 20, tzinfo=UTC),
    )
    current = _fee_schedule()
    history = (current, old)

    assert (
        resolve_fee_schedule(
            history,
            date(2024, 12, 31),
            datetime(2024, 12, 31, 8, tzinfo=UTC),
        ).schedule_id
        == "fees-2024"
    )
    assert (
        resolve_fee_schedule(
            history,
            date(2025, 1, 1),
            datetime(2024, 12, 31, 8, tzinfo=UTC),
        ).schedule_id
        == "fees-2025"
    )


def test_fee_schedule_resolution_fails_on_zero_or_multiple_visible_matches() -> None:
    future = _fee_schedule(available_at=datetime(2025, 1, 2, tzinfo=UTC))
    with pytest.raises(BacktestContractError, match="found 0"):
        resolve_fee_schedule(
            (future,),
            date(2025, 1, 1),
            datetime(2025, 1, 1, tzinfo=UTC),
        )

    overlapping = _fee_schedule(
        "overlap",
        effective_from=date(2024, 12, 1),
        available_at=datetime(2024, 11, 1, tzinfo=UTC),
    )
    with pytest.raises(BacktestContractError, match="found 2"):
        resolve_fee_schedule(
            (_fee_schedule(), overlapping),
            date(2025, 1, 2),
            datetime(2025, 1, 2, tzinfo=UTC),
        )


@pytest.mark.parametrize(
    ("history", "session_date", "decision_time", "message"),
    [
        ("not-history", date(2025, 1, 1), datetime(2025, 1, 1, tzinfo=UTC), "iterable"),
        ((_fee_schedule(),), datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 1, tzinfo=UTC), "exact date"),
        ((_fee_schedule(),), date(2025, 1, 1), datetime(2025, 1, 1), "timezone-aware"),
        ((object(),), date(2025, 1, 1), datetime(2025, 1, 1, tzinfo=UTC), "non-canonical"),
    ],
)
def test_fee_schedule_resolution_rejects_ambiguous_input_types(
    history: object,
    session_date: object,
    decision_time: object,
    message: str,
) -> None:
    with pytest.raises(BacktestContractError, match=message):
        resolve_fee_schedule(  # type: ignore[arg-type]
            history,
            session_date,
            decision_time,
        )


def test_fee_components_are_side_specific_and_independently_half_up_rounded() -> None:
    schedule = _fee_schedule()
    buy = calculate_fees(
        Decimal("12345.67"),
        OrderSide.BUY,
        schedule,
        Decimal("0.01"),
    )
    sell = calculate_fees(
        Decimal("12345.67"),
        OrderSide.SELL,
        schedule,
        Decimal("0.01"),
    )

    assert buy.broker_commission_cny == Decimal("5")
    assert buy.transfer_fee_cny == Decimal("0.12")
    assert buy.handling_fee_cny == Decimal("0.25")
    assert buy.stamp_duty_cny == Decimal("0")
    assert buy.total_cny == Decimal("5.37")
    assert sell.broker_commission_cny == Decimal("5")
    assert sell.transfer_fee_cny == Decimal("0.25")
    assert sell.handling_fee_cny == Decimal("0.37")
    assert sell.stamp_duty_cny == Decimal("6.17")
    assert sell.total_cny == Decimal("11.79")


def test_fee_rounding_uses_half_up_and_zero_notional_avoids_the_minimum() -> None:
    schedule = _fee_schedule(
        broker_commission_rate="0.01",
        minimum_broker_commission_cny="0",
    )
    rounded = calculate_fees(
        Decimal("100.5"),
        OrderSide.BUY,
        schedule,
        Decimal("0.01"),
    )
    zero = calculate_fees(Decimal("0"), OrderSide.BUY, schedule, Decimal("0.01"))

    assert rounded.broker_commission_cny == Decimal("1.01")
    assert zero.total_cny == Decimal("0")


def test_fee_rounding_supports_an_arbitrary_positive_cash_quantum() -> None:
    schedule = _fee_schedule(
        broker_commission_rate="0.01",
        minimum_broker_commission_cny="0",
    )

    result = calculate_fees(
        Decimal("102.5"),
        OrderSide.BUY,
        schedule,
        Decimal("0.05"),
    )

    assert result.broker_commission_cny == Decimal("1.05")
    assert all(
        component % Decimal("0.05") == 0
        for component in (
            result.broker_commission_cny,
            result.transfer_fee_cny,
            result.handling_fee_cny,
            result.stamp_duty_cny,
        )
    )


@pytest.mark.parametrize(
    ("notional", "side", "quantum", "message"),
    [
        (1, OrderSide.BUY, Decimal("0.01"), "explicit Decimal"),
        (Decimal("-1"), OrderSide.BUY, Decimal("0.01"), "non-negative"),
        (Decimal("1"), "BUY", Decimal("0.01"), "OrderSide"),
        (Decimal("1"), OrderSide.BUY, Decimal("0"), "positive"),
    ],
)
def test_fee_calculation_rejects_lossy_or_invalid_values(
    notional: object,
    side: object,
    quantum: object,
    message: str,
) -> None:
    with pytest.raises(BacktestContractError, match=message):
        calculate_fees(  # type: ignore[arg-type]
            notional,
            side,
            _fee_schedule(),
            quantum,
        )


def test_capacity_uses_lagged_amount_and_floors_to_whole_lots() -> None:
    evidence = _capacity_evidence()
    policy = _policy()

    assert calculate_capacity_share_limit(evidence, Decimal("10"), policy) == 10_005
    assert calculate_capacity_shares(evidence, Decimal("10"), 100, policy) == 10_000
    assert (
        calculate_capacity_shares(
            _capacity_evidence(annualized_volatility="9.99"),
            Decimal("10"),
            100,
            policy,
        )
        == 10_000
    )
    assert (
        calculate_capacity_shares(
            _capacity_evidence(lagged_median_amount_cny="9000"),
            Decimal("10"),
            100,
            policy,
        )
        == 0
    )
    assert (
        calculate_capacity_share_limit(
            _capacity_evidence(lagged_median_amount_cny="9000"),
            Decimal("10"),
            policy,
        )
        == 90
    )


@pytest.mark.parametrize(
    ("evidence", "price", "lot_size", "policy", "message"),
    [
        (_capacity_evidence(lookback_sessions=19), Decimal("10"), 100, _policy(), "lookback"),
        (_capacity_evidence(), 10, 100, _policy(), "explicit Decimal"),
        (_capacity_evidence(), Decimal("0"), 100, _policy(), "positive"),
        (_capacity_evidence(), Decimal("10"), True, _policy(), "strict positive integer"),
        (_capacity_evidence(), Decimal("10"), 100, object(), "SlippageCapacityPolicy"),
    ],
)
def test_capacity_fails_closed_on_incompatible_inputs(
    evidence: object,
    price: object,
    lot_size: object,
    policy: object,
    message: str,
) -> None:
    with pytest.raises(BacktestContractError, match=message):
        calculate_capacity_shares(  # type: ignore[arg-type]
            evidence,
            price,
            lot_size,
            policy,
        )


def test_slippage_uses_lagged_volatility_participation_and_directional_ticks() -> None:
    evidence = _capacity_evidence()
    policy = _policy()

    buy = calculate_slippage_price(
        Decimal("10"),
        OrderSide.BUY,
        evidence,
        Decimal("0.037"),
        Decimal("0.01"),
        policy,
    )
    sell = calculate_slippage_price(
        Decimal("10"),
        OrderSide.SELL,
        evidence,
        Decimal("0.037"),
        Decimal("0.01"),
        policy,
    )

    assert buy == Decimal("10.03")
    assert sell == Decimal("9.97")
    assert buy % Decimal("0.01") == 0
    assert sell % Decimal("0.01") == 0


def test_slippage_is_capped_before_arbitrary_tick_rounding() -> None:
    evidence = _capacity_evidence(annualized_volatility="10")
    policy = _policy()

    assert (
        calculate_slippage_price(
            Decimal("10"),
            OrderSide.BUY,
            evidence,
            Decimal("0.10"),
            Decimal("0.05"),
            policy,
        )
        == Decimal("10.50")
    )
    assert (
        calculate_slippage_price(
            Decimal("10"),
            OrderSide.SELL,
            evidence,
            Decimal("0.10"),
            Decimal("0.05"),
            policy,
        )
        == Decimal("9.50")
    )


@pytest.mark.parametrize(
    ("price", "side", "evidence", "participation", "tick", "policy", "message"),
    [
        (10, OrderSide.BUY, _capacity_evidence(), Decimal("0.01"), Decimal("0.01"), _policy(), "explicit Decimal"),
        (Decimal("10"), "BUY", _capacity_evidence(), Decimal("0.01"), Decimal("0.01"), _policy(), "OrderSide"),
        (Decimal("10"), OrderSide.BUY, _capacity_evidence(), Decimal("0.1001"), Decimal("0.01"), _policy(), "maximum_participation"),
        (Decimal("10"), OrderSide.BUY, _capacity_evidence(), Decimal("0.01"), Decimal("0"), _policy(), "positive"),
        (Decimal("10"), OrderSide.BUY, _capacity_evidence(lookback_sessions=19), Decimal("0.01"), Decimal("0.01"), _policy(), "lookback"),
    ],
)
def test_slippage_rejects_invalid_or_incompatible_values(
    price: object,
    side: object,
    evidence: object,
    participation: object,
    tick: object,
    policy: object,
    message: str,
) -> None:
    with pytest.raises(BacktestContractError, match=message):
        calculate_slippage_price(  # type: ignore[arg-type]
            price,
            side,
            evidence,
            participation,
            tick,
            policy,
        )


def test_execution_math_defensively_revalidates_model_copy_tampering() -> None:
    tampered_schedule = _fee_schedule().model_copy(
        update={"broker_commission_rate": 0.1}
    )
    with pytest.raises(BacktestContractError, match="defensive validation"):
        calculate_fees(
            Decimal("100"),
            OrderSide.BUY,
            tampered_schedule,
            Decimal("0.01"),
        )

    tampered_evidence = _capacity_evidence().model_copy(
        update={"lagged_median_amount_cny": Decimal("-1")}
    )
    with pytest.raises(BacktestContractError, match="defensive validation"):
        calculate_capacity_shares(
            tampered_evidence,
            Decimal("10"),
            100,
            _policy(),
        )


def test_execution_math_is_independent_of_ambient_decimal_precision() -> None:
    schedule = _fee_schedule(
        broker_commission_rate="0.000123456789",
        minimum_broker_commission_cny="0",
    )
    results = []
    for precision in (4, 5, 6, 8, 28, 50):
        with localcontext() as context:
            context.prec = precision
            results.append(
                calculate_fees(
                    Decimal("987654321.987654321"),
                    OrderSide.SELL,
                    schedule,
                    Decimal("0.01"),
                )
            )

    assert len(set(results)) == 1


def test_capacity_rejects_numeric_domains_beyond_exact_or_share_bounds() -> None:
    too_wide = _capacity_evidence(
        lagged_median_amount_cny="1" + "9" * 203,
    )
    with pytest.raises(BacktestContractError, match="128 significant digits"):
        calculate_capacity_shares(
            too_wide,
            Decimal("1e200"),
            100,
            _policy(maximum_participation_rate="0.05"),
        )

    with pytest.raises(BacktestContractError, match="supported share quantity"):
        calculate_capacity_shares(
            _capacity_evidence(lagged_median_amount_cny="1e30"),
            Decimal("1"),
            100,
            _policy(maximum_participation_rate="0.10"),
        )


def test_fee_and_slippage_entry_points_reject_overwide_decimal_inputs() -> None:
    with pytest.raises(BacktestContractError, match="128 significant digits"):
        calculate_fees(
            Decimal("9" * 129),
            OrderSide.BUY,
            _fee_schedule(),
            Decimal("0.01"),
        )

    with pytest.raises(BacktestContractError, match="128 significant digits"):
        calculate_slippage_price(
            Decimal("10"),
            OrderSide.BUY,
            _capacity_evidence(),
            Decimal("0." + "1" * 129),
            Decimal("0.01"),
            _policy(),
        )
