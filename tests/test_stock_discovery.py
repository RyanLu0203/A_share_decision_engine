from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

import ashare_decision_engine.decision.stock_discovery as discovery_module
from ashare_decision_engine.config import StockDiscoveryConfig, load_settings
from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.industry_membership import IndustryMembershipRecord
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    RiskWarningStatus,
)
from ashare_decision_engine.decision._stock_discovery_calculation import (
    _build_core_maps,
    _hard_filter_reasons,
    _score_symbol,
)
from ashare_decision_engine.decision._stock_discovery_contracts import _content_hash
from ashare_decision_engine.decision.sector_rotation import SectorRotationLeaderboard
from ashare_decision_engine.decision.stock_discovery import (
    STOCK_DISCOVERY_USAGE_SEMANTICS,
    ClearanceState,
    EvidenceAvailability,
    FallingKnifeTrigger,
    OptionalStockEvidence,
    PriceLimitState,
    StockComponentName,
    StockComponentWeights,
    StockDiscoveryIntegrityError,
    StockDiscoveryPolicy,
    StockDiscoveryReadiness,
    StockEligibilityEvidence,
    StockEvidenceValue,
    StockExclusionReason,
    StockHardFilterPolicy,
    calculate_stock_discovery,
    stock_discovery_policy_from_config,
)
from test_market_regime import _security, _universe
from test_sector_rotation import (
    DECISION_TIME,
    END_DATE,
    SYMBOLS,
    _build,
    _build_market_inputs,
    _Inputs,
)
from test_sector_rotation import (
    _policy as sector_policy,
)

ROOT = Path(__file__).resolve().parents[1]
UNIVERSE_TRADE_DATE = date(2026, 1, 8)
OPTIONAL_COMPONENTS = (
    StockComponentName.FUNDAMENTAL_QUALITY,
    StockComponentName.VALUATION,
    StockComponentName.CATALYST_EVIDENCE,
)


@dataclass(frozen=True, slots=True)
class _Fixture:
    inputs: _Inputs
    universe: ExpectedUniverseSnapshot
    sector: SectorRotationLeaderboard
    memberships: tuple[IndustryMembershipRecord, ...]
    eligibility: tuple[StockEligibilityEvidence, ...]
    optional: tuple[OptionalStockEvidence, ...]


@pytest.fixture(scope="module")
def discovery_fixture(tmp_path_factory: pytest.TempPathFactory) -> _Fixture:
    tmp_path = tmp_path_factory.mktemp("stock-discovery")
    inputs = _build_market_inputs(
        tmp_path,
        history_sessions=120,
        shortest_horizon=20,
    )
    universe = _universe(
        decision_time=DECISION_TIME,
        trade_date=UNIVERSE_TRADE_DATE,
        symbols=SYMBOLS,
    )
    lineage = inputs.closure.lineage.model_copy(
        update={"expected_universe_hash": universe.universe_hash}
    )
    closure = replace(
        inputs.closure,
        expected_universe=universe,
        lineage=lineage,
    )
    monkeypatch = pytest.MonkeyPatch()
    sector = _build(
        inputs,
        monkeypatch,
        policy=sector_policy(
            horizons=(20, 60, 120),
            horizon_weights=(
                Decimal("0.20"),
                Decimal("0.30"),
                Decimal("0.50"),
            ),
        ),
        closure=closure,
    )
    eligibility = tuple(_eligibility(symbol) for symbol in SYMBOLS)
    fixture = _Fixture(
        inputs=inputs,
        universe=universe,
        sector=sector,
        memberships=closure.memberships,
        eligibility=eligibility,
        optional=_unavailable_optional(),
    )
    yield fixture
    monkeypatch.undo()


def _policy(
    *,
    hard_filters: StockHardFilterPolicy | None = None,
    weights: StockComponentWeights | None = None,
) -> StockDiscoveryPolicy:
    return StockDiscoveryPolicy(
        hard_filters=hard_filters or StockHardFilterPolicy(minimum_median_amount_cny=Decimal(0)),
        weights=weights or StockComponentWeights(),
        top_k_for_deep_diagnosis=3,
        top_k_for_daily_report=2,
    )


def _eligibility(
    symbol: str,
    *,
    suspension: ClearanceState = ClearanceState.CLEAR,
    corporate_action: ClearanceState = ClearanceState.UNKNOWN,
    price_limit: PriceLimitState = PriceLimitState.UNKNOWN,
    quality: QualityStatus = QualityStatus.GREEN,
) -> StockEligibilityEvidence:
    return StockEligibilityEvidence(
        evidence_version="eligibility-test.v1",
        symbol=symbol,
        as_of_date=END_DATE,
        available_at=DECISION_TIME - timedelta(minutes=1),
        suspension_clearance=suspension,
        corporate_action_clearance=corporate_action,
        price_limit_state=price_limit,
        quality_status=quality,
        source_content_sha256="a" * 64,
    )


def _unavailable_optional() -> tuple[OptionalStockEvidence, ...]:
    return tuple(
        OptionalStockEvidence(
            component=component,
            status=EvidenceAvailability.UNAVAILABLE,
            evidence_version="unavailable.v1",
            provenance_kind=None,
            source_content_sha256=None,
            available_at=None,
            quality_status=None,
            values=(),
            unavailable_reason=f"{component.value.upper()}_UNAVAILABLE",
        )
        for component in OPTIONAL_COMPONENTS
    )


def _available_optional(
    component: StockComponentName,
    values: tuple[tuple[str, str], ...],
    *,
    quality: QualityStatus = QualityStatus.GREEN,
) -> OptionalStockEvidence:
    return OptionalStockEvidence(
        component=component,
        status=EvidenceAvailability.AVAILABLE,
        evidence_version="pit-metric.v1",
        provenance_kind="PIT_CANONICAL_METRIC",
        source_content_sha256="b" * 64,
        available_at=DECISION_TIME - timedelta(minutes=1),
        quality_status=quality,
        values=tuple(
            StockEvidenceValue(symbol=symbol, score=Decimal(score)) for symbol, score in values
        ),
        unavailable_reason=None,
    )


def _calculate(
    fixture: _Fixture,
    *,
    policy: StockDiscoveryPolicy | None = None,
    eligibility: tuple[StockEligibilityEvidence, ...] | None = None,
    optional: tuple[OptionalStockEvidence, ...] | None = None,
    memberships: tuple[IndustryMembershipRecord, ...] | None = None,
    sector: SectorRotationLeaderboard | None = None,
):
    return calculate_stock_discovery(
        expected_universe=fixture.universe,
        adjusted_returns=fixture.inputs.adjusted_returns,
        daily_bars=fixture.inputs.daily_bars,
        daily_indicators=fixture.inputs.daily_indicators,
        sector_rotation=sector or fixture.sector,
        memberships=memberships if memberships is not None else fixture.memberships,
        eligibility_evidence=(eligibility if eligibility is not None else fixture.eligibility),
        optional_evidence=optional if optional is not None else fixture.optional,
        policy=policy or _policy(),
    )


def test_default_config_maps_every_policy_family_and_universe_owner() -> None:
    settings = load_settings(ROOT / "configs/default.yaml")

    policy = stock_discovery_policy_from_config(
        settings.stock_discovery,
        settings.universe,
    )

    assert policy.version == "stock_discovery.v1"
    assert policy.formula_version == "stock-opportunity-score.v1"
    assert policy.horizons == (20, 60, 120)
    assert policy.horizon_weights == (
        Decimal("0.2"),
        Decimal("0.3"),
        Decimal("0.5"),
    )
    assert policy.hard_filters.allowed_exchanges == (
        Exchange.BSE,
        Exchange.SSE,
        Exchange.SZSE,
    )
    assert policy.hard_filters.minimum_listing_age_days == 120
    assert policy.hard_filters.minimum_median_amount_cny == Decimal("30000000")
    assert policy.hard_filters.exclude_latest_observed_suspension is True
    assert settings.stock_discovery.hard_filters.exclude_latest_observed_suspension is True
    assert policy.hard_filters.require_corporate_action_clearance is False
    assert policy.hard_filters.require_price_limit_clearance is False
    assert policy.hard_filters.recent_activity_window_observed_dates == 60
    assert policy.hard_filters.minimum_recent_observations == 45
    assert policy.formula.relative_strength_market_weight == Decimal("0.6")
    assert policy.formula.trend_higher_low_weight == Decimal("0.2")
    assert policy.formula.structural_stabilization_weight == Decimal("0.3")
    assert policy.falling_knife.veto_trigger_count == 2
    assert policy.confidence.quality_amber_multiplier == Decimal("0.8")
    assert policy.numeric_quantum == Decimal("0.000000000001")
    assert len(policy.policy_sha256) == 64

    changed = policy.model_copy(
        update={
            "falling_knife": policy.falling_knife.model_copy(update={"score_cap": Decimal("0.24")})
        }
    )
    assert changed.policy_sha256 != policy.policy_sha256


def test_policy_adapter_rejects_unmapped_universe_and_window_semantics() -> None:
    settings = load_settings(ROOT / "configs/default.yaml")
    unsafe_universe = settings.universe.model_copy(
        update={"exclude_delisted_before_decision_day": False}
    )
    wrong_window = settings.stock_discovery.model_copy(
        update={
            "hard_filters": settings.stock_discovery.hard_filters.model_copy(
                update={"liquidity_window_sessions": 19}
            )
        }
    )

    with pytest.raises(ValueError, match="delisted"):
        stock_discovery_policy_from_config(
            settings.stock_discovery,
            unsafe_universe,
        )
    with pytest.raises(ValueError, match="exactly 20"):
        stock_discovery_policy_from_config(wrong_window, settings.universe)
    with pytest.raises(ValidationError, match="exact 20/60/120"):
        StockDiscoveryPolicy(horizons=(10, 30, 60))
    for invalid_quantum in (Decimal("0.03"), Decimal("2")):
        with pytest.raises(ValidationError, match="power of ten"):
            StockDiscoveryPolicy(numeric_quantum=invalid_quantum)
    for invalid_quantum in (0.03, 2.0):
        with pytest.raises(ValidationError, match="power of ten"):
            StockDiscoveryConfig(numeric_quantum=invalid_quantum)

    decision_day_relaxed = settings.universe.model_copy(
        update={"exclude_suspended_on_decision_day": False}
    )
    assert (
        stock_discovery_policy_from_config(
            settings.stock_discovery,
            decision_day_relaxed,
        ).hard_filters.exclude_latest_observed_suspension
        is True
    )
    latest_observation_relaxed = settings.stock_discovery.model_copy(
        update={
            "hard_filters": settings.stock_discovery.hard_filters.model_copy(
                update={"exclude_latest_observed_suspension": False}
            )
        }
    )
    assert (
        stock_discovery_policy_from_config(
            latest_observation_relaxed,
            settings.universe,
        ).hard_filters.exclude_latest_observed_suspension
        is False
    )


def test_result_is_deterministic_complete_explainable_and_research_only(
    discovery_fixture: _Fixture,
) -> None:
    first = _calculate(discovery_fixture)
    second = _calculate(discovery_fixture)
    permuted = _calculate(
        discovery_fixture,
        memberships=tuple(reversed(discovery_fixture.memberships)),
    )

    assert first == second
    assert first.discovery_id == second.discovery_id
    assert first == permuted
    assert first.discovery_id == permuted.discovery_id
    assert first.readiness is StockDiscoveryReadiness.DEGRADED
    assert first.usage_semantics == STOCK_DISCOVERY_USAGE_SEMANTICS
    assert first.execution_authorized is False
    assert first.historical_universe_coverage_attested is False
    assert first.historical_calendar_coverage_attested is False
    assert first.input_snapshot_id == discovery_fixture.sector.input_snapshot_id
    assert first.lineage.decision_snapshot_reference_path == (
        discovery_fixture.sector.lineage.decision_snapshot_reference_path
    )
    assert first.lineage.decision_snapshot_reference_sha256 == (
        discovery_fixture.sector.lineage.decision_snapshot_reference_sha256
    )
    assert tuple(item.symbol for item in first.candidates) == SYMBOLS
    assert first.lineage.expected_universe_symbols == SYMBOLS
    assert first.full_ranking == ("600001.SH", "600002.SH")
    assert first.deep_diagnosis_pool == first.full_ranking
    assert first.daily_report_pool == first.full_ranking
    assert first.top_k_for_deep_diagnosis == 3
    assert first.top_k_for_daily_report == 2
    assert "CURRENT_UNIVERSE_HISTORICAL_COVERAGE_UNATTESTED" in first.warnings
    assert "HISTORICAL_SESSION_CALENDAR_UNATTESTED" in first.warnings
    assert "EXECUTION_SESSION_TRADABILITY_UNATTESTED" in first.warnings
    assert "CORPORATE_ACTION_CLEARANCE_UNATTESTED" in first.warnings
    assert "LATEST_DATA_COVERAGE_IS_THREE_FIELD_PRESENCE_RATIO" in first.warnings
    assert all(
        candidate.confidence.history_coverage_definition
        == "count_of_ok_adjusted_returns_divided_by_minimum_history_observations.v1"
        for candidate in first.candidates
    )
    assert all(
        candidate.confidence.latest_data_coverage_definition
        == "presence_of_ok_adjusted_return,daily_bar_amount,turnover_rate_pct_on_as_of_date.v1"
        for candidate in first.candidates
    )
    assert all(
        tuple(item.sessions for item in candidate.horizons) == (20, 60, 120)
        and all(
            item.horizon_semantics == "last_n_observed_market_dates_unverified_against_calendar.v1"
            for item in candidate.horizons
        )
        for candidate in first.candidates
    )


def test_optional_unavailable_is_zero_weight_and_available_values_renormalize(
    discovery_fixture: _Fixture,
) -> None:
    unavailable = _calculate(discovery_fixture)
    fundamental = _available_optional(
        StockComponentName.FUNDAMENTAL_QUALITY,
        tuple((symbol, "0.5") for symbol in SYMBOLS),
    )
    valuation = _available_optional(
        StockComponentName.VALUATION,
        (("600001.SH", "1"),),
    )
    available = _calculate(
        discovery_fixture,
        optional=(fundamental, valuation, discovery_fixture.optional[-1]),
    )

    for candidate in unavailable.candidates:
        for component in candidate.components[4:]:
            assert component.available is False
            assert component.effective_weight == 0
            assert component.contribution == 0
            assert component.warning is not None
    by_symbol = {item.symbol: item for item in available.candidates}
    complete = by_symbol["600001.SH"]
    partial = by_symbol["600002.SH"]
    assert complete.components[4].available is True
    assert complete.components[5].available is True
    assert complete.components[6].effective_weight == 0
    assert partial.components[4].available is True
    assert partial.components[5].available is False
    assert partial.components[5].warning == "VALUATION_MISSING_FOR_SYMBOL"
    assert sum((item.effective_weight for item in complete.components), Decimal(0)) == 1
    assert available.discovery_id != unavailable.discovery_id


def test_zero_configured_component_never_receives_rounding_residual(
    discovery_fixture: _Fixture,
) -> None:
    policy = _policy(
        weights=StockComponentWeights(
            relative_strength=Decimal("0.40"),
            trend_and_structure=Decimal("0.30"),
            structural_low=Decimal("0.30"),
            volume_quality=Decimal(0),
            fundamental_quality=Decimal(0),
            valuation=Decimal(0),
            catalyst_evidence=Decimal(0),
        )
    )

    result = _calculate(discovery_fixture, policy=policy)

    for candidate in result.candidates:
        assert candidate.components[3].effective_weight == 0
        assert candidate.components[3].contribution == 0
        assert all(item.effective_weight == 0 for item in candidate.components[4:])


def test_falling_knife_trace_caps_and_vetoes_without_rank(
    discovery_fixture: _Fixture,
) -> None:
    result = _calculate(discovery_fixture)
    by_symbol = {item.symbol: item for item in result.candidates}

    falling = by_symbol["000001.SZ"]
    assert falling.falling_knife_vetoed is True
    assert falling.falling_knife_capped is True
    assert falling.rank is None
    assert StockExclusionReason.FALLING_KNIFE_VETO in falling.exclusion_reasons
    assert FallingKnifeTrigger.LONG_RETURN_DRAWDOWN in falling.falling_knife_triggers
    assert FallingKnifeTrigger.DECLINE_VOLUME_EXPANSION in (falling.falling_knife_triggers)
    assert falling.score is not None
    assert falling.score <= result.policy.falling_knife.score_cap
    healthy = by_symbol["600001.SH"]
    assert healthy.falling_knife_triggers == ()
    assert healthy.falling_knife_capped is False
    assert healthy.rank == 1


def test_missing_membership_and_red_evidence_are_explicit_exclusions(
    discovery_fixture: _Fixture,
) -> None:
    memberships = tuple(
        item for item in discovery_fixture.memberships if item.symbol != "600001.SH"
    )
    eligibility = tuple(
        _eligibility(item.symbol, quality=QualityStatus.RED) if item.symbol == "600002.SH" else item
        for item in discovery_fixture.eligibility
    )

    result = _calculate(
        discovery_fixture,
        memberships=memberships,
        eligibility=eligibility,
    )
    by_symbol = {item.symbol: item for item in result.candidates}

    missing = by_symbol["600001.SH"]
    assert StockExclusionReason.INDUSTRY_MEMBERSHIP_MISSING in missing.exclusion_reasons
    assert StockExclusionReason.MANDATORY_COMPONENT_UNAVAILABLE in (missing.exclusion_reasons)
    assert missing.rank is None
    red = by_symbol["600002.SH"]
    assert StockExclusionReason.ELIGIBILITY_DATA_QUALITY_RED in red.exclusion_reasons
    assert StockExclusionReason.INPUT_QUALITY_RED in red.exclusion_reasons
    assert red.quality_status is QualityStatus.RED
    assert red.rank is None


def test_incomplete_latest_horizon_and_liquidity_gaps_degrade_one_candidate(
    discovery_fixture: _Fixture,
) -> None:
    policy = _policy()
    maps = _build_core_maps(
        discovery_fixture.inputs.adjusted_returns,
        discovery_fixture.inputs.daily_bars,
        discovery_fixture.inputs.daily_indicators,
    )
    symbol = "600001.SH"
    membership = next(item for item in discovery_fixture.memberships if item.symbol == symbol)
    eligibility = next(item for item in discovery_fixture.eligibility if item.symbol == symbol)
    optional_by_component = {item.component: item for item in discovery_fixture.optional}
    sector_by_code = {item.industry_code: item for item in discovery_fixture.sector.sectors}

    observations = maps.returns[symbol]
    gap_rows = list(observations)
    gap_rows[0] = replace(gap_rows[0], daily_return=Decimal("0.001"))
    gap_rows[-10] = replace(gap_rows[-10], daily_return=None)
    gap_observations = tuple(gap_rows)
    gap_maps = replace(
        maps,
        returns={**maps.returns, symbol: gap_observations},
    )
    gap_candidate = _score_symbol(
        record=next(item for item in discovery_fixture.universe.records if item.symbol == symbol),
        as_of_date=END_DATE,
        universe_trade_date=UNIVERSE_TRADE_DATE,
        maps=gap_maps,
        membership=membership,
        sector_by_code=sector_by_code,
        eligibility=eligibility,
        optional_by_component=optional_by_component,
        policy=policy,
        input_quality=QualityStatus.GREEN,
    )
    assert sum(item.daily_return is not None for item in gap_observations) == 120
    assert StockExclusionReason.INSUFFICIENT_RETURN_HISTORY not in (gap_candidate.exclusion_reasons)
    assert StockExclusionReason.INCOMPLETE_HORIZON_COVERAGE in (gap_candidate.exclusion_reasons)
    assert gap_candidate.horizons == ()
    assert gap_candidate.components[3].available is False
    assert gap_candidate.components[3].warning == "VOLUME_QUALITY_HISTORY_UNAVAILABLE"

    missing_date = maps.observed_market_dates[-10]
    symbol_amounts = dict(maps.amounts[symbol])
    symbol_amounts.pop(missing_date)
    amount_gap_maps = replace(
        maps,
        amounts={**maps.amounts, symbol: symbol_amounts},
    )
    liquidity_candidate = _score_symbol(
        record=next(item for item in discovery_fixture.universe.records if item.symbol == symbol),
        as_of_date=END_DATE,
        universe_trade_date=UNIVERSE_TRADE_DATE,
        maps=amount_gap_maps,
        membership=membership,
        sector_by_code=sector_by_code,
        eligibility=eligibility,
        optional_by_component=optional_by_component,
        policy=policy,
        input_quality=QualityStatus.GREEN,
    )
    assert StockExclusionReason.LOW_MEDIAN_AMOUNT in (liquidity_candidate.exclusion_reasons)
    assert liquidity_candidate.components[3].available is False


def test_clearance_switches_and_known_blocks_follow_policy(
    discovery_fixture: _Fixture,
) -> None:
    target = "600001.SH"
    blocked = tuple(
        _eligibility(
            item.symbol,
            suspension=ClearanceState.BLOCKED,
            corporate_action=ClearanceState.BLOCKED,
            price_limit=PriceLimitState.ONE_PRICE_LIMIT_DOWN,
        )
        if item.symbol == target
        else item
        for item in discovery_fixture.eligibility
    )

    result = _calculate(discovery_fixture, eligibility=blocked)
    candidate = next(item for item in result.candidates if item.symbol == target)
    assert StockExclusionReason.SUSPENDED in candidate.exclusion_reasons
    assert StockExclusionReason.CORPORATE_ACTION_BLOCKED in candidate.exclusion_reasons
    assert StockExclusionReason.ONE_PRICE_LIMIT_CONDITION in candidate.exclusion_reasons

    strict = _policy(
        hard_filters=StockHardFilterPolicy(
            minimum_median_amount_cny=Decimal(0),
            require_corporate_action_clearance=True,
            require_price_limit_clearance=True,
        )
    )
    unknown = _calculate(discovery_fixture, policy=strict)
    candidate = next(item for item in unknown.candidates if item.symbol == target)
    assert StockExclusionReason.CORPORATE_ACTION_CLEARANCE_UNKNOWN in (candidate.exclusion_reasons)
    assert StockExclusionReason.PRICE_LIMIT_CLEARANCE_UNKNOWN in (candidate.exclusion_reasons)

    unknown_suspension = tuple(
        _eligibility(item.symbol, suspension=ClearanceState.UNKNOWN)
        if item.symbol == target
        else item
        for item in discovery_fixture.eligibility
    )
    uncertain = _calculate(discovery_fixture, eligibility=unknown_suspension)
    candidate = next(item for item in uncertain.candidates if item.symbol == target)
    warning = "LATEST_OBSERVED_SUSPENSION_CLEARANCE_UNATTESTED"
    assert warning in candidate.warnings
    assert warning in uncertain.warnings


def test_hard_filter_emits_each_static_reason_without_short_circuiting() -> None:
    record = _security("000001.SZ").model_copy(update={"risk_warning_status": RiskWarningStatus.ST})
    hard = StockHardFilterPolicy(
        allowed_exchanges=(Exchange.SSE,),
        allowed_boards=(Board.STAR,),
        minimum_listing_age_days=10_000,
        minimum_history_sessions=120,
        liquidity_window_sessions=20,
        minimum_median_amount_cny=Decimal("1"),
        minimum_recent_observations=45,
        minimum_latest_data_coverage=Decimal("1"),
    )
    observed_dates = tuple(END_DATE - timedelta(days=index) for index in range(59, -1, -1))

    reasons = _hard_filter_reasons(
        record=record,
        universe_trade_date=UNIVERSE_TRADE_DATE,
        usable_return_count=119,
        latest_ok_return_present=True,
        latest_daily_bar_amount_present=True,
        latest_turnover_rate_present=False,
        amounts={},
        observed_market_dates=observed_dates,
        membership=None,
        eligibility=None,
        policy=_policy(hard_filters=hard),
    )

    assert reasons == tuple(item for item in StockExclusionReason if item in reasons)
    assert {
        StockExclusionReason.INELIGIBLE_EXCHANGE,
        StockExclusionReason.INELIGIBLE_BOARD,
        StockExclusionReason.INSUFFICIENT_LISTING_AGE,
        StockExclusionReason.INSUFFICIENT_RETURN_HISTORY,
        StockExclusionReason.INSUFFICIENT_RECENT_TRADING_ACTIVITY,
        StockExclusionReason.LATEST_MARKET_DATA_MISSING,
        StockExclusionReason.LOW_MEDIAN_AMOUNT,
        StockExclusionReason.RISK_WARNING_EXCLUDED,
        StockExclusionReason.INDUSTRY_MEMBERSHIP_MISSING,
        StockExclusionReason.ELIGIBILITY_EVIDENCE_MISSING,
    }.issubset(reasons)

    delisted = record.model_copy(
        update={
            "listing_status": ListingStatus.DELISTED,
            "delist_date": date(2025, 1, 1),
        }
    )
    delisted_reasons = _hard_filter_reasons(
        record=delisted,
        universe_trade_date=UNIVERSE_TRADE_DATE,
        usable_return_count=120,
        latest_ok_return_present=True,
        latest_daily_bar_amount_present=True,
        latest_turnover_rate_present=True,
        amounts={item: Decimal(1) for item in observed_dates},
        observed_market_dates=observed_dates,
        membership=None,
        eligibility=None,
        policy=_policy(),
    )
    assert StockExclusionReason.NOT_LISTED in delisted_reasons


def test_future_evidence_scope_and_sector_lineage_tampering_fail_closed(
    discovery_fixture: _Fixture,
) -> None:
    future = list(discovery_fixture.eligibility)
    future[0] = future[0].model_copy(
        update={"available_at": DECISION_TIME + timedelta(microseconds=1)}
    )
    with pytest.raises(StockDiscoveryIntegrityError, match="future eligibility"):
        _calculate(discovery_fixture, eligibility=tuple(future))

    wrong_date = list(discovery_fixture.eligibility)
    wrong_date[0] = wrong_date[0].model_copy(update={"as_of_date": END_DATE - timedelta(days=1)})
    with pytest.raises(StockDiscoveryIntegrityError, match="latest observed"):
        _calculate(discovery_fixture, eligibility=tuple(wrong_date))

    escaped = (
        *discovery_fixture.eligibility,
        _eligibility("600999.SH"),
    )
    with pytest.raises(StockDiscoveryIntegrityError, match=r"symbol-sorted|escapes"):
        _calculate(discovery_fixture, eligibility=escaped)

    tampered_lineage = discovery_fixture.sector.lineage.model_copy(
        update={"expected_universe_hash": "0" * 64}
    )
    tampered_sector = discovery_fixture.sector.model_copy(update={"lineage": tampered_lineage})
    with pytest.raises(StockDiscoveryIntegrityError, match="content-integrity"):
        _calculate(discovery_fixture, sector=tampered_sector)

    first_sector = discovery_fixture.sector.sectors[0]
    stale_sector = discovery_fixture.sector.model_copy(
        update={
            "sectors": (
                first_sector.model_copy(
                    update={"confidence": first_sector.confidence - Decimal("0.001")}
                ),
                *discovery_fixture.sector.sectors[1:],
            )
        }
    )
    with pytest.raises(StockDiscoveryIntegrityError, match="content-integrity"):
        _calculate(discovery_fixture, sector=stale_sector)

    invalid_policy = _policy().model_copy(update={"numeric_quantum": Decimal("0.03")})
    with pytest.raises(StockDiscoveryIntegrityError, match="policy failed integrity"):
        _calculate(discovery_fixture, policy=invalid_policy)


def test_result_contract_rejects_truncated_universe_and_changed_content_id(
    discovery_fixture: _Fixture,
) -> None:
    result = _calculate(discovery_fixture)
    payload = result.model_dump(mode="python")
    payload["candidates"] = result.candidates[:-1]
    payload["discovery_id"] = "0" * 64

    with pytest.raises(ValidationError, match="exactly cover"):
        discovery_module.StockDiscoveryResult.model_validate(payload)

    payload = result.model_dump(mode="python")
    payload["warnings"] = tuple(
        item for item in result.warnings if item != "EXECUTION_SESSION_TRADABILITY_UNATTESTED"
    )
    payload["discovery_id"] = "0" * 64
    with pytest.raises(ValidationError, match="mandatory research-boundary"):
        discovery_module.StockDiscoveryResult.model_validate(payload)


def test_result_contract_rejects_rehashed_policy_inconsistent_nested_values(
    discovery_fixture: _Fixture,
) -> None:
    result = _calculate(discovery_fixture)
    candidate_index = next(
        index
        for index, candidate in enumerate(result.candidates)
        if candidate.symbol == "600001.SH"
    )
    falling_index = next(
        index
        for index, candidate in enumerate(result.candidates)
        if candidate.symbol == "000001.SZ"
    )

    def payload() -> dict[str, object]:
        value = copy.deepcopy(result.model_dump(mode="python"))
        semantic = {key: item for key, item in value.items() if key != "discovery_id"}
        value["discovery_id"] = _content_hash(
            "stock-discovery-result.v1",
            semantic,
        )
        return value

    wrong_horizon_weight = payload()
    wrong_horizon_weight["candidates"][candidate_index]["horizons"][0][  # type: ignore[index]
        "configured_weight"
    ] = Decimal("0.21")
    semantic = {key: item for key, item in wrong_horizon_weight.items() if key != "discovery_id"}
    wrong_horizon_weight["discovery_id"] = _content_hash("stock-discovery-result.v1", semantic)
    with pytest.raises(ValidationError, match="horizon weights"):
        discovery_module.StockDiscoveryResult.model_validate(wrong_horizon_weight)

    wrong_horizon_date = payload()
    wrong_horizon_date["candidates"][candidate_index]["horizons"][0][  # type: ignore[index]
        "observed_start_date"
    ] = END_DATE + timedelta(days=1)
    semantic = {key: item for key, item in wrong_horizon_date.items() if key != "discovery_id"}
    wrong_horizon_date["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        semantic,
    )
    with pytest.raises(ValidationError, match="observed start"):
        discovery_module.StockDiscoveryResult.model_validate(wrong_horizon_date)

    wrong_universe_trade_date = payload()
    for item in wrong_universe_trade_date["candidates"]:  # type: ignore[union-attr]
        item["hard_filter"]["universe_trade_date"] += timedelta(days=1)
    semantic = {
        key: item
        for key, item in wrong_universe_trade_date.items()
        if key != "discovery_id"
    }
    wrong_universe_trade_date["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        semantic,
    )
    with pytest.raises(ValidationError, match="universe trade-date"):
        discovery_module.StockDiscoveryResult.model_validate(wrong_universe_trade_date)

    wrong_component_weight = payload()
    wrong_component_weight["candidates"][candidate_index]["components"][0][  # type: ignore[index]
        "configured_weight"
    ] = Decimal("0.23")
    semantic = {key: item for key, item in wrong_component_weight.items() if key != "discovery_id"}
    wrong_component_weight["discovery_id"] = _content_hash("stock-discovery-result.v1", semantic)
    with pytest.raises(ValidationError, match="component weights"):
        discovery_module.StockDiscoveryResult.model_validate(wrong_component_weight)

    wrong_confidence = payload()
    wrong_confidence["candidates"][candidate_index]["confidence"][  # type: ignore[index]
        "composite"
    ] = Decimal("0.01")
    semantic = {key: item for key, item in wrong_confidence.items() if key != "discovery_id"}
    wrong_confidence["discovery_id"] = _content_hash("stock-discovery-result.v1", semantic)
    with pytest.raises(ValidationError, match="confidence formula"):
        discovery_module.StockDiscoveryResult.model_validate(wrong_confidence)

    quality_result = _calculate(
        discovery_fixture,
        eligibility=tuple(
            _eligibility(item.symbol, quality=QualityStatus.AMBER)
            if item.symbol == "600001.SH"
            else item
            for item in discovery_fixture.eligibility
        ),
    )
    quality_payload = copy.deepcopy(quality_result.model_dump(mode="python"))
    quality_candidate = next(
        item for item in quality_payload["candidates"] if item["symbol"] == "600001.SH"
    )
    quality_candidate["quality_status"] = QualityStatus.GREEN
    quality_candidate["confidence"]["quality_factor"] = Decimal(1)
    coverage = (
        quality_candidate["confidence"]["history_coverage"]
        + quality_candidate["confidence"]["latest_data_coverage"]
    ) / Decimal(2)
    quality_candidate["confidence"]["composite"] = (
        coverage * quality_result.policy.confidence.coverage_weight
        + quality_candidate["confidence"]["component_availability"]
        * quality_result.policy.confidence.component_availability_weight
        + quality_result.policy.confidence.quality_weight
    ).quantize(quality_result.policy.numeric_quantum)
    quality_candidate["warnings"] = tuple(
        item
        for item in quality_candidate["warnings"]
        if item != "CANDIDATE_INPUT_QUALITY_AMBER"
    )
    quality_payload["warnings"] = tuple(
        item for item in quality_payload["warnings"] if item != "INPUT_QUALITY_AMBER"
    )
    quality_payload["quality_status"] = QualityStatus.GREEN
    quality_payload["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        {key: item for key, item in quality_payload.items() if key != "discovery_id"},
    )
    with pytest.raises(ValidationError, match="candidate quality"):
        discovery_module.StockDiscoveryResult.model_validate(quality_payload)

    wrong_history_evidence = payload()
    confidence = wrong_history_evidence["candidates"][candidate_index][  # type: ignore[index]
        "confidence"
    ]
    confidence["usable_return_observation_count"] = 60
    wrong_history_evidence["candidates"][candidate_index]["hard_filter"][  # type: ignore[index]
        "usable_return_observation_count"
    ] = 60
    wrong_history_evidence["candidates"][candidate_index][  # type: ignore[index]
        "exclusion_reasons"
    ] = (StockExclusionReason.INSUFFICIENT_RETURN_HISTORY,)
    wrong_history_evidence["candidates"][candidate_index]["eligible"] = False  # type: ignore[index]
    wrong_history_evidence["candidates"][candidate_index]["rank"] = None  # type: ignore[index]
    semantic = {
        key: item for key, item in wrong_history_evidence.items() if key != "discovery_id"
    }
    wrong_history_evidence["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        semantic,
    )
    with pytest.raises(
        ValidationError,
        match=r"usable-return evidence|history coverage evidence",
    ):
        discovery_module.StockDiscoveryResult.model_validate(wrong_history_evidence)

    contradictory_horizon_evidence = payload()
    candidate = contradictory_horizon_evidence["candidates"][falling_index]  # type: ignore[index]
    candidate["hard_filter"]["usable_return_observation_count"] = 0
    candidate["confidence"]["usable_return_observation_count"] = 0
    candidate["confidence"]["history_coverage"] = Decimal(0)
    candidate["confidence"]["composite"] = (
        (
            candidate["confidence"]["latest_data_coverage"]
            / Decimal(2)
            * result.policy.confidence.coverage_weight
        )
        + candidate["confidence"]["component_availability"]
        * result.policy.confidence.component_availability_weight
        + candidate["confidence"]["quality_factor"]
        * result.policy.confidence.quality_weight
    ).quantize(result.policy.numeric_quantum)
    reasons = set(candidate["exclusion_reasons"])
    reasons.add(StockExclusionReason.INSUFFICIENT_RETURN_HISTORY)
    candidate["exclusion_reasons"] = tuple(
        item for item in StockExclusionReason if item in reasons
    )
    semantic = {
        key: item
        for key, item in contradictory_horizon_evidence.items()
        if key != "discovery_id"
    }
    contradictory_horizon_evidence["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        semantic,
    )
    with pytest.raises(ValidationError, match="contradict usable-return evidence"):
        discovery_module.StockDiscoveryResult.model_validate(
            contradictory_horizon_evidence
        )

    wrong_score = payload()
    wrong_score["candidates"][candidate_index]["score"] = Decimal("0.01")  # type: ignore[index]
    semantic = {key: item for key, item in wrong_score.items() if key != "discovery_id"}
    wrong_score["discovery_id"] = _content_hash("stock-discovery-result.v1", semantic)
    with pytest.raises(ValidationError, match="cap policy"):
        discovery_module.StockDiscoveryResult.model_validate(wrong_score)

    duplicate_metric = payload()
    metrics = duplicate_metric["candidates"][candidate_index]["components"][0][  # type: ignore[index]
        "metrics"
    ]
    duplicate_metric["candidates"][candidate_index]["components"][0][  # type: ignore[index]
        "metrics"
    ] = (metrics[0], *metrics)
    semantic = {key: item for key, item in duplicate_metric.items() if key != "discovery_id"}
    duplicate_metric["discovery_id"] = _content_hash("stock-discovery-result.v1", semantic)
    with pytest.raises(ValidationError, match="metric names must be unique"):
        discovery_module.StockDiscoveryResult.model_validate(duplicate_metric)

    wrong_triggers = payload()
    wrong_triggers["candidates"][falling_index]["falling_knife_triggers"] = ()  # type: ignore[index]
    semantic = {key: item for key, item in wrong_triggers.items() if key != "discovery_id"}
    wrong_triggers["discovery_id"] = _content_hash("stock-discovery-result.v1", semantic)
    with pytest.raises(ValidationError, match="triggers do not follow raw evidence"):
        discovery_module.StockDiscoveryResult.model_validate(wrong_triggers)

    divergent_volume_evidence = payload()
    falling = divergent_volume_evidence["candidates"][falling_index]  # type: ignore[index]
    falling["falling_knife_diagnostic"]["up_amount_cny"] = Decimal("1")
    falling["falling_knife_diagnostic"]["down_amount_cny"] = Decimal("0")
    falling["falling_knife_triggers"] = tuple(
        item
        for item in falling["falling_knife_triggers"]
        if item is not FallingKnifeTrigger.DECLINE_VOLUME_EXPANSION
    )
    semantic = {
        key: item
        for key, item in divergent_volume_evidence.items()
        if key != "discovery_id"
    }
    divergent_volume_evidence["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        semantic,
    )
    with pytest.raises(ValidationError, match="differs from volume-quality metrics"):
        discovery_module.StockDiscoveryResult.model_validate(divergent_volume_evidence)

    false_suspension = payload()
    candidate = false_suspension["candidates"][candidate_index]  # type: ignore[index]
    candidate["exclusion_reasons"] = (StockExclusionReason.SUSPENDED,)
    candidate["eligible"] = False
    candidate["rank"] = None
    semantic = {key: item for key, item in false_suspension.items() if key != "discovery_id"}
    false_suspension["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        semantic,
    )
    with pytest.raises(ValidationError, match="exclusions do not follow raw evidence"):
        discovery_module.StockDiscoveryResult.model_validate(false_suspension)

    suppressed_global_warning = payload()
    suppressed_global_warning["warnings"] = tuple(
        item
        for item in suppressed_global_warning["warnings"]
        if item != "CORPORATE_ACTION_CLEARANCE_UNATTESTED"
    )
    semantic = {
        key: item
        for key, item in suppressed_global_warning.items()
        if key != "discovery_id"
    }
    suppressed_global_warning["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        semantic,
    )
    with pytest.raises(ValidationError, match="result warnings do not follow"):
        discovery_module.StockDiscoveryResult.model_validate(suppressed_global_warning)

    suppressed_candidate_warning = payload()
    candidate = suppressed_candidate_warning["candidates"][candidate_index]  # type: ignore[index]
    candidate["warnings"] = tuple(
        item for item in candidate["warnings"] if item != "VALUATION_UNAVAILABLE"
    )
    semantic = {
        key: item
        for key, item in suppressed_candidate_warning.items()
        if key != "discovery_id"
    }
    suppressed_candidate_warning["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        semantic,
    )
    with pytest.raises(ValidationError, match="candidate warnings do not follow"):
        discovery_module.StockDiscoveryResult.model_validate(suppressed_candidate_warning)


def test_component_metric_schema_and_formula_are_closed_under_rehashed_tampering(
    discovery_fixture: _Fixture,
) -> None:
    result = _calculate(discovery_fixture)
    candidate_index = next(
        index
        for index, candidate in enumerate(result.candidates)
        if candidate.symbol == "600001.SH"
    )

    def payload() -> dict[str, object]:
        return copy.deepcopy(result.model_dump(mode="python"))

    def rehash(value: dict[str, object]) -> None:
        value["discovery_id"] = _content_hash(
            "stock-discovery-result.v1",
            {key: item for key, item in value.items() if key != "discovery_id"},
        )

    relative_metric = payload()
    relative_metrics = relative_metric["candidates"][candidate_index]["components"][  # type: ignore[index]
        0
    ]["metrics"]
    relative_metrics[0]["value"] += Decimal("0.001")
    rehash(relative_metric)
    with pytest.raises(ValidationError, match="do not reconstruct from horizons"):
        discovery_module.StockDiscoveryResult.model_validate(relative_metric)

    trend_schema = payload()
    trend_metrics = trend_schema["candidates"][candidate_index]["components"][1][  # type: ignore[index]
        "metrics"
    ]
    trend_metrics[0]["name"] = "alternate_signal"
    rehash(trend_schema)
    with pytest.raises(ValidationError, match="metric schema differs"):
        discovery_module.StockDiscoveryResult.model_validate(trend_schema)

    structural_normalized = payload()
    structural_normalized["candidates"][candidate_index]["components"][2][  # type: ignore[index]
        "normalized_value"
    ] += Decimal("0.01")
    rehash(structural_normalized)
    with pytest.raises(ValidationError, match="raw/normalized values do not follow policy"):
        discovery_module.StockDiscoveryResult.model_validate(structural_normalized)

    fundamental = _available_optional(
        StockComponentName.FUNDAMENTAL_QUALITY,
        tuple((symbol, "0.5") for symbol in SYMBOLS),
    )
    optional_result = _calculate(
        discovery_fixture,
        optional=(
            fundamental,
            discovery_fixture.optional[1],
            discovery_fixture.optional[2],
        ),
    )
    optional_payload = copy.deepcopy(optional_result.model_dump(mode="python"))
    optional_payload["candidates"][candidate_index]["components"][4]["metrics"][0][
        "value"
    ] = Decimal("0.4")
    optional_payload["discovery_id"] = _content_hash(
        "stock-discovery-result.v1",
        {key: item for key, item in optional_payload.items() if key != "discovery_id"},
    )
    with pytest.raises(ValidationError, match="raw/normalized values do not follow policy"):
        discovery_module.StockDiscoveryResult.model_validate(optional_payload)


def test_public_facade_does_not_expose_untrusted_build_alias() -> None:
    assert hasattr(discovery_module, "calculate_stock_discovery")
    assert not hasattr(discovery_module, "build_stock_discovery")
