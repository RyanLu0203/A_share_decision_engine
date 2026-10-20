from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_CEILING, Decimal, localcontext
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

import ashare_decision_engine.decision.stock_discovery_baseline as stock_baseline_module
from ashare_decision_engine.backtest.contracts import (
    InventoryLot,
    PortfolioState,
    ValuationMark,
)
from ashare_decision_engine.config import PortfolioPolicyConfig, ProjectSettings, load_settings
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.decision._portfolio_contracts import canonical_sha256
from ashare_decision_engine.decision.market_regime import market_regime_policy_from_config
from ashare_decision_engine.decision.market_sector_baseline import (
    build_market_sector_baseline,
)
from ashare_decision_engine.decision.portfolio import (
    ActionPlanStatus,
    BindingConstraint,
    CashLedgerAttestation,
    DesiredAction,
    EntryConfirmation,
    ExecutionFeasibility,
    FactorExposure,
    NetAssetValueObservation,
    PortfolioDecisionResult,
    PortfolioLedgerSnapshot,
    PortfolioPolicy,
    PortfolioPolicyIntegrityError,
    PortfolioSourceKind,
    PriorActionState,
    SecurityPolicyOverlay,
    SecurityRiskClassification,
    ThesisState,
    build_portfolio_ledger_snapshot,
    calculate_portfolio_decision,
    portfolio_policy_from_config,
    portfolio_risk_policy_from_config,
)
from ashare_decision_engine.decision.stock_discovery import (
    stock_discovery_policy_from_config,
)
from ashare_decision_engine.decision.stock_discovery_baseline import (
    StockDiscoveryBaselineResult,
    build_stock_discovery_baseline,
)
from ashare_decision_engine.features.adjusted_returns import AdjustedDailyReturnBatch
from ashare_decision_engine.features.portfolio_risk import (
    PortfolioRiskIntegrityError,
    PortfolioRiskPolicy,
    PortfolioRiskResult,
    calculate_portfolio_risk,
)
from ashare_decision_engine.storage.decision_snapshot import (
    load_decision_input_snapshot,
    write_decision_input_snapshot,
)
from test_decision_snapshot_storage import (
    _build_snapshot,
    _layout,
    _publish_real_input_closure,
)
from test_market_sector_baseline import (
    MARKET_END,
    MARKET_START,
    ROOT,
    SYMBOLS,
    _market_rows,
    _membership_records,
    _security_records,
    _taxonomy_nodes,
)
from test_sector_rotation import _policy as sector_policy_fixture

SHANGHAI = ZoneInfo("Asia/Shanghai")
GOOD_SYMBOLS = ("600000.SH", "600001.SH")


@dataclass(frozen=True, slots=True)
class _RealPortfolioCase:
    settings: ProjectSettings
    baseline: StockDiscoveryBaselineResult
    adjusted_returns: AdjustedDailyReturnBatch
    policy: PortfolioPolicy
    risk: PortfolioRiskResult


@pytest.fixture(scope="module")
def real_case(tmp_path_factory: pytest.TempPathFactory) -> _RealPortfolioCase:
    """Build one real P3/P4/P5 closure and reuse its exact P5 return projection."""

    layout = _layout(tmp_path_factory.mktemp("portfolio-policy-real"))
    sources, universe_reference = _publish_real_input_closure(
        layout,
        security_records=_security_records(),
        taxonomy_nodes=_taxonomy_nodes(),
        membership_records=_membership_records(),
        market_rows=_market_rows(),
        market_start_date=MARKET_START,
        market_end_date=MARKET_END,
    )
    snapshot = _build_snapshot(
        layout,
        sources,
        universe_reference,
        market_start_date=MARKET_START,
        market_end_date=MARKET_END,
    )
    published = write_decision_input_snapshot(layout, snapshot)
    loaded = load_decision_input_snapshot(layout, published.reference)
    settings = load_settings(ROOT / "configs/default.yaml")
    market_sector = build_market_sector_baseline(
        layout=layout,
        decision_inputs=loaded,
        regime_policy=market_regime_policy_from_config(settings.market_regime),
        sector_policy=sector_policy_fixture(
            horizons=(20, 60, 120),
            horizon_weights=(Decimal("0.20"), Decimal("0.30"), Decimal("0.50")),
        ).model_copy(update={"maximum_stale_calendar_days": 7}),
        code_version="git.portfolio-policy-test",
    )
    stock_policy = stock_discovery_policy_from_config(
        settings.stock_discovery,
        settings.universe.model_copy(
            update={"minimum_median_amount_cny_20_observations": 0}
        ),
    )
    baseline = build_stock_discovery_baseline(
        layout=layout,
        decision_inputs=loaded,
        market_sector_baseline=market_sector,
        policy=stock_policy,
        code_version="git.portfolio-policy-test",
    )
    _, adjusted_returns, _ = stock_baseline_module._load_exact_market_closure(
        layout=layout,
        decision_inputs=loaded,
    )
    policy = portfolio_policy_from_config(settings.portfolio_policy)
    risk = calculate_portfolio_risk(
        adjusted_returns,
        policy=portfolio_risk_policy_from_config(settings.portfolio_policy),
    )
    assert risk.stock_discovery_projection_sha256 == (
        baseline.discovery.lineage.adjusted_returns_content_sha256
    )
    return _RealPortfolioCase(
        settings=settings,
        baseline=baseline,
        adjusted_returns=adjusted_returns,
        policy=policy,
        risk=risk,
    )


def _sha(label: str) -> str:
    from hashlib import sha256

    return sha256(label.encode("utf-8")).hexdigest()


def _policy(case: _RealPortfolioCase, **updates: object) -> PortfolioPolicy:
    values = case.policy.model_dump(mode="python")
    values.update(updates)
    return PortfolioPolicy.model_validate(values, strict=True)


def _risk(case: _RealPortfolioCase, policy: PortfolioPolicy) -> PortfolioRiskResult:
    risk_policy = PortfolioRiskPolicy(
        policy_version=f"{policy.version}.risk",
        annualization_sessions=policy.annualization_sessions,
        lookback_sessions=policy.risk_lookback_sessions,
        minimum_symbol_observations=policy.minimum_risk_observations,
        minimum_pair_overlap=policy.minimum_correlation_overlap,
        positive_correlation_threshold=policy.correlation_threshold,
        metric_quantum=policy.risk_metric_quantum,
    )
    return calculate_portfolio_risk(case.adjusted_returns, policy=risk_policy)


def _classifications(
    case: _RealPortfolioCase,
    *,
    common_issuer: bool = False,
    reverse: bool = False,
) -> tuple[SecurityRiskClassification, ...]:
    candidates = {
        item.symbol: item for item in case.baseline.discovery.candidates
    }
    values = tuple(
        SecurityRiskClassification(
            symbol=symbol,
            issuer_id="COMMON-ISSUER" if common_issuer else f"ISSUER-{symbol}",
            industry_code=candidates[symbol].industry_code,
            industry_name=candidates[symbol].industry_name,
            board=candidates[symbol].hard_filter.board,
            style_bucket="LARGE-CAP",
            factor_exposures=(
                FactorExposure(
                    factor="MARKET-BETA",
                    exposure=Decimal("1.0") + Decimal(index) / Decimal(10),
                ),
            ),
            effective_from=date(2020, 1, 1),
            effective_to=None,
            available_at=case.baseline.decision_time - timedelta(hours=1),
            quality_status=QualityStatus.GREEN,
            source_reference=f"fixture://classification/{symbol}",
            source_content_sha256=_sha(f"classification:{symbol}:{common_issuer}"),
        )
        for index, symbol in enumerate(SYMBOLS)
    )
    return tuple(reversed(values)) if reverse else values


def _overlays(
    case: _RealPortfolioCase,
    *,
    entry_confirmation: EntryConfirmation = EntryConfirmation.CONFIRMED,
    reverse: bool = False,
    invalidated_symbols: frozenset[str] = frozenset(),
) -> tuple[SecurityPolicyOverlay, ...]:
    values = tuple(
        SecurityPolicyOverlay(
            symbol=symbol,
            entry_confirmation=entry_confirmation,
            thesis_state=(
                ThesisState.INVALIDATED
                if symbol in invalidated_symbols
                else ThesisState.INTACT
            ),
            invalidation_conditions=(
                ("PRICE_STRUCTURE_BROKEN",)
                if symbol in invalidated_symbols
                else ()
            ),
            available_at=case.baseline.decision_time - timedelta(minutes=30),
            quality_status=QualityStatus.GREEN,
            source_reference=f"fixture://overlay/{symbol}",
            source_content_sha256=_sha(
                f"overlay:{symbol}:{entry_confirmation}:{symbol in invalidated_symbols}"
            ),
        )
        for symbol in SYMBOLS
    )
    return tuple(reversed(values)) if reverse else values


def _ledger(
    case: _RealPortfolioCase,
    *,
    holding_weights: dict[str, Decimal] | None = None,
    unsellable_symbols: frozenset[str] = frozenset(),
    nav_cny: Decimal = Decimal("100000"),
    prior_flow_adjusted_nav: Decimal | None = None,
    current_flow_adjusted_nav: Decimal | None = None,
    net_external_flow_cny: Decimal = Decimal(0),
    nav_history_complete: bool = True,
    nav_history_days: int = 90,
    recent_gross_turnover: Decimal = Decimal(0),
    source_reference: str = "fixture://portfolio/default",
    imported_at: datetime | None = None,
) -> PortfolioLedgerSnapshot:
    weights = holding_weights or {}
    mark_price = Decimal("10")
    lots: list[InventoryLot] = []
    marks: list[ValuationMark] = []
    as_of_date = case.baseline.as_of_date
    state_time = datetime.combine(as_of_date, time(15), tzinfo=SHANGHAI)
    mark_time = datetime.combine(as_of_date, time(15, 5), tzinfo=SHANGHAI)
    decision_date = case.baseline.decision_time.astimezone(SHANGHAI).date()
    market_value = Decimal(0)
    for symbol in sorted(weights):
        desired_value = nav_cny * weights[symbol]
        shares = int(desired_value / mark_price)
        actual_value = mark_price * shares
        if shares <= 0 or actual_value != desired_value:
            raise AssertionError("test holding weights must map to an integral share count")
        market_value += actual_value
        lots.append(
            InventoryLot(
                lot_id=f"lot-{symbol}",
                symbol=symbol,
                quantity_shares=shares,
                acquired_session_date=as_of_date - timedelta(days=10),
                sellable_from_session_date=(
                    decision_date + timedelta(days=1)
                    if symbol in unsellable_symbols
                    else decision_date
                ),
                book_cost_cny=actual_value * Decimal("0.95"),
                source_event_id=f"fixture-event-{symbol}",
            )
        )
        marks.append(
            ValuationMark(
                symbol=symbol,
                price_cny=mark_price,
                as_of_session_date=as_of_date,
                available_at=mark_time,
                source_reference=f"fixture://mark/{symbol}",
                source_content_sha256=_sha(f"mark:{symbol}:{as_of_date}"),
            )
        )
    cash = nav_cny - market_value
    if cash < 0:
        raise AssertionError("test holdings cannot exceed NAV")
    state = PortfolioState(
        state_as_of=state_time,
        cash_cny=cash,
        inventory_lots=tuple(lots),
        valuation_marks=tuple(marks),
    )
    cash_ledger = CashLedgerAttestation(
        entry_count=1,
        balance_cny=cash,
        latest_effective_at=state_time,
        source_reference="fixture://cash-ledger",
        source_content_sha256=canonical_sha256(
            "fixture-cash-ledger.v1",
            {"balance_cny": cash},
        ),
    )
    prior_nav = (
        prior_flow_adjusted_nav
        if prior_flow_adjusted_nav is not None
        else nav_cny - net_external_flow_cny
    )
    if prior_nav <= 0:
        raise AssertionError("test NAV anchor must be positive")
    nav_history: list[NetAssetValueObservation] = []
    for days_ago in range(nav_history_days, 0, -1):
        session_date = as_of_date - timedelta(days=days_ago)
        nav_history.append(
            NetAssetValueObservation(
                session_date=session_date,
                nav_cny=prior_nav,
                net_external_flow_cny=Decimal(0),
                flow_adjusted_nav=prior_nav,
                available_at=datetime.combine(
                    session_date,
                    time(15, 5),
                    tzinfo=SHANGHAI,
                ),
            )
        )
    expected_current_adjusted = prior_nav * (
        nav_cny - net_external_flow_cny
    ) / prior_nav
    current_adjusted = (
        current_flow_adjusted_nav
        if current_flow_adjusted_nav is not None
        else expected_current_adjusted
    )
    nav_history.append(
        NetAssetValueObservation(
            session_date=as_of_date,
            nav_cny=nav_cny,
            net_external_flow_cny=net_external_flow_cny,
            flow_adjusted_nav=current_adjusted,
            available_at=mark_time,
        )
    )
    return build_portfolio_ledger_snapshot(
        portfolio_id="portfolio-test.v1",
        source_kind=PortfolioSourceKind.MANUAL_ATTESTED,
        decision_time=case.baseline.decision_time,
        imported_at=imported_at or case.baseline.decision_time - timedelta(minutes=10),
        state=state,
        cash_ledger=cash_ledger,
        nav_history=tuple(nav_history),
        nav_history_complete=nav_history_complete,
        realized_pnl_cny=Decimal("123.45"),
        recent_gross_turnover=recent_gross_turnover,
        quality_status=QualityStatus.GREEN,
        source_reference=source_reference,
        source_content_sha256=_sha(source_reference),
        warnings=("MANUAL_PORTFOLIO_STATE_ATTESTED",),
    )


def _decision(
    case: _RealPortfolioCase,
    *,
    policy: PortfolioPolicy | None = None,
    ledger: PortfolioLedgerSnapshot | None = None,
    classifications: tuple[SecurityRiskClassification, ...] | None = None,
    overlays: tuple[SecurityPolicyOverlay, ...] | None = None,
    prior_actions: tuple[PriorActionState, ...] = (),
    reverse_focus: bool = False,
) -> PortfolioDecisionResult:
    selected_policy = policy or case.policy
    return calculate_portfolio_decision(
        stock_discovery_baseline=case.baseline,
        portfolio=ledger or _ledger(case),
        risk=_risk(case, selected_policy),
        classifications=classifications or _classifications(case),
        policy_overlays=overlays or _overlays(case),
        prior_actions=prior_actions,
        focus_symbols=tuple(reversed(SYMBOLS)) if reverse_focus else SYMBOLS,
        policy=selected_policy,
    )


def _by_symbol(values: tuple[Any, ...]) -> dict[str, Any]:
    return {item.symbol: item for item in values}


def test_default_config_maps_exactly_to_runtime_and_risk_policy(
    real_case: _RealPortfolioCase,
) -> None:
    config = real_case.settings.portfolio_policy
    policy = portfolio_policy_from_config(config)
    risk_policy = portfolio_risk_policy_from_config(config)

    direct_fields = (
        "version",
        "action_policy_version",
        "formula_version",
        "risk_lookback_sessions",
        "minimum_risk_observations",
        "annualization_sessions",
        "minimum_correlation_overlap",
        "maximum_exit_days",
        "maximum_prior_action_age_days",
        "maximum_portfolio_age_days",
        "maximum_risk_evidence_age_days",
        "minimum_nav_history_observations",
        "minimum_nav_history_span_days",
        "maximum_nav_history_gap_days",
    )
    decimal_fields = (
        "max_single_stock_weight",
        "max_issuer_weight",
        "max_sector_weight",
        "max_correlated_cluster_weight",
        "max_daily_turnover",
        "minimum_cash_buffer",
        "target_annualized_volatility",
        "volatility_floor",
        "correlation_threshold",
        "maximum_adv_participation_rate",
        "minimum_position_weight",
        "new_position_multiplier",
        "minimum_candidate_score",
        "minimum_candidate_confidence",
        "quality_amber_multiplier",
        "conviction_multiplier_floor",
        "conviction_multiplier_ceiling",
        "sector_score_floor_multiplier",
        "target_envelope_half_width",
        "entry_trade_threshold",
        "exit_trade_threshold",
        "action_retention_band",
        "incomplete_nav_history_exposure_multiplier",
        "risk_metric_quantum",
        "weight_quantum",
    )
    assert all(getattr(policy, name) == getattr(config, name) for name in direct_fields)
    assert all(
        getattr(policy, name) == Decimal(str(getattr(config, name)))
        for name in decimal_fields
    )
    assert tuple(
        (level.threshold, level.exposure_multiplier)
        for level in policy.drawdown_de_risk_levels
    ) == tuple(
        (Decimal(str(level.threshold)), Decimal(str(level.exposure_multiplier)))
        for level in config.drawdown_de_risk_levels
    )
    assert risk_policy.policy_version == f"{policy.version}.risk"
    assert risk_policy.lookback_sessions == policy.risk_lookback_sessions
    assert risk_policy.minimum_symbol_observations == policy.minimum_risk_observations
    assert risk_policy.minimum_pair_overlap == policy.minimum_correlation_overlap
    assert risk_policy.positive_correlation_threshold == policy.correlation_threshold
    assert risk_policy.metric_quantum == policy.risk_metric_quantum


@pytest.mark.parametrize(
    ("updates", "match"),
    (
        ({"risk_metric_quantum": 0.00003}, "power of ten"),
        ({"weight_quantum": 0.00003}, "power of ten"),
        (
            {
                "risk_lookback_sessions": 1,
                "minimum_risk_observations": 1,
                "minimum_correlation_overlap": 1,
            },
            "greater than or equal to 2",
        ),
        ({"risk_lookback_sessions": 10001}, "less than or equal to 10000"),
        ({"annualization_sessions": 10001}, "less than or equal to 10000"),
        ({"correlation_threshold": 0.0}, "greater than 0"),
    ),
)
def test_config_rejects_values_outside_required_risk_policy_domain(
    updates: dict[str, object],
    match: str,
) -> None:
    values = PortfolioPolicyConfig().model_dump(mode="python")
    values.update(updates)
    with pytest.raises(ValidationError, match=match):
        PortfolioPolicyConfig.model_validate(values, strict=True)


@pytest.mark.parametrize(
    "updates",
    (
        {"risk_metric_quantum": Decimal("0.00003")},
        {"weight_quantum": Decimal("0.00003")},
        {
            "risk_lookback_sessions": 1,
            "minimum_risk_observations": 1,
            "minimum_correlation_overlap": 1,
        },
        {"correlation_threshold": Decimal(0)},
        {
            "max_single_stock_weight": Decimal(0),
            "minimum_position_weight": Decimal(0),
        },
        {
            "weight_quantum": Decimal("0.001"),
            "minimum_position_weight": Decimal("0.0005"),
        },
    ),
)
def test_runtime_policy_rejects_values_that_cannot_reach_the_risk_engine(
    real_case: _RealPortfolioCase,
    updates: dict[str, object],
) -> None:
    values = real_case.policy.model_dump(mode="python")
    values.update(updates)
    with pytest.raises(ValidationError):
        PortfolioPolicy.model_validate(values, strict=True)


def test_ledger_is_strict_content_addressed_and_point_in_time(
    real_case: _RealPortfolioCase,
) -> None:
    first = _ledger(real_case)
    retry = _ledger(real_case)
    changed = _ledger(
        real_case,
        source_reference="fixture://portfolio/changed-source",
    )

    assert first == retry
    assert first.snapshot_id == retry.snapshot_id
    assert changed.snapshot_id != first.snapshot_id
    assert first.current_nav_cny == Decimal("100000")
    with pytest.raises(ValidationError, match="snapshot_id"):
        PortfolioLedgerSnapshot.model_validate(
            {**first.model_dump(mode="python"), "snapshot_id": "0" * 64},
            strict=True,
        )
    with pytest.raises((TypeError, ValidationError)):
        build_portfolio_ledger_snapshot(
            portfolio_id=first.portfolio_id,
            source_kind=first.source_kind,
            decision_time=first.decision_time,
            imported_at=first.imported_at,
            state=first.state,
            cash_ledger=first.cash_ledger,
            nav_history=first.nav_history,
            nav_history_complete=first.nav_history_complete,
            realized_pnl_cny=0.0,
            recent_gross_turnover=Decimal(0),
            quality_status=QualityStatus.GREEN,
            source_reference="fixture://strictness",
            source_content_sha256=_sha("strictness"),
        )
    with pytest.raises(ValidationError, match="point-in-time"):
        _ledger(
            real_case,
            imported_at=real_case.baseline.decision_time + timedelta(microseconds=1),
        )


def test_ledger_rejects_future_lots_non_close_state_and_false_nav_recurrence(
    real_case: _RealPortfolioCase,
) -> None:
    source = _ledger(
        real_case,
        holding_weights={"600000.SH": Decimal("0.01")},
    )
    lot = source.state.inventory_lots[0]
    future_date = source.nav_history[-1].session_date + timedelta(days=1)
    future_lot = lot.model_copy(
        update={
            "acquired_session_date": future_date,
            "sellable_from_session_date": future_date + timedelta(days=1),
        }
    )
    future_state = source.state.model_copy(update={"inventory_lots": (future_lot,)})
    with pytest.raises(ValidationError, match="acquired after"):
        build_portfolio_ledger_snapshot(
            portfolio_id=source.portfolio_id,
            source_kind=source.source_kind,
            decision_time=source.decision_time,
            imported_at=source.imported_at,
            state=future_state,
            cash_ledger=source.cash_ledger,
            nav_history=source.nav_history,
            nav_history_complete=True,
            realized_pnl_cny=source.realized_pnl_cny,
            recent_gross_turnover=source.recent_gross_turnover,
            quality_status=source.quality_status,
            source_reference=source.source_reference,
            source_content_sha256=source.source_content_sha256,
            warnings=source.warnings,
        )

    state_date = source.nav_history[-1].session_date
    non_close_state = source.state.model_copy(
        update={
            "state_as_of": datetime.combine(
                state_date,
                time(0, 1),
                tzinfo=SHANGHAI,
            )
        }
    )
    with pytest.raises(ValidationError, match="15:00 Shanghai close"):
        build_portfolio_ledger_snapshot(
            portfolio_id=source.portfolio_id,
            source_kind=source.source_kind,
            decision_time=source.decision_time,
            imported_at=source.imported_at,
            state=non_close_state,
            cash_ledger=source.cash_ledger,
            nav_history=source.nav_history,
            nav_history_complete=True,
            realized_pnl_cny=source.realized_pnl_cny,
            recent_gross_turnover=source.recent_gross_turnover,
            quality_status=source.quality_status,
            source_reference=source.source_reference,
            source_content_sha256=source.source_content_sha256,
            warnings=source.warnings,
        )

    with pytest.raises(ValidationError, match="flow-adjusted NAV"):
        _ledger(
            real_case,
            nav_cny=Decimal("80000"),
            prior_flow_adjusted_nav=Decimal("100000"),
            current_flow_adjusted_nav=Decimal("100000"),
        )


def test_decision_rejects_future_classification_and_wrong_risk_policy_version(
    real_case: _RealPortfolioCase,
) -> None:
    future = list(_classifications(real_case))
    future[0] = future[0].model_copy(
        update={"available_at": real_case.baseline.decision_time + timedelta(seconds=1)}
    )
    with pytest.raises(PortfolioPolicyIntegrityError, match="future evidence"):
        _decision(real_case, classifications=tuple(future))

    wrong_name = list(_classifications(real_case))
    wrong_name[0] = wrong_name[0].model_copy(update={"industry_name": "WRONG-NAME"})
    with pytest.raises(PortfolioPolicyIntegrityError, match="industry"):
        _decision(real_case, classifications=tuple(wrong_name))

    wrong_policy_risk = calculate_portfolio_risk(
        real_case.adjusted_returns,
        policy=portfolio_risk_policy_from_config(
            real_case.settings.portfolio_policy.model_copy(
                update={"version": "portfolio-policy-wrong.v1"}
            )
        ),
    )
    with pytest.raises(PortfolioPolicyIntegrityError, match="policy version"):
        calculate_portfolio_decision(
            stock_discovery_baseline=real_case.baseline,
            portfolio=_ledger(real_case),
            risk=wrong_policy_risk,
            classifications=_classifications(real_case),
            policy_overlays=_overlays(real_case),
            focus_symbols=SYMBOLS,
            policy=real_case.policy,
        )


def test_decision_accepts_only_intact_factory_produced_risk(
    real_case: _RealPortfolioCase,
) -> None:
    risk = _risk(real_case, real_case.policy)
    reconstructed = PortfolioRiskResult.model_validate(
        risk.model_dump(mode="python"),
        strict=True,
    )

    with pytest.raises(PortfolioRiskIntegrityError, match="factory-produced"):
        calculate_portfolio_decision(
            stock_discovery_baseline=real_case.baseline,
            portfolio=_ledger(real_case),
            risk=reconstructed,
            classifications=_classifications(real_case),
            policy_overlays=_overlays(real_case),
            focus_symbols=SYMBOLS,
            policy=real_case.policy,
        )


def test_decision_is_deterministic_under_input_order_and_decimal_context(
    real_case: _RealPortfolioCase,
) -> None:
    forward = _decision(real_case)
    with localcontext() as context:
        context.prec = 4
        context.rounding = ROUND_CEILING
        reversed_inputs = _decision(
            real_case,
            classifications=_classifications(real_case, reverse=True),
            overlays=_overlays(real_case, reverse=True),
            reverse_focus=True,
        )

    assert forward == reversed_inputs
    assert forward.decision_id == reversed_inputs.decision_id
    forward.require_integrity()
    reconstructed = PortfolioDecisionResult.model_validate(
        forward.model_dump(mode="python"),
        strict=True,
    )
    with pytest.raises(PortfolioPolicyIntegrityError, match="factory-produced"):
        reconstructed.require_integrity()
    copied = forward.model_copy(update={"_factory_seal": "forged"})
    with pytest.raises(PortfolioPolicyIntegrityError, match="factory-produced"):
        copied.require_integrity()
    assert tuple(item.symbol for item in forward.targets) == SYMBOLS
    assert "P7_OUTPUT_EXCLUDED_FROM_POLICY" in forward.warnings

    precision_result = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            nav_cny=Decimal("200000"),
            holding_weights={"000001.SZ": Decimal("0.12345")},
        ),
    )
    precision_payload = precision_result.model_dump(mode="python")
    with localcontext() as context:
        context.prec = 4
        context.rounding = ROUND_CEILING
        revalidated = PortfolioDecisionResult.model_validate(
            precision_payload,
            strict=True,
        )
    precision_action = _by_symbol(revalidated.actions)["000001.SZ"]
    assert precision_action.desired_trade_weight == Decimal("-0.12345")


def test_effective_exposure_limit_is_not_quantized_away_from_action_planner(
    real_case: _RealPortfolioCase,
) -> None:
    policy = _policy(
        real_case,
        weight_quantum=Decimal("0.001"),
        incomplete_nav_history_exposure_multiplier=Decimal("0.341234567"),
    )
    result = _decision(
        real_case,
        policy=policy,
        ledger=_ledger(real_case, nav_history_complete=False),
    )
    expected_upper = min(
        result.diagnostics.regime_exposure_upper
        * result.diagnostics.drawdown_exposure_multiplier
        * result.diagnostics.data_quality_multiplier,
        Decimal(1) - policy.minimum_cash_buffer,
    )

    assert expected_upper % policy.weight_quantum != 0
    assert result.diagnostics.effective_exposure_upper == expected_upper
    result.require_integrity()


def test_inverse_risk_allocation_identity_uses_exact_p5_adjusted_returns(
    real_case: _RealPortfolioCase,
) -> None:
    result = _decision(real_case)
    targets = _by_symbol(result.targets)
    normalized_scores: dict[str, Decimal] = {}
    for symbol in GOOD_SYMBOLS:
        target = targets[symbol]
        assert target.stock_score is not None
        assert target.raw_allocation_score > 0
        normalized_scores[symbol] = (
            target.raw_allocation_score
            * target.effective_annualized_risk
            / (
                target.stock_score
                * target.confidence_multiplier
                * target.portfolio_fit.composite
            )
        )

    assert (
        abs(normalized_scores[GOOD_SYMBOLS[0]] - normalized_scores[GOOD_SYMBOLS[1]])
        <= real_case.policy.risk_metric_quantum
    )
    assert result.lineage.portfolio_risk_id == _risk(real_case, real_case.policy).risk_id


@pytest.mark.parametrize(
    ("name", "updates", "expected_constraint"),
    (
        (
            "single",
            {
                "max_single_stock_weight": Decimal("0.05"),
            },
            BindingConstraint.SINGLE_STOCK_CAP,
        ),
        (
            "sector",
            {
                "max_single_stock_weight": Decimal("0.10"),
                "max_issuer_weight": Decimal("0.10"),
                "max_sector_weight": Decimal("0.10"),
            },
            BindingConstraint.SECTOR_CAP,
        ),
        (
            "cash",
            {"minimum_cash_buffer": Decimal("0.90")},
            BindingConstraint.CASH_BUFFER,
        ),
        (
            "volatility",
            {"target_annualized_volatility": Decimal("0.01")},
            BindingConstraint.TARGET_VOLATILITY,
        ),
        (
            "liquidity",
            {
                "maximum_adv_participation_rate": Decimal("0.0005"),
                "maximum_exit_days": 1,
            },
            BindingConstraint.LIQUIDITY_EXIT_CAP,
        ),
    ),
)
def test_hard_caps_bind_and_every_target_vector_remains_feasible(
    real_case: _RealPortfolioCase,
    name: str,
    updates: dict[str, object],
    expected_constraint: BindingConstraint,
) -> None:
    del name
    policy = _policy(real_case, **updates)
    result = _decision(real_case, policy=policy)
    targets = result.targets

    assert any(
        expected_constraint in item.binding_constraints for item in targets
    )
    for field_name in (
        "target_lower_weight",
        "target_base_weight",
        "target_upper_weight",
    ):
        total = sum((getattr(item, field_name) for item in targets), Decimal(0))
        assert total <= Decimal(1) - policy.minimum_cash_buffer
        risk_proxy = sum(
            (
                getattr(item, field_name) * item.effective_annualized_risk
                for item in targets
            ),
            Decimal(0),
        )
        assert risk_proxy <= policy.target_annualized_volatility
        assert all(
            getattr(item, field_name)
            <= min(policy.max_single_stock_weight, item.liquidity_weight_cap)
            for item in targets
        )
        for group_field, cap in (
            ("issuer_id", policy.max_issuer_weight),
            ("industry_code", policy.max_sector_weight),
            ("correlation_cluster_id", policy.max_correlated_cluster_weight),
        ):
            keys = {getattr(item, group_field) for item in targets}
            assert all(
                sum(
                    (
                        getattr(item, field_name)
                        for item in targets
                        if getattr(item, group_field) == key
                    ),
                    Decimal(0),
                )
                <= cap
                for key in keys
            )


def test_issuer_cap_binds_across_distinct_symbols_of_one_issuer(
    real_case: _RealPortfolioCase,
) -> None:
    policy = _policy(
        real_case,
        max_single_stock_weight=Decimal("0.10"),
        max_issuer_weight=Decimal("0.10"),
    )
    result = _decision(
        real_case,
        policy=policy,
        classifications=_classifications(real_case, common_issuer=True),
    )
    common = tuple(item for item in result.targets if item.issuer_id == "COMMON-ISSUER")

    assert sum((item.target_upper_weight for item in common), Decimal(0)) <= Decimal(
        "0.10"
    )
    assert any(BindingConstraint.ISSUER_CAP in item.binding_constraints for item in common)


def test_exact_risk_cluster_ids_are_carried_into_and_capped_in_targets(
    real_case: _RealPortfolioCase,
) -> None:
    policy = _policy(
        real_case,
        max_single_stock_weight=Decimal("0.10"),
        max_correlated_cluster_weight=Decimal("0.10"),
    )
    result = _decision(real_case, policy=policy)
    target_clusters = {
        item.symbol: item.correlation_cluster_id for item in result.targets
    }
    exact_risk_clusters = {
        item.symbol: item.cluster_id for item in _risk(real_case, policy).symbol_metrics
    }

    assert target_clusters == exact_risk_clusters
    for cluster_id in set(target_clusters.values()):
        assert sum(
            (
                item.target_upper_weight
                for item in result.targets
                if item.correlation_cluster_id == cluster_id
            ),
            Decimal(0),
        ) <= policy.max_correlated_cluster_weight


def test_flow_adjusted_drawdown_de_risks_but_external_cash_flow_does_not(
    real_case: _RealPortfolioCase,
) -> None:
    drawdown = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            nav_cny=Decimal("88000"),
            prior_flow_adjusted_nav=Decimal("100000"),
            current_flow_adjusted_nav=Decimal("88000"),
        ),
    )
    external_deposit = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            nav_cny=Decimal("150000"),
            prior_flow_adjusted_nav=Decimal("100000"),
            current_flow_adjusted_nav=Decimal("100000"),
            net_external_flow_cny=Decimal("50000"),
        ),
    )

    assert drawdown.diagnostics.peak_flow_adjusted_nav == Decimal("100000")
    assert drawdown.diagnostics.portfolio_drawdown == Decimal("-0.12")
    assert drawdown.diagnostics.drawdown_exposure_multiplier == Decimal("0.60")
    assert drawdown.diagnostics.effective_exposure_upper == (
        drawdown.diagnostics.regime_exposure_upper * Decimal("0.60")
    )
    assert all(
        BindingConstraint.DRAWDOWN_DE_RISK in item.binding_constraints
        for item in drawdown.targets
        if item.raw_allocation_score > 0
    )
    assert external_deposit.diagnostics.portfolio_drawdown == Decimal(0)
    assert external_deposit.diagnostics.drawdown_exposure_multiplier == Decimal(1)


def test_incomplete_nav_history_uses_the_conservative_exposure_multiplier(
    real_case: _RealPortfolioCase,
) -> None:
    result = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            nav_history_complete=False,
            nav_history_days=1,
        ),
    )

    assert result.diagnostics.portfolio_drawdown == 0
    assert result.diagnostics.drawdown_exposure_multiplier == (
        real_case.policy.incomplete_nav_history_exposure_multiplier
    )
    assert "NAV_HISTORY_COVERAGE_INSUFFICIENT" in result.warnings
    assert all(
        BindingConstraint.NAV_HISTORY_COVERAGE in item.binding_constraints
        for item in result.targets
        if item.raw_allocation_score > 0
    )


def test_six_action_state_machine_existing_entry_gate_t1_and_turnover(
    real_case: _RealPortfolioCase,
) -> None:
    fresh = _by_symbol(_decision(real_case).actions)
    assert fresh["000001.SZ"].desired_action is DesiredAction.AVOID
    assert fresh["000002.SZ"].desired_action is DesiredAction.WATCH
    assert fresh["600000.SH"].desired_action is DesiredAction.ADD

    unconfirmed_new = _decision(
        real_case,
        overlays=_overlays(
            real_case,
            entry_confirmation=EntryConfirmation.NOT_CONFIRMED,
        ),
    )
    unconfirmed_targets = _by_symbol(unconfirmed_new.targets)
    unconfirmed_actions = _by_symbol(unconfirmed_new.actions)
    assert unconfirmed_actions["600000.SH"].desired_action is DesiredAction.WATCH
    assert BindingConstraint.NO_ENTRY_CONFIRMATION in (
        unconfirmed_targets["600000.SH"].binding_constraints
    )
    stale_add = PriorActionState(
        portfolio_id="portfolio-test.v1",
        prior_decision_id="2" * 64,
        policy_version=real_case.policy.version,
        decision_time=real_case.baseline.decision_time - timedelta(days=1),
        symbol="600000.SH",
        action=DesiredAction.ADD,
    )
    unconfirmed_with_prior = _decision(
        real_case,
        overlays=_overlays(
            real_case,
            entry_confirmation=EntryConfirmation.NOT_CONFIRMED,
        ),
        prior_actions=(stale_add,),
    )
    assert (
        _by_symbol(unconfirmed_with_prior.actions)["600000.SH"].desired_action
        is DesiredAction.WATCH
    )

    held_small = _by_symbol(
        _decision(
            real_case,
            ledger=_ledger(
                real_case,
                holding_weights={"600000.SH": Decimal("0.01")},
            ),
            overlays=_overlays(
                real_case,
                entry_confirmation=EntryConfirmation.NOT_CONFIRMED,
            ),
        ).actions
    )["600000.SH"]
    assert held_small.desired_action is DesiredAction.ADD

    held_inside = _by_symbol(
        _decision(
            real_case,
            ledger=_ledger(
                real_case,
                holding_weights={"600000.SH": Decimal("0.15")},
            ),
        ).actions
    )["600000.SH"]
    assert held_inside.desired_action is DesiredAction.HOLD

    overweight = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            holding_weights={"600000.SH": Decimal("0.25")},
        ),
    )
    reduce = _by_symbol(overweight.actions)["600000.SH"]
    assert reduce.desired_action is DesiredAction.REDUCE
    assert reduce.today_planned_trade_weight < 0

    blocked_exit = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            holding_weights={"000001.SZ": Decimal("0.10")},
            unsellable_symbols=frozenset({"000001.SZ"}),
        ),
    )
    exit_action = _by_symbol(blocked_exit.actions)["000001.SZ"]
    assert exit_action.desired_action is DesiredAction.EXIT
    assert exit_action.desired_trade_weight == Decimal("-0.10")
    assert exit_action.today_planned_trade_weight == 0
    assert exit_action.plan_status is ActionPlanStatus.BLOCKED
    assert exit_action.feasibility is ExecutionFeasibility.BLOCKED
    assert BindingConstraint.T_PLUS_ONE in exit_action.blockers

    turnover_policy = _policy(real_case, max_daily_turnover=Decimal("0.02"))
    turnover_limited = _decision(real_case, policy=turnover_policy)
    assert sum(
        (abs(item.today_planned_trade_weight) for item in turnover_limited.actions),
        Decimal(0),
    ) <= Decimal("0.02")
    assert any(
        BindingConstraint.DAILY_TURNOVER in item.blockers
        for item in turnover_limited.actions
    )


def test_sub_quantum_real_holding_remains_owned_and_sellable(
    real_case: _RealPortfolioCase,
) -> None:
    policy = _policy(real_case, weight_quantum=Decimal("0.001"))
    result = _decision(
        real_case,
        policy=policy,
        ledger=_ledger(
            real_case,
            holding_weights={"000001.SZ": Decimal("0.0005")},
        ),
    )
    target = _by_symbol(result.targets)["000001.SZ"]
    action = _by_symbol(result.actions)["000001.SZ"]

    assert target.current_weight == Decimal("0.0005")
    assert target.sellable_weight == Decimal("0.0005")
    assert action.desired_action is DesiredAction.EXIT
    assert action.desired_trade_weight == Decimal("-0.0005")
    assert action.today_planned_trade_weight == Decimal("-0.0005")


def test_blocked_risk_reduction_cannot_create_a_post_plan_issuer_breach(
    real_case: _RealPortfolioCase,
) -> None:
    result = _decision(
        real_case,
        policy=_policy(real_case, max_issuer_weight=Decimal("0.15")),
        ledger=_ledger(
            real_case,
            holding_weights={"600000.SH": Decimal("0.15")},
            unsellable_symbols=frozenset({"600000.SH"}),
        ),
        classifications=_classifications(real_case, common_issuer=True),
        overlays=_overlays(
            real_case,
            invalidated_symbols=frozenset({"600000.SH"}),
        ),
    )
    actions = _by_symbol(result.actions)

    assert actions["600000.SH"].desired_action is DesiredAction.EXIT
    assert BindingConstraint.T_PLUS_ONE in actions["600000.SH"].blockers
    assert actions["600001.SH"].desired_action is DesiredAction.ADD
    assert actions["600001.SH"].today_planned_trade_weight == 0
    assert BindingConstraint.ISSUER_CAP in actions["600001.SH"].blockers
    post_issuer_weight = sum(
        (
            item.current_weight
            + actions[item.symbol].today_planned_trade_weight
            for item in result.targets
            if item.issuer_id == "COMMON-ISSUER"
        ),
        Decimal(0),
    )
    assert post_issuer_weight <= Decimal("0.15")


def test_missing_critical_evidence_freezes_an_existing_position(
    real_case: _RealPortfolioCase,
) -> None:
    classifications = tuple(
        item
        for item in _classifications(real_case)
        if item.symbol != "600000.SH"
    )
    result = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            holding_weights={"600000.SH": Decimal("0.05")},
        ),
        classifications=classifications,
    )
    action = _by_symbol(result.actions)["600000.SH"]
    target = _by_symbol(result.targets)["600000.SH"]

    assert action.desired_action is DesiredAction.HOLD
    assert "CRITICAL_EVIDENCE_UNUSABLE_FREEZE" in action.reasons
    assert BindingConstraint.POOR_DATA in target.binding_constraints
    assert BindingConstraint.MISSING_CLASSIFICATION in target.binding_constraints

    incomplete_overlays = tuple(
        item for item in _overlays(real_case) if item.symbol != "600000.SH"
    )
    missing_thesis = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            holding_weights={"600000.SH": Decimal("0.05")},
        ),
        overlays=incomplete_overlays,
    )
    missing_action = _by_symbol(missing_thesis.actions)["600000.SH"]
    assert missing_action.desired_action is DesiredAction.HOLD
    assert "CRITICAL_EVIDENCE_UNUSABLE_FREEZE" in missing_action.reasons

    prior_reduce = PriorActionState(
        portfolio_id="portfolio-test.v1",
        prior_decision_id="3" * 64,
        policy_version=real_case.policy.version,
        decision_time=real_case.baseline.decision_time - timedelta(days=1),
        symbol="600000.SH",
        action=DesiredAction.REDUCE,
    )
    frozen_with_prior = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            holding_weights={"600000.SH": Decimal("0.15")},
        ),
        classifications=classifications,
        prior_actions=(prior_reduce,),
    )
    frozen_action = _by_symbol(frozen_with_prior.actions)["600000.SH"]
    assert frozen_action.desired_action is DesiredAction.HOLD
    assert frozen_action.hysteresis_retained is False


def test_usable_evidence_with_target_collapsed_to_zero_exits(
    real_case: _RealPortfolioCase,
) -> None:
    policy = _policy(
        real_case,
        maximum_adv_participation_rate=Decimal("0.0001"),
        maximum_exit_days=1,
    )
    result = _decision(
        real_case,
        policy=policy,
        ledger=_ledger(
            real_case,
            holding_weights={"600000.SH": Decimal("0.01")},
        ),
    )
    action = _by_symbol(result.actions)["600000.SH"]
    target = _by_symbol(result.targets)["600000.SH"]

    assert target.target_upper_weight == 0
    assert action.desired_action is DesiredAction.EXIT
    assert "TARGET_COLLAPSED_TO_ZERO" in action.reasons


def test_red_overlay_cannot_turn_unusable_invalidation_into_an_exit(
    real_case: _RealPortfolioCase,
) -> None:
    overlays = list(
        _overlays(
            real_case,
            invalidated_symbols=frozenset({"600000.SH"}),
        )
    )
    index = next(index for index, item in enumerate(overlays) if item.symbol == "600000.SH")
    overlays[index] = overlays[index].model_copy(
        update={"quality_status": QualityStatus.RED}
    )
    result = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            holding_weights={"600000.SH": Decimal("0.05")},
        ),
        overlays=tuple(overlays),
    )
    action = _by_symbol(result.actions)["600000.SH"]
    target = _by_symbol(result.targets)["600000.SH"]

    assert action.desired_action is DesiredAction.HOLD
    assert BindingConstraint.POOR_DATA in target.binding_constraints
    assert BindingConstraint.HARD_VETO not in target.binding_constraints


def test_group_hard_cap_breach_bypasses_exit_hysteresis(
    real_case: _RealPortfolioCase,
) -> None:
    policy = _policy(real_case, max_sector_weight=Decimal("0.15"))
    result = _decision(
        real_case,
        policy=policy,
        ledger=_ledger(
            real_case,
            holding_weights={
                "600000.SH": Decimal("0.076"),
                "600001.SH": Decimal("0.076"),
            },
        ),
    )
    actions = _by_symbol(result.actions)
    targets = _by_symbol(result.targets)
    above_envelope = tuple(
        symbol
        for symbol in GOOD_SYMBOLS
        if targets[symbol].current_weight > targets[symbol].target_upper_weight
    )

    assert BindingConstraint.SECTOR_CAP in result.diagnostics.current_constraint_breaches
    assert above_envelope
    assert all(
        actions[symbol].desired_action is DesiredAction.REDUCE
        for symbol in above_envelope
    )


def test_zero_retention_band_does_not_turn_zero_delta_watch_into_add(
    real_case: _RealPortfolioCase,
) -> None:
    zero_band = _policy(real_case, action_retention_band=Decimal(0))
    prior = PriorActionState(
        portfolio_id="portfolio-test.v1",
        prior_decision_id="1" * 64,
        policy_version=zero_band.version,
        decision_time=real_case.baseline.decision_time - timedelta(days=1),
        symbol="000002.SZ",
        action=DesiredAction.ADD,
    )
    result = _decision(
        real_case,
        policy=zero_band,
        prior_actions=(prior,),
    )
    action = _by_symbol(result.actions)["000002.SZ"]

    assert action.target_base_weight == action.current_weight == 0
    assert action.desired_action is DesiredAction.WATCH
    assert action.hysteresis_retained is False
    assert action.today_planned_trade_weight == 0
    assert action.plan_status is ActionPlanStatus.NO_TRADE


def test_result_contract_rejects_rehashed_wrong_direction_planned_trade(
    real_case: _RealPortfolioCase,
) -> None:
    result = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            holding_weights={"600000.SH": Decimal("0.25")},
        ),
    )
    actions = list(result.actions)
    index = next(
        index for index, item in enumerate(actions) if item.symbol == "600000.SH"
    )
    assert actions[index].desired_action is DesiredAction.REDUCE
    actions[index] = actions[index].model_copy(
        update={"today_planned_trade_weight": Decimal("0.001")}
    )
    payload = result.model_dump(mode="python", exclude={"decision_id"})
    payload["actions"] = tuple(actions)
    payload["decision_id"] = canonical_sha256("portfolio-decision-result.v1", payload)
    with pytest.raises(ValidationError, match="planned trade"):
        PortfolioDecisionResult.model_validate(payload, strict=True)


def test_result_contract_rejects_rehashed_t_plus_one_bypass(
    real_case: _RealPortfolioCase,
) -> None:
    result = _decision(
        real_case,
        ledger=_ledger(
            real_case,
            holding_weights={"000001.SZ": Decimal("0.10")},
            unsellable_symbols=frozenset({"000001.SZ"}),
        ),
    )
    actions = list(result.actions)
    index = next(
        index for index, item in enumerate(actions) if item.symbol == "000001.SZ"
    )
    blocked = actions[index]
    assert blocked.sellable_weight == 0
    actions[index] = blocked.model_copy(
        update={
            "today_planned_trade_weight": blocked.desired_trade_weight,
            "plan_status": ActionPlanStatus.PROPOSED_RESEARCH_ONLY,
            "feasibility": ExecutionFeasibility.UNKNOWN_NEXT_OPEN,
            "blockers": (),
        }
    )
    payload = result.model_dump(mode="python", exclude={"decision_id"})
    payload["actions"] = tuple(actions)
    payload["decision_id"] = canonical_sha256("portfolio-decision-result.v1", payload)

    with pytest.raises(ValidationError, match=r"T\+1 blocker|sellable capacity"):
        PortfolioDecisionResult.model_validate(payload, strict=True)


def test_p7_is_not_imported_or_accepted_by_the_p8_policy_boundary() -> None:
    paths = (
        ROOT / "src/ashare_decision_engine/decision/portfolio.py",
        ROOT / "src/ashare_decision_engine/decision/_portfolio_contracts.py",
        ROOT / "src/ashare_decision_engine/decision/_portfolio_calculation.py",
        ROOT / "src/ashare_decision_engine/features/portfolio_risk.py",
    )
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imports = (
            node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        )
        names = (
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        )
        assert not any("forecast" in value for value in (*imports, *names))

    parameters = set(
        __import__("inspect").signature(calculate_portfolio_decision).parameters
    )
    assert not parameters & {
        "forecast",
        "model",
        "model_id",
        "probability",
        "prediction",
    }


def test_strict_contracts_reject_extra_fields() -> None:
    config_payload = PortfolioPolicyConfig().model_dump(mode="python")
    config_payload["forecast_probability"] = 0.99
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PortfolioPolicyConfig.model_validate(config_payload, strict=True)

    policy_payload = portfolio_policy_from_config(
        PortfolioPolicyConfig()
    ).model_dump(mode="python")
    policy_payload["forecast_probability"] = Decimal("0.99")
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PortfolioPolicy.model_validate(policy_payload, strict=True)
