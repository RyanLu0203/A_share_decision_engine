"""Storage-backed P4 market and sector baseline orchestration.

The lower-level regime and rotation calculators deliberately accept typed feature
inputs so they can be tested in isolation.  This module is the public trust
boundary for a historical run: scope, universe, market heads and industry
history are derived exclusively from one replayed P3 decision-input snapshot.
Callers cannot substitute a date, symbol list, table or manifest reference.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import InitVar, asdict, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final

import pyarrow as pa
from pydantic import TypeAdapter

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.decision_snapshot import (
    ProjectionScopeKind,
    SnapshotReadinessStatus,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.decision._market_regime_contracts import (
    _RESULT_FACTORY_TOKEN as _REGIME_RESULT_FACTORY_TOKEN,
)
from ashare_decision_engine.decision.market_regime import (
    MarketRegimePolicy,
    MarketRegimeResult,
    RegimeReadiness,
    calculate_market_regime,
    prior_regime_state,
)
from ashare_decision_engine.decision.sector_rotation import (
    OptionalEvidenceStatus,
    OptionalSectorEvidence,
    SectorComponentName,
    SectorRotationLeaderboard,
    SectorRotationPolicy,
    SectorRotationReadiness,
    build_sector_rotation_leaderboard,
)
from ashare_decision_engine.features.market_inputs import (
    MarketFeatureInput,
    load_market_feature_input,
)
from ashare_decision_engine.features.registered_returns import derive_registered_adjusted_returns
from ashare_decision_engine.storage.analytics_catalog import (
    MarketHeadBinding,
    open_verified_market_catalog,
)
from ashare_decision_engine.storage.decision_snapshot import (
    LoadedDecisionInputSnapshot,
    ReplayedProjection,
    load_decision_input_snapshot,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    canonical_market_table_content_hash,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

MARKET_SECTOR_BASELINE_FORMAT_VERSION: Final = "market-sector-baseline.v1"
MARKET_SECTOR_BASELINE_SEMANTICS: Final = (
    "research-diagnostic-only; no target weights, orders, or execution authority"
)

_MARKET_DATASETS: Final = (
    DatasetName.ADJUSTMENT_FACTOR,
    DatasetName.DAILY_BAR,
    DatasetName.DAILY_INDICATOR,
    DatasetName.SUSPENSION,
)
_FACTORY_TOKEN: Final = object()
_QUALITY_RANK: Final = {
    QualityStatus.GREEN: 0,
    QualityStatus.AMBER: 1,
    QualityStatus.RED: 2,
}
_REGIME_POLICY_ADAPTER: Final = TypeAdapter(MarketRegimePolicy)
_REGIME_RESULT_ADAPTER: Final = TypeAdapter(MarketRegimeResult)


class MarketSectorBaselineError(ValueError):
    """Raised when one P3 snapshot cannot support a trusted P4 calculation."""


class MarketSectorBaselineReadiness(StrEnum):
    """Operational readiness, separate from source-integrity verification."""

    READY = "READY"
    DEGRADED = "DEGRADED"


@dataclass(frozen=True, slots=True)
class MarketSectorBaselineResult:
    """Content-addressed P4 result bound to one exact P3 snapshot."""

    format_version: str
    baseline_id: str
    decision_snapshot_reference: ManifestRef
    decision_snapshot_id: str
    previous_baseline_id: str | None
    previous_decision_snapshot_reference: ManifestRef | None
    previous_decision_snapshot_id: str | None
    code_version: str
    decision_time: datetime
    market_start_date: date
    market_end_date: date
    input_quality_status: QualityStatus
    input_snapshot_readiness: SnapshotReadinessStatus
    readiness: MarketSectorBaselineReadiness
    historical_universe_coverage_attested: bool
    execution_authorized: bool
    semantics: str
    warnings: tuple[str, ...]
    regime_policy: MarketRegimePolicy
    sector_policy: SectorRotationPolicy
    regime: MarketRegimeResult
    sector_rotation: SectorRotationLeaderboard
    _factory_token: InitVar[object] = None

    def __post_init__(self, _factory_token: object) -> None:
        if _factory_token is not _FACTORY_TOKEN:
            raise MarketSectorBaselineError(
                "MarketSectorBaselineResult values must be created by "
                "build_market_sector_baseline()"
            )
        _require_baseline_integrity(self)

    def semantic_bytes(self) -> bytes:
        """Return deterministic bytes hashed into ``baseline_id``."""

        return _canonical_json_bytes(_semantic_payload(self))

    def require_integrity(self) -> None:
        """Re-run every construction invariant and nested content check."""

        _require_baseline_integrity(self)


def _require_baseline_integrity(result: MarketSectorBaselineResult) -> None:
    """Shared construction/runtime validator for the complete P4 envelope."""

    if result.format_version != MARKET_SECTOR_BASELINE_FORMAT_VERSION:
        raise MarketSectorBaselineError("unknown market-sector baseline format")
    _require_sha256(result.baseline_id, field_name="baseline_id")
    _require_sha256(result.decision_snapshot_id, field_name="decision_snapshot_id")
    previous_values = (
        result.previous_baseline_id,
        result.previous_decision_snapshot_reference,
        result.previous_decision_snapshot_id,
    )
    if any(value is None for value in previous_values) and any(
        value is not None for value in previous_values
    ):
        raise MarketSectorBaselineError("previous baseline lineage is incomplete")
    if result.previous_baseline_id is not None:
        _require_sha256(result.previous_baseline_id, field_name="previous_baseline_id")
        _require_sha256(
            result.previous_decision_snapshot_id,
            field_name="previous_decision_snapshot_id",
        )
        _strictly_validate_manifest_reference(
            result.previous_decision_snapshot_reference,
            field_name="previous decision snapshot reference",
        )
    if (
        type(result.code_version) is not str
        or not result.code_version
        or result.code_version != result.code_version.strip()
        or len(result.code_version) > 128
    ):
        raise MarketSectorBaselineError("code_version must be canonical nonblank text")
    _strictly_validate_manifest_reference(
        result.decision_snapshot_reference,
        field_name="decision snapshot reference",
    )
    normalized_time = _aware_utc(result.decision_time, field_name="decision_time")
    object.__setattr__(result, "decision_time", normalized_time)
    if (
        type(result.market_start_date) is not date
        or type(result.market_end_date) is not date
        or result.market_start_date > result.market_end_date
    ):
        raise MarketSectorBaselineError("market date scope is invalid")
    if type(result.input_quality_status) is not QualityStatus or (
        result.input_quality_status not in {QualityStatus.GREEN, QualityStatus.AMBER}
    ):
        raise MarketSectorBaselineError("P4 input quality status is invalid")
    if type(result.input_snapshot_readiness) is not SnapshotReadinessStatus:
        raise MarketSectorBaselineError("P3 snapshot readiness is invalid")
    if result.readiness is not MarketSectorBaselineReadiness.DEGRADED:
        raise MarketSectorBaselineError(
            "P4 v1 cannot be READY without point-in-time historical universes"
        )
    if result.historical_universe_coverage_attested is not False:
        raise MarketSectorBaselineError(
            "P4 v1 must expose unattested historical-universe coverage"
        )
    if result.execution_authorized is not False:
        raise MarketSectorBaselineError("P4 output cannot authorize execution")
    if result.semantics != MARKET_SECTOR_BASELINE_SEMANTICS:
        raise MarketSectorBaselineError("P4 output semantics are invalid")
    if result.warnings != tuple(sorted(set(result.warnings))):
        raise MarketSectorBaselineError("P4 warnings must be sorted and unique")
    if "HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED" not in result.warnings:
        raise MarketSectorBaselineError(
            "P4 output must disclose current-universe historical bias"
        )

    validated_regime_policy = _strictly_validate_regime_policy(result.regime_policy)
    validated_sector_policy = _strictly_validate_sector_policy(result.sector_policy)
    validated_regime = _strictly_validate_regime(result.regime)
    validated_sector = _strictly_validate_sector(result.sector_rotation)
    object.__setattr__(result, "regime_policy", validated_regime_policy)
    object.__setattr__(result, "sector_policy", validated_sector_policy)
    object.__setattr__(result, "regime", validated_regime)
    object.__setattr__(result, "sector_rotation", validated_sector)
    _require_nested_lineage_closure(
        result=result,
        regime=validated_regime,
        sector=validated_sector,
    )

    if validated_regime.decision_time != normalized_time:
        raise MarketSectorBaselineError("regime cutoff differs from P4 cutoff")
    if validated_sector.decision_time != normalized_time:
        raise MarketSectorBaselineError("sector cutoff differs from P4 cutoff")
    if validated_regime.as_of_date != result.market_end_date:
        raise MarketSectorBaselineError("regime as-of date differs from P4 scope")
    if validated_sector.latest_market_date != result.market_end_date:
        raise MarketSectorBaselineError("sector as-of date differs from P4 scope")
    if validated_sector.input_snapshot_id != result.decision_snapshot_id:
        raise MarketSectorBaselineError("sector result differs from P3 snapshot")
    if validated_regime.policy_sha256 != validated_regime_policy.policy_sha256:
        raise MarketSectorBaselineError("regime result differs from its embedded policy")
    if (
        validated_sector.policy_version != validated_sector_policy.policy_version
        or validated_sector.policy_sha256
        != _sector_policy_sha256(validated_sector_policy)
    ):
        raise MarketSectorBaselineError("sector result differs from its embedded policy")
    if validated_regime.readiness is not RegimeReadiness.DEGRADED:
        raise MarketSectorBaselineError("P4 v1 regime must remain degraded")
    if validated_sector.readiness_status is not SectorRotationReadiness.DEGRADED:
        raise MarketSectorBaselineError("P4 v1 sector result must remain degraded")
    if result.baseline_id != _baseline_hash(_semantic_payload(result)):
        raise MarketSectorBaselineError(
            "market-sector baseline no longer matches its semantic content"
        )


def _require_nested_lineage_closure(
    *,
    result: MarketSectorBaselineResult,
    regime: MarketRegimeResult,
    sector: SectorRotationLeaderboard,
) -> None:
    """Bind both P4 calculations to the same P3 snapshot, universe and heads."""

    sector_lineage = sector.lineage
    if (
        sector_lineage.decision_snapshot_reference_path
        != result.decision_snapshot_reference.path
        or sector_lineage.decision_snapshot_reference_sha256
        != result.decision_snapshot_reference.sha256
        or sector_lineage.decision_snapshot_id != result.decision_snapshot_id
    ):
        raise MarketSectorBaselineError(
            "sector lineage differs from the P4 decision snapshot"
        )
    if (
        regime.lineage.universe_hash,
        regime.lineage.universe_count,
        regime.lineage.symbol_scope,
    ) != (
        sector_lineage.expected_universe_hash,
        sector_lineage.expected_universe_count,
        sector_lineage.expected_universe_symbols,
    ):
        raise MarketSectorBaselineError(
            "regime and sector results do not share one exact universe"
        )

    regime_inputs = {item.dataset: item for item in regime.lineage.inputs}
    sector_heads = {item.dataset: item for item in sector_lineage.market_heads}
    for dataset in (
        DatasetName.DAILY_BAR,
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.DAILY_INDICATOR,
    ):
        regime_input = regime_inputs[dataset]
        sector_head = sector_heads[dataset]
        if (
            regime_input.reference.path,
            regime_input.reference.sha256,
            regime_input.dataset_version,
            regime_input.dataset_content_hash,
            regime_input.schema_fingerprint,
            regime_input.commit_created_at,
            regime_input.projected_row_count,
            regime_input.effective_quality_status,
        ) != (
            sector_head.manifest_path,
            sector_head.manifest_sha256,
            sector_head.dataset_version,
            sector_head.dataset_content_hash,
            sector_head.canonical_schema_fingerprint,
            sector_head.commit_created_at,
            sector_head.projected_row_count,
            sector_head.effective_quality,
        ):
            raise MarketSectorBaselineError(
                f"regime and sector {dataset.value} lineage differ"
            )
    if any(
        item.decision_time != result.decision_time
        for item in sector_lineage.market_heads
    ):
        raise MarketSectorBaselineError(
            "sector market-head cutoffs differ from the P4 decision time"
        )


def _strictly_validate_manifest_reference(
    value: object,
    *,
    field_name: str,
) -> ManifestRef:
    if type(value) is not ManifestRef:
        raise MarketSectorBaselineError(f"{field_name} is invalid")
    try:
        validated = ManifestRef.model_validate(value.model_dump(mode="python"), strict=True)
    except (TypeError, ValueError) as error:
        raise MarketSectorBaselineError(f"{field_name} failed integrity validation") from error
    if validated != value:
        raise MarketSectorBaselineError(f"{field_name} is not canonical")
    return validated


def _strictly_validate_sector_policy(value: object) -> SectorRotationPolicy:
    if type(value) is not SectorRotationPolicy:
        raise MarketSectorBaselineError("sector policy is invalid")
    try:
        validated = SectorRotationPolicy.model_validate(
            value.model_dump(mode="python"),
            strict=True,
        )
    except (TypeError, ValueError) as error:
        raise MarketSectorBaselineError(
            "sector policy failed integrity validation"
        ) from error
    if validated != value:
        raise MarketSectorBaselineError("sector policy is not canonical")
    return validated


def _strictly_validate_sector(value: object) -> SectorRotationLeaderboard:
    if type(value) is not SectorRotationLeaderboard:
        raise MarketSectorBaselineError("sector result is invalid")
    try:
        validated = SectorRotationLeaderboard.model_validate(
            value.model_dump(mode="python"),
            strict=True,
        )
    except (TypeError, ValueError) as error:
        raise MarketSectorBaselineError(
            "sector result failed integrity validation"
        ) from error
    if validated != value:
        raise MarketSectorBaselineError("sector result is not canonical")
    return validated


def _strictly_validate_regime_policy(value: object) -> MarketRegimePolicy:
    if type(value) is not MarketRegimePolicy:
        raise MarketSectorBaselineError("regime policy is invalid")
    payload = _REGIME_POLICY_ADAPTER.dump_python(value, mode="python")
    try:
        validated = _REGIME_POLICY_ADAPTER.validate_python(payload)
    except (TypeError, ValueError) as error:
        raise MarketSectorBaselineError(
            "regime policy failed integrity validation"
        ) from error
    if not _same_exact_python_tree(
        payload,
        _REGIME_POLICY_ADAPTER.dump_python(validated, mode="python"),
    ):
        raise MarketSectorBaselineError("regime policy is not in strict canonical form")
    return validated


def _strictly_validate_regime(value: object) -> MarketRegimeResult:
    if type(value) is not MarketRegimeResult:
        raise MarketSectorBaselineError("regime result is invalid")
    payload = _REGIME_RESULT_ADAPTER.dump_python(value, mode="python")
    if not isinstance(payload, dict):
        raise MarketSectorBaselineError("regime result dump is invalid")
    validation_payload = {**payload, "_factory_token": _REGIME_RESULT_FACTORY_TOKEN}
    try:
        validated = _REGIME_RESULT_ADAPTER.validate_python(validation_payload)
    except (TypeError, ValueError) as error:
        raise MarketSectorBaselineError(
            "regime result failed integrity validation"
        ) from error
    if not _same_exact_python_tree(
        payload,
        _REGIME_RESULT_ADAPTER.dump_python(validated, mode="python"),
    ):
        raise MarketSectorBaselineError("regime result is not in strict canonical form")
    return validated


def _same_exact_python_tree(left: object, right: object) -> bool:
    """Compare a Pydantic round-trip without accepting any coercion."""

    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if not isinstance(right, dict):
            return False
        return left.keys() == right.keys() and all(
            _same_exact_python_tree(left[key], right[key]) for key in left
        )
    if isinstance(left, (list, tuple)):
        if not isinstance(right, (list, tuple)):
            return False
        return len(left) == len(right) and all(
            _same_exact_python_tree(left_item, right_item)
            for left_item, right_item in zip(left, right, strict=True)
        )
    return left == right


def build_market_sector_baseline(
    *,
    layout: LakeLayout,
    decision_inputs: LoadedDecisionInputSnapshot,
    regime_policy: MarketRegimePolicy,
    sector_policy: SectorRotationPolicy,
    code_version: str,
    previous_baseline: MarketSectorBaselineResult | None = None,
) -> MarketSectorBaselineResult:
    """Run P4 from one exact storage-loaded P3 snapshot.

    Every feature scope and manifest comes from ``decision_inputs``.  The v1
    path intentionally supplies all optional sector families as unavailable;
    they may only become available through a future storage-attested feature
    artifact.
    """

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(decision_inputs, LoadedDecisionInputSnapshot):
        raise TypeError("decision_inputs must be a LoadedDecisionInputSnapshot")
    if not isinstance(regime_policy, MarketRegimePolicy):
        raise TypeError("regime_policy must be a MarketRegimePolicy")
    if not isinstance(sector_policy, SectorRotationPolicy):
        raise TypeError("sector_policy must be a SectorRotationPolicy")
    if (
        type(code_version) is not str
        or not code_version
        or code_version != code_version.strip()
        or len(code_version) > 128
    ):
        raise MarketSectorBaselineError("code_version must be canonical nonblank text")
    try:
        decision_inputs.require_storage_attestation(layout)
    except (OSError, TypeError, ValueError) as error:
        raise MarketSectorBaselineError(
            "decision inputs failed exact storage replay"
        ) from error
    previous_state = None
    if previous_baseline is not None:
        if type(previous_baseline) is not MarketSectorBaselineResult:
            raise TypeError(
                "previous_baseline must be a MarketSectorBaselineResult or None"
            )
        try:
            previous_baseline.require_integrity()
        except (TypeError, ValueError) as error:
            raise MarketSectorBaselineError(
                "previous baseline failed integrity validation"
            ) from error
        if previous_baseline.decision_time >= decision_inputs.snapshot.decision_time:
            raise MarketSectorBaselineError(
                "previous baseline must have a strictly earlier decision cutoff"
            )
        if previous_baseline.decision_snapshot_id == decision_inputs.snapshot.snapshot_id:
            raise MarketSectorBaselineError(
                "previous baseline cannot reuse the current decision snapshot"
            )
        if previous_baseline.code_version != code_version:
            raise MarketSectorBaselineError(
                "previous baseline code_version requires an explicit migration policy"
            )
        try:
            loaded_previous = load_decision_input_snapshot(
                layout,
                previous_baseline.decision_snapshot_reference,
            )
            loaded_previous.require_storage_attestation(layout)
        except (OSError, TypeError, ValueError) as error:
            raise MarketSectorBaselineError(
                "previous baseline lacks a replayable storage snapshot"
            ) from error
        if loaded_previous.snapshot.snapshot_id != previous_baseline.decision_snapshot_id:
            raise MarketSectorBaselineError(
                "previous baseline snapshot identity is inconsistent"
            )
        previous_state = prior_regime_state(previous_baseline.regime)
    snapshot = decision_inputs.snapshot
    replay = decision_inputs.replay
    expected_universe = replay.expected_universe
    bindings = {item.dataset: item for item in snapshot.datasets}
    projections = {item.dataset: item for item in replay.projections}
    if any(dataset not in bindings or dataset not in projections for dataset in _MARKET_DATASETS):
        raise MarketSectorBaselineError("P3 snapshot lacks the four market datasets")

    market_scope = bindings[DatasetName.DAILY_BAR].projection.scope
    if (
        market_scope.kind is not ProjectionScopeKind.MARKET_HISTORY
        or market_scope.start_date is None
        or market_scope.end_date is None
        or market_scope.expected_universe_hash != expected_universe.universe_hash
    ):
        raise MarketSectorBaselineError("P3 market projection scope is incomplete")
    scope_payload = market_scope.model_dump(mode="json")
    for dataset in _MARKET_DATASETS:
        binding = bindings[dataset]
        if (
            binding.projection.decision_time != snapshot.decision_time
            or binding.projection.scope.model_dump(mode="json") != scope_payload
        ):
            raise MarketSectorBaselineError(
                "the four P3 market datasets do not share one exact scope"
            )

    industry_scope = bindings[DatasetName.INDUSTRY_TAXONOMY].projection.scope
    if (
        industry_scope.taxonomy != sector_policy.taxonomy
        or industry_scope.taxonomy_version != sector_policy.taxonomy_version
        or industry_scope.industry_level != sector_policy.industry_level
    ):
        raise MarketSectorBaselineError(
            "sector policy taxonomy differs from the P3 snapshot scope"
        )
    if not expected_universe.symbols:
        raise MarketSectorBaselineError("P4 requires a non-empty expected universe")

    heads = tuple(
        MarketHeadBinding(
            dataset=dataset,
            reference=ManifestRef(
                path=bindings[dataset].manifest_path,
                sha256=bindings[dataset].manifest_sha256,
            ),
        )
        for dataset in _MARKET_DATASETS
    )
    try:
        with open_verified_market_catalog(
            layout.root,
            heads,
            decision_time=snapshot.decision_time,
        ) as catalog:
            market_inputs = {
                dataset: load_market_feature_input(
                    catalog,
                    dataset=dataset,
                    start_date=market_scope.start_date,
                    end_date=market_scope.end_date,
                    symbols=expected_universe.symbols,
                )
                for dataset in _MARKET_DATASETS
            }
            _require_exact_replay_tables(market_inputs, projections)
            adjusted_returns = derive_registered_adjusted_returns(
                catalog,
                history_start_date=market_scope.start_date,
                output_start_date=market_scope.start_date,
                end_date=market_scope.end_date,
                symbols=expected_universe.symbols,
            )
    except MarketSectorBaselineError:
        raise
    except (OSError, TypeError, ValueError) as error:
        raise MarketSectorBaselineError(
            "P4 feature derivation failed the exact P3 market closure"
        ) from error

    if previous_baseline is not None and (
        previous_baseline.regime.lineage.adjusted_return_policy_version != adjusted_returns.policy_version
    ):
        raise MarketSectorBaselineError("return policy transition requires an explicit state reset or migration")
    daily_bars = market_inputs[DatasetName.DAILY_BAR]
    daily_indicators = market_inputs[DatasetName.DAILY_INDICATOR]
    regime = calculate_market_regime(
        expected_universe=expected_universe,
        adjusted_returns=adjusted_returns,
        daily_bars=daily_bars,
        daily_indicators=daily_indicators,
        reference_quality_status=max(
            (
                bindings[DatasetName.SECURITY_MASTER].effective_quality,
                bindings[DatasetName.TRADING_CALENDAR].effective_quality,
            ),
            key=_QUALITY_RANK.__getitem__,
        ),
        policy=regime_policy,
        previous=previous_state,
    )
    sector_rotation = build_sector_rotation_leaderboard(
        decision_time=snapshot.decision_time,
        layout=layout,
        decision_inputs=decision_inputs,
        expected_universe=expected_universe,
        adjusted_returns=adjusted_returns,
        daily_bars=daily_bars,
        daily_indicators=daily_indicators,
        optional_evidence=_unavailable_sector_evidence(),
        policy=sector_policy,
    )
    warnings = tuple(
        sorted(
            {
                "HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED",
                "RESEARCH_ONLY_NON_EXECUTIONAL",
                *snapshot.readiness_warning_codes,
                *(str(item) for item in regime.warnings),
                *sector_rotation.warnings,
                *(
                    ("P3_INPUT_QUALITY_AMBER",)
                    if any(
                        item.effective_quality is QualityStatus.AMBER
                        for item in snapshot.datasets
                    )
                    else ()
                ),
            }
        )
    )
    fields = {
        "format_version": MARKET_SECTOR_BASELINE_FORMAT_VERSION,
        "decision_snapshot_reference": decision_inputs.reference,
        "decision_snapshot_id": snapshot.snapshot_id,
        "previous_baseline_id": (
            None if previous_baseline is None else previous_baseline.baseline_id
        ),
        "previous_decision_snapshot_reference": (
            None
            if previous_baseline is None
            else previous_baseline.decision_snapshot_reference
        ),
        "previous_decision_snapshot_id": (
            None
            if previous_baseline is None
            else previous_baseline.decision_snapshot_id
        ),
        "code_version": code_version,
        "decision_time": snapshot.decision_time,
        "market_start_date": market_scope.start_date,
        "market_end_date": market_scope.end_date,
        "input_quality_status": max(
            (item.effective_quality for item in snapshot.datasets),
            key=_QUALITY_RANK.__getitem__,
        ),
        "input_snapshot_readiness": snapshot.readiness_status,
        "readiness": MarketSectorBaselineReadiness.DEGRADED,
        "historical_universe_coverage_attested": False,
        "execution_authorized": False,
        "semantics": MARKET_SECTOR_BASELINE_SEMANTICS,
        "warnings": warnings,
        "regime_policy": regime_policy,
        "sector_policy": sector_policy,
        "regime": regime,
        "sector_rotation": sector_rotation,
    }
    baseline_id = _baseline_hash(_semantic_payload_from_fields(fields))
    return MarketSectorBaselineResult(
        baseline_id=baseline_id,
        _factory_token=_FACTORY_TOKEN,
        **fields,  # type: ignore[arg-type]
    )


def _require_exact_replay_tables(
    market_inputs: Mapping[DatasetName, MarketFeatureInput],
    projections: Mapping[DatasetName, ReplayedProjection],
) -> None:
    for dataset in _MARKET_DATASETS:
        projection = projections[dataset]
        rows = getattr(projection, "rows", None)
        row_count = getattr(projection, "row_count", None)
        content_sha256 = getattr(projection, "content_sha256", None)
        if not isinstance(rows, pa.Table):
            raise MarketSectorBaselineError(
                f"P3 replay projection for {dataset.value} is not an Arrow table"
            )
        feature = market_inputs[dataset]
        if feature.row_count != row_count or not feature.table.equals(
            rows,
            check_metadata=True,
        ):
            raise MarketSectorBaselineError(
                f"{dataset.value} feature rows differ from the P3 replay projection"
            )
        actual_hash = canonical_market_table_content_hash(feature.table, spec=_market_spec(dataset))
        if actual_hash != content_sha256:
            raise MarketSectorBaselineError(
                f"{dataset.value} feature hash differs from the P3 replay projection"
            )


def _market_spec(dataset: DatasetName) -> MarketDatasetSpec:
    return {
        DatasetName.ADJUSTMENT_FACTOR: ADJUSTMENT_FACTOR_SPEC,
        DatasetName.DAILY_BAR: DAILY_BAR_SPEC,
        DatasetName.DAILY_INDICATOR: DAILY_INDICATOR_SPEC,
        DatasetName.SUSPENSION: SUSPENSION_SPEC,
    }[dataset]


def _unavailable_sector_evidence() -> tuple[OptionalSectorEvidence, ...]:
    reason = "P4_V1_STORAGE_ATTESTED_FEATURE_UNAVAILABLE"
    return tuple(
        OptionalSectorEvidence(
            component=component,  # type: ignore[arg-type]
            status=OptionalEvidenceStatus.UNAVAILABLE,
            evidence_version="unavailable.v1",
            provenance_kind=None,
            source_content_sha256=None,
            available_at=None,
            quality_status=None,
            values=(),
            unavailable_reason=reason,
        )
        for component in (
            SectorComponentName.EARNINGS_MOMENTUM,
            SectorComponentName.VALUATION,
            SectorComponentName.CATALYST_EVIDENCE,
        )
    )


def _semantic_payload(result: MarketSectorBaselineResult) -> dict[str, object]:
    return _semantic_payload_from_fields(
        {
            "format_version": result.format_version,
            "decision_snapshot_reference": result.decision_snapshot_reference,
            "decision_snapshot_id": result.decision_snapshot_id,
            "previous_baseline_id": result.previous_baseline_id,
            "previous_decision_snapshot_reference": (
                result.previous_decision_snapshot_reference
            ),
            "previous_decision_snapshot_id": result.previous_decision_snapshot_id,
            "code_version": result.code_version,
            "decision_time": result.decision_time,
            "market_start_date": result.market_start_date,
            "market_end_date": result.market_end_date,
            "input_quality_status": result.input_quality_status,
            "input_snapshot_readiness": result.input_snapshot_readiness,
            "readiness": result.readiness,
            "historical_universe_coverage_attested": (
                result.historical_universe_coverage_attested
            ),
            "execution_authorized": result.execution_authorized,
            "semantics": result.semantics,
            "warnings": result.warnings,
            "regime_policy": result.regime_policy,
            "sector_policy": result.sector_policy,
            "regime": result.regime,
            "sector_rotation": result.sector_rotation,
        }
    )


def _semantic_payload_from_fields(fields: dict[str, object]) -> dict[str, object]:
    reference = fields["decision_snapshot_reference"]
    previous_reference = fields["previous_decision_snapshot_reference"]
    regime_policy = fields["regime_policy"]
    sector_policy = fields["sector_policy"]
    regime = fields["regime"]
    sector_rotation = fields["sector_rotation"]
    if not isinstance(reference, ManifestRef):
        raise MarketSectorBaselineError("decision snapshot reference is invalid")
    if previous_reference is not None and not isinstance(previous_reference, ManifestRef):
        raise MarketSectorBaselineError("previous decision snapshot reference is invalid")
    if not isinstance(regime_policy, MarketRegimePolicy):
        raise MarketSectorBaselineError("regime policy is invalid")
    if not isinstance(sector_policy, SectorRotationPolicy):
        raise MarketSectorBaselineError("sector policy is invalid")
    if not isinstance(regime, MarketRegimeResult):
        raise MarketSectorBaselineError("regime result is invalid")
    if not isinstance(sector_rotation, SectorRotationLeaderboard):
        raise MarketSectorBaselineError("sector result is invalid")
    warnings = fields["warnings"]
    if not isinstance(warnings, tuple) or any(
        not isinstance(item, str) for item in warnings
    ):
        raise MarketSectorBaselineError("warnings are invalid")
    return {
        "format_version": fields["format_version"],
        "decision_snapshot_reference": {
            "path": reference.path,
            "sha256": reference.sha256,
        },
        "decision_snapshot_id": fields["decision_snapshot_id"],
        "previous_baseline_id": fields["previous_baseline_id"],
        "previous_decision_snapshot_reference": (
            None
            if previous_reference is None
            else {"path": previous_reference.path, "sha256": previous_reference.sha256}
        ),
        "previous_decision_snapshot_id": fields["previous_decision_snapshot_id"],
        "code_version": fields["code_version"],
        "decision_time": _utc_text(fields["decision_time"]),
        "market_start_date": _date_text(fields["market_start_date"]),
        "market_end_date": _date_text(fields["market_end_date"]),
        "input_quality_status": str(fields["input_quality_status"]),
        "input_snapshot_readiness": str(fields["input_snapshot_readiness"]),
        "readiness": str(fields["readiness"]),
        "historical_universe_coverage_attested": fields[
            "historical_universe_coverage_attested"
        ],
        "execution_authorized": fields["execution_authorized"],
        "semantics": fields["semantics"],
        "warnings": list(warnings),
        "regime_policy": _jsonable(asdict(regime_policy)),
        "sector_policy": sector_policy.model_dump(mode="json"),
        "regime": json.loads(regime.semantic_bytes()),
        "sector_rotation": sector_rotation.model_dump(mode="json"),
    }


def _baseline_hash(payload: object) -> str:
    envelope = {
        "algorithm": MARKET_SECTOR_BASELINE_FORMAT_VERSION,
        "payload": payload,
    }
    return hashlib.sha256(_canonical_json_bytes(envelope)).hexdigest()


def _sector_policy_sha256(policy: SectorRotationPolicy) -> str:
    encoded = _canonical_json_bytes(_jsonable(policy.model_dump(mode="json")))
    return hashlib.sha256(b"sector-rotation-policy.v1\x00" + encoded).hexdigest()


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise MarketSectorBaselineError("policy contains a non-finite Decimal")
        return format(value, "f")
    if isinstance(value, datetime):
        return _utc_text(value)
    if type(value) is date:
        return value.isoformat()
    return value


def _canonical_json_bytes(payload: object) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _aware_utc(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise MarketSectorBaselineError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _utc_text(value: object) -> str:
    return _aware_utc(value, field_name="decision_time").isoformat().replace(
        "+00:00", "Z"
    )


def _date_text(value: object) -> str:
    if type(value) is not date:
        raise MarketSectorBaselineError("market scope values must be dates")
    return value.isoformat()


def _require_sha256(value: object, *, field_name: str) -> None:
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise MarketSectorBaselineError(f"{field_name} must be a lowercase SHA-256")


__all__ = [
    "MARKET_SECTOR_BASELINE_FORMAT_VERSION",
    "MARKET_SECTOR_BASELINE_SEMANTICS",
    "MarketSectorBaselineError",
    "MarketSectorBaselineReadiness",
    "MarketSectorBaselineResult",
    "build_market_sector_baseline",
]
