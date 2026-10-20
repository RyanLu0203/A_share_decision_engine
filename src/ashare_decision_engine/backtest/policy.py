"""Typed configuration adapter for deterministic backtest mechanics."""

from __future__ import annotations

from decimal import Decimal

from ashare_decision_engine.backtest.contracts import (
    BacktestPolicy,
    SlippageCapacityPolicy,
)
from ashare_decision_engine.config import BacktestConfig


def backtest_policy_from_config(config: BacktestConfig) -> BacktestPolicy:
    """Map every configured float through its exact decimal text representation."""

    if type(config) is not BacktestConfig:
        raise TypeError("config must be a BacktestConfig")

    slippage_capacity = config.slippage_capacity

    def decimal(value: float) -> Decimal:
        return Decimal(str(value))

    return BacktestPolicy(
        policy_version=config.policy_version,
        cash_quantum_cny=decimal(config.cash_quantum_cny),
        slippage_capacity=SlippageCapacityPolicy(
            capacity_lookback_sessions=(
                slippage_capacity.capacity_lookback_sessions
            ),
            maximum_participation_rate=decimal(
                slippage_capacity.maximum_participation_rate
            ),
            base_slippage_rate=decimal(slippage_capacity.base_slippage_rate),
            volatility_coefficient=decimal(
                slippage_capacity.volatility_coefficient
            ),
            participation_coefficient=decimal(
                slippage_capacity.participation_coefficient
            ),
            maximum_slippage_rate=decimal(
                slippage_capacity.maximum_slippage_rate
            ),
        ),
    )


__all__ = ["backtest_policy_from_config"]
