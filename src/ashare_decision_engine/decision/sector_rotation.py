"""Public facade for the deterministic point-in-time sector baseline."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.industry_membership import IndustryMembershipRecord
from ashare_decision_engine.data.industry_taxonomy import IndustryTaxonomyNode
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.decision._sector_rotation_calculation import (
    _calculate_raw_sectors,
    _finalize_sectors,
)
from ashare_decision_engine.decision._sector_rotation_contracts import (
    SECTOR_ROTATION_LEADERBOARD_FORMAT_VERSION,
    SECTOR_ROTATION_POLICY_FORMAT_VERSION,
    DatasetProjectionLineage,
    EvidenceProvenanceKind,
    MarketHeadLineage,
    OptionalEvidenceStatus,
    OptionalSectorEvidence,
    SectorComponentDiagnostic,
    SectorComponentName,
    SectorComponentWeights,
    SectorDiagnostic,
    SectorEvidenceValue,
    SectorHorizonDiagnostic,
    SectorRawComponentEvidence,
    SectorRotationLeaderboard,
    SectorRotationLineage,
    SectorRotationPolicy,
    SectorRotationReadiness,
    SectorStage,
    SectorStageEvidence,
)
from ashare_decision_engine.decision._sector_rotation_inputs import (
    _normalize_optional_evidence,
    _prepare_inputs,
    _resolve_membership_history,
    _validate_optional_scope,
)
from ashare_decision_engine.decision._sector_rotation_inputs import (
    _TrustedDecisionClosure as _TrustedDecisionClosure,
)
from ashare_decision_engine.decision._sector_rotation_inputs import (
    _validate_decision_closure as _validate_decision_closure,
)
from ashare_decision_engine.decision._sector_rotation_policy import (
    sector_rotation_policy_from_config,
)
from ashare_decision_engine.decision._sector_rotation_utils import (
    SectorRotationError,
    _aware_utc,
    _canonical_warning_code,
    _content_hash,
    _jsonable,
    _worst_quality,
)
from ashare_decision_engine.features.adjusted_returns import AdjustedDailyReturnBatch
from ashare_decision_engine.features.market_inputs import MarketFeatureInput
from ashare_decision_engine.storage.decision_snapshot import LoadedDecisionInputSnapshot
from ashare_decision_engine.storage.layout import LakeLayout


def build_sector_rotation_leaderboard(
    *,
    decision_time: datetime,
    layout: LakeLayout,
    decision_inputs: LoadedDecisionInputSnapshot,
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    optional_evidence: Iterable[OptionalSectorEvidence],
    policy: SectorRotationPolicy,
) -> SectorRotationLeaderboard:
    """Build the deterministic sector baseline from one exact as-of input closure."""

    normalized_decision_time = _aware_utc(decision_time, field_name="decision_time")
    if not isinstance(policy, SectorRotationPolicy):
        raise TypeError("policy must be a SectorRotationPolicy")

    closure = _validate_decision_closure(
        layout=layout,
        decision_inputs=decision_inputs,
        expected_universe=expected_universe,
        decision_time=normalized_decision_time,
        policy=policy,
    )
    evidence = _normalize_optional_evidence(optional_evidence, normalized_decision_time)
    prepared = _prepare_inputs(
        adjusted_returns=adjusted_returns,
        daily_bars=daily_bars,
        daily_indicators=daily_indicators,
        expected_symbols=closure.expected_universe.symbols,
        market_lineage=closure.lineage.market_heads,
        replay_market_tables=closure.market_tables,
        decision_time=normalized_decision_time,
        policy=policy,
    )
    projection = _resolve_membership_history(
        records=closure.memberships,
        nodes=closure.taxonomy_nodes,
        symbols=prepared.symbols,
        market_dates=tuple(sorted({key[1] for key in prepared.bar_rows})),
        observed_keys=frozenset(prepared.bar_rows),
        decision_time=normalized_decision_time,
        policy=policy,
    )
    optional_values, optional_quality, optional_warnings = _validate_optional_scope(
        evidence=evidence,
        projection=projection,
    )
    quality = _worst_quality(
        prepared.upstream_quality,
        optional_quality,
        closure.reference_quality,
    )
    mandatory_warnings = (
        "HISTORICAL_SESSION_CALENDAR_UNATTESTED",
        "HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED",
        *tuple(_canonical_warning_code(code) for code in closure.expected_universe.warning_codes),
    )
    raw_sectors = _calculate_raw_sectors(
        prepared=prepared,
        projection=projection,
        policy=policy,
    )
    sector_rows = _finalize_sectors(
        raw_sectors=raw_sectors,
        optional_evidence=evidence,
        optional_values=optional_values,
        quality=quality,
        global_degradation_warnings=mandatory_warnings,
        policy=policy,
    )
    warnings = [*optional_warnings, *mandatory_warnings]
    if quality is QualityStatus.AMBER:
        warnings.append("UPSTREAM_OR_OPTIONAL_QUALITY_AMBER")
    readiness = SectorRotationReadiness.DEGRADED

    policy_payload = policy.model_dump(mode="json")
    policy_sha256 = _content_hash("sector-rotation-policy.v1", policy_payload)
    input_fingerprint = _input_fingerprint(
        input_snapshot_id=closure.snapshot_id,
        adjusted_returns=adjusted_returns,
        daily_bars=daily_bars,
        daily_indicators=daily_indicators,
        memberships=closure.memberships,
        nodes=closure.taxonomy_nodes,
        evidence=evidence,
    )
    payload: dict[str, object] = {
        "format_version": SECTOR_ROTATION_LEADERBOARD_FORMAT_VERSION,
        "policy_version": policy.policy_version,
        "policy_sha256": policy_sha256,
        "input_snapshot_id": closure.snapshot_id,
        "input_fingerprint": input_fingerprint,
        "lineage": closure.lineage.model_dump(mode="json"),
        "decision_time": normalized_decision_time.isoformat().replace("+00:00", "Z"),
        "latest_market_date": prepared.latest_market_date.isoformat(),
        "taxonomy": policy.taxonomy,
        "taxonomy_version": policy.taxonomy_version,
        "industry_level": policy.industry_level,
        "benchmark_definition": "equal_weight_effective_universe_daily.v1",
        "usage_semantics": "diagnostic_only_not_order_or_execution_authority",
        "quality_status": quality.value,
        "readiness_status": readiness.value,
        "warnings": tuple(sorted(set(warnings))),
        "rank_tie_break": "score_desc,confidence_desc,industry_code_asc",
        "sectors": [item.model_dump(mode="json") for item in sector_rows],
    }
    leaderboard_id = _content_hash("sector-rotation-leaderboard.v1", payload)
    return SectorRotationLeaderboard.model_validate(
        {"leaderboard_id": leaderboard_id, **payload},
        strict=False,
    )


def _input_fingerprint(
    *,
    input_snapshot_id: str,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    memberships: tuple[IndustryMembershipRecord, ...],
    nodes: tuple[IndustryTaxonomyNode, ...],
    evidence: tuple[OptionalSectorEvidence, ...],
) -> str:
    payload = {
        "input_snapshot_id": input_snapshot_id,
        "adjusted_return_policy_version": adjusted_returns.policy_version,
        "adjusted_returns": _jsonable(adjusted_returns.table.to_pylist()),
        "daily_bars": _jsonable(daily_bars.table.to_pylist()),
        "daily_indicators": _jsonable(daily_indicators.table.to_pylist()),
        "memberships": [item.model_dump(mode="json") for item in memberships],
        "taxonomy_nodes": [item.model_dump(mode="json") for item in nodes],
        "optional_evidence": [item.model_dump(mode="json") for item in evidence],
    }
    return _content_hash("sector-rotation-input-closure.v1", payload)


__all__ = [
    "SECTOR_ROTATION_LEADERBOARD_FORMAT_VERSION",
    "SECTOR_ROTATION_POLICY_FORMAT_VERSION",
    "DatasetProjectionLineage",
    "EvidenceProvenanceKind",
    "MarketHeadLineage",
    "OptionalEvidenceStatus",
    "OptionalSectorEvidence",
    "SectorComponentDiagnostic",
    "SectorComponentName",
    "SectorComponentWeights",
    "SectorDiagnostic",
    "SectorEvidenceValue",
    "SectorHorizonDiagnostic",
    "SectorRawComponentEvidence",
    "SectorRotationError",
    "SectorRotationLeaderboard",
    "SectorRotationLineage",
    "SectorRotationPolicy",
    "SectorRotationReadiness",
    "SectorStage",
    "SectorStageEvidence",
    "build_sector_rotation_leaderboard",
    "sector_rotation_policy_from_config",
]
