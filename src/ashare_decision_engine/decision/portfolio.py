"""Public facade for deterministic rules-only portfolio decisions."""

from __future__ import annotations

from decimal import Decimal

from ashare_decision_engine.config import PortfolioPolicyConfig
from ashare_decision_engine.decision._portfolio_calculation import (
    calculate_portfolio_decision,
)
from ashare_decision_engine.decision._portfolio_contracts import (
    PORTFOLIO_DECISION_FORMAT_VERSION,
    PORTFOLIO_DECISION_SEMANTICS,
    PORTFOLIO_LEDGER_FORMAT_VERSION,
    PORTFOLIO_POLICY_FORMAT_VERSION,
    UNRESOLVED_ISSUER,
    UNRESOLVED_SECTOR,
    UNRESOLVED_STYLE,
    ActionDecision,
    ActionPlanStatus,
    BindingConstraint,
    CashLedgerAttestation,
    DesiredAction,
    DrawdownDeRiskLevel,
    EntryConfirmation,
    ExecutionFeasibility,
    ExposureDiagnostic,
    ExposureKind,
    FactorExposure,
    FactorExposureDiagnostic,
    NetAssetValueObservation,
    PortfolioDecisionLineage,
    PortfolioDecisionResult,
    PortfolioDiagnostics,
    PortfolioFitDiagnostic,
    PortfolioLedgerSnapshot,
    PortfolioPolicy,
    PortfolioPolicyError,
    PortfolioPolicyIntegrityError,
    PortfolioReadiness,
    PortfolioSourceKind,
    PriorActionState,
    SecurityPolicyOverlay,
    SecurityRiskClassification,
    TargetWeightEnvelope,
    ThesisState,
    build_portfolio_ledger_snapshot,
)
from ashare_decision_engine.features.portfolio_risk import PortfolioRiskPolicy


def portfolio_policy_from_config(config: PortfolioPolicyConfig) -> PortfolioPolicy:
    """Compile typed YAML settings into an immutable Decimal policy."""

    if type(config) is not PortfolioPolicyConfig:
        raise TypeError("config must be a PortfolioPolicyConfig")

    def decimal(value: object) -> Decimal:
        return Decimal(str(value))

    return PortfolioPolicy(
        version=config.version,
        action_policy_version=config.action_policy_version,
        formula_version=config.formula_version,
        max_single_stock_weight=decimal(config.max_single_stock_weight),
        max_issuer_weight=decimal(config.max_issuer_weight),
        max_sector_weight=decimal(config.max_sector_weight),
        max_correlated_cluster_weight=decimal(
            config.max_correlated_cluster_weight
        ),
        max_daily_turnover=decimal(config.max_daily_turnover),
        minimum_cash_buffer=decimal(config.minimum_cash_buffer),
        target_annualized_volatility=decimal(
            config.target_annualized_volatility
        ),
        risk_lookback_sessions=config.risk_lookback_sessions,
        minimum_risk_observations=config.minimum_risk_observations,
        annualization_sessions=config.annualization_sessions,
        volatility_floor=decimal(config.volatility_floor),
        correlation_threshold=decimal(config.correlation_threshold),
        minimum_correlation_overlap=config.minimum_correlation_overlap,
        maximum_adv_participation_rate=decimal(
            config.maximum_adv_participation_rate
        ),
        maximum_exit_days=config.maximum_exit_days,
        minimum_position_weight=decimal(config.minimum_position_weight),
        new_position_multiplier=decimal(config.new_position_multiplier),
        minimum_candidate_score=decimal(config.minimum_candidate_score),
        minimum_candidate_confidence=decimal(
            config.minimum_candidate_confidence
        ),
        quality_amber_multiplier=decimal(config.quality_amber_multiplier),
        conviction_multiplier_floor=decimal(
            config.conviction_multiplier_floor
        ),
        conviction_multiplier_ceiling=decimal(
            config.conviction_multiplier_ceiling
        ),
        sector_score_floor_multiplier=decimal(
            config.sector_score_floor_multiplier
        ),
        target_envelope_half_width=decimal(
            config.target_envelope_half_width
        ),
        entry_trade_threshold=decimal(config.entry_trade_threshold),
        exit_trade_threshold=decimal(config.exit_trade_threshold),
        action_retention_band=decimal(config.action_retention_band),
        maximum_prior_action_age_days=config.maximum_prior_action_age_days,
        maximum_portfolio_age_days=config.maximum_portfolio_age_days,
        maximum_risk_evidence_age_days=config.maximum_risk_evidence_age_days,
        minimum_nav_history_observations=config.minimum_nav_history_observations,
        minimum_nav_history_span_days=config.minimum_nav_history_span_days,
        maximum_nav_history_gap_days=config.maximum_nav_history_gap_days,
        incomplete_nav_history_exposure_multiplier=decimal(
            config.incomplete_nav_history_exposure_multiplier
        ),
        risk_metric_quantum=decimal(config.risk_metric_quantum),
        weight_quantum=decimal(config.weight_quantum),
        drawdown_de_risk_levels=tuple(
            DrawdownDeRiskLevel(
                threshold=decimal(item.threshold),
                exposure_multiplier=decimal(item.exposure_multiplier),
            )
            for item in config.drawdown_de_risk_levels
        ),
    )


def portfolio_risk_policy_from_config(
    config: PortfolioPolicyConfig,
) -> PortfolioRiskPolicy:
    """Compile the exact risk-evidence subset owned by the P8 policy."""

    if type(config) is not PortfolioPolicyConfig:
        raise TypeError("config must be a PortfolioPolicyConfig")
    return PortfolioRiskPolicy(
        policy_version=f"{config.version}.risk",
        annualization_sessions=config.annualization_sessions,
        lookback_sessions=config.risk_lookback_sessions,
        minimum_symbol_observations=config.minimum_risk_observations,
        minimum_pair_overlap=config.minimum_correlation_overlap,
        positive_correlation_threshold=Decimal(str(config.correlation_threshold)),
        metric_quantum=Decimal(str(config.risk_metric_quantum)),
    )


__all__ = [
    "PORTFOLIO_DECISION_FORMAT_VERSION",
    "PORTFOLIO_DECISION_SEMANTICS",
    "PORTFOLIO_LEDGER_FORMAT_VERSION",
    "PORTFOLIO_POLICY_FORMAT_VERSION",
    "UNRESOLVED_ISSUER",
    "UNRESOLVED_SECTOR",
    "UNRESOLVED_STYLE",
    "ActionDecision",
    "ActionPlanStatus",
    "BindingConstraint",
    "CashLedgerAttestation",
    "DesiredAction",
    "DrawdownDeRiskLevel",
    "EntryConfirmation",
    "ExecutionFeasibility",
    "ExposureDiagnostic",
    "ExposureKind",
    "FactorExposure",
    "FactorExposureDiagnostic",
    "NetAssetValueObservation",
    "PortfolioDecisionLineage",
    "PortfolioDecisionResult",
    "PortfolioDiagnostics",
    "PortfolioFitDiagnostic",
    "PortfolioLedgerSnapshot",
    "PortfolioPolicy",
    "PortfolioPolicyError",
    "PortfolioPolicyIntegrityError",
    "PortfolioReadiness",
    "PortfolioSourceKind",
    "PriorActionState",
    "SecurityPolicyOverlay",
    "SecurityRiskClassification",
    "TargetWeightEnvelope",
    "ThesisState",
    "build_portfolio_ledger_snapshot",
    "calculate_portfolio_decision",
    "portfolio_policy_from_config",
    "portfolio_risk_policy_from_config",
]
