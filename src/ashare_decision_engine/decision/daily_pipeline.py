"""Public, storage-attested rules-only P3-to-P8 decision pipeline."""

from __future__ import annotations

from dataclasses import dataclass

from ashare_decision_engine.config import ProjectSettings
from ashare_decision_engine.decision.market_regime import (
    market_regime_policy_from_config,
)
from ashare_decision_engine.decision.market_sector_baseline import (
    MarketSectorBaselineResult,
    build_market_sector_baseline,
)
from ashare_decision_engine.decision.portfolio import (
    PortfolioDecisionResult,
    PortfolioLedgerSnapshot,
    PriorActionState,
    SecurityPolicyOverlay,
    SecurityRiskClassification,
    calculate_portfolio_decision,
    portfolio_policy_from_config,
    portfolio_risk_policy_from_config,
)
from ashare_decision_engine.decision.sector_rotation import (
    sector_rotation_policy_from_config,
)
from ashare_decision_engine.decision.stock_discovery import (
    stock_discovery_policy_from_config,
)
from ashare_decision_engine.decision.stock_discovery_baseline import (
    StockDiscoveryBaselineResult,
    build_stock_discovery_baseline,
    load_stock_discovery_adjusted_returns,
)
from ashare_decision_engine.features.portfolio_risk import (
    PortfolioRiskResult,
    calculate_portfolio_risk,
)
from ashare_decision_engine.storage.decision_snapshot import (
    LoadedDecisionInputSnapshot,
    load_decision_input_snapshot,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef


class DailyDecisionPipelineError(ValueError):
    """Raised when the exact P3-to-P8 closure cannot be built safely."""


@dataclass(frozen=True, slots=True)
class RulesOnlyDailyDecision:
    """Factory-produced daily decision and every deterministic upstream identity."""

    decision_inputs: LoadedDecisionInputSnapshot
    market_sector: MarketSectorBaselineResult
    stock_discovery: StockDiscoveryBaselineResult
    risk: PortfolioRiskResult
    portfolio: PortfolioDecisionResult
    previous_decision_inputs: LoadedDecisionInputSnapshot | None

    def require_integrity(self, layout: LakeLayout) -> None:
        """Recheck storage and in-process factory seals for the whole closure."""

        try:
            self.decision_inputs.require_storage_attestation(layout)
            self.market_sector.require_integrity()
            self.stock_discovery.require_integrity()
            self.risk.require_integrity()
            self.portfolio.require_integrity()
            if self.previous_decision_inputs is not None:
                self.previous_decision_inputs.require_storage_attestation(layout)
        except (OSError, TypeError, ValueError) as error:
            raise DailyDecisionPipelineError(
                "daily decision closure failed integrity verification"
            ) from error
        lineage = self.portfolio.lineage
        if (
            lineage.decision_snapshot_id != self.decision_inputs.snapshot.snapshot_id
            or lineage.market_sector_baseline_id != self.market_sector.baseline_id
            or lineage.stock_discovery_baseline_id != self.stock_discovery.baseline_id
            or lineage.portfolio_risk_id != self.risk.risk_id
            or self.stock_discovery.market_sector_baseline_id
            != self.market_sector.baseline_id
        ):
            raise DailyDecisionPipelineError(
                "daily decision lineage does not close across P3/P4/P5/P8"
            )


def build_rules_only_daily_decision(
    *,
    layout: LakeLayout,
    settings: ProjectSettings,
    decision_snapshot_reference: ManifestRef,
    portfolio: PortfolioLedgerSnapshot,
    classifications: tuple[SecurityRiskClassification, ...],
    policy_overlays: tuple[SecurityPolicyOverlay, ...] = (),
    prior_actions: tuple[PriorActionState, ...] = (),
    focus_symbols: tuple[str, ...] = (),
    code_version: str,
    previous_decision_snapshot_reference: ManifestRef | None = None,
    loaded_decision_inputs: LoadedDecisionInputSnapshot | None = None,
) -> RulesOnlyDailyDecision:
    """Rebuild one exact, offline, rules-only P3→P8 decision.

    The function never reads mutable watermarks, never contacts a provider and
    never accepts P7 output. A previous P3 reference is rebuilt under the same
    code and policy only to supply P4 hysteresis; absence is an explicit reset at
    the orchestration/reporting layer.
    """

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if type(settings) is not ProjectSettings:
        raise TypeError("settings must be a ProjectSettings")
    if not isinstance(decision_snapshot_reference, ManifestRef):
        raise TypeError("decision_snapshot_reference must be a ManifestRef")
    if type(portfolio) is not PortfolioLedgerSnapshot:
        raise TypeError("portfolio must be a PortfolioLedgerSnapshot")
    if (
        type(code_version) is not str
        or not code_version.strip()
        or code_version != code_version.strip()
    ):
        raise DailyDecisionPipelineError(
            "code_version must be canonical nonblank text"
        )
    if len(code_version) > 128:
        raise DailyDecisionPipelineError(
            "code_version must not exceed 128 characters"
        )

    try:
        if loaded_decision_inputs is None:
            decision_inputs = load_decision_input_snapshot(
                layout,
                decision_snapshot_reference,
            )
        else:
            if type(loaded_decision_inputs) is not LoadedDecisionInputSnapshot:
                raise TypeError(
                    "loaded_decision_inputs must be a LoadedDecisionInputSnapshot"
                )
            loaded_decision_inputs.require_storage_attestation(layout)
            if loaded_decision_inputs.reference != decision_snapshot_reference:
                raise DailyDecisionPipelineError(
                    "loaded decision inputs differ from the requested reference"
                )
            decision_inputs = loaded_decision_inputs
        previous_inputs = (
            load_decision_input_snapshot(
                layout,
                previous_decision_snapshot_reference,
            )
            if previous_decision_snapshot_reference is not None
            else None
        )
        regime_policy = market_regime_policy_from_config(settings.market_regime)
        sector_policy = sector_rotation_policy_from_config(settings.sector_rotation)
        stock_policy = stock_discovery_policy_from_config(
            settings.stock_discovery,
            settings.universe,
        )
        portfolio_policy = portfolio_policy_from_config(settings.portfolio_policy)

        previous_market_sector = (
            build_market_sector_baseline(
                layout=layout,
                decision_inputs=previous_inputs,
                regime_policy=regime_policy,
                sector_policy=sector_policy,
                code_version=code_version,
            )
            if previous_inputs is not None
            else None
        )
        market_sector = build_market_sector_baseline(
            layout=layout,
            decision_inputs=decision_inputs,
            regime_policy=regime_policy,
            sector_policy=sector_policy,
            code_version=code_version,
            previous_baseline=previous_market_sector,
        )
        stock_discovery = build_stock_discovery_baseline(
            layout=layout,
            decision_inputs=decision_inputs,
            market_sector_baseline=market_sector,
            policy=stock_policy,
            code_version=code_version,
        )
        adjusted_returns = load_stock_discovery_adjusted_returns(
            layout=layout,
            decision_inputs=decision_inputs,
            stock_discovery_baseline=stock_discovery,
        )
        risk = calculate_portfolio_risk(
            adjusted_returns,
            policy=portfolio_risk_policy_from_config(settings.portfolio_policy),
        )
        portfolio_decision = calculate_portfolio_decision(
            stock_discovery_baseline=stock_discovery,
            portfolio=portfolio,
            risk=risk,
            classifications=classifications,
            policy_overlays=policy_overlays,
            prior_actions=prior_actions,
            focus_symbols=focus_symbols,
            policy=portfolio_policy,
        )
    except DailyDecisionPipelineError:
        raise
    except (OSError, TypeError, ValueError) as error:
        raise DailyDecisionPipelineError(
            f"rules-only daily decision could not be built: {error}"
        ) from error

    result = RulesOnlyDailyDecision(
        decision_inputs=decision_inputs,
        market_sector=market_sector,
        stock_discovery=stock_discovery,
        risk=risk,
        portfolio=portfolio_decision,
        previous_decision_inputs=previous_inputs,
    )
    result.require_integrity(layout)
    return result


__all__ = [
    "DailyDecisionPipelineError",
    "RulesOnlyDailyDecision",
    "build_rules_only_daily_decision",
]
