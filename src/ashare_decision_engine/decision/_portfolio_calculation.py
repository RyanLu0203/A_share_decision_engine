"""Deterministic constrained risk-budget and action calculation for P8."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Context, Decimal, localcontext
from itertools import pairwise
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.decision._portfolio_contracts import (
    UNRESOLVED_ISSUER,
    UNRESOLVED_SECTOR,
    UNRESOLVED_STYLE,
    ActionDecision,
    ActionPlanStatus,
    BindingConstraint,
    DesiredAction,
    EntryConfirmation,
    ExecutionFeasibility,
    ExposureDiagnostic,
    ExposureKind,
    FactorExposureDiagnostic,
    PortfolioDecisionLineage,
    PortfolioDecisionResult,
    PortfolioDiagnostics,
    PortfolioFitDiagnostic,
    PortfolioLedgerSnapshot,
    PortfolioPolicy,
    PortfolioPolicyIntegrityError,
    PortfolioReadiness,
    PriorActionState,
    SecurityPolicyOverlay,
    SecurityRiskClassification,
    TargetWeightEnvelope,
    ThesisState,
    _register_portfolio_decision_result,
    canonical_sha256,
)
from ashare_decision_engine.decision._stock_discovery_contracts import (
    StockCandidate,
    StockExclusionReason,
)
from ashare_decision_engine.decision.sector_rotation import (
    SectorDiagnostic,
    SectorStage,
)
from ashare_decision_engine.decision.stock_discovery_baseline import (
    StockDiscoveryBaselineResult,
)
from ashare_decision_engine.features.portfolio_risk import (
    PortfolioRiskResult,
    SymbolRiskMetric,
)

_ZERO = Decimal(0)
_ONE = Decimal(1)
_TWO = Decimal(2)
_EIGHT = Decimal(8)
_UNRESOLVED_CLUSTER = "UNRESOLVED_CORRELATION"
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_UPSTREAM_DECIMAL_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)

_HARD_EXIT_REASONS = frozenset(
    {
        StockExclusionReason.NOT_LISTED,
        StockExclusionReason.INELIGIBLE_EXCHANGE,
        StockExclusionReason.INELIGIBLE_BOARD,
        StockExclusionReason.INSUFFICIENT_LISTING_AGE,
        StockExclusionReason.RISK_WARNING_EXCLUDED,
        StockExclusionReason.CORPORATE_ACTION_BLOCKED,
        StockExclusionReason.FALLING_KNIFE_VETO,
    }
)
_POOR_DATA_REASONS = frozenset(
    {
        StockExclusionReason.INSUFFICIENT_RETURN_HISTORY,
        StockExclusionReason.INCOMPLETE_HORIZON_COVERAGE,
        StockExclusionReason.LATEST_MARKET_DATA_MISSING,
        StockExclusionReason.ELIGIBILITY_EVIDENCE_MISSING,
        StockExclusionReason.CORPORATE_ACTION_CLEARANCE_UNKNOWN,
        StockExclusionReason.PRICE_LIMIT_CLEARANCE_UNKNOWN,
        StockExclusionReason.ELIGIBILITY_DATA_QUALITY_RED,
        StockExclusionReason.MANDATORY_COMPONENT_UNAVAILABLE,
        StockExclusionReason.INPUT_QUALITY_RED,
    }
)


@dataclass(slots=True)
class _Asset:
    symbol: str
    candidate: StockCandidate | None
    sector: SectorDiagnostic | None
    classification: SecurityRiskClassification | None
    overlay: SecurityPolicyOverlay | None
    risk_metric: SymbolRiskMetric | None
    issuer_id: str
    industry_code: str
    cluster_id: str
    board: str
    style: str
    current_weight: Decimal
    sellable_weight: Decimal
    effective_risk: Decimal
    liquidity_cap: Decimal
    allocation_cap: Decimal
    raw_score: Decimal
    confidence_multiplier: Decimal
    fit: PortfolioFitDiagnostic
    hard_veto: bool
    poor_data: bool
    entry_confirmed: bool
    current_hard_cap_breach: bool
    constraints: set[BindingConstraint] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class _Projection:
    weights: dict[str, Decimal]
    constraints: dict[str, set[BindingConstraint]]


def calculate_portfolio_decision(
    *,
    stock_discovery_baseline: StockDiscoveryBaselineResult,
    portfolio: PortfolioLedgerSnapshot,
    risk: PortfolioRiskResult,
    classifications: Iterable[SecurityRiskClassification],
    policy_overlays: Iterable[SecurityPolicyOverlay] = (),
    prior_actions: Iterable[PriorActionState] = (),
    focus_symbols: Iterable[str] = (),
    policy: PortfolioPolicy,
) -> PortfolioDecisionResult:
    """Build a rules-only portfolio target and a non-executable premarket action plan.

    The exact P5 baseline owns the P3/P4/P5 closure.  The function never accepts an
    execution-session outcome, a model probability or an order object.  Strategic
    targets satisfy every configured hard cap; today's proposed weight changes are
    separately constrained by cash, T+1 inventory and gross turnover.
    """

    _validate_top_level_types(
        stock_discovery_baseline=stock_discovery_baseline,
        portfolio=portfolio,
        risk=risk,
        policy=policy,
    )
    canonical_portfolio = PortfolioLedgerSnapshot.model_validate(
        portfolio.model_dump(mode="python"),
        strict=True,
    )
    canonical_policy = PortfolioPolicy.model_validate(
        policy.model_dump(mode="python"),
        strict=True,
    )
    # P5 v1 was built under Python's explicit default Decimal arithmetic.  Its
    # integrity replay must not inherit either P8's ROUND_DOWN context or a
    # caller-modified ambient context.
    with localcontext(_UPSTREAM_DECIMAL_CONTEXT):
        stock_discovery_baseline.require_integrity()
    # Unlike a plain content hash, the factory seal prevents a caller from
    # replacing derived statistics and simply rehashing the public payload.
    risk.require_integrity()
    canonical_risk = risk
    _validate_clocks_and_policy(
        baseline=stock_discovery_baseline,
        portfolio=canonical_portfolio,
        risk=canonical_risk,
        policy=canonical_policy,
    )
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_DOWN
        return _calculate(
            stock_discovery_baseline=stock_discovery_baseline,
            portfolio=canonical_portfolio,
            risk=canonical_risk,
            classifications=tuple(classifications),
            policy_overlays=tuple(policy_overlays),
            prior_actions=tuple(prior_actions),
            focus_symbols=tuple(focus_symbols),
            policy=canonical_policy,
        )


def _calculate(
    *,
    stock_discovery_baseline: StockDiscoveryBaselineResult,
    portfolio: PortfolioLedgerSnapshot,
    risk: PortfolioRiskResult,
    classifications: tuple[SecurityRiskClassification, ...],
    policy_overlays: tuple[SecurityPolicyOverlay, ...],
    prior_actions: tuple[PriorActionState, ...],
    focus_symbols: tuple[str, ...],
    policy: PortfolioPolicy,
) -> PortfolioDecisionResult:
    discovery = stock_discovery_baseline.discovery
    market_sector = stock_discovery_baseline.market_sector_baseline
    candidate_by_symbol = {item.symbol: item for item in discovery.candidates}
    held = _held_state(portfolio)
    focus = _canonical_focus(focus_symbols, candidate_by_symbol)
    scope = tuple(
        sorted(
            set(held)
            | set(discovery.daily_report_pool)
            | set(focus)
        )
    )
    classification_by_symbol = _classifications(
        classifications,
        scope=scope,
        as_of_date=stock_discovery_baseline.as_of_date,
        decision_time=stock_discovery_baseline.decision_time,
        candidate_by_symbol=candidate_by_symbol,
    )
    overlay_by_symbol = _overlays(
        policy_overlays,
        scope=scope,
        decision_time=stock_discovery_baseline.decision_time,
    )
    prior_by_symbol = _prior_actions(
        prior_actions,
        scope=scope,
        portfolio=portfolio,
        policy=policy,
    )
    risk_by_symbol = {item.symbol: item for item in risk.symbol_metrics}
    sector_by_code = {
        item.industry_code: item
        for item in market_sector.sector_rotation.sectors
    }

    nav = portfolio.current_nav_cny
    current_weights = {
        symbol: values[0] / nav
        for symbol, values in held.items()
    }
    sellable_weights = {
        symbol: values[1] / nav
        for symbol, values in held.items()
    }
    current_equity = sum(current_weights.values(), _ZERO)
    drawdown, peak_flow_adjusted_nav = _portfolio_drawdown(portfolio)
    nav_history_sufficient = _nav_history_sufficient(portfolio, policy)
    drawdown_multiplier = _drawdown_multiplier(drawdown, policy)
    if not nav_history_sufficient:
        drawdown_multiplier = min(
            drawdown_multiplier,
            policy.incomplete_nav_history_exposure_multiplier,
        )
    quality_multiplier = _quality_multiplier(
        stock_discovery_baseline.input_quality_status,
        portfolio.quality_status,
        risk.quality_status,
        policy=policy,
    )
    regime = market_sector.regime
    regime_lower = regime.exposure_band.lower
    regime_upper = regime.exposure_band.upper
    cash_ceiling = _ONE - policy.minimum_cash_buffer
    common_multiplier = drawdown_multiplier * quality_multiplier
    effective_lower = min(regime_lower * common_multiplier, cash_ceiling)
    effective_upper = min(regime_upper * common_multiplier, cash_ceiling)
    regime_base = regime_lower + regime.confidence.composite * (
        regime_upper - regime_lower
    )
    effective_base = min(regime_base * common_multiplier, effective_upper)

    current_groups = _current_groups(
        scope=scope,
        current_weights=current_weights,
        candidates=candidate_by_symbol,
        classifications=classification_by_symbol,
        risk_metrics=risk_by_symbol,
    )
    assets = _build_assets(
        scope=scope,
        candidates=candidate_by_symbol,
        sectors=sector_by_code,
        classifications=classification_by_symbol,
        overlays=overlay_by_symbol,
        risk_metrics=risk_by_symbol,
        current_weights=current_weights,
        sellable_weights=sellable_weights,
        current_groups=current_groups,
        current_equity=current_equity,
        drawdown=drawdown,
        portfolio=portfolio,
        effective_exposure_upper=effective_upper,
        policy=policy,
        regime_compatibility=_unit((regime.composite + _ONE) / _TWO),
    )
    lower_projection = _project(assets, effective_lower, policy)
    base_projection = _project(assets, effective_base, policy)
    upper_projection = _project(assets, effective_upper, policy)
    lower, base, upper = _nested_projections(
        lower_projection.weights,
        base_projection.weights,
        upper_projection.weights,
        quantum=policy.weight_quantum,
        half_width=policy.target_envelope_half_width,
    )
    combined_constraints = _combined_constraints(
        assets,
        lower_projection,
        base_projection,
        upper_projection,
        drawdown_multiplier=drawdown_multiplier,
        nav_history_sufficient=nav_history_sufficient,
        quality_multiplier=quality_multiplier,
        effective_upper=effective_upper,
        regime_upper=regime_upper,
        policy=policy,
    )
    targets = _targets(
        assets,
        lower=lower,
        base=base,
        upper=upper,
        constraints=combined_constraints,
        quantum=policy.weight_quantum,
    )
    diagnostics = _diagnostics(
        assets=assets,
        portfolio=portfolio,
        nav=nav,
        peak_flow_adjusted_nav=peak_flow_adjusted_nav,
        drawdown=drawdown,
        drawdown_multiplier=drawdown_multiplier,
        quality_multiplier=quality_multiplier,
        regime_lower=regime_lower,
        regime_upper=regime_upper,
        effective_lower=effective_lower,
        effective_base=effective_base,
        effective_upper=effective_upper,
        current_weights=current_weights,
        lower=lower,
        base=base,
        upper=upper,
        policy=policy,
    )
    actions = _actions(
        assets=assets,
        targets=targets,
        prior_actions=prior_by_symbol,
        portfolio=portfolio,
        effective_exposure_upper=effective_upper,
        portfolio_remediation_required=(
            current_equity > effective_upper
            or sum(
                (
                    current_weights.get(symbol, _ZERO) * asset.effective_risk
                    for symbol, asset in assets.items()
                ),
                _ZERO,
            )
            > policy.target_annualized_volatility
        ),
        policy=policy,
    )
    warnings = _warnings(
        stock_discovery_baseline=stock_discovery_baseline,
        portfolio=portfolio,
        risk=risk,
        classifications=classification_by_symbol,
        assets=assets,
        diagnostics=diagnostics,
        nav_history_sufficient=nav_history_sufficient,
    )
    lineage = PortfolioDecisionLineage(
        stock_discovery_baseline_id=stock_discovery_baseline.baseline_id,
        market_sector_baseline_id=market_sector.baseline_id,
        decision_snapshot_id=stock_discovery_baseline.decision_snapshot_id,
        regime_id=regime.regime_id,
        sector_leaderboard_id=market_sector.sector_rotation.leaderboard_id,
        stock_discovery_id=discovery.discovery_id,
        portfolio_snapshot_id=portfolio.snapshot_id,
        portfolio_risk_id=risk.risk_id,
        classifications_sha256=canonical_sha256(
            "portfolio-classifications.v1",
            tuple(
                classification_by_symbol[symbol]
                for symbol in sorted(classification_by_symbol)
            ),
        ),
        overlays_sha256=canonical_sha256(
            "portfolio-policy-overlays.v1",
            tuple(overlay_by_symbol[symbol] for symbol in sorted(overlay_by_symbol)),
        ),
        prior_actions_sha256=canonical_sha256(
            "portfolio-prior-actions.v1",
            tuple(prior_by_symbol[symbol] for symbol in sorted(prior_by_symbol)),
        ),
    )
    payload: dict[str, object] = {
        "format_version": "portfolio-decision-result.v1",
        "portfolio_id": portfolio.portfolio_id,
        "decision_time": stock_discovery_baseline.decision_time,
        "as_of_date": stock_discovery_baseline.as_of_date,
        "policy": policy,
        "policy_sha256": policy.policy_sha256,
        "action_policy_version": policy.action_policy_version,
        "semantics": (
            "research_only_rules_based_target_and_action_plan_not_recommendation_or_order"
        ),
        "readiness": PortfolioReadiness.RESEARCH_ONLY_DEGRADED,
        "actionable": False,
        "execution_authorized": False,
        "warnings": warnings,
        "diagnostics": diagnostics,
        "targets": targets,
        "actions": actions,
        "lineage": lineage,
    }
    decision_id = canonical_sha256("portfolio-decision-result.v1", payload)
    result = PortfolioDecisionResult.model_validate(
        {"decision_id": decision_id, **payload},
        strict=True,
    )
    _register_portfolio_decision_result(result)
    return result


def _validate_top_level_types(
    *,
    stock_discovery_baseline: object,
    portfolio: object,
    risk: object,
    policy: object,
) -> None:
    if type(stock_discovery_baseline) is not StockDiscoveryBaselineResult:
        raise TypeError("stock_discovery_baseline must be a StockDiscoveryBaselineResult")
    if type(portfolio) is not PortfolioLedgerSnapshot:
        raise TypeError("portfolio must be a PortfolioLedgerSnapshot")
    if type(risk) is not PortfolioRiskResult:
        raise TypeError("risk must be a PortfolioRiskResult")
    if type(policy) is not PortfolioPolicy:
        raise TypeError("policy must be a PortfolioPolicy")


def _validate_clocks_and_policy(
    *,
    baseline: StockDiscoveryBaselineResult,
    portfolio: PortfolioLedgerSnapshot,
    risk: PortfolioRiskResult,
    policy: PortfolioPolicy,
) -> None:
    decision_time = baseline.decision_time
    if portfolio.decision_time != decision_time or risk.decision_time != decision_time:
        raise PortfolioPolicyIntegrityError("P5, portfolio and risk decision clocks differ")
    decision_date = decision_time.astimezone(_SHANGHAI).date()
    if baseline.as_of_date >= decision_date:
        raise PortfolioPolicyIntegrityError("P8 market evidence must close before decision day")
    if risk.as_of_date != baseline.as_of_date:
        raise PortfolioPolicyIntegrityError("risk and P5 as-of dates differ")
    if (
        risk.stock_discovery_projection_sha256
        != baseline.discovery.lineage.adjusted_returns_content_sha256
    ):
        raise PortfolioPolicyIntegrityError(
            "portfolio risk does not derive from the exact P5 return projection"
        )
    state_date = portfolio.state.state_as_of.astimezone(_SHANGHAI).date()
    if state_date != baseline.as_of_date:
        raise PortfolioPolicyIntegrityError("portfolio state is not marked at the P5 close")
    if decision_date - state_date > timedelta(days=policy.maximum_portfolio_age_days):
        raise PortfolioPolicyIntegrityError("portfolio state is stale")
    if decision_date - risk.as_of_date > timedelta(
        days=policy.maximum_risk_evidence_age_days
    ):
        raise PortfolioPolicyIntegrityError("portfolio risk evidence is stale")
    if any(
        mark.as_of_session_date != baseline.as_of_date
        for mark in portfolio.state.valuation_marks
    ):
        raise PortfolioPolicyIntegrityError("held marks are not from the exact P5 close")
    risk_policy = risk.policy
    if risk_policy.policy_version != f"{policy.version}.risk":
        raise PortfolioPolicyIntegrityError(
            "portfolio risk policy version differs from the P8 policy"
        )
    expected = (
        (risk_policy.lookback_sessions, policy.risk_lookback_sessions),
        (risk_policy.annualization_sessions, policy.annualization_sessions),
        (risk_policy.minimum_symbol_observations, policy.minimum_risk_observations),
        (risk_policy.minimum_pair_overlap, policy.minimum_correlation_overlap),
        (risk_policy.positive_correlation_threshold, policy.correlation_threshold),
        (risk_policy.metric_quantum, policy.risk_metric_quantum),
    )
    if any(actual != configured for actual, configured in expected):
        raise PortfolioPolicyIntegrityError("portfolio risk policy differs from P8 policy")


def _canonical_focus(
    values: tuple[str, ...],
    candidates: dict[str, StockCandidate],
) -> tuple[str, ...]:
    if len(values) != len(set(values)):
        raise PortfolioPolicyIntegrityError("focus symbols must be unique")
    unknown = sorted(set(values) - set(candidates))
    if unknown:
        raise PortfolioPolicyIntegrityError(f"focus symbols are outside P5 universe: {unknown}")
    return tuple(sorted(values))


def _held_state(
    portfolio: PortfolioLedgerSnapshot,
) -> dict[str, tuple[Decimal, Decimal, Decimal]]:
    quantities: dict[str, int] = {}
    sellable: dict[str, int] = {}
    book_costs: dict[str, Decimal] = {}
    decision_date = portfolio.decision_time.astimezone(_SHANGHAI).date()
    for lot in portfolio.state.inventory_lots:
        quantities[lot.symbol] = quantities.get(lot.symbol, 0) + lot.quantity_shares
        book_costs[lot.symbol] = book_costs.get(lot.symbol, _ZERO) + lot.book_cost_cny
        if lot.sellable_from_session_date <= decision_date:
            sellable[lot.symbol] = sellable.get(lot.symbol, 0) + lot.quantity_shares
    marks = {item.symbol: item.price_cny for item in portfolio.state.valuation_marks}
    return {
        symbol: (
            marks[symbol] * quantity,
            marks[symbol] * sellable.get(symbol, 0),
            book_costs[symbol],
        )
        for symbol, quantity in quantities.items()
    }


def _classifications(
    values: tuple[SecurityRiskClassification, ...],
    *,
    scope: tuple[str, ...],
    as_of_date: date,
    decision_time: datetime,
    candidate_by_symbol: dict[str, StockCandidate],
) -> dict[str, SecurityRiskClassification]:
    canonical: list[SecurityRiskClassification] = []
    for item in values:
        if type(item) is not SecurityRiskClassification:
            raise TypeError("classifications must contain SecurityRiskClassification values")
        canonical.append(
            SecurityRiskClassification.model_validate(
                item.model_dump(mode="python"),
                strict=True,
            )
        )
    by_symbol = {item.symbol: item for item in canonical}
    if len(by_symbol) != len(values):
        raise PortfolioPolicyIntegrityError("security classifications contain duplicates")
    extras = sorted(set(by_symbol) - set(scope))
    if extras:
        raise PortfolioPolicyIntegrityError(f"classifications include out-of-scope symbols: {extras}")
    for symbol, item in by_symbol.items():
        if item.available_at > decision_time:
            raise PortfolioPolicyIntegrityError("classification contains future evidence")
        if as_of_date < item.effective_from or (
            item.effective_to is not None and as_of_date >= item.effective_to
        ):
            raise PortfolioPolicyIntegrityError("classification is not effective as of P5 close")
        candidate = candidate_by_symbol.get(symbol)
        if candidate is not None:
            if (
                item.industry_code is not None
                and candidate.industry_code is not None
                and item.industry_code != candidate.industry_code
            ):
                raise PortfolioPolicyIntegrityError("classification and P5 industry differ")
            if (
                item.industry_name is not None
                and candidate.industry_name is not None
                and item.industry_name != candidate.industry_name
            ):
                raise PortfolioPolicyIntegrityError(
                    "classification and P5 industry name differ"
                )
            if item.board is not None and item.board is not candidate.hard_filter.board:
                raise PortfolioPolicyIntegrityError("classification and P5 board differ")
    return by_symbol


def _overlays(
    values: tuple[SecurityPolicyOverlay, ...],
    *,
    scope: tuple[str, ...],
    decision_time: datetime,
) -> dict[str, SecurityPolicyOverlay]:
    canonical: list[SecurityPolicyOverlay] = []
    for item in values:
        if type(item) is not SecurityPolicyOverlay:
            raise TypeError("policy overlays must contain SecurityPolicyOverlay values")
        canonical.append(
            SecurityPolicyOverlay.model_validate(
                item.model_dump(mode="python"),
                strict=True,
            )
        )
    by_symbol = {item.symbol: item for item in canonical}
    if len(by_symbol) != len(values):
        raise PortfolioPolicyIntegrityError("policy overlays contain duplicates")
    extras = sorted(set(by_symbol) - set(scope))
    if extras:
        raise PortfolioPolicyIntegrityError(f"overlays include out-of-scope symbols: {extras}")
    if any(item.available_at > decision_time for item in values):
        raise PortfolioPolicyIntegrityError("policy overlay contains future evidence")
    return by_symbol


def _prior_actions(
    values: tuple[PriorActionState, ...],
    *,
    scope: tuple[str, ...],
    portfolio: PortfolioLedgerSnapshot,
    policy: PortfolioPolicy,
) -> dict[str, PriorActionState]:
    canonical: list[PriorActionState] = []
    for item in values:
        if type(item) is not PriorActionState:
            raise TypeError("prior actions must contain PriorActionState values")
        canonical.append(
            PriorActionState.model_validate(
                item.model_dump(mode="python"),
                strict=True,
            )
        )
    by_symbol = {item.symbol: item for item in canonical}
    if len(by_symbol) != len(values):
        raise PortfolioPolicyIntegrityError("prior actions contain duplicates")
    extras = sorted(set(by_symbol) - set(scope))
    if extras:
        raise PortfolioPolicyIntegrityError(f"prior actions include out-of-scope symbols: {extras}")
    kept: dict[str, PriorActionState] = {}
    for symbol, item in by_symbol.items():
        if item.portfolio_id != portfolio.portfolio_id:
            raise PortfolioPolicyIntegrityError("prior action belongs to another portfolio")
        if item.policy_version != policy.version:
            raise PortfolioPolicyIntegrityError("prior action policy requires explicit migration")
        if item.decision_time >= portfolio.decision_time:
            raise PortfolioPolicyIntegrityError("prior action is not strictly earlier")
        if portfolio.decision_time - item.decision_time > timedelta(
            days=policy.maximum_prior_action_age_days
        ):
            continue
        kept[symbol] = item
    return kept


def _portfolio_drawdown(
    portfolio: PortfolioLedgerSnapshot,
) -> tuple[Decimal, Decimal]:
    peak = max(item.flow_adjusted_nav for item in portfolio.nav_history)
    drawdown = portfolio.nav_history[-1].flow_adjusted_nav / peak - _ONE
    return min(_ZERO, drawdown), peak


def _nav_history_sufficient(
    portfolio: PortfolioLedgerSnapshot,
    policy: PortfolioPolicy,
) -> bool:
    history = portfolio.nav_history
    if not portfolio.nav_history_complete:
        return False
    if len(history) < policy.minimum_nav_history_observations:
        return False
    if (
        history[-1].session_date - history[0].session_date
    ).days < policy.minimum_nav_history_span_days:
        return False
    return all(
        (current.session_date - previous.session_date).days
        <= policy.maximum_nav_history_gap_days
        for previous, current in pairwise(history)
    )


def _drawdown_multiplier(drawdown: Decimal, policy: PortfolioPolicy) -> Decimal:
    multiplier = _ONE
    for level in policy.drawdown_de_risk_levels:
        if drawdown <= level.threshold:
            multiplier = level.exposure_multiplier
    return multiplier


def _quality_multiplier(
    *statuses: QualityStatus,
    policy: PortfolioPolicy,
) -> Decimal:
    if QualityStatus.RED in statuses:
        raise PortfolioPolicyIntegrityError("RED global input quality blocks portfolio policy")
    if QualityStatus.AMBER in statuses:
        return policy.quality_amber_multiplier
    return _ONE


def _current_groups(
    *,
    scope: tuple[str, ...],
    current_weights: dict[str, Decimal],
    candidates: dict[str, StockCandidate],
    classifications: dict[str, SecurityRiskClassification],
    risk_metrics: dict[str, SymbolRiskMetric],
) -> dict[ExposureKind, dict[str, Decimal]]:
    groups: dict[ExposureKind, dict[str, Decimal]] = {
        kind: {} for kind in ExposureKind
    }
    for symbol in scope:
        weight = current_weights.get(symbol, _ZERO)
        classification = classifications.get(symbol)
        candidate = candidates.get(symbol)
        risk = risk_metrics.get(symbol)
        keys = {
            ExposureKind.ISSUER: (
                classification.issuer_id
                if classification is not None and classification.issuer_id is not None
                else UNRESOLVED_ISSUER
            ),
            ExposureKind.SECTOR: (
                classification.industry_code
                if classification is not None and classification.industry_code is not None
                else (
                    candidate.industry_code
                    if candidate is not None and candidate.industry_code is not None
                    else UNRESOLVED_SECTOR
                )
            ),
            ExposureKind.CORRELATION_CLUSTER: (
                risk.cluster_id if risk is not None else _UNRESOLVED_CLUSTER
            ),
            ExposureKind.BOARD: (
                classification.board.value
                if classification is not None and classification.board is not None
                else (
                    candidate.hard_filter.board.value
                    if candidate is not None
                    else "UNRESOLVED_BOARD"
                )
            ),
            ExposureKind.STYLE: (
                classification.style_bucket
                if classification is not None and classification.style_bucket is not None
                else UNRESOLVED_STYLE
            ),
        }
        for kind, key in keys.items():
            groups[kind][key] = groups[kind].get(key, _ZERO) + weight
    return groups


def _build_assets(
    *,
    scope: tuple[str, ...],
    candidates: dict[str, StockCandidate],
    sectors: dict[str, SectorDiagnostic],
    classifications: dict[str, SecurityRiskClassification],
    overlays: dict[str, SecurityPolicyOverlay],
    risk_metrics: dict[str, SymbolRiskMetric],
    current_weights: dict[str, Decimal],
    sellable_weights: dict[str, Decimal],
    current_groups: dict[ExposureKind, dict[str, Decimal]],
    current_equity: Decimal,
    drawdown: Decimal,
    portfolio: PortfolioLedgerSnapshot,
    effective_exposure_upper: Decimal,
    policy: PortfolioPolicy,
    regime_compatibility: Decimal,
) -> dict[str, _Asset]:
    assets: dict[str, _Asset] = {}
    for symbol in scope:
        candidate = candidates.get(symbol)
        classification = classifications.get(symbol)
        overlay = overlays.get(symbol)
        risk_metric = risk_metrics.get(symbol)
        current = current_weights.get(symbol, _ZERO)
        issuer = (
            classification.issuer_id
            if classification is not None and classification.issuer_id is not None
            else UNRESOLVED_ISSUER
        )
        industry = (
            classification.industry_code
            if classification is not None and classification.industry_code is not None
            else (
                candidate.industry_code
                if candidate is not None and candidate.industry_code is not None
                else UNRESOLVED_SECTOR
            )
        )
        sector = sectors.get(industry)
        cluster = risk_metric.cluster_id if risk_metric is not None else _UNRESOLVED_CLUSTER
        board = (
            classification.board.value
            if classification is not None and classification.board is not None
            else (
                candidate.hard_filter.board.value
                if candidate is not None
                else "UNRESOLVED_BOARD"
            )
        )
        style = (
            classification.style_bucket
            if classification is not None and classification.style_bucket is not None
            else UNRESOLVED_STYLE
        )
        exclusion_set = set(candidate.exclusion_reasons) if candidate is not None else set()
        hard_veto = bool(exclusion_set & _HARD_EXIT_REASONS) or (
            overlay is not None
            and overlay.quality_status is not QualityStatus.RED
            and overlay.thesis_state is ThesisState.INVALIDATED
        )
        annualized = risk_metric.annualized_volatility if risk_metric is not None else None
        downside = (
            risk_metric.annualized_downside_volatility
            if risk_metric is not None
            else None
        )
        if annualized is None or downside is None:
            # One maximum-size unresolved holding consumes at least the entire
            # configured risk budget; missing volatility is never treated as safe.
            effective_risk = max(
                policy.volatility_floor,
                policy.target_annualized_volatility / policy.max_single_stock_weight,
            )
        else:
            effective_risk = max(
                annualized,
                downside,
                policy.volatility_floor,
            )
        missing_classification = (
            classification is None
            or classification.issuer_id is None
            or classification.industry_code is None
        )
        poor_data = (
            candidate is None
            or bool(exclusion_set & _POOR_DATA_REASONS)
            or candidate.quality_status is QualityStatus.RED
            or risk_metric is None
            or annualized is None
            or downside is None
            or missing_classification
            or (classification is not None and classification.quality_status is QualityStatus.RED)
            or (overlay is not None and overlay.quality_status is QualityStatus.RED)
            or (
                current > _ZERO
                and (
                    overlay is None
                    or overlay.thesis_state is ThesisState.UNKNOWN
                )
            )
        )
        median_amount = (
            candidate.hard_filter.median_amount_cny
            if candidate is not None
            else None
        )
        if median_amount is None:
            liquidity_cap = current if current else _ZERO
        else:
            liquidity_cap = min(
                _ONE,
                median_amount
                * policy.maximum_adv_participation_rate
                * policy.maximum_exit_days
                / portfolio.current_nav_cny,
            )
        entry_confirmed = bool(
            overlay is not None
            and overlay.entry_confirmation is EntryConfirmation.CONFIRMED
            and overlay.quality_status is not QualityStatus.RED
        )
        fresh_sector = bool(
            sector is not None
            and sector.stage in {SectorStage.EMERGING, SectorStage.ADVANCING}
        )
        signal_qualified = bool(
            candidate is not None
            and candidate.eligible
            and candidate.score is not None
            and candidate.score >= policy.minimum_candidate_score
            and candidate.confidence.composite >= policy.minimum_candidate_confidence
        )
        normal_cap = min(policy.max_single_stock_weight, liquidity_cap)
        current_hard_cap_breach = bool(
            current > normal_cap
            or current_groups[ExposureKind.ISSUER].get(issuer, _ZERO)
            > policy.max_issuer_weight
            or current_groups[ExposureKind.SECTOR].get(industry, _ZERO)
            > policy.max_sector_weight
            or current_groups[ExposureKind.CORRELATION_CLUSTER].get(cluster, _ZERO)
            > policy.max_correlated_cluster_weight
        )
        allocation_cap = normal_cap
        if hard_veto or (
            current == _ZERO
            and (
                poor_data
                or not entry_confirmed
                or not fresh_sector
                or not signal_qualified
            )
        ):
            allocation_cap = _ZERO
        elif current > _ZERO and (
            poor_data or not fresh_sector or not signal_qualified
        ):
            allocation_cap = min(current, normal_cap)

        fit = _portfolio_fit(
            industry=industry,
            cluster=cluster,
            liquidity_cap=liquidity_cap,
            current_groups=current_groups,
            current_equity=current_equity,
            effective_exposure_upper=effective_exposure_upper,
            drawdown=drawdown,
            recent_turnover=portfolio.recent_gross_turnover,
            regime_compatibility=regime_compatibility,
            policy=policy,
        )
        confidence_multiplier = _confidence_multiplier(candidate, classification, policy)
        if current > _ZERO and poor_data and not hard_veto:
            # Missing evidence freezes an existing holding instead of fabricating
            # either a fresh exit thesis or an unconstrained conviction score.
            raw_score = current
        elif candidate is not None and candidate.score is not None:
            sector_multiplier = _sector_multiplier(sector, policy)
            raw_score = (
                candidate.score
                * confidence_multiplier
                * sector_multiplier
                * fit.composite
                / effective_risk
            )
            if current == _ZERO:
                raw_score *= policy.new_position_multiplier
        elif current:
            raw_score = current * effective_risk
        else:
            raw_score = _ZERO
        if allocation_cap == _ZERO:
            raw_score = _ZERO
        constraints: set[BindingConstraint] = set()
        if hard_veto:
            constraints.add(BindingConstraint.HARD_VETO)
        if poor_data:
            constraints.add(BindingConstraint.POOR_DATA)
        if missing_classification:
            constraints.add(BindingConstraint.MISSING_CLASSIFICATION)
        if risk_metric is None or annualized is None or downside is None:
            constraints.add(BindingConstraint.MISSING_RISK_EVIDENCE)
        if current == _ZERO and not entry_confirmed:
            constraints.add(BindingConstraint.NO_ENTRY_CONFIRMATION)
        if not fresh_sector:
            constraints.add(BindingConstraint.SECTOR_STAGE)
        if liquidity_cap < policy.max_single_stock_weight:
            constraints.add(BindingConstraint.LIQUIDITY_EXIT_CAP)
        assets[symbol] = _Asset(
            symbol=symbol,
            candidate=candidate,
            sector=sector,
            classification=classification,
            overlay=overlay,
            risk_metric=risk_metric,
            issuer_id=issuer,
            industry_code=industry,
            cluster_id=cluster,
            board=board,
            style=style,
            current_weight=current,
            sellable_weight=sellable_weights.get(symbol, _ZERO),
            effective_risk=effective_risk,
            liquidity_cap=liquidity_cap,
            allocation_cap=allocation_cap,
            raw_score=raw_score,
            confidence_multiplier=confidence_multiplier,
            fit=fit,
            hard_veto=hard_veto,
            poor_data=poor_data,
            entry_confirmed=entry_confirmed,
            current_hard_cap_breach=current_hard_cap_breach,
            constraints=constraints,
        )
    return assets


def _confidence_multiplier(
    candidate: StockCandidate | None,
    classification: SecurityRiskClassification | None,
    policy: PortfolioPolicy,
) -> Decimal:
    if candidate is None or candidate.score is None:
        return policy.conviction_multiplier_floor
    span = policy.conviction_multiplier_ceiling - policy.conviction_multiplier_floor
    multiplier = policy.conviction_multiplier_floor + span * candidate.score
    multiplier *= candidate.confidence.composite
    if (
        candidate.quality_status is QualityStatus.AMBER
        or (
            classification is not None
            and classification.quality_status is QualityStatus.AMBER
        )
    ):
        multiplier *= policy.quality_amber_multiplier
    return max(policy.conviction_multiplier_floor, min(multiplier, policy.conviction_multiplier_ceiling))


def _sector_multiplier(
    sector: SectorDiagnostic | None,
    policy: PortfolioPolicy,
) -> Decimal:
    if sector is None:
        return policy.sector_score_floor_multiplier
    normalized_score = (sector.score + _ONE) / _TWO
    return policy.sector_score_floor_multiplier + (
        _ONE - policy.sector_score_floor_multiplier
    ) * normalized_score * sector.confidence


def _portfolio_fit(
    *,
    industry: str,
    cluster: str,
    liquidity_cap: Decimal,
    current_groups: dict[ExposureKind, dict[str, Decimal]],
    current_equity: Decimal,
    effective_exposure_upper: Decimal,
    drawdown: Decimal,
    recent_turnover: Decimal,
    regime_compatibility: Decimal,
    policy: PortfolioPolicy,
) -> PortfolioFitDiagnostic:
    sector_weight = current_groups[ExposureKind.SECTOR].get(industry, _ZERO)
    cluster_weight = current_groups[ExposureKind.CORRELATION_CLUSTER].get(cluster, _ZERO)
    sector_penalty = _unit(sector_weight / policy.max_sector_weight)
    cluster_penalty = _unit(cluster_weight / policy.max_correlated_cluster_weight)
    diversification = _ONE - cluster_penalty
    liquidity_fit = _unit(liquidity_cap / policy.max_single_stock_weight)
    risk_budget = (
        _ZERO
        if effective_exposure_upper == _ZERO
        else _unit((effective_exposure_upper - current_equity) / effective_exposure_upper)
    )
    deepest = abs(policy.drawdown_de_risk_levels[-1].threshold)
    drawdown_penalty = _unit(abs(drawdown) / deepest)
    turnover_penalty = (
        _ONE
        if policy.max_daily_turnover == _ZERO
        else _unit(recent_turnover / policy.max_daily_turnover)
    )
    composite = (
        diversification
        + _unit(regime_compatibility)
        + liquidity_fit
        + risk_budget
        + (_ONE - sector_penalty)
        + (_ONE - cluster_penalty)
        + (_ONE - drawdown_penalty)
        + (_ONE - turnover_penalty)
    ) / _EIGHT
    return PortfolioFitDiagnostic(
        diversification_benefit=diversification,
        regime_compatibility=_unit(regime_compatibility),
        liquidity_fit=liquidity_fit,
        risk_budget_availability=risk_budget,
        sector_concentration_penalty=sector_penalty,
        correlation_cluster_penalty=cluster_penalty,
        drawdown_contribution_penalty=drawdown_penalty,
        turnover_penalty=turnover_penalty,
        composite=_unit(composite),
    )


def _project(
    assets: dict[str, _Asset],
    exposure: Decimal,
    policy: PortfolioPolicy,
) -> _Projection:
    constraints = {symbol: set(asset.constraints) for symbol, asset in assets.items()}
    total_raw = sum((asset.raw_score for asset in assets.values()), _ZERO)
    if total_raw == _ZERO or exposure == _ZERO:
        return _Projection(
            weights={symbol: _ZERO for symbol in assets},
            constraints=constraints,
        )
    weights = {
        symbol: min(exposure * asset.raw_score / total_raw, asset.allocation_cap)
        for symbol, asset in assets.items()
    }
    for symbol, asset in assets.items():
        unconstrained = exposure * asset.raw_score / total_raw
        if weights[symbol] < unconstrained:
            if (
                asset.allocation_cap == policy.max_single_stock_weight
                and policy.max_single_stock_weight <= asset.liquidity_cap
            ):
                constraints[symbol].add(BindingConstraint.SINGLE_STOCK_CAP)
            if (
                asset.allocation_cap == asset.liquidity_cap
                and asset.liquidity_cap <= policy.max_single_stock_weight
            ):
                constraints[symbol].add(BindingConstraint.LIQUIDITY_EXIT_CAP)
    _scale_group(
        weights,
        assets,
        key=lambda item: item.issuer_id,
        cap=policy.max_issuer_weight,
        reason=BindingConstraint.ISSUER_CAP,
        constraints=constraints,
    )
    _scale_group(
        weights,
        assets,
        key=lambda item: item.industry_code,
        cap=policy.max_sector_weight,
        reason=BindingConstraint.SECTOR_CAP,
        constraints=constraints,
    )
    _scale_group(
        weights,
        assets,
        key=lambda item: item.cluster_id,
        cap=policy.max_correlated_cluster_weight,
        reason=BindingConstraint.CORRELATION_CLUSTER_CAP,
        constraints=constraints,
    )
    total = sum(weights.values(), _ZERO)
    if total > exposure:
        scale = exposure / total
        for symbol in weights:
            weights[symbol] *= scale
            constraints[symbol].add(BindingConstraint.REGIME_EXPOSURE)
    risk_proxy = sum(
        (weights[symbol] * assets[symbol].effective_risk for symbol in weights),
        _ZERO,
    )
    if risk_proxy > policy.target_annualized_volatility:
        scale = policy.target_annualized_volatility / risk_proxy
        for symbol in weights:
            if weights[symbol]:
                constraints[symbol].add(BindingConstraint.TARGET_VOLATILITY)
            weights[symbol] *= scale
    for symbol, weight in tuple(weights.items()):
        if _ZERO < weight < policy.minimum_position_weight:
            weights[symbol] = _ZERO
            constraints[symbol].add(BindingConstraint.MINIMUM_POSITION)
        else:
            weights[symbol] = _weight(weight, policy.weight_quantum)
    return _Projection(weights=weights, constraints=constraints)


def _scale_group(
    weights: dict[str, Decimal],
    assets: dict[str, _Asset],
    *,
    key: Callable[[_Asset], str],
    cap: Decimal,
    reason: BindingConstraint,
    constraints: dict[str, set[BindingConstraint]],
) -> None:
    grouped: dict[str, list[str]] = {}
    for symbol in sorted(weights):
        group = key(assets[symbol])
        grouped.setdefault(group, []).append(symbol)
    for symbols in grouped.values():
        total = sum((weights[symbol] for symbol in symbols), _ZERO)
        if total <= cap:
            continue
        scale = cap / total
        for symbol in symbols:
            weights[symbol] *= scale
            constraints[symbol].add(reason)


def _nested_projections(
    lower: dict[str, Decimal],
    base: dict[str, Decimal],
    upper: dict[str, Decimal],
    *,
    quantum: Decimal,
    half_width: Decimal,
) -> tuple[dict[str, Decimal], dict[str, Decimal], dict[str, Decimal]]:
    nested_lower: dict[str, Decimal] = {}
    nested_base: dict[str, Decimal] = {}
    nested_upper: dict[str, Decimal] = {}
    for symbol in sorted(base):
        full_upper = upper[symbol]
        base_value = min(base[symbol], full_upper)
        lower_value = max(
            min(lower[symbol], base_value),
            max(_ZERO, base_value - half_width),
        )
        upper_value = min(full_upper, base_value + half_width)
        nested_lower[symbol] = _weight(lower_value, quantum)
        nested_base[symbol] = _weight(base_value, quantum)
        nested_upper[symbol] = _weight(upper_value, quantum)
    return nested_lower, nested_base, nested_upper


def _combined_constraints(
    assets: dict[str, _Asset],
    *projections: _Projection,
    drawdown_multiplier: Decimal,
    nav_history_sufficient: bool,
    quality_multiplier: Decimal,
    effective_upper: Decimal,
    regime_upper: Decimal,
    policy: PortfolioPolicy,
) -> dict[str, set[BindingConstraint]]:
    combined = {symbol: set(asset.constraints) for symbol, asset in assets.items()}
    for projection in projections:
        for symbol, values in projection.constraints.items():
            combined[symbol].update(values)
    for symbol, asset in assets.items():
        if asset.raw_score:
            combined[symbol].add(BindingConstraint.REGIME_EXPOSURE)
            if drawdown_multiplier < _ONE:
                combined[symbol].add(BindingConstraint.DRAWDOWN_DE_RISK)
            if not nav_history_sufficient:
                combined[symbol].add(BindingConstraint.NAV_HISTORY_COVERAGE)
            if quality_multiplier < _ONE:
                combined[symbol].add(BindingConstraint.DATA_QUALITY)
            if effective_upper < regime_upper * drawdown_multiplier * quality_multiplier:
                combined[symbol].add(BindingConstraint.CASH_BUFFER)
    return combined


def _targets(
    assets: dict[str, _Asset],
    *,
    lower: dict[str, Decimal],
    base: dict[str, Decimal],
    upper: dict[str, Decimal],
    constraints: dict[str, set[BindingConstraint]],
    quantum: Decimal,
) -> tuple[TargetWeightEnvelope, ...]:
    results: list[TargetWeightEnvelope] = []
    for symbol, asset in sorted(assets.items()):
        candidate = asset.candidate
        sector = asset.sector
        qualities = [
            item
            for item in (
                candidate.quality_status if candidate is not None else None,
                (
                    asset.classification.quality_status
                    if asset.classification is not None
                    else None
                ),
                asset.overlay.quality_status if asset.overlay is not None else None,
            )
            if item is not None
        ]
        quality = (
            QualityStatus.RED
            if QualityStatus.RED in qualities
            else QualityStatus.AMBER
            if asset.poor_data or QualityStatus.AMBER in qualities
            else QualityStatus.GREEN
        )
        results.append(
            TargetWeightEnvelope(
                symbol=symbol,
                issuer_id=asset.issuer_id,
                industry_code=asset.industry_code,
                correlation_cluster_id=asset.cluster_id,
                board=asset.board,
                style_bucket=asset.style,
                factor_exposures=(
                    asset.classification.factor_exposures
                    if asset.classification is not None
                    else ()
                ),
                current_weight=asset.current_weight,
                sellable_weight=asset.sellable_weight,
                target_lower_weight=lower[symbol],
                target_base_weight=base[symbol],
                target_upper_weight=upper[symbol],
                raw_allocation_score=asset.raw_score,
                effective_annualized_risk=asset.effective_risk,
                liquidity_weight_cap=_weight(asset.liquidity_cap, quantum),
                stock_score=candidate.score if candidate is not None else None,
                stock_confidence=(
                    candidate.confidence.composite if candidate is not None else None
                ),
                confidence_multiplier=asset.confidence_multiplier,
                sector_rank=sector.rank if sector is not None else None,
                sector_stage=sector.stage.value if sector is not None else None,
                sector_confidence=sector.confidence if sector is not None else None,
                evidence_quality_status=quality,
                portfolio_fit=asset.fit,
                binding_constraints=_canonical_constraints(constraints[symbol]),
            )
        )
    return tuple(results)


def _diagnostics(
    *,
    assets: dict[str, _Asset],
    portfolio: PortfolioLedgerSnapshot,
    nav: Decimal,
    peak_flow_adjusted_nav: Decimal,
    drawdown: Decimal,
    drawdown_multiplier: Decimal,
    quality_multiplier: Decimal,
    regime_lower: Decimal,
    regime_upper: Decimal,
    effective_lower: Decimal,
    effective_base: Decimal,
    effective_upper: Decimal,
    current_weights: dict[str, Decimal],
    lower: dict[str, Decimal],
    base: dict[str, Decimal],
    upper: dict[str, Decimal],
    policy: PortfolioPolicy,
) -> PortfolioDiagnostics:
    # Observed holdings are economic state, not an allocation instruction.  Keep
    # their fixed-context ratios exact so a sub-quantum real lot cannot disappear.
    displayed_current_weights = {
        symbol: current_weights.get(symbol, _ZERO) for symbol in assets
    }
    exposure_rows: list[ExposureDiagnostic] = []
    kind_caps: dict[ExposureKind, Decimal | None] = {
        ExposureKind.ISSUER: policy.max_issuer_weight,
        ExposureKind.SECTOR: policy.max_sector_weight,
        ExposureKind.CORRELATION_CLUSTER: policy.max_correlated_cluster_weight,
        ExposureKind.BOARD: None,
        ExposureKind.STYLE: None,
    }
    for kind in ExposureKind:
        keys_by_symbol = {
            symbol: _asset_group_key(asset, kind)
            for symbol, asset in assets.items()
        }
        keys = sorted(set(keys_by_symbol.values()))
        for key in keys:
            symbols = tuple(
                symbol for symbol, value in keys_by_symbol.items() if value == key
            )
            current = sum(
                (displayed_current_weights.get(symbol, _ZERO) for symbol in symbols),
                _ZERO,
            )
            lower_value = sum((lower[symbol] for symbol in symbols), _ZERO)
            base_value = sum((base[symbol] for symbol in symbols), _ZERO)
            upper_value = sum((upper[symbol] for symbol in symbols), _ZERO)
            cap = kind_caps[kind]
            exposure_rows.append(
                ExposureDiagnostic(
                    kind=kind,
                    key=key,
                    current_weight=current,
                    target_lower_weight=_weight(lower_value, policy.weight_quantum),
                    target_base_weight=_weight(base_value, policy.weight_quantum),
                    target_upper_weight=_weight(upper_value, policy.weight_quantum),
                    hard_cap=cap,
                    current_breach=False if cap is None else current > cap,
                )
            )
    factor_names = sorted(
        {
            item.factor
            for asset in assets.values()
            if asset.classification is not None
            for item in asset.classification.factor_exposures
        }
    )
    factors: list[FactorExposureDiagnostic] = []
    for factor in factor_names:
        current_value = _ZERO
        target_value = _ZERO
        for symbol, asset in assets.items():
            values = {
                item.factor: item.exposure
                for item in (
                    asset.classification.factor_exposures
                    if asset.classification is not None
                    else ()
                )
            }
            if factor in values:
                current_value += displayed_current_weights.get(symbol, _ZERO) * values[factor]
                target_value += base[symbol] * values[factor]
        factors.append(
            FactorExposureDiagnostic(
                factor=factor,
                current_exposure=current_value,
                target_base_exposure=target_value,
            )
        )
    current_risk = sum(
        (
            displayed_current_weights.get(symbol, _ZERO) * asset.effective_risk
            for symbol, asset in assets.items()
        ),
        _ZERO,
    )
    current_breaches = _current_breaches(
        assets=assets,
        current_weights=displayed_current_weights,
        exposure_rows=exposure_rows,
        current_equity=sum(displayed_current_weights.values(), _ZERO),
        current_risk=current_risk,
        effective_exposure_upper=effective_upper,
        current_cash=portfolio.state.cash_cny / nav,
        recent_turnover=portfolio.recent_gross_turnover,
        policy=policy,
    )
    unrealized = sum(
        (values[0] - values[2] for values in _held_state(portfolio).values()),
        _ZERO,
    )
    target_risk = sum(
        (base[symbol] * asset.effective_risk for symbol, asset in assets.items()),
        _ZERO,
    )
    lower_total = sum(lower.values(), _ZERO)
    base_total = sum(base.values(), _ZERO)
    upper_total = sum(upper.values(), _ZERO)
    return PortfolioDiagnostics(
        nav_cny=nav,
        cash_cny=portfolio.state.cash_cny,
        realized_pnl_cny=portfolio.realized_pnl_cny,
        unrealized_pnl_cny=unrealized,
        peak_flow_adjusted_nav=peak_flow_adjusted_nav,
        portfolio_drawdown=drawdown,
        drawdown_exposure_multiplier=drawdown_multiplier,
        data_quality_multiplier=quality_multiplier,
        regime_exposure_lower=regime_lower,
        regime_exposure_upper=regime_upper,
        # Exposure budgets are diagnostics and hard planning limits, not strategic
        # target vectors.  Preserve the fixed-context values so the planner and
        # result validator enforce the exact same boundary.
        effective_exposure_lower=effective_lower,
        effective_exposure_base=effective_base,
        effective_exposure_upper=effective_upper,
        current_equity_weight=sum(
            (
                displayed_current_weights.get(symbol, _ZERO) for symbol in assets
            ),
            _ZERO,
        ),
        target_lower_equity_weight=_weight(lower_total, policy.weight_quantum),
        target_base_equity_weight=_weight(base_total, policy.weight_quantum),
        target_upper_equity_weight=_weight(upper_total, policy.weight_quantum),
        target_cash_weight=_weight(_ONE - base_total, policy.weight_quantum),
        current_weighted_risk_proxy=current_risk,
        target_weighted_risk_proxy=target_risk,
        target_annualized_volatility_limit=policy.target_annualized_volatility,
        recent_gross_turnover=portfolio.recent_gross_turnover,
        exposure_diagnostics=tuple(
            sorted(exposure_rows, key=lambda item: (item.kind.value, item.key))
        ),
        factor_exposures=tuple(factors),
        current_constraint_breaches=_canonical_constraints(current_breaches),
    )


def _asset_group_key(asset: _Asset, kind: ExposureKind) -> str:
    return {
        ExposureKind.ISSUER: asset.issuer_id,
        ExposureKind.SECTOR: asset.industry_code,
        ExposureKind.CORRELATION_CLUSTER: asset.cluster_id,
        ExposureKind.BOARD: asset.board,
        ExposureKind.STYLE: asset.style,
    }[kind]


def _current_breaches(
    *,
    assets: dict[str, _Asset],
    current_weights: dict[str, Decimal],
    exposure_rows: list[ExposureDiagnostic],
    current_equity: Decimal,
    current_risk: Decimal,
    effective_exposure_upper: Decimal,
    current_cash: Decimal,
    recent_turnover: Decimal,
    policy: PortfolioPolicy,
) -> set[BindingConstraint]:
    breaches: set[BindingConstraint] = set()
    if any(weight > policy.max_single_stock_weight for weight in current_weights.values()):
        breaches.add(BindingConstraint.SINGLE_STOCK_CAP)
    mapping = {
        ExposureKind.ISSUER: BindingConstraint.ISSUER_CAP,
        ExposureKind.SECTOR: BindingConstraint.SECTOR_CAP,
        ExposureKind.CORRELATION_CLUSTER: BindingConstraint.CORRELATION_CLUSTER_CAP,
    }
    for row in exposure_rows:
        if row.current_breach and row.kind in mapping:
            breaches.add(mapping[row.kind])
    if current_equity > _ONE - policy.minimum_cash_buffer or current_cash < policy.minimum_cash_buffer:
        breaches.add(BindingConstraint.CASH_BUFFER)
    if current_equity > effective_exposure_upper:
        breaches.add(BindingConstraint.REGIME_EXPOSURE)
    if current_risk > policy.target_annualized_volatility:
        breaches.add(BindingConstraint.TARGET_VOLATILITY)
    if recent_turnover > policy.max_daily_turnover:
        breaches.add(BindingConstraint.DAILY_TURNOVER)
    if any(
        current_weights.get(symbol, _ZERO) > asset.liquidity_cap
        for symbol, asset in assets.items()
    ):
        breaches.add(BindingConstraint.LIQUIDITY_EXIT_CAP)
    return breaches


def _non_worsening_headroom(current: Decimal, cap: Decimal) -> Decimal:
    """Return additive capacity without increasing an existing hard breach."""

    return _ZERO if current >= cap else cap - current


def _group_headroom(
    weights: dict[str, Decimal],
    assets: dict[str, _Asset],
    *,
    kind: ExposureKind,
    key: str,
    cap: Decimal,
) -> Decimal:
    current = sum(
        (
            weights[symbol]
            for symbol, asset in assets.items()
            if _asset_group_key(asset, kind) == key
        ),
        _ZERO,
    )
    return _non_worsening_headroom(current, cap)


def _risk_headroom(
    weights: dict[str, Decimal],
    assets: dict[str, _Asset],
    *,
    added_asset: _Asset,
    policy: PortfolioPolicy,
) -> Decimal:
    current = sum(
        (weights[symbol] * asset.effective_risk for symbol, asset in assets.items()),
        _ZERO,
    )
    if current >= policy.target_annualized_volatility:
        return _ZERO
    return (
        policy.target_annualized_volatility - current
    ) / added_asset.effective_risk


def _actions(
    *,
    assets: dict[str, _Asset],
    targets: tuple[TargetWeightEnvelope, ...],
    prior_actions: dict[str, PriorActionState],
    portfolio: PortfolioLedgerSnapshot,
    effective_exposure_upper: Decimal,
    portfolio_remediation_required: bool,
    policy: PortfolioPolicy,
) -> tuple[ActionDecision, ...]:
    target_by_symbol = {item.symbol: item for item in targets}
    desired: dict[str, tuple[DesiredAction, bool, Decimal, list[str]]] = {}
    for symbol, asset in assets.items():
        target = target_by_symbol[symbol]
        current = target.current_weight
        reasons: list[str] = []
        retained = False
        if current == _ZERO:
            if asset.hard_veto or (
                asset.candidate is not None and not asset.candidate.eligible
            ):
                action = DesiredAction.AVOID
                reasons.append("HARD_VETO_OR_INELIGIBLE")
            elif asset.poor_data:
                action = DesiredAction.AVOID
                reasons.append("CRITICAL_EVIDENCE_UNUSABLE")
            elif not asset.entry_confirmed:
                action = DesiredAction.WATCH
                reasons.append("ENTRY_CONFIRMATION_ABSENT")
            elif target.target_base_weight < policy.entry_trade_threshold:
                action = DesiredAction.WATCH
                reasons.append("TARGET_BELOW_ENTRY_THRESHOLD")
            else:
                action = DesiredAction.ADD
                reasons.append("POSITIVE_RULES_ONLY_TARGET")
        elif asset.hard_veto:
            action = DesiredAction.EXIT
            reasons.append("THESIS_OR_HARD_RISK_INVALIDATED")
        elif asset.poor_data:
            if current > target.target_upper_weight and (
                asset.current_hard_cap_breach or portfolio_remediation_required
            ):
                action = DesiredAction.REDUCE
                reasons.append("HARD_CAP_REMEDIATION_WITH_DEGRADED_EVIDENCE")
            else:
                action = DesiredAction.HOLD
                reasons.append("CRITICAL_EVIDENCE_UNUSABLE_FREEZE")
        elif target.target_upper_weight == _ZERO:
            action = DesiredAction.EXIT
            reasons.append("TARGET_COLLAPSED_TO_ZERO")
        elif current > target.target_upper_weight:
            difference = current - target.target_upper_weight
            if (
                difference >= policy.exit_trade_threshold
                or _position_breaches(asset, current, policy)
                or portfolio_remediation_required
            ):
                action = DesiredAction.REDUCE
                reasons.append("CURRENT_WEIGHT_ABOVE_TARGET_ENVELOPE")
            else:
                action = DesiredAction.HOLD
                reasons.append("EXIT_HYSTERESIS_BAND")
        elif target.target_lower_weight > current:
            difference = target.target_lower_weight - current
            if difference >= policy.entry_trade_threshold:
                action = DesiredAction.ADD
                reasons.append("CURRENT_WEIGHT_BELOW_TARGET_ENVELOPE")
            else:
                action = DesiredAction.HOLD
                reasons.append("ENTRY_HYSTERESIS_BAND")
        else:
            action = DesiredAction.HOLD
            reasons.append("CURRENT_WEIGHT_INSIDE_TARGET_ENVELOPE")
        prior = prior_actions.get(symbol)
        delta = target.target_base_weight - current
        if (
            prior is not None
            and not asset.poor_data
            and action in {DesiredAction.HOLD, DesiredAction.WATCH}
        ):
            if (
                prior.action is DesiredAction.ADD
                and (current > _ZERO or asset.entry_confirmed)
                and delta > _ZERO
                and delta >= policy.action_retention_band
            ):
                action = DesiredAction.ADD
                retained = True
                reasons.append("PRIOR_ADD_RETAINED")
            elif (
                current > _ZERO
                and prior.action is DesiredAction.REDUCE
                and delta < _ZERO
                and delta <= -policy.action_retention_band
            ):
                action = DesiredAction.REDUCE
                retained = True
                reasons.append("PRIOR_REDUCE_RETAINED")
        trade = _ZERO
        if action is DesiredAction.ADD:
            trade = max(_ZERO, delta)
        elif action in {DesiredAction.REDUCE, DesiredAction.EXIT}:
            trade = min(_ZERO, delta)
            if action is DesiredAction.EXIT:
                trade = -current
        desired[symbol] = (action, retained, trade, reasons)

    order = sorted(
        assets,
        key=lambda symbol: _action_priority(
            symbol,
            desired[symbol][0],
            assets[symbol],
        ),
    )
    planned: dict[str, Decimal] = {symbol: _ZERO for symbol in assets}
    blockers: dict[str, set[BindingConstraint]] = {symbol: set() for symbol in assets}
    remaining_turnover = policy.max_daily_turnover
    cash_capacity = max(
        _ZERO,
        portfolio.state.cash_cny / portfolio.current_nav_cny
        - policy.minimum_cash_buffer,
    )
    for symbol in order:
        action, _, trade, _ = desired[symbol]
        if trade >= _ZERO or action not in {DesiredAction.REDUCE, DesiredAction.EXIT}:
            continue
        requested = abs(trade)
        sellable = assets[symbol].sellable_weight
        turnover_capacity = remaining_turnover
        allowed = min(requested, sellable, turnover_capacity)
        planned[symbol] = -allowed
        remaining_turnover -= abs(planned[symbol])
        if sellable < requested:
            blockers[symbol].add(BindingConstraint.T_PLUS_ONE)
        if turnover_capacity < min(requested, sellable):
            blockers[symbol].add(BindingConstraint.DAILY_TURNOVER)

    post_weights = {
        symbol: target_by_symbol[symbol].current_weight + planned[symbol]
        for symbol in assets
    }
    for symbol in order:
        action, _, trade, _ = desired[symbol]
        if trade <= _ZERO or action is not DesiredAction.ADD:
            continue
        asset = assets[symbol]
        capacities: tuple[tuple[Decimal, BindingConstraint], ...] = (
            (remaining_turnover, BindingConstraint.DAILY_TURNOVER),
            (cash_capacity, BindingConstraint.CASH_BUFFER),
            (
                _non_worsening_headroom(
                    post_weights[symbol],
                    policy.max_single_stock_weight,
                ),
                BindingConstraint.SINGLE_STOCK_CAP,
            ),
            (
                _non_worsening_headroom(
                    post_weights[symbol],
                    asset.liquidity_cap,
                ),
                BindingConstraint.LIQUIDITY_EXIT_CAP,
            ),
            (
                _group_headroom(
                    post_weights,
                    assets,
                    kind=ExposureKind.ISSUER,
                    key=asset.issuer_id,
                    cap=policy.max_issuer_weight,
                ),
                BindingConstraint.ISSUER_CAP,
            ),
            (
                _group_headroom(
                    post_weights,
                    assets,
                    kind=ExposureKind.SECTOR,
                    key=asset.industry_code,
                    cap=policy.max_sector_weight,
                ),
                BindingConstraint.SECTOR_CAP,
            ),
            (
                _group_headroom(
                    post_weights,
                    assets,
                    kind=ExposureKind.CORRELATION_CLUSTER,
                    key=asset.cluster_id,
                    cap=policy.max_correlated_cluster_weight,
                ),
                BindingConstraint.CORRELATION_CLUSTER_CAP,
            ),
            (
                _non_worsening_headroom(
                    sum(post_weights.values(), _ZERO),
                    effective_exposure_upper,
                ),
                BindingConstraint.REGIME_EXPOSURE,
            ),
            (
                _risk_headroom(
                    post_weights,
                    assets,
                    added_asset=asset,
                    policy=policy,
                ),
                BindingConstraint.TARGET_VOLATILITY,
            ),
        )
        allowed = min((trade, *(capacity for capacity, _ in capacities)))
        planned[symbol] = allowed
        remaining_turnover -= planned[symbol]
        cash_capacity -= planned[symbol]
        post_weights[symbol] += planned[symbol]
        if allowed < trade:
            blockers[symbol].update(
                reason
                for capacity, reason in capacities
                if capacity <= allowed
            )

    results: list[ActionDecision] = []
    for symbol in sorted(assets):
        asset = assets[symbol]
        target = target_by_symbol[symbol]
        action, retained, trade, reasons = desired[symbol]
        plan = planned[symbol]
        action_blockers = blockers[symbol]
        if action in {DesiredAction.AVOID, DesiredAction.WATCH, DesiredAction.HOLD}:
            plan_status = ActionPlanStatus.NO_TRADE
            feasibility = ExecutionFeasibility.NOT_APPLICABLE
        elif plan == _ZERO:
            if not action_blockers:
                action_blockers.add(BindingConstraint.DAILY_TURNOVER)
            plan_status = ActionPlanStatus.BLOCKED
            feasibility = ExecutionFeasibility.BLOCKED
        elif abs(plan) < abs(trade):
            plan_status = ActionPlanStatus.PARTIAL
            feasibility = (
                ExecutionFeasibility.BLOCKED
                if BindingConstraint.T_PLUS_ONE in action_blockers
                else ExecutionFeasibility.UNKNOWN_NEXT_OPEN
            )
        else:
            plan_status = ActionPlanStatus.PROPOSED_RESEARCH_ONLY
            feasibility = ExecutionFeasibility.UNKNOWN_NEXT_OPEN
        overlay = asset.overlay
        invalidations = (
            overlay.invalidation_conditions if overlay is not None else ()
        )
        results.append(
            ActionDecision(
                symbol=symbol,
                desired_action=action,
                prior_action=(
                    prior_actions[symbol].action if symbol in prior_actions else None
                ),
                hysteresis_retained=retained,
                feasibility=feasibility,
                plan_status=plan_status,
                current_weight=target.current_weight,
                sellable_weight=target.sellable_weight,
                target_lower_weight=target.target_lower_weight,
                target_base_weight=target.target_base_weight,
                target_upper_weight=target.target_upper_weight,
                desired_trade_weight=trade,
                today_planned_trade_weight=plan,
                actionable=False,
                execution_authorized=False,
                reasons=tuple(sorted(set(reasons))),
                blockers=_canonical_constraints(action_blockers),
                invalidation_conditions=invalidations,
            )
        )
    if sum((abs(item.today_planned_trade_weight) for item in results), _ZERO) > (
        policy.max_daily_turnover
    ):
        raise PortfolioPolicyIntegrityError("planned gross turnover exceeds policy cap")
    return tuple(results)


def _position_breaches(
    asset: _Asset,
    current: Decimal,
    policy: PortfolioPolicy,
) -> bool:
    return asset.current_hard_cap_breach or current > min(
        policy.max_single_stock_weight, asset.liquidity_cap, asset.allocation_cap
    )


def _action_priority(
    symbol: str,
    action: DesiredAction,
    asset: _Asset,
) -> tuple[int, int, Decimal, str]:
    priority = {
        DesiredAction.EXIT: 0,
        DesiredAction.REDUCE: 1,
        DesiredAction.ADD: 2 if asset.current_weight else 3,
        DesiredAction.HOLD: 4,
        DesiredAction.WATCH: 5,
        DesiredAction.AVOID: 6,
    }[action]
    rank = asset.candidate.rank if asset.candidate is not None and asset.candidate.rank else 10**9
    score = asset.candidate.score if asset.candidate is not None and asset.candidate.score else _ZERO
    return priority, rank, -score, symbol


def _warnings(
    *,
    stock_discovery_baseline: StockDiscoveryBaselineResult,
    portfolio: PortfolioLedgerSnapshot,
    risk: PortfolioRiskResult,
    classifications: dict[str, SecurityRiskClassification],
    assets: dict[str, _Asset],
    diagnostics: PortfolioDiagnostics,
    nav_history_sufficient: bool,
) -> tuple[str, ...]:
    warnings = {
        "NEXT_OPEN_EXECUTION_UNATTESTED",
        "P4_P5_RESEARCH_ONLY",
        "P6_FEE_LOT_AND_FILL_REALIZATION_REQUIRED",
        "P7_OUTPUT_EXCLUDED_FROM_POLICY",
        *stock_discovery_baseline.warnings,
        *portfolio.warnings,
        *risk.warnings,
    }
    if len(classifications) != len(assets):
        warnings.add("SECURITY_CLASSIFICATION_INCOMPLETE")
    if any(asset.poor_data for asset in assets.values()):
        warnings.add("ASSET_EVIDENCE_DEGRADED")
    if any(
        asset.classification is None
        or asset.classification.style_bucket is None
        or not asset.classification.factor_exposures
        for asset in assets.values()
    ):
        warnings.add("STYLE_FACTOR_COVERAGE_INCOMPLETE")
    if diagnostics.current_constraint_breaches:
        warnings.add("CURRENT_PORTFOLIO_REMEDIATION_REQUIRED")
    if not nav_history_sufficient:
        warnings.add("NAV_HISTORY_COVERAGE_INSUFFICIENT")
    return tuple(sorted(warnings))


def _canonical_constraints(
    values: Iterable[BindingConstraint],
) -> tuple[BindingConstraint, ...]:
    materialized = set(values)
    return tuple(item for item in BindingConstraint if item in materialized)


def _unit(value: Decimal) -> Decimal:
    return max(_ZERO, min(_ONE, value))


def _weight(value: Decimal, quantum: Decimal) -> Decimal:
    if value == _ZERO:
        return _ZERO
    return value.quantize(quantum, rounding=ROUND_DOWN)


__all__ = ["calculate_portfolio_decision"]
