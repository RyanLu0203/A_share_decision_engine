"""Deterministic, PIT-bounded stock-discovery calculation.

The module ranks research priorities only.  It deliberately does not infer an
execution-session tradability state from historical daily observations.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException
from typing import Any, Protocol, cast

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.expected_universe import (
    ExpectedUniverseSnapshot,
    UniverseCoverageStatus,
)
from ashare_decision_engine.data.industry_membership import (
    IndustryMembershipRecord,
    validate_industry_membership_history,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import (
    SecurityMasterRecord,
)
from ashare_decision_engine.decision._sector_rotation_contracts import (
    MarketHeadLineage,
    SectorDiagnostic,
    SectorRotationLeaderboard,
)
from ashare_decision_engine.decision._stock_discovery_contracts import (
    STOCK_DISCOVERY_RESULT_FORMAT_VERSION,
    STOCK_DISCOVERY_USAGE_SEMANTICS,
    ClearanceState,
    EvidenceAvailability,
    FallingKnifeTrigger,
    OptionalStockEvidence,
    PriceLimitState,
    StockCandidate,
    StockCandidateConfidence,
    StockComponentDiagnostic,
    StockComponentName,
    StockDiscoveryIntegrityError,
    StockDiscoveryLineage,
    StockDiscoveryPolicy,
    StockDiscoveryReadiness,
    StockDiscoveryResult,
    StockEligibilityEvidence,
    StockExclusionReason,
    StockFallingKnifeDiagnostic,
    StockHardFilterDiagnostic,
    StockHorizonDiagnostic,
    StockMetric,
    _content_hash,
)
from ashare_decision_engine.features.adjusted_returns import (
    AdjustedDailyReturnBatch,
    AdjustedReturnStatus,
)
from ashare_decision_engine.features.market_inputs import (
    MarketCatalogAttestation,
    MarketFeatureInput,
)
from ashare_decision_engine.storage.market import DAILY_BAR_SPEC, DAILY_INDICATOR_SPEC
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

_ZERO = Decimal(0)
_ONE = Decimal(1)
_TWO = Decimal(2)
_OPTIONAL_COMPONENTS = (
    StockComponentName.FUNDAMENTAL_QUALITY,
    StockComponentName.VALUATION,
    StockComponentName.CATALYST_EVIDENCE,
)
_QUALITY_RANK = {
    QualityStatus.GREEN: 0,
    QualityStatus.AMBER: 1,
    QualityStatus.RED: 2,
}


class _ClosedMarketAttestation(MarketCatalogAttestation, Protocol):
    @property
    def dataset_content_hash(self) -> str: ...

    @property
    def dataset_version(self) -> str: ...

    @property
    def reference(self) -> ManifestRef: ...


@dataclass(frozen=True, slots=True)
class _ReturnObservation:
    trade_date: date
    adjusted_price: Decimal
    daily_return: Decimal | None


@dataclass(frozen=True, slots=True)
class _CoreMaps:
    returns: Mapping[str, tuple[_ReturnObservation, ...]]
    amounts: Mapping[str, Mapping[date, Decimal]]
    turnover: Mapping[str, Mapping[date, Decimal]]
    observed_market_dates: tuple[date, ...]


@dataclass(frozen=True, slots=True)
class _ScoredCandidate:
    symbol: str
    industry_code: str | None
    industry_name: str | None
    hard_filter: StockHardFilterDiagnostic
    exclusion_reasons: tuple[StockExclusionReason, ...]
    weighted_score_before_cap: Decimal | None
    score: Decimal | None
    falling_knife_triggers: tuple[FallingKnifeTrigger, ...]
    falling_knife_diagnostic: StockFallingKnifeDiagnostic
    falling_knife_capped: bool
    horizons: tuple[StockHorizonDiagnostic, ...]
    components: tuple[StockComponentDiagnostic, ...]
    confidence: StockCandidateConfidence
    quality_status: QualityStatus
    warnings: tuple[str, ...]


def calculate_stock_discovery(
    *,
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    sector_rotation: SectorRotationLeaderboard,
    memberships: Sequence[IndustryMembershipRecord],
    eligibility_evidence: Sequence[StockEligibilityEvidence],
    optional_evidence: Sequence[OptionalStockEvidence],
    policy: StockDiscoveryPolicy,
) -> StockDiscoveryResult:
    """Build a deterministic full-universe research-priority ranking.

    This pure calculator validates its supplied immutable values but is not the
    storage trust boundary; production callers must use the storage-backed P5
    baseline wrapper.  Every symbol
    in the manifest-attested universe remains visible in ``candidates`` even
    when excluded.  No output is an order, target position or recommendation.
    """

    _require_input_types(
        expected_universe,
        adjusted_returns,
        daily_bars,
        daily_indicators,
        sector_rotation,
        policy,
    )
    supplied_memberships = tuple(memberships)
    if any(type(item) is not IndustryMembershipRecord for item in supplied_memberships):
        raise TypeError("memberships must contain IndustryMembershipRecord values")
    materialized_memberships = tuple(
        sorted(supplied_memberships, key=lambda item: item.primary_key)
    )
    materialized_eligibility = tuple(eligibility_evidence)
    materialized_optional = tuple(optional_evidence)
    _require_matching_scopes(
        expected_universe=expected_universe,
        adjusted_returns=adjusted_returns,
        daily_bars=daily_bars,
        daily_indicators=daily_indicators,
        sector_rotation=sector_rotation,
        memberships=materialized_memberships,
        eligibility_evidence=materialized_eligibility,
        optional_evidence=materialized_optional,
        policy=policy,
    )

    maps = _build_core_maps(adjusted_returns, daily_bars, daily_indicators)
    membership_by_symbol = _current_memberships(
        materialized_memberships,
        expected_symbols=expected_universe.symbols,
        as_of_date=adjusted_returns.end_date,
        decision_time=adjusted_returns.decision_time,
        sector_rotation=sector_rotation,
    )
    eligibility_by_symbol = {item.symbol: item for item in materialized_eligibility}
    optional_by_component = {item.component: item for item in materialized_optional}
    sector_by_code = {item.industry_code: item for item in sector_rotation.sectors}
    records_by_symbol = {record.symbol: record for record in expected_universe.records}
    core_input_quality = _worst_quality(
        adjusted_returns.quality_status,
        daily_bars.quality_status,
        daily_indicators.quality_status,
        sector_rotation.quality_status,
    )

    scored = tuple(
        _score_symbol(
            record=records_by_symbol[symbol],
            as_of_date=adjusted_returns.end_date,
            universe_trade_date=expected_universe.trade_date,
            maps=maps,
            membership=membership_by_symbol.get(symbol),
            sector_by_code=sector_by_code,
            eligibility=eligibility_by_symbol.get(symbol),
            optional_by_component=optional_by_component,
            policy=policy,
            input_quality=core_input_quality,
        )
        for symbol in expected_universe.symbols
    )
    eligible_scored = tuple(
        sorted(
            (item for item in scored if not item.exclusion_reasons and item.score is not None),
            key=lambda item: (
                -_required_score(item),
                -item.confidence.composite,
                item.symbol,
            ),
        )
    )
    rank_by_symbol = {item.symbol: rank for rank, item in enumerate(eligible_scored, 1)}
    candidates = tuple(
        _candidate_contract(item, rank=rank_by_symbol.get(item.symbol)) for item in scored
    )
    full_ranking = tuple(item.symbol for item in eligible_scored)
    result_quality = _worst_quality(
        core_input_quality,
        *(item.quality_status for item in candidates),
    )
    warnings = _result_warnings(
        expected_universe=expected_universe,
        candidates=candidates,
        quality_status=result_quality,
    )
    lineage = _lineage(
        expected_universe=expected_universe,
        adjusted_returns=adjusted_returns,
        daily_bars=daily_bars,
        daily_indicators=daily_indicators,
        sector_rotation=sector_rotation,
        memberships=materialized_memberships,
        eligibility=materialized_eligibility,
        optional_evidence=materialized_optional,
    )
    payload: dict[str, Any] = {
        "format_version": STOCK_DISCOVERY_RESULT_FORMAT_VERSION,
        "policy_version": policy.version,
        "policy_sha256": policy.policy_sha256,
        "formula_version": policy.formula_version,
        "policy": policy,
        "input_snapshot_id": sector_rotation.input_snapshot_id,
        "decision_time": adjusted_returns.decision_time,
        "as_of_date": adjusted_returns.end_date,
        "usage_semantics": STOCK_DISCOVERY_USAGE_SEMANTICS,
        "execution_authorized": False,
        "historical_universe_coverage_attested": False,
        "historical_calendar_coverage_attested": False,
        "readiness": StockDiscoveryReadiness.DEGRADED,
        "universe_coverage_status": expected_universe.coverage_status,
        "core_input_quality_status": core_input_quality,
        "quality_status": result_quality,
        "warnings": warnings,
        "rank_tie_break": "score_desc,confidence_desc,symbol_asc",
        "candidates": candidates,
        "full_ranking": full_ranking,
        "top_k_for_deep_diagnosis": policy.top_k_for_deep_diagnosis,
        "top_k_for_daily_report": policy.top_k_for_daily_report,
        "deep_diagnosis_pool": full_ranking[: policy.top_k_for_deep_diagnosis],
        "daily_report_pool": full_ranking[: policy.top_k_for_daily_report],
        "lineage": lineage,
    }
    discovery_id = _content_hash("stock-discovery-result.v1", payload)
    return StockDiscoveryResult(discovery_id=discovery_id, **payload)


def _require_input_types(
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    sector_rotation: SectorRotationLeaderboard,
    policy: StockDiscoveryPolicy,
) -> None:
    if type(expected_universe) is not ExpectedUniverseSnapshot:
        raise TypeError("expected_universe must be an ExpectedUniverseSnapshot")
    try:
        expected_universe.require_manifest_attestation()
    except ValueError as error:
        raise StockDiscoveryIntegrityError(
            "expected_universe must carry intact manifest attestation"
        ) from error
    if type(adjusted_returns) is not AdjustedDailyReturnBatch:
        raise TypeError("adjusted_returns must be an AdjustedDailyReturnBatch")
    if type(daily_bars) is not MarketFeatureInput:
        raise TypeError("daily_bars must be a MarketFeatureInput")
    if type(daily_indicators) is not MarketFeatureInput:
        raise TypeError("daily_indicators must be a MarketFeatureInput")
    if type(sector_rotation) is not SectorRotationLeaderboard:
        raise TypeError("sector_rotation must be a SectorRotationLeaderboard")
    if type(policy) is not StockDiscoveryPolicy:
        raise TypeError("policy must be a StockDiscoveryPolicy")
    try:
        SectorRotationLeaderboard.model_validate(
            sector_rotation.model_dump(mode="python"),
            strict=True,
        )
    except ValueError as error:
        raise StockDiscoveryIntegrityError(
            "sector leaderboard failed content-integrity validation"
        ) from error
    try:
        StockDiscoveryPolicy.model_validate(
            policy.model_dump(mode="python"),
            strict=True,
        )
    except ValueError as error:
        raise StockDiscoveryIntegrityError(
            "stock-discovery policy failed integrity validation"
        ) from error


def _require_matching_scopes(
    *,
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    sector_rotation: SectorRotationLeaderboard,
    memberships: tuple[IndustryMembershipRecord, ...],
    eligibility_evidence: tuple[StockEligibilityEvidence, ...],
    optional_evidence: tuple[OptionalStockEvidence, ...],
    policy: StockDiscoveryPolicy,
) -> None:
    if daily_bars.dataset is not DatasetName.DAILY_BAR:
        raise StockDiscoveryIntegrityError("daily_bars has the wrong dataset")
    if daily_indicators.dataset is not DatasetName.DAILY_INDICATOR:
        raise StockDiscoveryIntegrityError("daily_indicators has the wrong dataset")
    decision_time = expected_universe.decision_time
    if not (
        adjusted_returns.decision_time
        == daily_bars.decision_time
        == daily_indicators.decision_time
        == sector_rotation.decision_time
        == decision_time
    ):
        raise StockDiscoveryIntegrityError("all discovery inputs must share decision_time")
    if not (
        adjusted_returns.history_start_date == daily_bars.start_date == daily_indicators.start_date
        and adjusted_returns.end_date
        == daily_bars.end_date
        == daily_indicators.end_date
        == sector_rotation.latest_market_date
    ):
        raise StockDiscoveryIntegrityError("all discovery inputs must share history scope")
    if adjusted_returns.end_date > expected_universe.trade_date:
        raise StockDiscoveryIntegrityError("market date follows universe trade_date")
    expected_symbols = expected_universe.symbols
    if adjusted_returns.symbols is None or not (
        adjusted_returns.symbols
        == daily_bars.symbols
        == daily_indicators.symbols
        == expected_symbols
    ):
        raise StockDiscoveryIntegrityError(
            "market inputs must exactly match manifest-attested universe"
        )
    lineage = sector_rotation.lineage
    if (
        sector_rotation.input_snapshot_id != lineage.decision_snapshot_id
        or lineage.expected_universe_hash != expected_universe.universe_hash
        or lineage.expected_universe_symbols != expected_symbols
        or lineage.expected_universe_count != expected_universe.universe_count
    ):
        raise StockDiscoveryIntegrityError(
            "sector leaderboard does not bind the same P3 snapshot universe"
        )
    sector_horizons = tuple(
        sorted({item.sessions for row in sector_rotation.sectors for item in row.horizons})
    )
    if sector_horizons != policy.horizons or any(
        tuple(item.sessions for item in row.horizons) != policy.horizons
        for row in sector_rotation.sectors
    ):
        raise StockDiscoveryIntegrityError("sector leaderboard horizons do not match stock policy")
    _require_same_daily_bar_lineage(adjusted_returns, daily_bars)
    _require_attestation_dataset(
        daily_indicators.attestation,
        dataset=DatasetName.DAILY_INDICATOR,
        schema_fingerprint=DAILY_INDICATOR_SPEC.schema_fingerprint,
    )
    market_heads = {item.dataset: item for item in sector_rotation.lineage.market_heads}
    _require_attestation_matches_sector_head(
        adjusted_returns.daily_bar_attestation,
        market_heads[DatasetName.DAILY_BAR],
    )
    _require_attestation_matches_sector_head(
        adjusted_returns.adjustment_factor_attestation,
        market_heads[DatasetName.ADJUSTMENT_FACTOR],
    )
    _require_attestation_matches_sector_head(
        daily_indicators.attestation,
        market_heads[DatasetName.DAILY_INDICATOR],
    )
    _require_membership_envelope(
        memberships,
        expected_symbols=expected_symbols,
        decision_time=decision_time,
        sector_rotation=sector_rotation,
    )
    evidence_symbols = tuple(item.symbol for item in eligibility_evidence)
    if evidence_symbols != tuple(sorted(set(evidence_symbols))):
        raise StockDiscoveryIntegrityError("eligibility evidence must be symbol-sorted and unique")
    if not set(evidence_symbols).issubset(expected_symbols):
        raise StockDiscoveryIntegrityError("eligibility evidence escapes universe scope")
    for item in eligibility_evidence:
        if item.as_of_date != adjusted_returns.end_date:
            raise StockDiscoveryIntegrityError(
                "eligibility evidence must describe latest observed market date"
            )
        if item.available_at > decision_time:
            raise StockDiscoveryIntegrityError("future eligibility evidence is forbidden")
    if tuple(item.component for item in optional_evidence) != _OPTIONAL_COMPONENTS:
        raise StockDiscoveryIntegrityError(
            "optional evidence must explicitly cover canonical component order"
        )
    for optional_item in optional_evidence:
        if optional_item.available_at is not None and optional_item.available_at > decision_time:
            raise StockDiscoveryIntegrityError("future optional evidence is forbidden")
        if not {value.symbol for value in optional_item.values}.issubset(expected_symbols):
            raise StockDiscoveryIntegrityError("optional evidence escapes universe scope")


def _require_membership_envelope(
    memberships: tuple[IndustryMembershipRecord, ...],
    *,
    expected_symbols: tuple[str, ...],
    decision_time: datetime,
    sector_rotation: SectorRotationLeaderboard,
) -> None:
    if any(type(item) is not IndustryMembershipRecord for item in memberships):
        raise TypeError("memberships must contain IndustryMembershipRecord values")
    if any(item.symbol not in expected_symbols for item in memberships):
        raise StockDiscoveryIntegrityError("membership evidence escapes universe scope")
    if any(
        item.taxonomy != sector_rotation.taxonomy
        or item.taxonomy_version != sector_rotation.taxonomy_version
        or item.level != sector_rotation.industry_level
        for item in memberships
    ):
        raise StockDiscoveryIntegrityError("membership taxonomy differs from sector leaderboard")
    try:
        validate_industry_membership_history(memberships).raise_for_errors()
    except ValueError as error:
        raise StockDiscoveryIntegrityError("industry membership history is invalid") from error
    if any(
        item.published_at > decision_time or not item.pit.is_available_by(decision_time)
        for item in memberships
    ):
        raise StockDiscoveryIntegrityError("future/unavailable membership evidence is forbidden")


def _current_memberships(
    memberships: tuple[IndustryMembershipRecord, ...],
    *,
    expected_symbols: tuple[str, ...],
    as_of_date: date,
    decision_time: datetime,
    sector_rotation: SectorRotationLeaderboard,
) -> dict[str, IndustryMembershipRecord]:
    _require_membership_envelope(
        memberships,
        expected_symbols=expected_symbols,
        decision_time=decision_time,
        sector_rotation=sector_rotation,
    )
    output: dict[str, IndustryMembershipRecord] = {}
    valid_codes = {item.industry_code for item in sector_rotation.sectors}
    for record in memberships:
        if not record.is_effective_on(as_of_date):
            continue
        if record.symbol in output:
            raise StockDiscoveryIntegrityError("multiple effective memberships for symbol")
        if record.industry_code not in valid_codes:
            raise StockDiscoveryIntegrityError(
                "effective membership has no matching sector diagnostic"
            )
        output[record.symbol] = record
    return output


def _build_core_maps(
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
) -> _CoreMaps:
    returns: dict[str, list[_ReturnObservation]] = {}
    seen_return_keys: set[tuple[str, date]] = set()
    for index, row in enumerate(adjusted_returns.table.to_pylist()):
        symbol = row.get("symbol")
        trade_date = row.get("trade_date")
        close = row.get("close_cny")
        factor = row.get("adjustment_factor")
        status = row.get("return_status")
        value = row.get("factor_adjusted_close_return")
        if (
            type(symbol) is not str
            or type(trade_date) is not date
            or type(close) is not Decimal
            or type(factor) is not Decimal
        ):
            raise StockDiscoveryIntegrityError(f"adjusted return row {index} is invalid")
        key = (symbol, trade_date)
        if key in seen_return_keys:
            raise StockDiscoveryIntegrityError("duplicate adjusted return symbol/date")
        seen_return_keys.add(key)
        adjusted_price = _finite(close * factor, name="adjusted price")
        daily_return: Decimal | None = None
        if status == AdjustedReturnStatus.OK.value:
            if type(value) is not Decimal or value <= -_ONE:
                raise StockDiscoveryIntegrityError("usable adjusted return is invalid")
            daily_return = _finite(value, name="adjusted return")
        elif status != AdjustedReturnStatus.NO_PREVIOUS_INPUT_BAR.value or value is not None:
            raise StockDiscoveryIntegrityError("adjusted return status/value mismatch")
        returns.setdefault(symbol, []).append(
            _ReturnObservation(trade_date, adjusted_price, daily_return)
        )
    frozen_returns = {
        symbol: tuple(sorted(values, key=lambda item: item.trade_date))
        for symbol, values in returns.items()
    }
    amounts = _decimal_map(daily_bars, "amount_cny", allow_none=False)
    turnover = _decimal_map(daily_indicators, "turnover_rate_pct", allow_none=True)
    observed_dates = tuple(
        sorted(
            {
                item.trade_date
                for values in frozen_returns.values()
                for item in values
                if item.daily_return is not None
            }
        )
    )
    return _CoreMaps(
        returns=frozen_returns,
        amounts=amounts,
        turnover=turnover,
        observed_market_dates=observed_dates,
    )


def _decimal_map(
    feature_input: MarketFeatureInput,
    column: str,
    *,
    allow_none: bool,
) -> dict[str, dict[date, Decimal]]:
    output: dict[str, dict[date, Decimal]] = {}
    rows = feature_input.table.select(["symbol", "trade_date", column]).to_pylist()
    for index, row in enumerate(rows):
        symbol = row.get("symbol")
        trade_date = row.get("trade_date")
        value = row.get(column)
        if type(symbol) is not str or type(trade_date) is not date:
            raise StockDiscoveryIntegrityError(f"{column} row {index} is invalid")
        if value is None and allow_none:
            continue
        if type(value) is not Decimal or value < _ZERO:
            raise StockDiscoveryIntegrityError(f"{column} row {index} is invalid")
        if trade_date in output.setdefault(symbol, {}):
            raise StockDiscoveryIntegrityError(f"duplicate {column} symbol/date")
        output[symbol][trade_date] = _finite(value, name=column)
    return output


def _score_symbol(
    *,
    record: SecurityMasterRecord,
    as_of_date: date,
    universe_trade_date: date,
    maps: _CoreMaps,
    membership: IndustryMembershipRecord | None,
    sector_by_code: Mapping[str, SectorDiagnostic],
    eligibility: StockEligibilityEvidence | None,
    optional_by_component: Mapping[StockComponentName, OptionalStockEvidence],
    policy: StockDiscoveryPolicy,
    input_quality: QualityStatus,
) -> _ScoredCandidate:
    observations = maps.returns.get(record.symbol, ())
    usable = tuple(item for item in observations if item.daily_return is not None)
    amounts = maps.amounts.get(record.symbol, {})
    turnovers = maps.turnover.get(record.symbol, {})
    latest_return = any(item.trade_date == as_of_date for item in usable)
    latest_coverage = Decimal(
        sum(
            (
                latest_return,
                as_of_date in amounts,
                as_of_date in turnovers,
            )
        )
    ) / Decimal(3)
    hard_filter = _hard_filter_diagnostic(
        record=record,
        universe_trade_date=universe_trade_date,
        usable_return_count=len(usable),
        latest_ok_return_present=latest_return,
        latest_daily_bar_amount_present=as_of_date in amounts,
        latest_turnover_rate_present=as_of_date in turnovers,
        amounts=amounts,
        observed_market_dates=maps.observed_market_dates,
        membership=membership,
        eligibility=eligibility,
        policy=policy,
    )
    reasons = hard_filter.base_exclusion_reasons(policy)
    sector = None if membership is None else sector_by_code.get(membership.industry_code)
    horizons = _horizon_diagnostics(
        observations=usable,
        sector=sector,
        observed_market_dates=maps.observed_market_dates,
        policy=policy,
    )
    if len(horizons) != len(policy.horizons):
        reasons = _canonical_reasons((*reasons, StockExclusionReason.INCOMPLETE_HORIZON_COVERAGE))
    mandatory = _mandatory_components(
        observations=observations,
        usable=usable,
        amounts=amounts,
        turnovers=turnovers,
        observed_market_dates=maps.observed_market_dates,
        horizons=horizons,
        sector=sector,
        policy=policy,
    )
    optional = _optional_components(
        symbol=record.symbol,
        optional_by_component=optional_by_component,
        policy=policy,
    )
    components = _apply_effective_weights(
        (*mandatory, *optional),
        policy=policy,
    )
    available = tuple(
        item for item in components if item.available and item.effective_weight > _ZERO
    )
    weighted_before = (
        _q(sum((item.contribution for item in available), _ZERO), policy) if available else None
    )
    triggers, falling_knife_diagnostic = _falling_knife_triggers(
        horizons,
        amounts,
        usable,
        policy,
    )
    vetoed = len(triggers) >= policy.falling_knife.veto_trigger_count
    if vetoed:
        reasons = _canonical_reasons((*reasons, StockExclusionReason.FALLING_KNIFE_VETO))
    final_score = weighted_before
    capped = bool(triggers and final_score is not None)
    if capped:
        final_score = min(cast(Decimal, final_score), policy.falling_knife.score_cap)

    if not all(item.available for item in components[:4]):
        reasons = _canonical_reasons(
            (*reasons, StockExclusionReason.MANDATORY_COMPONENT_UNAVAILABLE)
        )

    optional_quality = tuple(
        item.quality_status
        for item in optional_by_component.values()
        if item.status is EvidenceAvailability.AVAILABLE
        and any(value.symbol == record.symbol for value in item.values)
        and item.quality_status is not None
    )
    candidate_quality = _worst_quality(
        input_quality,
        eligibility.quality_status if eligibility is not None else QualityStatus.AMBER,
        *optional_quality,
    )
    if candidate_quality is QualityStatus.RED:
        reasons = _canonical_reasons((*reasons, StockExclusionReason.INPUT_QUALITY_RED))
    history_coverage = _clamp01(
        Decimal(len(usable)) / Decimal(policy.hard_filters.minimum_history_sessions)
    )
    configured = policy.weights.as_mapping()
    component_availability = _clamp01(
        sum(
            (configured[item.component] for item in components if item.available),
            _ZERO,
        )
    )
    quality_factor = {
        QualityStatus.GREEN: _ONE,
        QualityStatus.AMBER: policy.confidence.quality_amber_multiplier,
        QualityStatus.RED: _ZERO,
    }[candidate_quality]
    history_coverage = _q(history_coverage, policy)
    latest_coverage = _q(latest_coverage, policy)
    component_availability = _q(component_availability, policy)
    quality_factor = _q(quality_factor, policy)
    coverage = (history_coverage + latest_coverage) / _TWO
    confidence_composite = _q(
        coverage * policy.confidence.coverage_weight
        + component_availability * policy.confidence.component_availability_weight
        + quality_factor * policy.confidence.quality_weight,
        policy,
    )
    confidence = StockCandidateConfidence(
        usable_return_observation_count=len(usable),
        latest_ok_adjusted_return_present=latest_return,
        latest_daily_bar_amount_present=as_of_date in amounts,
        latest_turnover_rate_present=as_of_date in turnovers,
        history_coverage=history_coverage,
        latest_data_coverage=latest_coverage,
        component_availability=component_availability,
        quality_factor=quality_factor,
        composite=_clamp01(confidence_composite),
    )
    warnings: set[str] = set()
    warnings.update(item.warning for item in components if item.warning is not None)
    if (
        eligibility is not None
        and eligibility.suspension_clearance is ClearanceState.UNKNOWN
    ):
        warnings.add("LATEST_OBSERVED_SUSPENSION_CLEARANCE_UNATTESTED")
    if candidate_quality is QualityStatus.AMBER:
        warnings.add("CANDIDATE_INPUT_QUALITY_AMBER")
    elif candidate_quality is QualityStatus.RED:
        warnings.add("CANDIDATE_INPUT_QUALITY_RED")
    if triggers:
        warnings.add("FALLING_KNIFE_RISK_DETECTED")
    if latest_coverage < policy.hard_filters.minimum_latest_data_coverage:
        warnings.add("LATEST_DATA_COVERAGE_BELOW_POLICY")
    return _ScoredCandidate(
        symbol=record.symbol,
        industry_code=None if membership is None else membership.industry_code,
        industry_name=None if membership is None else membership.industry_name,
        hard_filter=hard_filter,
        exclusion_reasons=reasons,
        weighted_score_before_cap=weighted_before,
        score=None if weighted_before is None else _q(cast(Decimal, final_score), policy),
        falling_knife_triggers=triggers,
        falling_knife_diagnostic=falling_knife_diagnostic,
        falling_knife_capped=capped,
        horizons=horizons,
        components=components,
        confidence=confidence,
        quality_status=candidate_quality,
        warnings=tuple(sorted(warnings)),
    )


def _hard_filter_diagnostic(
    *,
    record: SecurityMasterRecord,
    universe_trade_date: date,
    usable_return_count: int,
    latest_ok_return_present: bool,
    latest_daily_bar_amount_present: bool,
    latest_turnover_rate_present: bool,
    amounts: Mapping[date, Decimal],
    observed_market_dates: tuple[date, ...],
    membership: IndustryMembershipRecord | None,
    eligibility: StockEligibilityEvidence | None,
    policy: StockDiscoveryPolicy,
) -> StockHardFilterDiagnostic:
    hard = policy.hard_filters
    recent_market_dates = observed_market_dates[-hard.recent_activity_window_observed_dates :]
    recent_bar_observations = sum(item in amounts for item in recent_market_dates)
    liquidity_dates = observed_market_dates[-hard.liquidity_window_sessions :]
    recent_amounts = tuple(amounts[item] for item in liquidity_dates if item in amounts)
    return StockHardFilterDiagnostic(
        universe_trade_date=universe_trade_date,
        listing_status=record.listing_status,
        record_effective_on_universe_trade_date=record.is_effective_on(
            universe_trade_date
        ),
        legally_listed_on_universe_trade_date=record.is_legally_listed_on(
            universe_trade_date
        ),
        exchange=record.exchange,
        board=record.board,
        listing_age_calendar_days=(universe_trade_date - record.list_date).days,
        risk_warning_status=record.risk_warning_status,
        usable_return_observation_count=usable_return_count,
        recent_activity_observed_date_count=len(recent_market_dates),
        recent_bar_observation_count=recent_bar_observations,
        liquidity_observed_date_count=len(liquidity_dates),
        liquidity_amount_observation_count=len(recent_amounts),
        median_amount_cny=None if not recent_amounts else _median(recent_amounts),
        latest_ok_adjusted_return_present=latest_ok_return_present,
        latest_daily_bar_amount_present=latest_daily_bar_amount_present,
        latest_turnover_rate_present=latest_turnover_rate_present,
        industry_membership_present=membership is not None,
        eligibility_evidence_present=eligibility is not None,
        suspension_clearance=(
            None if eligibility is None else eligibility.suspension_clearance
        ),
        corporate_action_clearance=(
            None if eligibility is None else eligibility.corporate_action_clearance
        ),
        price_limit_state=None if eligibility is None else eligibility.price_limit_state,
        eligibility_quality_status=(
            None if eligibility is None else eligibility.quality_status
        ),
    )


def _hard_filter_reasons(
    *,
    record: SecurityMasterRecord,
    universe_trade_date: date,
    usable_return_count: int,
    latest_ok_return_present: bool,
    latest_daily_bar_amount_present: bool,
    latest_turnover_rate_present: bool,
    amounts: Mapping[date, Decimal],
    observed_market_dates: tuple[date, ...],
    membership: IndustryMembershipRecord | None,
    eligibility: StockEligibilityEvidence | None,
    policy: StockDiscoveryPolicy,
) -> tuple[StockExclusionReason, ...]:
    """Compatibility helper used by focused tests; production retains diagnostics."""

    return _hard_filter_diagnostic(
        record=record,
        universe_trade_date=universe_trade_date,
        usable_return_count=usable_return_count,
        latest_ok_return_present=latest_ok_return_present,
        latest_daily_bar_amount_present=latest_daily_bar_amount_present,
        latest_turnover_rate_present=latest_turnover_rate_present,
        amounts=amounts,
        observed_market_dates=observed_market_dates,
        membership=membership,
        eligibility=eligibility,
        policy=policy,
    ).base_exclusion_reasons(policy)


def _horizon_diagnostics(
    *,
    observations: tuple[_ReturnObservation, ...],
    sector: SectorDiagnostic | None,
    observed_market_dates: tuple[date, ...],
    policy: StockDiscoveryPolicy,
) -> tuple[StockHorizonDiagnostic, ...]:
    if sector is None:
        return ()
    by_sessions = {item.sessions: item for item in sector.horizons}
    output: list[StockHorizonDiagnostic] = []
    for sessions, configured_weight in zip(
        policy.horizons,
        policy.horizon_weights,
        strict=True,
    ):
        if len(observed_market_dates) < sessions:
            return ()
        window_dates = observed_market_dates[-sessions:]
        by_date = {item.trade_date: item for item in observations}
        if any(item not in by_date for item in window_dates):
            return ()
        window = tuple(by_date[item] for item in window_dates)
        sector_horizon = by_sessions[sessions]
        if (
            sector_horizon.observed_start_date != window[0].trade_date
            or sector_horizon.observed_end_date != window[-1].trade_date
        ):
            raise StockDiscoveryIntegrityError(
                "sector and stock observed horizon dates do not match"
            )
        stock_return = _compound(tuple(cast(Decimal, item.daily_return) for item in window))
        output.append(
            StockHorizonDiagnostic(
                sessions=sessions,
                observed_start_date=window[0].trade_date,
                observed_end_date=window[-1].trade_date,
                configured_weight=configured_weight,
                stock_return=stock_return,
                market_return=sector_horizon.benchmark_return,
                sector_return=sector_horizon.sector_return,
                market_excess_return=stock_return - sector_horizon.benchmark_return,
                sector_excess_return=stock_return - sector_horizon.sector_return,
            )
        )
    return tuple(output)


def _mandatory_components(
    *,
    observations: tuple[_ReturnObservation, ...],
    usable: tuple[_ReturnObservation, ...],
    amounts: Mapping[date, Decimal],
    turnovers: Mapping[date, Decimal],
    observed_market_dates: tuple[date, ...],
    horizons: tuple[StockHorizonDiagnostic, ...],
    sector: SectorDiagnostic | None,
    policy: StockDiscoveryPolicy,
) -> tuple[StockComponentDiagnostic, ...]:
    configured = policy.weights.as_mapping()
    if not horizons or sector is None:
        relative_strength = _unavailable_component(
            StockComponentName.RELATIVE_STRENGTH,
            configured[StockComponentName.RELATIVE_STRENGTH],
            "RELATIVE_STRENGTH_HISTORY_OR_SECTOR_UNAVAILABLE",
        )
    else:
        market_rs = sum(
            (row.market_excess_return * row.configured_weight for row in horizons),
            _ZERO,
        )
        sector_rs = sum(
            (row.sector_excess_return * row.configured_weight for row in horizons),
            _ZERO,
        )
        raw = (
            market_rs * policy.formula.relative_strength_market_weight
            + sector_rs * policy.formula.relative_strength_sector_weight
        )
        normalized = _to_opportunity_score(raw / policy.normalization.relative_strength_scale)
        relative_strength = _component(
            StockComponentName.RELATIVE_STRENGTH,
            raw,
            normalized,
            configured[StockComponentName.RELATIVE_STRENGTH],
            (
                StockMetric(name="weighted_market_excess_return", value=market_rs),
                StockMetric(name="weighted_sector_excess_return", value=sector_rs),
            ),
        )

    prices = tuple(item.adjusted_price for item in observations)
    short = policy.horizons[0]
    medium = policy.horizons[1]
    if len(prices) < max(medium * 2, policy.horizons[-1]):
        trend = _unavailable_component(
            StockComponentName.TREND_AND_STRUCTURE,
            configured[StockComponentName.TREND_AND_STRUCTURE],
            "TREND_HISTORY_UNAVAILABLE",
        )
        structural = _unavailable_component(
            StockComponentName.STRUCTURAL_LOW,
            configured[StockComponentName.STRUCTURAL_LOW],
            "STRUCTURAL_LOW_HISTORY_UNAVAILABLE",
        )
    else:
        short_recent = _mean(prices[-short:])
        short_prior = _mean(prices[-(2 * short) : -short])
        medium_recent = _mean(prices[-medium:])
        medium_prior = _mean(prices[-(2 * medium) : -medium])
        short_slope = short_recent / short_prior - _ONE
        medium_slope = medium_recent / medium_prior - _ONE
        short_signal = _clamp_signed(short_slope / policy.normalization.trend_slope_scale)
        medium_signal = _clamp_signed(medium_slope / policy.normalization.trend_slope_scale)
        latest_price = prices[-1]
        reclaim = _ONE if latest_price >= short_recent >= medium_recent else -_ONE
        higher_low = (
            _ONE if min(prices[-(short // 2) :]) >= min(prices[-short : -(short // 2)]) else -_ONE
        )
        trend_signal = (
            short_signal * policy.formula.trend_short_slope_weight
            + medium_signal * policy.formula.trend_medium_slope_weight
            + reclaim * policy.formula.trend_reclaim_weight
            + higher_low * policy.formula.trend_higher_low_weight
        )
        trend = _component(
            StockComponentName.TREND_AND_STRUCTURE,
            trend_signal,
            _to_opportunity_score(trend_signal),
            configured[StockComponentName.TREND_AND_STRUCTURE],
            (
                StockMetric(name="higher_low_signal", value=higher_low),
                StockMetric(name="medium_ma_slope", value=medium_slope),
                StockMetric(name="reclaim_signal", value=reclaim),
                StockMetric(name="short_ma_slope", value=short_slope),
            ),
        )
        long_prices = prices[-policy.horizons[-1] :]
        price_min = min(long_prices)
        price_max = max(long_prices)
        location = (
            _ZERO
            if price_max == price_min
            else (latest_price - price_min) / (price_max - price_min)
        )
        location_signal = _clamp_signed(
            _ONE
            - _TWO
            * abs(location - policy.normalization.structural_low_location_target)
            / policy.normalization.structural_low_location_width
        )
        recent_returns = tuple(cast(Decimal, item.daily_return) for item in usable[-short:])
        baseline_returns = tuple(cast(Decimal, item.daily_return) for item in usable[-medium:])
        recent_vol = _standard_deviation(recent_returns)
        baseline_vol = _standard_deviation(baseline_returns)
        vol_ratio = _ZERO if baseline_vol == _ZERO else recent_vol / baseline_vol
        base_signal = _clamp_signed(_ONE - vol_ratio / policy.normalization.volatility_ratio_scale)
        short_return = _compound(
            tuple(cast(Decimal, item.daily_return) for item in usable[-short:])
        )
        medium_return = _compound(
            tuple(cast(Decimal, item.daily_return) for item in usable[-medium:])
        )
        medium_scaled = medium_return * Decimal(short) / Decimal(medium)
        stabilization_raw = short_return - medium_scaled
        stabilization_signal = _clamp_signed(
            stabilization_raw / policy.normalization.relative_strength_scale
        )
        structural_signal = (
            location_signal * policy.formula.structural_location_weight
            + base_signal * policy.formula.structural_base_weight
            + stabilization_signal * policy.formula.structural_stabilization_weight
        )
        structural = _component(
            StockComponentName.STRUCTURAL_LOW,
            structural_signal,
            _to_opportunity_score(structural_signal),
            configured[StockComponentName.STRUCTURAL_LOW],
            (
                StockMetric(name="price_range_location", value=location),
                StockMetric(name="recent_to_baseline_volatility_ratio", value=vol_ratio),
                StockMetric(name="stabilization_return_spread", value=stabilization_raw),
            ),
        )

    window_dates = observed_market_dates[-policy.hard_filters.liquidity_window_sessions :]
    return_by_date = {item.trade_date: cast(Decimal, item.daily_return) for item in usable}
    if len(window_dates) < policy.hard_filters.liquidity_window_sessions or any(
        item not in amounts or item not in turnovers or item not in return_by_date
        for item in window_dates
    ):
        volume = _unavailable_component(
            StockComponentName.VOLUME_QUALITY,
            configured[StockComponentName.VOLUME_QUALITY],
            "VOLUME_QUALITY_HISTORY_UNAVAILABLE",
        )
    else:
        up_amount = sum(
            (amounts[item] for item in window_dates if return_by_date[item] > _ZERO),
            _ZERO,
        )
        down_amount = sum(
            (amounts[item] for item in window_dates if return_by_date[item] < _ZERO),
            _ZERO,
        )
        amount_total = up_amount + down_amount
        up_down_signal = (
            _ZERO if amount_total == _ZERO else (up_amount - down_amount) / amount_total
        )
        recent_count = max(1, len(window_dates) // 4)
        recent_turnover = _mean(tuple(turnovers[item] for item in window_dates[-recent_count:]))
        prior_turnover = _mean(tuple(turnovers[item] for item in window_dates[:-recent_count]))
        turnover_total = recent_turnover + prior_turnover
        turnover_expansion = (
            _ZERO
            if turnover_total == _ZERO
            else (recent_turnover - prior_turnover) / turnover_total
        )
        turnover_signal = _clamp_signed(
            turnover_expansion / policy.normalization.volume_expansion_scale
        )
        volume_signal = (
            up_down_signal * policy.formula.volume_up_down_weight
            + turnover_signal * policy.formula.volume_turnover_weight
        )
        volume = _component(
            StockComponentName.VOLUME_QUALITY,
            volume_signal,
            _to_opportunity_score(volume_signal),
            configured[StockComponentName.VOLUME_QUALITY],
            (
                StockMetric(name="down_amount_cny", value=down_amount),
                StockMetric(name="turnover_symmetric_expansion", value=turnover_expansion),
                StockMetric(name="up_amount_cny", value=up_amount),
            ),
        )
    return (relative_strength, trend, structural, volume)


def _optional_components(
    *,
    symbol: str,
    optional_by_component: Mapping[StockComponentName, OptionalStockEvidence],
    policy: StockDiscoveryPolicy,
) -> tuple[StockComponentDiagnostic, ...]:
    configured = policy.weights.as_mapping()
    output: list[StockComponentDiagnostic] = []
    for component in _OPTIONAL_COMPONENTS:
        evidence = optional_by_component[component]
        warning_prefix = component.value.upper()
        values = {item.symbol: item.score for item in evidence.values}
        if evidence.status is EvidenceAvailability.UNAVAILABLE:
            output.append(
                _unavailable_component(
                    component,
                    configured[component],
                    cast(str, evidence.unavailable_reason),
                )
            )
        elif evidence.quality_status is QualityStatus.RED:
            output.append(
                _unavailable_component(
                    component,
                    configured[component],
                    f"{warning_prefix}_QUALITY_RED",
                    evidence_quality_status=(
                        QualityStatus.RED if symbol in values else None
                    ),
                )
            )
        elif symbol not in values:
            output.append(
                _unavailable_component(
                    component,
                    configured[component],
                    f"{warning_prefix}_MISSING_FOR_SYMBOL",
                )
            )
        else:
            raw = values[symbol]
            output.append(
                _component(
                    component,
                    raw,
                    _to_opportunity_score(raw),
                    configured[component],
                    (StockMetric(name="pit_evidence_score", value=raw),),
                    evidence_quality_status=cast(QualityStatus, evidence.quality_status),
                )
            )
    return tuple(output)


def _apply_effective_weights(
    components: tuple[StockComponentDiagnostic, ...],
    *,
    policy: StockDiscoveryPolicy,
) -> tuple[StockComponentDiagnostic, ...]:
    positive = tuple(
        item for item in components if item.available and item.configured_weight > _ZERO
    )
    if not positive:
        return components
    denominator = sum((item.configured_weight for item in positive), _ZERO)
    weights: dict[StockComponentName, Decimal] = {}
    for item in positive:
        weights[item.component] = _q(item.configured_weight / denominator, policy)
    target = positive[-1].component
    weights[target] += _ONE - sum(weights.values(), _ZERO)
    contributions: dict[StockComponentName, Decimal] = {}
    by_name = {item.component: item for item in components}
    for item in positive:
        normalized = cast(Decimal, item.normalized_value)
        contributions[item.component] = _q(normalized * weights[item.component], policy)
    expected_score = _q(
        sum(
            (
                cast(Decimal, by_name[item.component].normalized_value) * weights[item.component]
                for item in positive
            ),
            _ZERO,
        ),
        policy,
    )
    contributions[target] += expected_score - sum(contributions.values(), _ZERO)
    return tuple(
        item.model_copy(
            update={
                "effective_weight": weights.get(item.component, _ZERO),
                "contribution": contributions.get(item.component, _ZERO),
            }
        )
        for item in components
    )


def _falling_knife_triggers(
    horizons: tuple[StockHorizonDiagnostic, ...],
    amounts: Mapping[date, Decimal],
    usable: tuple[_ReturnObservation, ...],
    policy: StockDiscoveryPolicy,
) -> tuple[tuple[FallingKnifeTrigger, ...], StockFallingKnifeDiagnostic]:
    if len(horizons) != len(policy.horizons):
        return (), StockFallingKnifeDiagnostic(
            return_acceleration=None,
            up_amount_cny=None,
            down_amount_cny=None,
        )
    triggers: set[FallingKnifeTrigger] = set()
    short = horizons[0]
    medium = horizons[1]
    long = horizons[-1]
    if long.stock_return <= policy.falling_knife.long_return_ceiling:
        triggers.add(FallingKnifeTrigger.LONG_RETURN_DRAWDOWN)
    short_daily = tuple(cast(Decimal, item.daily_return) for item in usable[-short.sessions :])
    preceding_daily = tuple(
        cast(Decimal, item.daily_return) for item in usable[-medium.sessions : -short.sessions]
    )
    acceleration = (
        _ZERO
        if not short_daily or not preceding_daily
        else _mean(short_daily) - _mean(preceding_daily)
    )
    if acceleration <= policy.falling_knife.acceleration_ceiling:
        triggers.add(FallingKnifeTrigger.NEGATIVE_ACCELERATION)
    relevant = usable[-policy.hard_filters.liquidity_window_sessions :]
    up_amount: Decimal | None = None
    down_amount: Decimal | None = None
    if relevant and all(item.trade_date in amounts for item in relevant):
        up_amount = sum(
            (
                amounts[item.trade_date]
                for item in relevant
                if cast(Decimal, item.daily_return) > _ZERO
            ),
            _ZERO,
        )
        down_amount = sum(
            (
                amounts[item.trade_date]
                for item in relevant
                if cast(Decimal, item.daily_return) < _ZERO
            ),
            _ZERO,
        )
        if (up_amount == _ZERO and down_amount > _ZERO) or (
            up_amount > _ZERO
            and down_amount / up_amount >= policy.falling_knife.down_volume_ratio_floor
        ):
            triggers.add(FallingKnifeTrigger.DECLINE_VOLUME_EXPANSION)
    if (
        long.sector_return < _ZERO
        and long.sector_excess_return <= policy.falling_knife.sector_declining_stock_rs_ceiling
    ):
        triggers.add(FallingKnifeTrigger.DECLINING_SECTOR_WITHOUT_RS)
    return (
        tuple(item for item in FallingKnifeTrigger if item in triggers),
        StockFallingKnifeDiagnostic(
            return_acceleration=acceleration,
            up_amount_cny=up_amount,
            down_amount_cny=down_amount,
        ),
    )


def _component(
    component: StockComponentName,
    raw: Decimal,
    normalized: Decimal,
    configured_weight: Decimal,
    metrics: tuple[StockMetric, ...],
    *,
    evidence_quality_status: QualityStatus | None = None,
) -> StockComponentDiagnostic:
    return StockComponentDiagnostic(
        component=component,
        available=True,
        raw_value=_finite(raw, name=f"{component.value} raw"),
        normalized_value=_clamp01(normalized),
        configured_weight=configured_weight,
        effective_weight=_ZERO,
        contribution=_ZERO,
        evidence_quality_status=evidence_quality_status,
        metrics=tuple(sorted(metrics, key=lambda item: item.name)),
        warning=None,
    )


def _unavailable_component(
    component: StockComponentName,
    configured_weight: Decimal,
    warning: str,
    *,
    evidence_quality_status: QualityStatus | None = None,
) -> StockComponentDiagnostic:
    return StockComponentDiagnostic(
        component=component,
        available=False,
        raw_value=None,
        normalized_value=None,
        configured_weight=configured_weight,
        effective_weight=_ZERO,
        contribution=_ZERO,
        evidence_quality_status=evidence_quality_status,
        metrics=(),
        warning=warning,
    )


def _candidate_contract(item: _ScoredCandidate, *, rank: int | None) -> StockCandidate:
    return StockCandidate(
        symbol=item.symbol,
        industry_code=item.industry_code,
        industry_name=item.industry_name,
        hard_filter=item.hard_filter,
        eligible=not item.exclusion_reasons,
        exclusion_reasons=item.exclusion_reasons,
        rank=rank,
        weighted_score_before_cap=item.weighted_score_before_cap,
        score=item.score,
        falling_knife_triggers=item.falling_knife_triggers,
        falling_knife_diagnostic=item.falling_knife_diagnostic,
        falling_knife_vetoed=StockExclusionReason.FALLING_KNIFE_VETO in item.exclusion_reasons,
        falling_knife_capped=item.falling_knife_capped,
        horizons=item.horizons,
        components=item.components,
        confidence=item.confidence,
        quality_status=item.quality_status,
        warnings=item.warnings,
    )


def _result_warnings(
    *,
    expected_universe: ExpectedUniverseSnapshot,
    candidates: tuple[StockCandidate, ...],
    quality_status: QualityStatus,
) -> tuple[str, ...]:
    warnings = {
        "CURRENT_UNIVERSE_HISTORICAL_COVERAGE_UNATTESTED",
        "EXECUTION_SESSION_TRADABILITY_UNATTESTED",
        "HISTORICAL_SESSION_CALENDAR_UNATTESTED",
        "LATEST_DATA_COVERAGE_IS_THREE_FIELD_PRESENCE_RATIO",
        "LISTING_AGE_USES_CALENDAR_DAYS",
        "RESEARCH_ONLY_NON_EXECUTION",
    }
    if expected_universe.coverage_status is not UniverseCoverageStatus.FULL_A_SHARE:
        warnings.add("UNIVERSE_NOT_FULL_A_SHARE")
    for candidate in candidates:
        warnings.update(candidate.warnings)
        if candidate.hard_filter.corporate_action_clearance is ClearanceState.UNKNOWN:
            warnings.add("CORPORATE_ACTION_CLEARANCE_UNATTESTED")
        if candidate.hard_filter.price_limit_state is PriceLimitState.UNKNOWN:
            warnings.add("PRICE_LIMIT_CLEARANCE_UNATTESTED")
    if quality_status is QualityStatus.AMBER:
        warnings.add("INPUT_QUALITY_AMBER")
    elif quality_status is QualityStatus.RED:
        warnings.add("INPUT_QUALITY_RED")
    return tuple(sorted(warnings))


def _lineage(
    *,
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    sector_rotation: SectorRotationLeaderboard,
    memberships: tuple[IndustryMembershipRecord, ...],
    eligibility: tuple[StockEligibilityEvidence, ...],
    optional_evidence: tuple[OptionalStockEvidence, ...],
) -> StockDiscoveryLineage:
    return StockDiscoveryLineage(
        input_snapshot_id=sector_rotation.input_snapshot_id,
        decision_snapshot_reference_path=(sector_rotation.lineage.decision_snapshot_reference_path),
        decision_snapshot_reference_sha256=(
            sector_rotation.lineage.decision_snapshot_reference_sha256
        ),
        expected_universe_hash=expected_universe.universe_hash,
        expected_universe_count=expected_universe.universe_count,
        expected_universe_symbols=expected_universe.symbols,
        adjusted_return_policy_version=adjusted_returns.policy_version,
        adjusted_returns_content_sha256=_content_hash(
            "stock-discovery-adjusted-return-projection.v1",
            adjusted_returns.table.to_pylist(),
        ),
        daily_bars_content_sha256=_content_hash(
            "stock-discovery-daily-bar-projection.v1",
            daily_bars.table.to_pylist(),
        ),
        daily_indicators_content_sha256=_content_hash(
            "stock-discovery-daily-indicator-projection.v1",
            daily_indicators.table.to_pylist(),
        ),
        sector_leaderboard_id=sector_rotation.leaderboard_id,
        sector_policy_sha256=sector_rotation.policy_sha256,
        sector_lineage_sha256=_content_hash(
            "stock-discovery-sector-lineage.v1",
            sector_rotation.lineage,
        ),
        membership_content_sha256=_content_hash(
            "stock-discovery-membership-projection.v1",
            memberships,
        ),
        eligibility_evidence_sha256=_content_hash(
            "stock-discovery-eligibility-evidence.v1",
            eligibility,
        ),
        optional_evidence_sha256=_content_hash(
            "stock-discovery-optional-evidence.v1",
            optional_evidence,
        ),
    )


def _require_same_daily_bar_lineage(
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
) -> None:
    left = _closed_attestation(adjusted_returns.daily_bar_attestation)
    right = _closed_attestation(daily_bars.attestation)
    fields = (
        "dataset",
        "canonical_schema_fingerprint",
        "commit_created_at",
        "decision_time",
        "projected_row_count",
        "effective_quality_status",
        "reference",
        "dataset_version",
        "dataset_content_hash",
    )
    if (
        tuple(getattr(left, item) for item in fields)
        != tuple(getattr(right, item) for item in fields)
        or left.canonical_schema_fingerprint != DAILY_BAR_SPEC.schema_fingerprint
    ):
        raise StockDiscoveryIntegrityError("daily-bar lineage differs from adjusted-return lineage")
    if left.dataset is not DatasetName.DAILY_BAR:
        raise StockDiscoveryIntegrityError("daily-bar attestation dataset mismatch")


def _require_attestation_dataset(
    value: MarketCatalogAttestation,
    *,
    dataset: DatasetName,
    schema_fingerprint: str,
) -> None:
    closed = _closed_attestation(value)
    if closed.dataset is not dataset or closed.canonical_schema_fingerprint != schema_fingerprint:
        raise StockDiscoveryIntegrityError("market attestation dataset/schema mismatch")


def _require_attestation_matches_sector_head(
    value: MarketCatalogAttestation,
    head: MarketHeadLineage,
) -> None:
    closed = _closed_attestation(value)
    reference = closed.reference
    try:
        observed = (
            closed.dataset,
            reference.path,
            reference.sha256,
            closed.dataset_version,
            closed.dataset_content_hash,
            closed.canonical_schema_fingerprint,
            closed.commit_created_at,
            closed.decision_time,
            closed.effective_quality_status,
        )
        expected = (
            head.dataset,
            head.manifest_path,
            head.manifest_sha256,
            head.dataset_version,
            head.dataset_content_hash,
            head.canonical_schema_fingerprint,
            head.commit_created_at,
            head.decision_time,
            head.effective_quality,
        )
    except AttributeError as error:
        raise StockDiscoveryIntegrityError("sector market-head lineage is incomplete") from error
    if observed != expected:
        raise StockDiscoveryIntegrityError(
            "market input head identity differs from sector leaderboard"
        )


def _closed_attestation(value: MarketCatalogAttestation) -> _ClosedMarketAttestation:
    if not all(
        hasattr(value, name) for name in ("reference", "dataset_version", "dataset_content_hash")
    ):
        raise StockDiscoveryIntegrityError("market attestation lacks immutable head identity")
    return cast(_ClosedMarketAttestation, value)


def _canonical_reasons(
    values: tuple[StockExclusionReason, ...],
) -> tuple[StockExclusionReason, ...]:
    selected = set(values)
    return tuple(item for item in StockExclusionReason if item in selected)


def _worst_quality(*values: QualityStatus) -> QualityStatus:
    if not values:
        return QualityStatus.GREEN
    return max(values, key=_QUALITY_RANK.__getitem__)


def _compound(values: tuple[Decimal, ...]) -> Decimal:
    result = _ONE
    for value in values:
        result *= _ONE + value
    return _finite(result - _ONE, name="cumulative return")


def _mean(values: tuple[Decimal, ...]) -> Decimal:
    if not values:
        raise StockDiscoveryIntegrityError("mean requires observations")
    return sum(values, _ZERO) / Decimal(len(values))


def _median(values: tuple[Decimal, ...]) -> Decimal:
    if not values:
        raise StockDiscoveryIntegrityError("median requires observations")
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / _TWO


def _standard_deviation(values: tuple[Decimal, ...]) -> Decimal:
    if len(values) < 2:
        return _ZERO
    average = _mean(values)
    variance = sum(((item - average) ** 2 for item in values), _ZERO) / Decimal(len(values) - 1)
    try:
        return variance.sqrt()
    except DecimalException as error:  # pragma: no cover - defensive Decimal boundary
        raise StockDiscoveryIntegrityError("volatility calculation failed") from error


def _to_opportunity_score(signed_signal: Decimal) -> Decimal:
    return (_clamp_signed(signed_signal) + _ONE) / _TWO


def _clamp_signed(value: Decimal) -> Decimal:
    return min(_ONE, max(-_ONE, _finite(value, name="signed value")))


def _clamp01(value: Decimal) -> Decimal:
    return min(_ONE, max(_ZERO, _finite(value, name="unit value")))


def _q(value: Decimal, policy: StockDiscoveryPolicy) -> Decimal:
    try:
        return _finite(value, name="quantized value").quantize(
            policy.numeric_quantum,
            rounding=ROUND_HALF_EVEN,
        )
    except DecimalException as error:
        raise StockDiscoveryIntegrityError("score quantization failed") from error


def _finite(value: Decimal, *, name: str) -> Decimal:
    if type(value) is not Decimal or not value.is_finite():
        raise StockDiscoveryIntegrityError(f"{name} must be a finite Decimal")
    return value


def _required_score(item: _ScoredCandidate) -> Decimal:
    if item.score is None:  # pragma: no cover - filtered by caller
        raise StockDiscoveryIntegrityError("ranked candidate has no score")
    return item.score


__all__ = ["calculate_stock_discovery"]
