from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal

import pyarrow as pa
import pytest

from ashare_decision_engine.backtest import research as research_module
from ashare_decision_engine.backtest.contracts import (
    BacktestContractError,
    BacktestInputMode,
    BacktestPolicy,
    BacktestReadiness,
    BacktestRequest,
    BacktestResult,
    BacktestSessionInput,
    FeeScheduleRecord,
    PortfolioState,
    SlippageCapacityPolicy,
    canonical_sha256,
)
from ashare_decision_engine.backtest.research import (
    research_orders_from_arrow,
    run_vectorized_research_backtest,
)
from ashare_decision_engine.backtest.simulator import simulate_daily_backtest
from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.data.trading_calendar import TradingSessionRecord

_COLUMNS = (
    "order_id",
    "signal_id",
    "symbol",
    "side",
    "quantity_shares",
    "signal_session_date",
    "generated_at",
)
_SCHEMA = pa.schema(
    [
        ("order_id", pa.string()),
        ("signal_id", pa.string()),
        ("symbol", pa.string()),
        ("side", pa.string()),
        ("quantity_shares", pa.int64()),
        ("signal_session_date", pa.date32()),
        ("generated_at", pa.timestamp("us", tz="UTC")),
    ]
)


def _row(
    order_id: str,
    *,
    symbol: str,
    side: str,
    signal_date: date = date(2025, 1, 3),
) -> dict[str, object]:
    return {
        "order_id": order_id,
        "signal_id": f"signal-{signal_date.isoformat()}",
        "symbol": symbol,
        "side": side,
        "quantity_shares": 100,
        "signal_session_date": signal_date,
        "generated_at": datetime(
            signal_date.year,
            signal_date.month,
            signal_date.day,
            7,
            30,
            tzinfo=UTC,
        ),
    }


def _table(rows: list[dict[str, object]]) -> object:
    return pa.Table.from_pylist(rows, schema=_SCHEMA)


def _pit() -> PITMetadata:
    return PITMetadata(
        event_time=datetime(2020, 1, 1, tzinfo=UTC),
        available_at=datetime(2020, 1, 1, tzinfo=UTC),
        observed_at=datetime(2025, 1, 1, tzinfo=UTC),
        ingested_at=datetime(2025, 1, 1, 0, 1, tzinfo=UTC),
        provider="fixture",
        ingestion_run_id="research-adapter-fixture",
    )


def _empty_request() -> BacktestRequest:
    policy = BacktestPolicy(
        policy_version="research-adapter-policy.v1",
        cash_quantum_cny=Decimal("0.01"),
        slippage_capacity=SlippageCapacityPolicy(
            capacity_lookback_sessions=20,
            maximum_participation_rate=Decimal("0.05"),
            base_slippage_rate=Decimal("0.001"),
            volatility_coefficient=Decimal("0.01"),
            participation_coefficient=Decimal("0.01"),
            maximum_slippage_rate=Decimal("0.05"),
        ),
    )
    security = SecurityMasterRecord(
        symbol="600000.SH",
        provider_symbols=(
            ProviderSymbol(provider="fixture", symbol="600000.SH"),
        ),
        exchange=Exchange.SSE,
        board=Board.MAIN,
        list_date=date(2020, 1, 1),
        effective_name="fixture",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=RiskWarningStatus.NORMAL,
        lot_size=100,
        effective_from=date(2020, 1, 1),
        pit=_pit(),
    )
    calendar = TradingSessionRecord(
        exchange=Exchange.SSE,
        session_date=date(2025, 1, 3),
        is_open=True,
        next_open_session=date(2025, 1, 6),
        open_time=time(9, 30),
        close_time=time(15),
        rule_version="fixture-calendar.v1",
        pit=_pit(),
    )
    fee_schedule = FeeScheduleRecord(
        schedule_id="fixture-fees.v1",
        effective_from=date(2020, 1, 1),
        available_at=datetime(2020, 1, 1, tzinfo=UTC),
        broker_commission_rate=Decimal("0"),
        minimum_broker_commission_cny=Decimal("0"),
        buy_transfer_fee_rate=Decimal("0"),
        sell_transfer_fee_rate=Decimal("0"),
        buy_handling_fee_rate=Decimal("0"),
        sell_handling_fee_rate=Decimal("0"),
        buy_stamp_duty_rate=Decimal("0"),
        sell_stamp_duty_rate=Decimal("0"),
        broker_policy_reference="fixture://broker-fees",
        statutory_source_reference="fixture://statutory-fees",
    )
    session = BacktestSessionInput(
        session_date=date(2025, 1, 3),
        calendars=(calendar,),
        bars=(),
        suspension_coverage_complete=True,
        corporate_action_coverage_complete=True,
    )
    return BacktestRequest(
        input_mode=BacktestInputMode.SYNTHETIC_SCENARIO,
        policy=policy,
        initial_state=PortfolioState(
            state_as_of=datetime(2025, 1, 2, 7, 0, tzinfo=UTC),
            cash_cny=Decimal("100000"),
        ),
        signals=(),
        sessions=(session,),
        security_history=(security,),
        market_rule_history=(),
        fee_schedule_history=(fee_schedule,),
        replay_as_of=datetime(2025, 1, 7, tzinfo=UTC),
        history_coverage_attested=True,
        market_rule_coverage_attested=False,
        security_event_coverage_attested=True,
        signal_source_reference="fixture://empty-research-signal-batch",
        signal_source_content_sha256="0" * 64,
        data_lineage_reference="fixture://research-request",
    )


def _rehashed_result(payload: dict[str, object]) -> BacktestResult:
    unhashed = {key: value for key, value in payload.items() if key != "result_id"}
    payload["result_id"] = canonical_sha256("daily-backtest-result.v1", unhashed)
    return BacktestResult.model_validate(payload, strict=True)


def test_research_orders_are_strictly_converted_and_canonically_sorted() -> None:
    table = _table(
        [
            _row("buy-late", symbol="600002.SH", side="BUY"),
            _row(
                "buy-early",
                symbol="600001.SH",
                side="BUY",
                signal_date=date(2025, 1, 2),
            ),
            _row("sell-high", symbol="600003.SH", side="SELL"),
            _row("sell-low", symbol="600001.SH", side="SELL"),
        ]
    )

    orders = research_orders_from_arrow(table, source_reference=" research:fixture ")

    assert tuple(item.order_id for item in orders) == (
        "buy-early",
        "sell-low",
        "sell-high",
        "buy-late",
    )
    assert all(item.source_reference == "research:fixture" for item in orders)


@pytest.mark.parametrize("mutation", ["missing", "extra", "reordered"])
def test_research_orders_require_exact_column_order(mutation: str) -> None:
    table = _table([_row("order-1", symbol="600000.SH", side="BUY")])
    if mutation == "missing":
        candidate = table.drop(["generated_at"])
    elif mutation == "extra":
        candidate = table.append_column("extra", pa.array([1]))
    else:
        candidate = table.select((_COLUMNS[1], _COLUMNS[0], *_COLUMNS[2:]))

    with pytest.raises(BacktestContractError, match="columns must exactly equal"):
        research_orders_from_arrow(candidate, source_reference="research:fixture")


def test_research_orders_reject_nulls_and_invalid_domain_values() -> None:
    null_row = _row("null-order", symbol="600000.SH", side="BUY")
    null_row["quantity_shares"] = None
    with pytest.raises(BacktestContractError, match="null"):
        research_orders_from_arrow(
            _table([null_row]),
            source_reference="research:fixture",
        )

    with pytest.raises(BacktestContractError, match="CloseOrderIntent"):
        research_orders_from_arrow(
            _table([_row("bad-side", symbol="600000.SH", side="HOLD")]),
            source_reference="research:fixture",
        )


def test_research_orders_reject_duplicate_order_and_signal_symbol_keys() -> None:
    with pytest.raises(BacktestContractError, match="IDs must be unique"):
        research_orders_from_arrow(
            _table(
                [
                    _row("duplicate", symbol="600000.SH", side="BUY"),
                    _row("duplicate", symbol="600001.SH", side="BUY"),
                ]
            ),
            source_reference="research:fixture",
        )

    with pytest.raises(BacktestContractError, match="signal date and symbol"):
        research_orders_from_arrow(
            _table(
                [
                    _row("buy", symbol="600000.SH", side="BUY"),
                    _row("sell", symbol="600000.SH", side="SELL"),
                ]
            ),
            source_reference="research:fixture",
        )


def test_research_orders_validate_table_protocol_and_source_reference() -> None:
    with pytest.raises(BacktestContractError, match="columns must exactly equal"):
        research_orders_from_arrow(object(), source_reference="research:fixture")
    with pytest.raises(BacktestContractError, match="must not be blank"):
        research_orders_from_arrow(_table([]), source_reference="  ")


def test_vectorized_adapter_rebuilds_request_and_reuses_simulator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _empty_request()
    captured: list[BacktestRequest] = []
    returned = []

    def simulator_spy(injected: BacktestRequest):  # type: ignore[no-untyped-def]
        captured.append(injected)
        simulated = simulate_daily_backtest(injected)
        returned.append(simulated)
        return simulated

    monkeypatch.setattr(research_module, "simulate_daily_backtest", simulator_spy)
    result = run_vectorized_research_backtest(
        _table([_row("order-1", symbol="600000.SH", side="BUY")]),
        request=request,
        source_reference="research:fixture",
    )

    assert result == returned[0]
    assert result is not returned[0]
    assert result.execution_authorized is False
    assert result.request_sha256 == captured[0].request_sha256
    assert result.final_state.state_as_of == datetime(2025, 1, 3, 7, tzinfo=UTC)
    assert len(captured) == 1
    assert tuple(item.order_id for item in captured[0].signals) == ("order-1",)
    assert captured[0] is not request


def test_vectorized_adapter_binds_source_reference_into_request_and_result_hashes() -> None:
    request = _empty_request()
    table = _table([_row("order-1", symbol="600000.SH", side="BUY")])

    first = run_vectorized_research_backtest(
        table,
        request=request,
        source_reference="research:first-source",
    )
    second = run_vectorized_research_backtest(
        table,
        request=request,
        source_reference="research:second-source",
    )

    assert first.request_sha256 != second.request_sha256
    assert first.result_id != second.result_id


def test_empty_research_tables_still_bind_source_reference_into_hashes() -> None:
    request = _empty_request()

    first = run_vectorized_research_backtest(
        _table([]),
        request=request,
        source_reference="research:empty-first-source",
    )
    second = run_vectorized_research_backtest(
        _table([]),
        request=request,
        source_reference="research:empty-second-source",
    )

    assert first.request_sha256 != second.request_sha256
    assert first.result_id != second.result_id


def test_vectorized_adapter_rejects_consistently_forged_coverage_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forged_result(injected: BacktestRequest) -> BacktestResult:
        payload = simulate_daily_backtest(injected).model_dump(
            mode="python", exclude_none=False
        )
        payload["market_rule_coverage_attested"] = True
        payload["readiness"] = BacktestReadiness.SYNTHETIC_VALIDATED
        payload["warnings"] = (
            "EXECUTION_AUTHORITY_FORBIDDEN",
            "SYNTHETIC_EVIDENCE_ONLY",
        )
        return _rehashed_result(payload)

    monkeypatch.setattr(research_module, "simulate_daily_backtest", forged_result)

    with pytest.raises(BacktestContractError, match="metadata does not match"):
        run_vectorized_research_backtest(
            _table([]),
            request=_empty_request(),
            source_reference="research:fixture",
        )


def test_vectorized_adapter_rejects_internally_consistent_first_cash_tamper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forged_result(injected: BacktestRequest) -> BacktestResult:
        payload = simulate_daily_backtest(injected).model_dump(
            mode="python", exclude_none=False
        )
        payload["daily"][0]["cash_cny"] += Decimal("1.00")
        payload["daily"][0]["nav_cny"] += Decimal("1.00")
        payload["daily"][0]["pretrade_nav_cny"] += Decimal("1.00")
        payload["summary"]["initial_nav_cny"] += Decimal("1.00")
        payload["summary"]["final_nav_cny"] += Decimal("1.00")
        payload["final_state"]["cash_cny"] += Decimal("1.00")
        return _rehashed_result(payload)

    monkeypatch.setattr(research_module, "simulate_daily_backtest", forged_result)

    with pytest.raises(BacktestContractError, match="preserve initial cash"):
        run_vectorized_research_backtest(
            _table([]),
            request=_empty_request(),
            source_reference="research:fixture",
        )


def test_vectorized_adapter_binds_final_state_time_to_request_calendar_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forged_result(injected: BacktestRequest) -> BacktestResult:
        payload = simulate_daily_backtest(injected).model_dump(
            mode="python", exclude_none=False
        )
        payload["final_state"]["state_as_of"] = datetime(
            2025, 1, 3, 8, tzinfo=UTC
        )
        payload["daily"][-1]["session_close_at"] = datetime(
            2025, 1, 3, 8, tzinfo=UTC
        )
        return _rehashed_result(payload)

    monkeypatch.setattr(research_module, "simulate_daily_backtest", forged_result)

    with pytest.raises(BacktestContractError, match="session closes"):
        run_vectorized_research_backtest(
            _table([]),
            request=_empty_request(),
            source_reference="research:fixture",
        )


def test_vectorized_adapter_rejects_result_for_another_injected_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _empty_request()
    request_payload = request.model_dump(mode="python", exclude_none=False)
    request_payload["signals"] = research_orders_from_arrow(
        _table([_row("order-1", symbol="600000.SH", side="BUY")]),
        source_reference="research:foreign-source",
    )
    foreign_request = BacktestRequest.model_validate(request_payload, strict=True)
    foreign_result = simulate_daily_backtest(foreign_request)
    monkeypatch.setattr(
        research_module,
        "simulate_daily_backtest",
        lambda _request: foreign_result,
    )

    with pytest.raises(BacktestContractError, match="does not bind"):
        run_vectorized_research_backtest(
            _table([_row("order-1", symbol="600000.SH", side="BUY")]),
            request=request,
            source_reference="research:expected-source",
        )


def test_vectorized_adapter_rejects_noncanonical_simulator_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        research_module,
        "simulate_daily_backtest",
        lambda _request: object(),
    )

    with pytest.raises(BacktestContractError, match="non-canonical result"):
        run_vectorized_research_backtest(
            _table([]),
            request=_empty_request(),
            source_reference="research:fixture",
        )


def test_vectorized_adapter_requires_an_empty_strictly_reconstructible_request() -> None:
    request = _empty_request()
    order = research_orders_from_arrow(
        _table([_row("order-1", symbol="600000.SH", side="BUY")]),
        source_reference="research:fixture",
    )[0]
    nonempty = request.model_copy(update={"signals": (order,)})
    with pytest.raises(BacktestContractError, match="signals must be empty"):
        run_vectorized_research_backtest(
            _table([]),
            request=nonempty,
            source_reference="research:fixture",
        )

    invalid_order = order.model_copy(update={"quantity_shares": 0})
    tampered = request.model_copy(update={"signals": (invalid_order,)})
    with pytest.raises(BacktestContractError, match="strict reconstruction"):
        run_vectorized_research_backtest(
            _table([]),
            request=tampered,
            source_reference="research:fixture",
        )
