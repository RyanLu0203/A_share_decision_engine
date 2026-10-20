"""Trusted P5 orchestration over one exact P3/P4 in-process closure.

The pure stock calculator is useful for deterministic unit tests, but this
module is the supported historical trust boundary.  It derives scope, symbols,
tables and eligibility evidence from one storage-attested P3 snapshot and
binds the output to the exact content-addressed P4 baseline.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import InitVar, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final, cast

import pyarrow as pa
from pydantic import BaseModel

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.decision_snapshot import (
    ProjectionScope,
    ProjectionScopeKind,
)
from ashare_decision_engine.data.industry_membership import IndustryMembershipRecord
from ashare_decision_engine.data.market_data import SuspensionState
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.decision._stock_discovery_contracts import (
    STOCK_DISCOVERY_USAGE_SEMANTICS,
    ClearanceState,
    EvidenceAvailability,
    OptionalStockEvidence,
    PriceLimitState,
    StockComponentName,
    StockDiscoveryPolicy,
    StockDiscoveryReadiness,
    StockDiscoveryResult,
    StockEligibilityEvidence,
)
from ashare_decision_engine.decision.market_sector_baseline import (
    MarketSectorBaselineResult,
)
from ashare_decision_engine.decision.stock_discovery import calculate_stock_discovery
from ashare_decision_engine.features.adjusted_returns import (
    AdjustedDailyReturnBatch,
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
from ashare_decision_engine.storage.reference import load_industry_membership_history

STOCK_DISCOVERY_BASELINE_FORMAT_VERSION: Final = "stock-discovery-baseline.v1"
STOCK_DISCOVERY_BASELINE_SEMANTICS: Final = STOCK_DISCOVERY_USAGE_SEMANTICS

_MARKET_DATASETS: Final = (
    DatasetName.ADJUSTMENT_FACTOR,
    DatasetName.DAILY_BAR,
    DatasetName.DAILY_INDICATOR,
    DatasetName.SUSPENSION,
)
_OPTIONAL_COMPONENTS: Final = (
    StockComponentName.FUNDAMENTAL_QUALITY,
    StockComponentName.VALUATION,
    StockComponentName.CATALYST_EVIDENCE,
)
_TRUSTED_OPTIONAL_UNAVAILABLE_WARNING: Final = (
    "P5_V1_STORAGE_ATTESTED_FEATURE_UNAVAILABLE"
)
_FACTORY_TOKEN: Final = object()
_QUALITY_RANK: Final = {
    QualityStatus.GREEN: 0,
    QualityStatus.AMBER: 1,
    QualityStatus.RED: 2,
}
_MANDATORY_WARNINGS: Final = frozenset(
    {
        "CODE_VERSION_SELF_DECLARED",
        "CURRENT_UNIVERSE_HISTORICAL_COVERAGE_UNATTESTED",
        "EXECUTION_SESSION_TRADABILITY_UNATTESTED",
        "HISTORICAL_SESSION_CALENDAR_UNATTESTED",
        "RESEARCH_ONLY_NON_EXECUTION",
    }
)


class StockDiscoveryBaselineError(ValueError):
    """Raised when the P3/P4 closure cannot support a trusted P5 result."""


@dataclass(frozen=True, slots=True)
class StockDiscoveryBaselineResult:
    """Content-addressed P5 envelope with complete P3/P4/policy lineage."""

    format_version: str
    baseline_id: str
    decision_snapshot_reference: ManifestRef
    decision_snapshot_id: str
    p3_code_version: str
    p3_config_version: str
    p3_config_sha256: str
    market_sector_baseline_id: str
    code_version: str
    decision_time: datetime
    as_of_date: date
    input_quality_status: QualityStatus
    readiness: StockDiscoveryReadiness
    historical_universe_coverage_attested: bool
    historical_calendar_coverage_attested: bool
    execution_authorized: bool
    semantics: str
    warnings: tuple[str, ...]
    policy: StockDiscoveryPolicy
    market_sector_baseline: MarketSectorBaselineResult
    discovery: StockDiscoveryResult
    _factory_token: InitVar[object] = None

    def __post_init__(self, _factory_token: object) -> None:
        if _factory_token is not _FACTORY_TOKEN:
            raise StockDiscoveryBaselineError(
                "StockDiscoveryBaselineResult values must be created by "
                "build_stock_discovery_baseline()"
            )
        _require_baseline_integrity(self)

    def semantic_bytes(self) -> bytes:
        """Return canonical semantic bytes covered by ``baseline_id``."""

        return _canonical_json_bytes(_semantic_payload(self))

    def require_integrity(self) -> None:
        """Re-run every construction invariant and nested content check."""

        _require_baseline_integrity(self)


def _require_baseline_integrity(result: StockDiscoveryBaselineResult) -> None:
    """Shared construction/runtime validator for every P5 envelope invariant."""

    if result.format_version != STOCK_DISCOVERY_BASELINE_FORMAT_VERSION:
        raise StockDiscoveryBaselineError("unknown stock-discovery baseline format")
    _require_sha256(result.baseline_id, field_name="baseline_id")
    _require_sha256(result.decision_snapshot_id, field_name="decision_snapshot_id")
    _require_sha256(result.p3_config_sha256, field_name="p3_config_sha256")
    _require_sha256(
        result.market_sector_baseline_id,
        field_name="market_sector_baseline_id",
    )
    if not isinstance(result.decision_snapshot_reference, ManifestRef):
        raise StockDiscoveryBaselineError("decision snapshot reference is invalid")
    _require_version(result.p3_code_version, field_name="p3_code_version")
    _require_version(result.p3_config_version, field_name="p3_config_version")
    _require_version(result.code_version, field_name="code_version")
    normalized_time = _aware_utc(result.decision_time, field_name="decision_time")
    object.__setattr__(result, "decision_time", normalized_time)
    if type(result.as_of_date) is not date:
        raise StockDiscoveryBaselineError("as_of_date must be an exact date")
    if result.readiness is not StockDiscoveryReadiness.DEGRADED:
        raise StockDiscoveryBaselineError("P5 v1 must remain DEGRADED")
    if (
        result.historical_universe_coverage_attested is not False
        or result.historical_calendar_coverage_attested is not False
        or result.execution_authorized is not False
    ):
        raise StockDiscoveryBaselineError(
            "P5 v1 cannot attest history or authorize execution"
        )
    if result.semantics != STOCK_DISCOVERY_BASELINE_SEMANTICS:
        raise StockDiscoveryBaselineError("P5 semantics are invalid")
    if result.warnings != tuple(sorted(set(result.warnings))):
        raise StockDiscoveryBaselineError("P5 warnings must be sorted and unique")
    if not _MANDATORY_WARNINGS.issubset(result.warnings):
        raise StockDiscoveryBaselineError(
            "P5 mandatory degradation warnings are absent"
        )
    if not isinstance(result.policy, StockDiscoveryPolicy):
        raise StockDiscoveryBaselineError("stock-discovery policy is invalid")
    if type(result.market_sector_baseline) is not MarketSectorBaselineResult:
        raise StockDiscoveryBaselineError("P4 baseline is invalid")
    validated_discovery = _strictly_validate_discovery(result.discovery)
    object.__setattr__(result, "discovery", validated_discovery)
    result.market_sector_baseline.require_integrity()
    if (
        result.market_sector_baseline_id
        != result.market_sector_baseline.baseline_id
        or result.decision_snapshot_reference
        != result.market_sector_baseline.decision_snapshot_reference
        or result.decision_snapshot_id
        != result.market_sector_baseline.decision_snapshot_id
        or result.code_version != result.market_sector_baseline.code_version
        or result.decision_time != result.market_sector_baseline.decision_time
        or result.as_of_date != result.market_sector_baseline.market_end_date
    ):
        raise StockDiscoveryBaselineError("P5 envelope differs from its P4 baseline")
    if (
        validated_discovery.input_snapshot_id != result.decision_snapshot_id
        or validated_discovery.decision_time != result.decision_time
        or validated_discovery.as_of_date != result.as_of_date
        or validated_discovery.policy != result.policy
        or validated_discovery.policy_sha256 != result.policy.policy_sha256
        or validated_discovery.execution_authorized is not False
        or validated_discovery.readiness is not StockDiscoveryReadiness.DEGRADED
    ):
        raise StockDiscoveryBaselineError("P5 discovery differs from its envelope")
    _require_discovery_lineage_closure(
        decision_snapshot_reference=result.decision_snapshot_reference,
        decision_snapshot_id=result.decision_snapshot_id,
        input_quality_status=result.input_quality_status,
        warnings=result.warnings,
        market_sector_baseline=result.market_sector_baseline,
        discovery=validated_discovery,
    )
    if result.baseline_id != _baseline_hash(_semantic_payload(result)):
        raise StockDiscoveryBaselineError("baseline_id differs from semantic content")


def _strictly_validate_discovery(value: object) -> StockDiscoveryResult:
    """Rebuild the nested Pydantic graph so frozen-instance shortcuts cannot bypass checks."""

    if type(value) is not StockDiscoveryResult:
        raise StockDiscoveryBaselineError("stock-discovery result is invalid")
    try:
        validated = StockDiscoveryResult.model_validate(
            value.model_dump(mode="python"),
            strict=True,
        )
    except (TypeError, ValueError) as error:
        raise StockDiscoveryBaselineError(
            "stock-discovery result failed integrity validation"
        ) from error
    if validated != value:
        raise StockDiscoveryBaselineError(
            "stock-discovery result is not in canonical validated form"
        )
    return validated


def _require_discovery_lineage_closure(
    *,
    decision_snapshot_reference: ManifestRef,
    decision_snapshot_id: str,
    input_quality_status: QualityStatus,
    warnings: tuple[str, ...],
    market_sector_baseline: MarketSectorBaselineResult,
    discovery: StockDiscoveryResult,
) -> None:
    """Cross-bind P5 lineage to the exact embedded P3 reference and P4 result."""

    sector = market_sector_baseline.sector_rotation
    sector_lineage = sector.lineage
    reference_values = (
        decision_snapshot_reference.path,
        decision_snapshot_reference.sha256,
        decision_snapshot_id,
    )
    if (
        sector_lineage.decision_snapshot_reference_path,
        sector_lineage.decision_snapshot_reference_sha256,
        sector_lineage.decision_snapshot_id,
    ) != reference_values:
        raise StockDiscoveryBaselineError(
            "embedded P4 lineage differs from the P3 snapshot reference"
        )

    lineage = discovery.lineage
    if (
        lineage.decision_snapshot_reference_path,
        lineage.decision_snapshot_reference_sha256,
        lineage.input_snapshot_id,
    ) != reference_values:
        raise StockDiscoveryBaselineError(
            "stock-discovery lineage differs from the P3 snapshot reference"
        )

    universe_values = (
        sector_lineage.expected_universe_hash,
        sector_lineage.expected_universe_count,
        sector_lineage.expected_universe_symbols,
    )
    if (
        lineage.expected_universe_hash,
        lineage.expected_universe_count,
        lineage.expected_universe_symbols,
    ) != universe_values:
        raise StockDiscoveryBaselineError(
            "stock-discovery universe lineage differs from embedded P4"
        )
    regime_lineage = market_sector_baseline.regime.lineage
    if (
        regime_lineage.universe_hash,
        regime_lineage.universe_count,
        regime_lineage.symbol_scope,
    ) != universe_values:
        raise StockDiscoveryBaselineError(
            "embedded P4 regime and sector universe lineage differ"
        )

    expected_sector_lineage_sha256 = _content_hash(
        "stock-discovery-sector-lineage.v1",
        sector_lineage,
    )
    if (
        lineage.sector_leaderboard_id != sector.leaderboard_id
        or lineage.sector_policy_sha256 != sector.policy_sha256
        or lineage.sector_lineage_sha256 != expected_sector_lineage_sha256
    ):
        raise StockDiscoveryBaselineError(
            "stock-discovery sector lineage differs from embedded P4"
        )

    expected_optional_evidence = _unavailable_optional_evidence()
    if lineage.optional_evidence_sha256 != _content_hash(
        "stock-discovery-optional-evidence.v1",
        expected_optional_evidence,
    ):
        raise StockDiscoveryBaselineError(
            "stock-discovery optional lineage differs from trusted P5 v1 evidence"
        )
    for candidate in discovery.candidates:
        optional_components = candidate.components[4:]
        if tuple(item.component for item in optional_components) != _OPTIONAL_COMPONENTS:
            raise StockDiscoveryBaselineError(
                "trusted P5 v1 optional component order is invalid"
            )
        for component in optional_components:
            if (
                component.available is not False
                or component.raw_value is not None
                or component.normalized_value is not None
                or component.effective_weight != Decimal(0)
                or component.contribution != Decimal(0)
                or component.evidence_quality_status is not None
                or component.metrics
                or component.warning != _TRUSTED_OPTIONAL_UNAVAILABLE_WARNING
            ):
                raise StockDiscoveryBaselineError(
                    "trusted P5 v1 optional components must remain explicitly unavailable"
                )

    if input_quality_status is not market_sector_baseline.input_quality_status:
        raise StockDiscoveryBaselineError(
            "P5 outer input quality differs from embedded P4 input quality"
        )
    market_heads = {item.dataset: item for item in sector_lineage.market_heads}
    expected_core_quality = _worst_quality(
        market_heads[DatasetName.ADJUSTMENT_FACTOR].effective_quality,
        market_heads[DatasetName.DAILY_BAR].effective_quality,
        market_heads[DatasetName.DAILY_INDICATOR].effective_quality,
        sector.quality_status,
    )
    if discovery.core_input_quality_status is not expected_core_quality:
        raise StockDiscoveryBaselineError(
            "stock-discovery core quality differs from consumed P4 market/sector inputs"
        )
    for candidate in discovery.candidates:
        eligibility_quality = (
            candidate.hard_filter.eligibility_quality_status
            if candidate.hard_filter.eligibility_evidence_present
            else QualityStatus.AMBER
        )
        if eligibility_quality is None:  # pragma: no cover - hard-filter invariant
            raise StockDiscoveryBaselineError(
                "candidate eligibility quality evidence is incomplete"
            )
        expected_candidate_quality = _worst_quality(
            expected_core_quality,
            eligibility_quality,
        )
        if candidate.quality_status is not expected_candidate_quality:
            raise StockDiscoveryBaselineError(
                "candidate quality differs from trusted visible P5 inputs"
            )
    expected_result_quality = _worst_quality(
        expected_core_quality,
        *(candidate.quality_status for candidate in discovery.candidates),
    )
    if discovery.quality_status is not expected_result_quality:
        raise StockDiscoveryBaselineError(
            "stock-discovery result quality differs from trusted visible P5 inputs"
        )
    expected_warnings = tuple(
        sorted(
            {
                *_MANDATORY_WARNINGS,
                *market_sector_baseline.warnings,
                *discovery.warnings,
            }
        )
    )
    if warnings != expected_warnings:
        raise StockDiscoveryBaselineError(
            "P5 warnings differ from the exact P4/discovery warning union"
        )

    sectors_by_code = {item.industry_code: item for item in sector.sectors}
    for candidate in discovery.candidates:
        if candidate.industry_code is None:
            if candidate.horizons:
                raise StockDiscoveryBaselineError(
                    "candidate without P4 industry context cannot carry horizons"
                )
            continue
        sector_row = sectors_by_code.get(candidate.industry_code)
        if sector_row is None or candidate.industry_name != sector_row.industry_name:
            raise StockDiscoveryBaselineError(
                "candidate industry identity differs from embedded P4"
            )
        if not candidate.horizons:
            continue
        if len(candidate.horizons) != len(sector_row.horizons):
            raise StockDiscoveryBaselineError(
                "candidate horizon count differs from embedded P4 sector"
            )
        for stock_horizon, sector_horizon in zip(
            candidate.horizons,
            sector_row.horizons,
            strict=True,
        ):
            if (
                stock_horizon.sessions,
                stock_horizon.observed_start_date,
                stock_horizon.observed_end_date,
                stock_horizon.configured_weight,
                stock_horizon.market_return,
                stock_horizon.sector_return,
            ) != (
                sector_horizon.sessions,
                sector_horizon.observed_start_date,
                sector_horizon.observed_end_date,
                sector_horizon.configured_weight,
                sector_horizon.benchmark_return,
                sector_horizon.sector_return,
            ):
                raise StockDiscoveryBaselineError(
                    "candidate horizon context differs from embedded P4 sector"
                )


def build_stock_discovery_baseline(
    *,
    layout: LakeLayout,
    decision_inputs: LoadedDecisionInputSnapshot,
    market_sector_baseline: MarketSectorBaselineResult,
    policy: StockDiscoveryPolicy,
    code_version: str,
) -> StockDiscoveryBaselineResult:
    """Build P5 without accepting caller-selected dates, symbols or rows."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(decision_inputs, LoadedDecisionInputSnapshot):
        raise TypeError("decision_inputs must be a LoadedDecisionInputSnapshot")
    if type(market_sector_baseline) is not MarketSectorBaselineResult:
        raise TypeError("market_sector_baseline must be a MarketSectorBaselineResult")
    if not isinstance(policy, StockDiscoveryPolicy):
        raise TypeError("policy must be a StockDiscoveryPolicy")
    _require_version(code_version, field_name="code_version")
    try:
        decision_inputs.require_storage_attestation(layout)
        market_sector_baseline.require_integrity()
    except (OSError, TypeError, ValueError) as error:
        raise StockDiscoveryBaselineError(
            "P3/P4 inputs failed exact integrity attestation"
        ) from error

    snapshot = decision_inputs.snapshot
    if (
        market_sector_baseline.decision_snapshot_reference != decision_inputs.reference
        or market_sector_baseline.decision_snapshot_id != snapshot.snapshot_id
        or market_sector_baseline.decision_time != snapshot.decision_time
        or market_sector_baseline.code_version != code_version
    ):
        raise StockDiscoveryBaselineError("P4 baseline does not bind the exact P3/code closure")

    market_inputs, adjusted_returns, market_scope = _load_exact_market_closure(
        layout=layout,
        decision_inputs=decision_inputs,
    )
    if (
        market_scope.start_date != market_sector_baseline.market_start_date
        or market_scope.end_date != market_sector_baseline.market_end_date
    ):
        raise StockDiscoveryBaselineError("P4 market scope differs from the P3 replay")

    projections = {item.dataset: item for item in decision_inputs.replay.projections}
    memberships = _load_exact_membership_history(
        layout=layout,
        decision_inputs=decision_inputs,
        market_sector_baseline=market_sector_baseline,
    )
    eligibility = _eligibility_evidence(
        decision_inputs=decision_inputs,
        projections=projections,
        as_of_date=market_scope.end_date,
    )
    discovery = calculate_stock_discovery(
        expected_universe=decision_inputs.replay.expected_universe,
        adjusted_returns=adjusted_returns,
        daily_bars=market_inputs[DatasetName.DAILY_BAR],
        daily_indicators=market_inputs[DatasetName.DAILY_INDICATOR],
        sector_rotation=market_sector_baseline.sector_rotation,
        memberships=memberships,
        eligibility_evidence=eligibility,
        optional_evidence=_unavailable_optional_evidence(),
        policy=policy,
    )
    quality = max(
        (item.effective_quality for item in snapshot.datasets),
        key=_QUALITY_RANK.__getitem__,
    )
    warnings = tuple(
        sorted(
            {
                *_MANDATORY_WARNINGS,
                *market_sector_baseline.warnings,
                *discovery.warnings,
            }
        )
    )
    fields: dict[str, object] = {
        "format_version": STOCK_DISCOVERY_BASELINE_FORMAT_VERSION,
        "decision_snapshot_reference": decision_inputs.reference,
        "decision_snapshot_id": snapshot.snapshot_id,
        "p3_code_version": snapshot.code_version,
        "p3_config_version": snapshot.config_version,
        "p3_config_sha256": snapshot.config_sha256,
        "market_sector_baseline_id": market_sector_baseline.baseline_id,
        "code_version": code_version,
        "decision_time": snapshot.decision_time,
        "as_of_date": market_scope.end_date,
        "input_quality_status": quality,
        "readiness": StockDiscoveryReadiness.DEGRADED,
        "historical_universe_coverage_attested": False,
        "historical_calendar_coverage_attested": False,
        "execution_authorized": False,
        "semantics": STOCK_DISCOVERY_BASELINE_SEMANTICS,
        "warnings": warnings,
        "policy": policy,
        "market_sector_baseline": market_sector_baseline,
        "discovery": discovery,
    }
    baseline_id = _baseline_hash(_semantic_payload_from_fields(fields))
    return StockDiscoveryBaselineResult(
        baseline_id=baseline_id,
        _factory_token=_FACTORY_TOKEN,
        **fields,  # type: ignore[arg-type]
    )


def load_stock_discovery_adjusted_returns(
    *,
    layout: LakeLayout,
    decision_inputs: LoadedDecisionInputSnapshot,
    stock_discovery_baseline: StockDiscoveryBaselineResult,
) -> AdjustedDailyReturnBatch:
    """Rebuild the exact storage-attested return projection bound to one P5 result.

    P8 risk calculation needs the factory-produced Arrow batch, not a caller-built
    table or a deserialized approximation. This public boundary keeps P9 away
    from the private P5 loader while rechecking the complete P3/P5 lineage first.
    """

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(decision_inputs, LoadedDecisionInputSnapshot):
        raise TypeError("decision_inputs must be a LoadedDecisionInputSnapshot")
    if type(stock_discovery_baseline) is not StockDiscoveryBaselineResult:
        raise TypeError(
            "stock_discovery_baseline must be a StockDiscoveryBaselineResult"
        )
    try:
        decision_inputs.require_storage_attestation(layout)
        stock_discovery_baseline.require_integrity()
    except (OSError, TypeError, ValueError) as error:
        raise StockDiscoveryBaselineError(
            "P3/P5 inputs failed exact integrity attestation"
        ) from error
    if (
        stock_discovery_baseline.decision_snapshot_reference
        != decision_inputs.reference
        or stock_discovery_baseline.decision_snapshot_id
        != decision_inputs.snapshot.snapshot_id
        or stock_discovery_baseline.decision_time
        != decision_inputs.snapshot.decision_time
    ):
        raise StockDiscoveryBaselineError(
            "P5 baseline does not bind the supplied P3 snapshot"
        )
    _, adjusted_returns, market_scope = _load_exact_market_closure(
        layout=layout,
        decision_inputs=decision_inputs,
    )
    if (
        market_scope.start_date
        != stock_discovery_baseline.market_sector_baseline.market_start_date
        or market_scope.end_date != stock_discovery_baseline.as_of_date
    ):
        raise StockDiscoveryBaselineError(
            "P5 adjusted-return scope differs from its embedded P4/P5 scope"
        )
    return adjusted_returns


def _load_exact_market_closure(
    *,
    layout: LakeLayout,
    decision_inputs: LoadedDecisionInputSnapshot,
) -> tuple[
    dict[DatasetName, MarketFeatureInput],
    AdjustedDailyReturnBatch,
    ProjectionScope,
]:
    snapshot = decision_inputs.snapshot
    expected_universe = decision_inputs.replay.expected_universe
    bindings = {item.dataset: item for item in snapshot.datasets}
    projections = {item.dataset: item for item in decision_inputs.replay.projections}
    if any(item not in bindings or item not in projections for item in _MARKET_DATASETS):
        raise StockDiscoveryBaselineError("P3 snapshot lacks the four market datasets")
    market_scope = bindings[DatasetName.DAILY_BAR].projection.scope
    if (
        market_scope.kind is not ProjectionScopeKind.MARKET_HISTORY
        or market_scope.start_date is None
        or market_scope.end_date is None
        or market_scope.expected_universe_hash != expected_universe.universe_hash
    ):
        raise StockDiscoveryBaselineError("P3 market projection scope is incomplete")
    scope_payload = market_scope.model_dump(mode="json")
    for dataset in _MARKET_DATASETS:
        projection_scope = bindings[dataset].projection
        if (
            projection_scope.decision_time != snapshot.decision_time
            or projection_scope.scope.model_dump(mode="json") != scope_payload
        ):
            raise StockDiscoveryBaselineError(
                "the four P3 market datasets do not share one exact scope"
            )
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
            inputs = {
                dataset: load_market_feature_input(
                    catalog,
                    dataset=dataset,
                    start_date=market_scope.start_date,
                    end_date=market_scope.end_date,
                    symbols=expected_universe.symbols,
                )
                for dataset in _MARKET_DATASETS
            }
            _require_exact_replay_tables(inputs, projections)
            adjusted = derive_registered_adjusted_returns(
                catalog,
                history_start_date=market_scope.start_date,
                output_start_date=market_scope.start_date,
                end_date=market_scope.end_date,
                symbols=expected_universe.symbols,
            )
    except StockDiscoveryBaselineError:
        raise
    except (OSError, TypeError, ValueError) as error:
        raise StockDiscoveryBaselineError(
            "P5 feature derivation failed the exact P3 market closure"
        ) from error
    return inputs, adjusted, market_scope


def _require_exact_replay_tables(
    inputs: Mapping[DatasetName, MarketFeatureInput],
    projections: Mapping[DatasetName, ReplayedProjection],
) -> None:
    for dataset in _MARKET_DATASETS:
        rows = projections[dataset].rows
        if not isinstance(rows, pa.Table):
            raise StockDiscoveryBaselineError(
                f"P3 replay projection for {dataset.value} is not an Arrow table"
            )
        feature = inputs[dataset]
        if (
            feature.row_count != projections[dataset].row_count
            or not feature.table.equals(rows, check_metadata=True)
            or canonical_market_table_content_hash(
                feature.table,
                spec=_market_spec(dataset),
            )
            != projections[dataset].content_sha256
        ):
            raise StockDiscoveryBaselineError(
                f"{dataset.value} feature differs from the P3 replay projection"
            )


def _load_exact_membership_history(
    *,
    layout: LakeLayout,
    decision_inputs: LoadedDecisionInputSnapshot,
    market_sector_baseline: MarketSectorBaselineResult,
) -> tuple[IndustryMembershipRecord, ...]:
    """Replay the exact effective-dated history used by the P4 sector result.

    The P3 membership projection is intentionally resolved at the decision
    cutoff.  P5 scores the latest observed market date, which can be earlier
    (for example on a weekend or in a historical replay), so using only that
    current projection would apply the wrong side of an effective-date change.
    """

    bindings = {item.dataset: item for item in decision_inputs.snapshot.datasets}
    binding = bindings.get(DatasetName.INDUSTRY_MEMBERSHIP)
    if binding is None:
        raise StockDiscoveryBaselineError("P3 snapshot lacks industry membership")
    p4_sources = {
        item.dataset: item
        for item in market_sector_baseline.sector_rotation.lineage.industry_sources
    }
    p4_source = p4_sources.get(DatasetName.INDUSTRY_MEMBERSHIP)
    if p4_source is None or (
        p4_source.manifest_path != binding.manifest_path
        or p4_source.manifest_sha256 != binding.manifest_sha256
        or p4_source.dataset_version != binding.dataset_version
        or p4_source.schema_version != binding.schema_version
        or p4_source.effective_quality is not binding.effective_quality
        or p4_source.projected_row_count != binding.projection.projected_row_count
        or p4_source.projected_content_sha256
        != binding.projection.projected_content_sha256
    ):
        raise StockDiscoveryBaselineError(
            "P4 membership lineage differs from the exact P3 binding"
        )
    try:
        all_records = load_industry_membership_history(
            layout.silver / binding.manifest_path,
            expected_manifest_sha256=binding.manifest_sha256,
        )
    except (OSError, TypeError, ValueError) as error:
        raise StockDiscoveryBaselineError(
            "industry membership history failed exact manifest replay"
        ) from error

    expected_symbols = frozenset(decision_inputs.replay.expected_universe.symbols)
    sector_policy = market_sector_baseline.sector_policy
    records = tuple(
        record
        for record in all_records
        if record.symbol in expected_symbols
        and record.taxonomy == sector_policy.taxonomy
        and record.taxonomy_version == sector_policy.taxonomy_version
        and record.level == sector_policy.industry_level
    )
    if not records:
        raise StockDiscoveryBaselineError(
            "replayed membership history has no P4 policy-scope records"
        )
    return records


def _eligibility_evidence(
    *,
    decision_inputs: LoadedDecisionInputSnapshot,
    projections: Mapping[DatasetName, ReplayedProjection],
    as_of_date: date,
) -> tuple[StockEligibilityEvidence, ...]:
    snapshot = decision_inputs.snapshot
    suspension_rows = projections[DatasetName.SUSPENSION].rows
    if not isinstance(suspension_rows, pa.Table):
        raise StockDiscoveryBaselineError("P3 suspension projection is not an Arrow table")
    suspension_states: dict[str, set[str]] = {}
    for row in suspension_rows.select(["symbol", "trade_date", "state"]).to_pylist():
        if row["trade_date"] == as_of_date:
            suspension_states.setdefault(str(row["symbol"]), set()).add(str(row["state"]))
    evidence_quality = max(
        (item.effective_quality for item in snapshot.datasets),
        key=_QUALITY_RANK.__getitem__,
    )
    evidence: list[StockEligibilityEvidence] = []
    for symbol in decision_inputs.replay.expected_universe.symbols:
        states = suspension_states.get(symbol, set())
        blocked = bool(
            states
            & {
                SuspensionState.FULL_DAY_SUSPENSION.value,
                SuspensionState.INTRADAY_SUSPENSION.value,
            }
        )
        suspension = (
            ClearanceState.BLOCKED
            if blocked
            else (
                ClearanceState.CLEAR
                if SuspensionState.RESUMPTION.value in states
                else ClearanceState.UNKNOWN
            )
        )
        payload = {
            "snapshot_id": snapshot.snapshot_id,
            "symbol": symbol,
            "as_of_date": as_of_date.isoformat(),
            "suspension_projection_sha256": projections[
                DatasetName.SUSPENSION
            ].content_sha256,
            "corporate_action_projection_sha256": projections[
                DatasetName.CORPORATE_ACTION
            ].content_sha256,
            "suspension_states": sorted(states),
            "suspension_clearance": suspension.value,
            "corporate_action_clearance": ClearanceState.UNKNOWN.value,
            "price_limit_state": PriceLimitState.UNKNOWN.value,
        }
        evidence.append(
            StockEligibilityEvidence(
                evidence_version="p3-decision-snapshot-eligibility.v1",
                symbol=symbol,
                as_of_date=as_of_date,
                available_at=snapshot.decision_time,
                suspension_clearance=suspension,
                corporate_action_clearance=ClearanceState.UNKNOWN,
                price_limit_state=PriceLimitState.UNKNOWN,
                quality_status=evidence_quality,
                source_content_sha256=_content_hash(
                    "stock-eligibility-from-p3.v1",
                    payload,
                ),
            )
        )
    return tuple(evidence)


def _unavailable_optional_evidence() -> tuple[OptionalStockEvidence, ...]:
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
            unavailable_reason=_TRUSTED_OPTIONAL_UNAVAILABLE_WARNING,
        )
        for component in _OPTIONAL_COMPONENTS
    )


def _market_spec(dataset: DatasetName) -> MarketDatasetSpec:
    return {
        DatasetName.ADJUSTMENT_FACTOR: ADJUSTMENT_FACTOR_SPEC,
        DatasetName.DAILY_BAR: DAILY_BAR_SPEC,
        DatasetName.DAILY_INDICATOR: DAILY_INDICATOR_SPEC,
        DatasetName.SUSPENSION: SUSPENSION_SPEC,
    }[dataset]


def _semantic_payload(result: StockDiscoveryBaselineResult) -> dict[str, object]:
    return _semantic_payload_from_fields(
        {
            "format_version": result.format_version,
            "decision_snapshot_reference": result.decision_snapshot_reference,
            "decision_snapshot_id": result.decision_snapshot_id,
            "p3_code_version": result.p3_code_version,
            "p3_config_version": result.p3_config_version,
            "p3_config_sha256": result.p3_config_sha256,
            "market_sector_baseline_id": result.market_sector_baseline_id,
            "code_version": result.code_version,
            "decision_time": result.decision_time,
            "as_of_date": result.as_of_date,
            "input_quality_status": result.input_quality_status,
            "readiness": result.readiness,
            "historical_universe_coverage_attested": (
                result.historical_universe_coverage_attested
            ),
            "historical_calendar_coverage_attested": (
                result.historical_calendar_coverage_attested
            ),
            "execution_authorized": result.execution_authorized,
            "semantics": result.semantics,
            "warnings": result.warnings,
            "policy": result.policy,
            "market_sector_baseline": result.market_sector_baseline,
            "discovery": result.discovery,
        }
    )


def _semantic_payload_from_fields(fields: Mapping[str, object]) -> dict[str, object]:
    reference = fields["decision_snapshot_reference"]
    policy = fields["policy"]
    p4 = fields["market_sector_baseline"]
    discovery = fields["discovery"]
    if not isinstance(reference, ManifestRef):
        raise StockDiscoveryBaselineError("decision snapshot reference is invalid")
    if not isinstance(policy, StockDiscoveryPolicy):
        raise StockDiscoveryBaselineError("stock-discovery policy is invalid")
    if not isinstance(p4, MarketSectorBaselineResult):
        raise StockDiscoveryBaselineError("P4 baseline is invalid")
    if not isinstance(discovery, StockDiscoveryResult):
        raise StockDiscoveryBaselineError("stock-discovery result is invalid")
    return {
        "format_version": fields["format_version"],
        "decision_snapshot_reference": {
            "path": reference.path,
            "sha256": reference.sha256,
        },
        "decision_snapshot_id": fields["decision_snapshot_id"],
        "p3_code_version": fields["p3_code_version"],
        "p3_config_version": fields["p3_config_version"],
        "p3_config_sha256": fields["p3_config_sha256"],
        "market_sector_baseline_id": fields["market_sector_baseline_id"],
        "code_version": fields["code_version"],
        "decision_time": _utc_text(fields["decision_time"]),
        "as_of_date": _date_text(fields["as_of_date"]),
        "input_quality_status": str(fields["input_quality_status"]),
        "readiness": str(fields["readiness"]),
        "historical_universe_coverage_attested": fields[
            "historical_universe_coverage_attested"
        ],
        "historical_calendar_coverage_attested": fields[
            "historical_calendar_coverage_attested"
        ],
        "execution_authorized": fields["execution_authorized"],
        "semantics": fields["semantics"],
        "warnings": list(cast(tuple[str, ...], fields["warnings"])),
        "policy": policy.model_dump(mode="json"),
        "market_sector_baseline": json.loads(p4.semantic_bytes()),
        "discovery": discovery.model_dump(mode="json"),
    }


def _baseline_hash(payload: object) -> str:
    return _content_hash(STOCK_DISCOVERY_BASELINE_FORMAT_VERSION, payload)


def _worst_quality(*values: QualityStatus) -> QualityStatus:
    if not values:
        return QualityStatus.GREEN
    return max(values, key=_QUALITY_RANK.__getitem__)


def _content_hash(domain: str, payload: object) -> str:
    return hashlib.sha256(
        domain.encode("ascii") + b"\0" + _canonical_json_bytes(payload)
    ).hexdigest()


def _canonical_json_bytes(payload: object) -> bytes:
    return json.dumps(
        _jsonable(payload),
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")


def _jsonable(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise StockDiscoveryBaselineError("cannot hash a non-finite Decimal")
        return format(value, "f")
    if isinstance(value, datetime):
        return _utc_text(value)
    if type(value) is date:
        return value.isoformat()
    if value is None or type(value) in {str, int, bool, float}:
        return value
    raise StockDiscoveryBaselineError(
        f"unsupported canonical hash value: {type(value)!r}"
    )


def _aware_utc(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise StockDiscoveryBaselineError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _utc_text(value: object) -> str:
    return _aware_utc(value, field_name="timestamp").isoformat().replace(
        "+00:00", "Z"
    )


def _date_text(value: object) -> str:
    if type(value) is not date:
        raise StockDiscoveryBaselineError("date field must be an exact date")
    return value.isoformat()


def _require_version(value: object, *, field_name: str) -> None:
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > 128
    ):
        raise StockDiscoveryBaselineError(f"{field_name} must be canonical nonblank text")


def _require_sha256(value: object, *, field_name: str) -> None:
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise StockDiscoveryBaselineError(f"{field_name} must be a lowercase SHA-256")


__all__ = [
    "STOCK_DISCOVERY_BASELINE_FORMAT_VERSION",
    "STOCK_DISCOVERY_BASELINE_SEMANTICS",
    "StockDiscoveryBaselineError",
    "StockDiscoveryBaselineResult",
    "build_stock_discovery_baseline",
    "load_stock_discovery_adjusted_returns",
]
