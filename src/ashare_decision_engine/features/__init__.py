"""Point-in-time-safe inputs and deterministic market feature derivations."""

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
