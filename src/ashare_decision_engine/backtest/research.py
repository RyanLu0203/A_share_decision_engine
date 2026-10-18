"""Arrow-shaped research adapters over the canonical daily simulator.

This module deliberately uses a tiny duck-typed table boundary so PyArrow is
not a core runtime dependency.  It only translates rows into strict order
contracts; execution mechanics remain owned by :mod:`backtest.simulator`.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from typing import Any, Final
from zoneinfo import ZoneInfo

from ashare_decision_engine.backtest.contracts import (
    BACKTEST_DECIMAL_CONTEXT,
    BacktestContractError,
    BacktestRequest,
    BacktestResult,
    CloseOrderIntent,
    OrderSide,
    canonical_sha256,
)
from ashare_decision_engine.backtest.simulator import simulate_daily_backtest

_ORDER_COLUMNS: Final = (
    "order_id",
    "signal_id",
    "symbol",
    "side",
    "quantity_shares",
    "signal_session_date",
    "generated_at",
)
_SIDE_SORT_ORDER: Final = {
    OrderSide.SELL: 0,
    OrderSide.BUY: 1,
}


def research_orders_from_arrow(
    table: object,
    *,
    source_reference: str,
) -> tuple[CloseOrderIntent, ...]:
    """Translate one exact Arrow-shaped table into canonical close intents."""

    normalized_source = _source_reference(source_reference)
    rows = _table_rows(table)
    orders: list[CloseOrderIntent] = []
    seen_order_ids: set[str] = set()
    seen_signal_symbol_keys: set[tuple[date, str]] = set()

    for index, row in enumerate(rows):
        if tuple(row) != _ORDER_COLUMNS:
            raise BacktestContractError(
                f"research order row {index} does not match the exact column order"
            )
        if any(row[column] is None for column in _ORDER_COLUMNS):
            raise BacktestContractError(
                f"research order row {index} contains a null value"
            )
        try:
            side = OrderSide(row["side"])
            order = CloseOrderIntent(
                order_id=row["order_id"],
                signal_id=row["signal_id"],
                symbol=row["symbol"],
                side=side,
                quantity_shares=row["quantity_shares"],
                signal_session_date=row["signal_session_date"],
                generated_at=row["generated_at"],
                source_reference=normalized_source,
            )
        except (TypeError, ValueError) as exc:
            raise BacktestContractError(
                f"research order row {index} violates CloseOrderIntent"
            ) from exc

        if order.order_id in seen_order_ids:
            raise BacktestContractError("research order IDs must be unique")
        signal_symbol_key = (order.signal_session_date, order.symbol)
        if signal_symbol_key in seen_signal_symbol_keys:
            raise BacktestContractError(
                "at most one research order is allowed per signal date and symbol"
            )
        seen_order_ids.add(order.order_id)
        seen_signal_symbol_keys.add(signal_symbol_key)
        orders.append(order)

    return tuple(
        sorted(
            orders,
            key=lambda item: (
                item.signal_session_date,
                _SIDE_SORT_ORDER[item.side],
                item.symbol,
                item.order_id,
            ),
        )
    )


def run_vectorized_research_backtest(
    table: object,
    *,
    request: BacktestRequest,
    source_reference: str,
) -> BacktestResult:
    """Inject table orders into an empty request and run the sole simulator."""

    if type(request) is not BacktestRequest:
        raise TypeError("request must be a BacktestRequest")
    try:
        request_payload = request.model_dump(mode="python", exclude_none=False)
        rebuilt_request = BacktestRequest.model_validate(request_payload, strict=True)
    except (TypeError, ValueError) as exc:
        raise BacktestContractError("request failed strict reconstruction") from exc
    if rebuilt_request.signals:
        raise BacktestContractError("research request signals must be empty")

    request_payload = rebuilt_request.model_dump(mode="python", exclude_none=False)
    normalized_source = _source_reference(source_reference)
    orders = research_orders_from_arrow(
        table,
        source_reference=normalized_source,
    )
    request_payload["signals"] = orders
    request_payload["signal_source_reference"] = normalized_source
    request_payload["signal_source_content_sha256"] = canonical_sha256(
        "research-signal-batch.v1",
        {"source_reference": normalized_source, "orders": orders},
    )
    try:
        request_with_orders = BacktestRequest.model_validate(request_payload, strict=True)
    except (TypeError, ValueError) as exc:
        raise BacktestContractError(
            "research orders are incompatible with the backtest request"
        ) from exc

    raw_result = simulate_daily_backtest(request_with_orders)
    if type(raw_result) is not BacktestResult:
        raise BacktestContractError("simulator returned a non-canonical result")
    try:
        result = BacktestResult.model_validate(
            raw_result.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (TypeError, ValueError) as exc:
        raise BacktestContractError("simulator result failed strict reconstruction") from exc
    if result.execution_authorized is not False:
        raise BacktestContractError(
            "research adapter cannot return execution-authorized output"
        )
    if result.request_sha256 != request_with_orders.request_sha256:
        raise BacktestContractError("simulator result does not bind the injected request")
    if (
        result.policy != request_with_orders.policy
        or result.input_mode is not request_with_orders.input_mode
        or result.data_lineage_reference != request_with_orders.data_lineage_reference
        or result.history_coverage_attested
        is not request_with_orders.history_coverage_attested
        or result.market_rule_coverage_attested
        is not request_with_orders.market_rule_coverage_attested
        or result.security_event_coverage_attested
        is not request_with_orders.security_event_coverage_attested
        or result.replay_as_of != request_with_orders.replay_as_of
    ):
        raise BacktestContractError("simulator result metadata does not match the request")
    _validate_result_against_request(result, request_with_orders)
    return result


def _validate_result_against_request(
    result: BacktestResult,
    request: BacktestRequest,
) -> None:
    expected_dates = tuple(item.session_date for item in request.sessions)
    if tuple(item.session_date for item in result.daily) != expected_dates:
        raise BacktestContractError("simulator result sessions do not match the request")
    expected_closes = tuple(
        max(
            datetime.combine(
                calendar.session_date,
                calendar.close_time,
                tzinfo=ZoneInfo("Asia/Shanghai"),
            ).astimezone(UTC)
            for calendar in session.calendars
            if calendar.is_open and calendar.close_time is not None
        )
        for session in request.sessions
    )
    if tuple(item.session_close_at for item in result.daily) != expected_closes:
        raise BacktestContractError("simulator result session closes do not match the request")

    intents = {item.order_id: item for item in request.signals}
    if set(intents) != {item.order_id for item in result.orders}:
        raise BacktestContractError("simulator result orders do not match request intents")
    for outcome in result.orders:
        intent = intents[outcome.order_id]
        if (
            outcome.signal_id != intent.signal_id
            or outcome.symbol != intent.symbol
            or outcome.side is not intent.side
            or outcome.signal_session_date != intent.signal_session_date
            or outcome.requested_shares != intent.quantity_shares
        ):
            raise BacktestContractError(
                "simulator result order identity does not match its request intent"
            )

    quantities: dict[str, int] = {}
    for lot in request.initial_state.inventory_lots:
        quantities[lot.symbol] = quantities.get(lot.symbol, 0) + lot.quantity_shares
    first_positions = {
        item.symbol: item.total_shares for item in result.daily[0].positions
    }
    if first_positions != quantities:
        raise BacktestContractError("simulator result does not preserve initial positions")
    if result.daily[0].cash_cny != request.initial_state.cash_cny:
        raise BacktestContractError("simulator result does not preserve initial cash")
    if result.daily[0].inventory_lots != request.initial_state.inventory_lots:
        raise BacktestContractError(
            "simulator result does not preserve initial inventory lots"
        )

    sessions = {item.session_date: item for item in request.sessions}
    intents_by_id = {item.order_id: item for item in request.signals}
    for outcome in result.orders:
        if outcome.side is not OrderSide.BUY or outcome.filled_shares == 0:
            continue
        intent = intents_by_id[outcome.order_id]
        securities = tuple(
            item
            for item in request.security_history
            if item.symbol == intent.symbol
            and item.is_effective_on(intent.signal_session_date)
            and item.pit.is_available_by(intent.generated_at)
        )
        execution_session = (
            None
            if outcome.execution_session_date is None
            else sessions.get(outcome.execution_session_date)
        )
        if len(securities) != 1 or execution_session is None:
            raise BacktestContractError(
                "filled buy lacks request-bound security/calendar evidence"
            )
        calendars = tuple(
            item
            for item in execution_session.calendars
            if item.exchange is securities[0].exchange and item.is_open
        )
        expected_sellable = calendars[0].next_open_session if len(calendars) == 1 else None
        if outcome.inventory_sellable_from_session_date != expected_sellable:
            raise BacktestContractError(
                "filled buy sellable date does not match the request calendar"
            )

    marks = {item.symbol: item.price_cny for item in request.initial_state.valuation_marks}
    with localcontext(BACKTEST_DECIMAL_CONTEXT):
        initial_nav = request.initial_state.cash_cny + sum(
            (marks[symbol] * quantity for symbol, quantity in quantities.items()),
            start=Decimal("0"),
        )
    if result.summary.initial_nav_cny != initial_nav:
        raise BacktestContractError("simulator result initial NAV does not match the request")

    expected_session_coverage = all(
        item.suspension_coverage_complete
        and item.corporate_action_coverage_complete
        and not item.unresolved_corporate_action_symbols
        for item in request.sessions
    )
    if result.session_negative_coverage_complete is not expected_session_coverage:
        raise BacktestContractError(
            "simulator result session coverage does not match the request"
        )


def _table_rows(table: object) -> tuple[Mapping[str, Any], ...]:
    column_names = getattr(table, "column_names", None)
    if not isinstance(column_names, (list, tuple)) or tuple(column_names) != _ORDER_COLUMNS:
        raise BacktestContractError(
            "research table columns must exactly equal: " + ",".join(_ORDER_COLUMNS)
        )
    to_pylist = getattr(table, "to_pylist", None)
    if not callable(to_pylist):
        raise BacktestContractError("research table must provide callable to_pylist()")
    materialized = to_pylist()
    if not isinstance(materialized, list):
        raise BacktestContractError("research table to_pylist() must return a list")
    if any(not isinstance(row, Mapping) for row in materialized):
        raise BacktestContractError("research table rows must be mappings")
    return tuple(materialized)


def _source_reference(value: object) -> str:
    if not isinstance(value, str):
        raise BacktestContractError("source_reference must be a string")
    normalized = value.strip()
    if not normalized:
        raise BacktestContractError("source_reference must not be blank")
    return normalized


__all__ = [
    "research_orders_from_arrow",
    "run_vectorized_research_backtest",
]
