"""A-share execution-aware research backtesting.

The public surface is intentionally pure and carries no brokerage or live-order
authority.  Real-data results stay degraded until the repository has accepted
historical rule/event coverage and independently reconciled corporate-action
accounting.
"""

from ashare_decision_engine.backtest.contracts import (
    BacktestContractError,
    BacktestInputMode,
    BacktestPolicy,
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
    OddLotSellPolicy,
    OpeningExecutionEvidence,
    OrderOutcome,
    OrderReason,
    OrderSide,
    OrderStatus,
    PortfolioState,
    PositionSnapshot,
    ReasonCount,
    SlippageCapacityPolicy,
    ValuationMark,
)
from ashare_decision_engine.backtest.execution import (
    calculate_capacity_share_limit,
    calculate_capacity_shares,
    calculate_fees,
    calculate_slippage_price,
    resolve_fee_schedule,
)
from ashare_decision_engine.backtest.policy import backtest_policy_from_config
from ashare_decision_engine.backtest.readiness import (
    BacktestSourceGate,
    assess_decision_snapshot_backtest_readiness,
    derive_backtest_source_blockers,
)
from ashare_decision_engine.backtest.research import (
    research_orders_from_arrow,
    run_vectorized_research_backtest,
)
from ashare_decision_engine.backtest.simulator import (
    floor_to_lot,
    simulate_daily_backtest,
)

__all__ = [
    "BacktestContractError",
    "BacktestInputMode",
    "BacktestPolicy",
    "BacktestReadiness",
    "BacktestRequest",
    "BacktestResult",
    "BacktestSessionInput",
    "BacktestSourceGate",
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
    "assess_decision_snapshot_backtest_readiness",
    "backtest_policy_from_config",
    "calculate_capacity_share_limit",
    "calculate_capacity_shares",
    "calculate_fees",
    "calculate_slippage_price",
    "derive_backtest_source_blockers",
    "floor_to_lot",
    "research_orders_from_arrow",
    "resolve_fee_schedule",
    "run_vectorized_research_backtest",
    "simulate_daily_backtest",
]
