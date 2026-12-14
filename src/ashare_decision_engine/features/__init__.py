"""Point-in-time-safe inputs and deterministic market feature derivations."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

# The portable demo uses pure-Python annual models. Resolve the Arrow-backed
# APIs only when a caller actually requests one of those public symbols.
if TYPE_CHECKING:
    from ashare_decision_engine.features.adjusted_returns import (
        ADJUSTED_DAILY_RETURN_POLICY_VERSION,
        ADJUSTED_DAILY_RETURN_SCHEMA,
        ADJUSTED_DAILY_RETURN_SCHEMA_VERSION,
        AdjustedDailyReturnBatch,
        AdjustedDailyReturnError,
        AdjustedDailyReturnIntegrityError,
        AdjustedReturnStatus,
        derive_factor_adjusted_daily_returns,
    )
    from ashare_decision_engine.features.market_inputs import (
        MarketFeatureDependencyError,
        MarketFeatureInput,
        MarketFeatureInputError,
        load_market_feature_input,
    )
    from ashare_decision_engine.features.portfolio_risk import (
        PORTFOLIO_RISK_POLICY_SCHEMA_VERSION,
        PORTFOLIO_RISK_RESULT_SCHEMA_VERSION,
        UNRESOLVED_CORRELATION_CLUSTER_ID,
        CorrelationCluster,
        PairCorrelation,
        PairCorrelationStatus,
        PortfolioRiskError,
        PortfolioRiskIntegrityError,
        PortfolioRiskPolicy,
        PortfolioRiskResult,
        SymbolRiskMetric,
        calculate_portfolio_risk,
    )

__all__ = [
    "ADJUSTED_DAILY_RETURN_POLICY_VERSION",
    "ADJUSTED_DAILY_RETURN_SCHEMA",
    "ADJUSTED_DAILY_RETURN_SCHEMA_VERSION",
    "PORTFOLIO_RISK_POLICY_SCHEMA_VERSION",
    "PORTFOLIO_RISK_RESULT_SCHEMA_VERSION",
    "UNRESOLVED_CORRELATION_CLUSTER_ID",
    "AdjustedDailyReturnBatch",
    "AdjustedDailyReturnError",
    "AdjustedDailyReturnIntegrityError",
    "AdjustedReturnStatus",
    "CorrelationCluster",
    "MarketFeatureDependencyError",
    "MarketFeatureInput",
    "MarketFeatureInputError",
    "PairCorrelation",
    "PairCorrelationStatus",
    "PortfolioRiskError",
    "PortfolioRiskIntegrityError",
    "PortfolioRiskPolicy",
    "PortfolioRiskResult",
    "SymbolRiskMetric",
    "calculate_portfolio_risk",
    "derive_factor_adjusted_daily_returns",
    "load_market_feature_input",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(name)
    if name in {
        "ADJUSTED_DAILY_RETURN_POLICY_VERSION",
        "ADJUSTED_DAILY_RETURN_SCHEMA",
        "ADJUSTED_DAILY_RETURN_SCHEMA_VERSION",
        "AdjustedDailyReturnBatch",
        "AdjustedDailyReturnError",
        "AdjustedDailyReturnIntegrityError",
        "AdjustedReturnStatus",
        "derive_factor_adjusted_daily_returns",
    }:
        module = "adjusted_returns"
    elif name in {
        "MarketFeatureDependencyError",
        "MarketFeatureInput",
        "MarketFeatureInputError",
        "load_market_feature_input",
    }:
        module = "market_inputs"
    else:
        module = "portfolio_risk"

    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(__all__) | globals().keys())
