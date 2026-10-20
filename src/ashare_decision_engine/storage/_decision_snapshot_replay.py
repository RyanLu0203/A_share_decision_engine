"""Private exact-source replay and projection engine for decision snapshots.

The public storage facade owns publication and loading.  This module owns the
closed P3 source set, trusted replay capability, PIT projection, and binding
recomputation.  It performs no decision-snapshot file publication.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from typing import Final, cast
from zoneinfo import ZoneInfo

import pyarrow as pa
from pydantic import BaseModel, ValidationError

from ashare_decision_engine.data.announcements import (
    AnnouncementDocumentMetadata,
    announcement_metadata_at,
)
from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.corporate_actions import (
    CorporateActionRecord,
    corporate_actions_at,
)
from ashare_decision_engine.data.decision_snapshot import (
    P3_DATASET_READER_VERSIONS,
    P3_DATASET_RESOLVER_VERSIONS,
    P3_DECISION_INPUT_DATASETS,
    DatasetArtifactBinding,
    DatasetArtifactKind,
    DecisionInputSnapshot,
    ExpectedUniverseBinding,
    ModuleInputStatus,
    ModuleRequirement,
    ModuleState,
    ProjectionScope,
    ProjectionScopeKind,
    ResolvedProjectionBinding,
    create_projection_scope,
    p3_dataset_versions,
)
from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.fundamentals import (
    FundamentalFactRecord,
    FundamentalStatementIdentity,
    fundamental_statement_at,
)
from ashare_decision_engine.data.industry_membership import (
    IndustryMembershipRecord,
    industry_membership_at,
)
from ashare_decision_engine.data.industry_taxonomy import (
    IndustryTaxonomyNode,
    industry_taxonomy_at,
)
from ashare_decision_engine.data.observed_security_master import (
    OBSERVED_SECURITY_MASTER_SCHEMA,
    ObservedSecurityMasterRecord,
    observed_master_records_at,
)
from ashare_decision_engine.data.qualified_cash_actions import (
    QualifiedCashActionRecord,
    qualified_cash_actions_at,
)
from ashare_decision_engine.data.quality import DataQualityError
from ashare_decision_engine.data.security_master import SecurityMasterRecord
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    open_exchanges_at,
)
from ashare_decision_engine.storage._decision_snapshot_errors import (
    DecisionSnapshotIntegrityError,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    aware_utc as _aware_utc,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes as _canonical_json_bytes,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    read_regular_file_without_symlinks as _read_regular_file_without_symlinks,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    require_sha256 as _require_sha256,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    resolve_silver_reference as _resolve_silver_reference,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    strict_json_object as _strict_json_object,
)
from ashare_decision_engine.storage._decision_snapshot_io import utc_text as _utc_text
from ashare_decision_engine.storage.analytics_catalog import (
    AnalyticsCatalogError,
    MarketHeadBinding,
    open_verified_market_catalog,
)
from ashare_decision_engine.storage.announcements import (
    load_announcement_metadata_history,
)
from ashare_decision_engine.storage.corporate_actions import (
    load_corporate_action_history,
)
from ashare_decision_engine.storage.fundamentals import load_fundamental_fact_history
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    ManifestIntegrityError,
    SilverManifest,
    load_manifest,
    sha256_bytes,
)
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    canonical_market_table_content_hash,
)
from ashare_decision_engine.storage.observed_security_master import (
    OBSERVED_SECURITY_MASTER_SPEC,
    load_observed_master_history,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.qualified_cash_actions import (
    QUALIFIED_CASH_ACTION_HISTORY_SPEC,
    load_qualified_cash_history,
)
from ashare_decision_engine.storage.reference import (
    load_industry_membership_history,
    load_industry_taxonomy,
    load_security_master_history,
    load_trading_calendar,
)
from ashare_decision_engine.storage.silver import (
    ANNOUNCEMENT_METADATA_HISTORY_SPEC,
    CORPORATE_ACTION_HISTORY_SPEC,
    FUNDAMENTAL_FACT_PIT_SPEC,
    INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
    INDUSTRY_TAXONOMY_SPEC,
    SECURITY_MASTER_HISTORY_SPEC,
    TRADING_CALENDAR_SPEC,
    ReferenceDatasetSpec,
)
from ashare_decision_engine.storage.universe_artifact import (
    ExpectedUniverseArtifact,
    ExpectedUniverseArtifactIntegrityError,
    canonical_expected_universe_artifact_bytes,
    load_expected_universe_artifact,
)

_SHANGHAI: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")
_DOMAIN_PROJECTION_HASH_VERSION: Final[str] = "decision-domain-projection.v1"
_STORAGE_CONSTRUCTION_TOKEN: Final[object] = object()

_MARKET_SPECS: Final[dict[DatasetName, MarketDatasetSpec]] = {
    DatasetName.ADJUSTMENT_FACTOR: ADJUSTMENT_FACTOR_SPEC,
    DatasetName.DAILY_BAR: DAILY_BAR_SPEC,
    DatasetName.DAILY_INDICATOR: DAILY_INDICATOR_SPEC,
    DatasetName.SUSPENSION: SUSPENSION_SPEC,
}
_SILVER_SPECS: Final[dict[DatasetName, ReferenceDatasetSpec]] = {
    DatasetName.ANNOUNCEMENT: ANNOUNCEMENT_METADATA_HISTORY_SPEC,
    DatasetName.CORPORATE_ACTION: CORPORATE_ACTION_HISTORY_SPEC,
    DatasetName.FUNDAMENTAL_PIT: FUNDAMENTAL_FACT_PIT_SPEC,
    DatasetName.INDUSTRY_MEMBERSHIP: INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
    DatasetName.INDUSTRY_TAXONOMY: INDUSTRY_TAXONOMY_SPEC,
    DatasetName.SECURITY_MASTER: SECURITY_MASTER_HISTORY_SPEC,
    DatasetName.TRADING_CALENDAR: TRADING_CALENDAR_SPEC,
}


def _silver_spec(dataset: DatasetName, schema_version: str) -> ReferenceDatasetSpec:
    spec = _SILVER_SPECS[dataset]
    if dataset is DatasetName.SECURITY_MASTER and schema_version == OBSERVED_SECURITY_MASTER_SCHEMA:
        return OBSERVED_SECURITY_MASTER_SPEC
    if dataset is DatasetName.CORPORATE_ACTION and schema_version == QUALIFIED_CASH_ACTION_HISTORY_SPEC.schema_version:
        return QUALIFIED_CASH_ACTION_HISTORY_SPEC
    return spec

@dataclass(frozen=True, slots=True)
class DecisionSnapshotSource:
    """One explicit external hash pin for a required dataset input."""

    dataset: DatasetName
    reference: ManifestRef

    def __post_init__(self) -> None:
        if not isinstance(self.dataset, DatasetName):
            raise TypeError("dataset must be a DatasetName")
        if not isinstance(self.reference, ManifestRef):
            raise TypeError("reference must be a ManifestRef")


@dataclass(frozen=True, slots=True)
class DecisionProjectionProfile:
    """Explicit closed ranges and industry identity used by v1 resolvers."""

    market_start_date: date
    market_end_date: date
    symbol_history_start_date: date
    symbol_history_end_date: date
    taxonomy: str
    taxonomy_version: str
    industry_level: int

    def __post_init__(self) -> None:
        for name in (
            "market_start_date",
            "market_end_date",
            "symbol_history_start_date",
            "symbol_history_end_date",
        ):
            if type(getattr(self, name)) is not date:
                raise TypeError(f"{name} must be an exact date")
        if self.market_start_date > self.market_end_date:
            raise ValueError("market_start_date cannot be later than market_end_date")
        if self.symbol_history_start_date > self.symbol_history_end_date:
            raise ValueError(
                "symbol_history_start_date cannot be later than symbol_history_end_date"
            )
        for name in ("taxonomy", "taxonomy_version"):
            value = getattr(self, name)
            if type(value) is not str or not value.strip() or value != value.strip():
                raise ValueError(f"{name} must be canonical nonblank text")
        if type(self.industry_level) is not int or self.industry_level < 1:
            raise ValueError("industry_level must be a strict positive integer")


@dataclass(frozen=True, slots=True)
class ReplayedProjection:
    """One recomputed projection attestation plus its immutable logical rows."""

    _construction_token: object = field(repr=False, compare=False)
    dataset: DatasetName
    row_count: int
    content_sha256: str
    rows: tuple[BaseModel, ...] | pa.Table
    schema_version: str | None = None

    def __post_init__(self) -> None:
        _require_storage_construction_token(self._construction_token)

    def require_storage_attestation(self) -> None:
        """Reject manually forged results and recheck the retained projection."""

        _require_storage_construction_token(self._construction_token)
        if not isinstance(self.dataset, DatasetName):
            raise DecisionSnapshotIntegrityError("replayed projection has an invalid dataset")
        if type(self.row_count) is not int or self.row_count < 0:
            raise DecisionSnapshotIntegrityError("replayed projection has an invalid row count")
        _require_sha256(self.content_sha256, field_name="projection content SHA-256")
        if isinstance(self.rows, pa.Table):
            spec = _MARKET_SPECS.get(self.dataset)
            if spec is None or self.rows.num_rows != self.row_count:
                raise DecisionSnapshotIntegrityError(
                    "replayed market projection does not match its dataset or row count"
                )
            if canonical_market_table_content_hash(self.rows, spec=spec) != self.content_sha256:
                raise DecisionSnapshotIntegrityError(
                    "replayed market projection bytes differ from its content hash"
                )
            return
        if type(self.rows) is not tuple or self.dataset not in _SILVER_SPECS:
            raise DecisionSnapshotIntegrityError(
                "replayed domain projection does not match its dataset kind"
            )
        if len(self.rows) != self.row_count or any(
            not isinstance(record, BaseModel) for record in self.rows
        ):
            raise DecisionSnapshotIntegrityError(
                "replayed domain projection does not match its retained rows"
            )
        schema = self.schema_version or _SILVER_SPECS[self.dataset].schema_version
        if schema != _silver_spec(self.dataset, schema).schema_version:
            raise DecisionSnapshotIntegrityError("replayed domain projection schema is not admitted")
        if self.dataset is DatasetName.CORPORATE_ACTION and any(
            getattr(record, "schema_version", None) != schema for record in self.rows
        ):
            raise DecisionSnapshotIntegrityError("corporate projection rows differ from their explicit schema")
        expected = _domain_projection_hash(
            dataset=self.dataset,
            schema_version=schema,
            records=self.rows,
        )
        if expected != self.content_sha256:
            raise DecisionSnapshotIntegrityError(
                "replayed domain projection rows differ from their content hash"
            )


@dataclass(frozen=True, slots=True)
class ReplayedDecisionInputs:
    """Fully replayed inputs used by both build and verification paths."""

    _construction_token: object = field(repr=False, compare=False)
    expected_universe: ExpectedUniverseSnapshot
    expected_universe_binding: ExpectedUniverseBinding
    dataset_bindings: tuple[DatasetArtifactBinding, ...]
    projections: tuple[ReplayedProjection, ...]

    def __post_init__(self) -> None:
        _require_storage_construction_token(self._construction_token)

    def require_storage_attestation(self) -> None:
        """Recheck the manifest-attested universe and projection/binding closure."""

        _require_storage_construction_token(self._construction_token)
        if not isinstance(self.expected_universe, ExpectedUniverseSnapshot):
            raise DecisionSnapshotIntegrityError(
                "replayed closure has no expected-universe domain snapshot"
            )
        try:
            self.expected_universe.require_manifest_attestation()
        except ValueError as error:
            raise DecisionSnapshotIntegrityError(
                "replayed expected universe has no exact manifest attestation"
            ) from error
        universe = self.expected_universe
        binding = self.expected_universe_binding
        if (
            binding.universe_hash != universe.universe_hash
            or binding.decision_time != universe.decision_time
            or binding.universe_count != universe.universe_count
            or binding.coverage_status is not universe.coverage_status
            or binding.warning_codes != universe.warning_codes
            or binding.requested_exchanges != universe.requested_exchanges
            or binding.covered_exchanges != universe.covered_exchanges
            or binding.unsupported_exchanges != universe.unsupported_exchanges
            or binding.security_master_version != universe.security_master_version
            or binding.calendar_version != universe.calendar_version
        ):
            raise DecisionSnapshotIntegrityError(
                "replayed expected-universe binding differs from its domain snapshot"
            )
        if tuple(item.dataset for item in self.dataset_bindings) != P3_DECISION_INPUT_DATASETS:
            raise DecisionSnapshotIntegrityError(
                "replayed dataset bindings are not the exact ordered P3 closure"
            )
        if tuple(item.dataset for item in self.projections) != P3_DECISION_INPUT_DATASETS:
            raise DecisionSnapshotIntegrityError(
                "replayed projections are not the exact ordered P3 closure"
            )
        for dataset_binding, projection in zip(
            self.dataset_bindings,
            self.projections,
            strict=True,
        ):
            projection.require_storage_attestation()
            if (
                dataset_binding.projection.projected_row_count != projection.row_count
                or dataset_binding.projection.projected_content_sha256
                != projection.content_sha256
            ):
                raise DecisionSnapshotIntegrityError(
                    f"{projection.dataset.value} replay differs from its dataset binding"
                )

@dataclass(frozen=True, slots=True)
class _LoadedSilverInput:
    binding_source: DecisionSnapshotSource
    manifest: SilverManifest
    records: tuple[BaseModel, ...]


def _require_storage_construction_token(value: object) -> None:
    if value is not _STORAGE_CONSTRUCTION_TOKEN:
        raise TypeError(
            "trusted decision-snapshot results can only be constructed by storage replay"
        )

def _replay_explicit_sources(
    *,
    layout: LakeLayout,
    sources: tuple[DecisionSnapshotSource, ...],
    expected_universe_reference: ManifestRef,
    decision_time: datetime,
    profile: DecisionProjectionProfile,
) -> ReplayedDecisionInputs:
    """Single source-to-projection primitive shared by build, write, and load."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(expected_universe_reference, ManifestRef):
        raise TypeError("expected_universe_reference must be a ManifestRef")
    cutoff = _aware_utc(decision_time, field_name="decision_time")
    _validate_profile_cutoff(profile, decision_time=cutoff)
    canonical_sources = _canonical_sources(sources)
    by_dataset = {source.dataset: source for source in canonical_sources}

    silver_inputs = {
        dataset: _load_silver_input(
            layout=layout,
            source=by_dataset[dataset],
            decision_time=cutoff,
        )
        for dataset in sorted(_SILVER_SPECS, key=lambda item: item.value)
    }
    universe_artifact, universe = _load_expected_universe_proof(
        layout=layout,
        reference=expected_universe_reference,
    )
    _verify_expected_universe_sources(
        artifact=universe_artifact,
        universe=universe,
        expected_reference=expected_universe_reference,
        decision_time=cutoff,
        security_source=by_dataset[DatasetName.SECURITY_MASTER],
        calendar_source=by_dataset[DatasetName.TRADING_CALENDAR],
        security_manifest=silver_inputs[DatasetName.SECURITY_MASTER].manifest,
        calendar_manifest=silver_inputs[DatasetName.TRADING_CALENDAR].manifest,
    )
    expected_binding = _expected_universe_binding(
        universe=universe,
        artifact=universe_artifact,
        reference=expected_universe_reference,
    )
    scopes = _projection_scopes(
        universe=universe,
        profile=profile,
    )

    projections: dict[DatasetName, ReplayedProjection] = {}
    projections.update(
        _domain_projections(
            silver_inputs=silver_inputs,
            universe=universe,
            decision_time=cutoff,
            profile=profile,
        )
    )
    market_bindings, market_projections = _market_projections(
        layout=layout,
        sources=by_dataset,
        universe=universe,
        decision_time=cutoff,
        profile=profile,
        scopes=scopes,
    )
    projections.update(market_projections)

    dataset_bindings: list[DatasetArtifactBinding] = []
    for dataset in P3_DECISION_INPUT_DATASETS:
        projection = projections[dataset]
        if dataset in _MARKET_SPECS:
            dataset_bindings.append(market_bindings[dataset])
            continue
        loaded = silver_inputs[dataset]
        manifest = loaded.manifest
        reader, resolver = p3_dataset_versions(dataset, manifest.schema_version)
        dataset_bindings.append(
            DatasetArtifactBinding(
                dataset=dataset,
                artifact_kind=DatasetArtifactKind.SILVER_MANIFEST,
                manifest_format_version=manifest.format_version,
                manifest_path=loaded.binding_source.reference.path,
                manifest_sha256=loaded.binding_source.reference.sha256,
                dataset_version=manifest.dataset_version,
                schema_version=manifest.schema_version,
                reader_version=reader,
                artifact_created_at=manifest.created_at,
                effective_quality=manifest.quality.status,
                projection=ResolvedProjectionBinding(
                    decision_time=cutoff,
                    resolver_version=resolver,
                    scope=scopes[dataset],
                    projected_row_count=projection.row_count,
                    projected_content_sha256=projection.content_sha256,
                ),
            )
        )

    ordered_projections = tuple(
        projections[dataset] for dataset in P3_DECISION_INPUT_DATASETS
    )
    return ReplayedDecisionInputs(
        _construction_token=_STORAGE_CONSTRUCTION_TOKEN,
        expected_universe=universe,
        expected_universe_binding=expected_binding,
        dataset_bindings=tuple(dataset_bindings),
        projections=ordered_projections,
    )


def _load_silver_input(
    *,
    layout: LakeLayout,
    source: DecisionSnapshotSource,
    decision_time: datetime,
) -> _LoadedSilverInput:
    manifest_path = _resolve_silver_reference(layout, source.reference)
    try:
        loaded = load_manifest(
            manifest_path,
            expected_sha256=source.reference.sha256,
            verify_files=True,
        )
    except (ManifestIntegrityError, OSError) as error:
        raise DecisionSnapshotIntegrityError(
            f"{source.dataset.value} Silver manifest failed exact replay: {error}"
        ) from error
    manifest = loaded.manifest
    spec = _silver_spec(source.dataset, manifest.schema_version)
    if (
        manifest.dataset is not source.dataset
        or manifest.schema_version != spec.schema_version
        or manifest.canonical_schema_fingerprint != spec.schema_fingerprint
    ):
        raise DecisionSnapshotIntegrityError(
            f"{source.dataset.value} Silver identity differs from its registered spec"
        )
    expected_path = PurePosixPath(
        f"dataset={source.dataset.value}",
        f"version={manifest.dataset_version}",
        "manifest.json",
    ).as_posix()
    if source.reference.path != expected_path:
        raise DecisionSnapshotIntegrityError(
            f"{source.dataset.value} Silver reference is not at its canonical version path"
        )
    if manifest.created_at > decision_time:
        raise DecisionSnapshotIntegrityError(
            f"{source.dataset.value} Silver artifact was created after decision_time"
        )
    if manifest.quality.status.value == "red":
        raise DecisionSnapshotIntegrityError(
            f"{source.dataset.value} RED Silver artifact cannot enter a snapshot"
        )

    records = _load_typed_silver_records(
        source.dataset,
        manifest_path=manifest_path,
        manifest_sha256=source.reference.sha256,
        schema_version=manifest.schema_version,
    )
    _require_history_causal_to_artifact(
        records,
        artifact_created_at=manifest.created_at,
        dataset=source.dataset,
    )
    return _LoadedSilverInput(
        binding_source=source,
        manifest=manifest,
        records=records,
    )


def _load_typed_silver_records(
    dataset: DatasetName,
    *,
    manifest_path: Path,
    manifest_sha256: str,
    schema_version: str,
) -> tuple[BaseModel, ...]:
    values: tuple[BaseModel, ...]
    try:
        if dataset is DatasetName.SECURITY_MASTER:
            values = cast(
                tuple[BaseModel, ...],
                (load_observed_master_history if schema_version == OBSERVED_SECURITY_MASTER_SCHEMA
                 else load_security_master_history)(
                    manifest_path,
                    expected_manifest_sha256=manifest_sha256,
                ),
            )
        elif dataset is DatasetName.TRADING_CALENDAR:
            values = cast(
                tuple[BaseModel, ...],
                load_trading_calendar(
                    manifest_path,
                    expected_manifest_sha256=manifest_sha256,
                ),
            )
        elif dataset is DatasetName.INDUSTRY_TAXONOMY:
            values = cast(
                tuple[BaseModel, ...],
                load_industry_taxonomy(
                    manifest_path,
                    expected_manifest_sha256=manifest_sha256,
                ),
            )
        elif dataset is DatasetName.INDUSTRY_MEMBERSHIP:
            values = cast(
                tuple[BaseModel, ...],
                load_industry_membership_history(
                    manifest_path,
                    expected_manifest_sha256=manifest_sha256,
                ),
            )
        elif dataset is DatasetName.FUNDAMENTAL_PIT:
            values = cast(
                tuple[BaseModel, ...],
                load_fundamental_fact_history(
                    manifest_path,
                    expected_manifest_sha256=manifest_sha256,
                ),
            )
        elif dataset is DatasetName.CORPORATE_ACTION:
            values = cast(
                tuple[BaseModel, ...],
                (load_qualified_cash_history if schema_version == QUALIFIED_CASH_ACTION_HISTORY_SPEC.schema_version else load_corporate_action_history)(
                    manifest_path,
                    expected_manifest_sha256=manifest_sha256,
                ),
            )
        elif dataset is DatasetName.ANNOUNCEMENT:
            values = cast(
                tuple[BaseModel, ...],
                load_announcement_metadata_history(
                    manifest_path,
                    expected_manifest_sha256=manifest_sha256,
                ),
            )
        else:
            raise AssertionError(f"unsupported Silver snapshot dataset: {dataset.value}")
    except (ManifestIntegrityError, OSError, TypeError, ValueError) as error:
        raise DecisionSnapshotIntegrityError(
            f"{dataset.value} failed typed Silver replay: {error}"
        ) from error
    return values


def _load_expected_universe_proof(
    *,
    layout: LakeLayout,
    reference: ManifestRef,
) -> tuple[ExpectedUniverseArtifact, ExpectedUniverseSnapshot]:
    artifact_path = _resolve_silver_reference(layout, reference)
    _, payload = _read_regular_file_without_symlinks(artifact_path)
    if sha256_bytes(payload) != reference.sha256:
        raise DecisionSnapshotIntegrityError(
            "expected-universe bytes differ from their external SHA-256"
        )
    raw = _strict_json_object(payload)
    if raw.get("format_version") != "expected-universe-artifact.v1":
        raise DecisionSnapshotIntegrityError("unknown expected-universe artifact format_version")
    try:
        artifact = ExpectedUniverseArtifact.model_validate_json(payload, strict=True)
    except (ValidationError, ValueError) as error:
        raise DecisionSnapshotIntegrityError(
            f"expected-universe contract validation failed: {error}"
        ) from error
    if payload != canonical_expected_universe_artifact_bytes(artifact):
        raise DecisionSnapshotIntegrityError(
            "expected-universe bytes are not canonical JSON"
        )
    try:
        universe = load_expected_universe_artifact(layout.silver, reference)
    except (ExpectedUniverseArtifactIntegrityError, OSError) as error:
        raise DecisionSnapshotIntegrityError(
            f"expected-universe source replay failed: {error}"
        ) from error
    return artifact, universe


def _verify_expected_universe_sources(
    *,
    artifact: ExpectedUniverseArtifact,
    universe: ExpectedUniverseSnapshot,
    expected_reference: ManifestRef,
    decision_time: datetime,
    security_source: DecisionSnapshotSource,
    calendar_source: DecisionSnapshotSource,
    security_manifest: SilverManifest,
    calendar_manifest: SilverManifest,
) -> None:
    if artifact.snapshot.decision_time != _utc_text(decision_time):
        raise DecisionSnapshotIntegrityError(
            "expected-universe nested decision_time differs from snapshot cutoff"
        )
    if universe.decision_time != decision_time:
        raise DecisionSnapshotIntegrityError(
            "replayed expected-universe decision_time differs from snapshot cutoff"
        )
    if artifact.security_master_manifest != security_source.reference:
        raise DecisionSnapshotIntegrityError(
            "expected-universe security-master ref differs from snapshot input"
        )
    if artifact.calendar_manifest != calendar_source.reference:
        raise DecisionSnapshotIntegrityError(
            "expected-universe calendar ref differs from snapshot input"
        )
    if (
        universe.security_master_version != security_manifest.dataset_version
        or artifact.snapshot.security_master_version != security_manifest.dataset_version
    ):
        raise DecisionSnapshotIntegrityError(
            "expected-universe security-master version differs from exact manifest"
        )
    if (
        universe.calendar_version != calendar_manifest.dataset_version
        or artifact.snapshot.calendar_version != calendar_manifest.dataset_version
    ):
        raise DecisionSnapshotIntegrityError(
            "expected-universe calendar version differs from exact manifest"
        )
    if security_manifest.created_at > decision_time or calendar_manifest.created_at > decision_time:
        raise DecisionSnapshotIntegrityError(
            "expected-universe source manifest was created after decision_time"
        )
    expected_path = PurePosixPath(
        "_metadata",
        "expected-universe",
        "snapshots",
        f"snapshot_sha256={expected_reference.sha256}",
        "snapshot.json",
    ).as_posix()
    if expected_reference.path != expected_path:
        raise DecisionSnapshotIntegrityError(
            "expected-universe reference is not at its canonical content path"
        )


def _expected_universe_binding(
    *,
    universe: ExpectedUniverseSnapshot,
    artifact: ExpectedUniverseArtifact,
    reference: ManifestRef,
) -> ExpectedUniverseBinding:
    return ExpectedUniverseBinding(
        artifact_path=reference.path,
        artifact_sha256=reference.sha256,
        universe_hash=universe.universe_hash,
        decision_time=universe.decision_time,
        universe_count=universe.universe_count,
        coverage_status=universe.coverage_status,
        warning_codes=universe.warning_codes,
        requested_exchanges=universe.requested_exchanges,
        covered_exchanges=universe.covered_exchanges,
        unsupported_exchanges=universe.unsupported_exchanges,
        security_master_version=universe.security_master_version,
        security_master_manifest_path=artifact.security_master_manifest.path,
        security_master_manifest_sha256=artifact.security_master_manifest.sha256,
        calendar_version=universe.calendar_version,
        calendar_manifest_path=artifact.calendar_manifest.path,
        calendar_manifest_sha256=artifact.calendar_manifest.sha256,
    )


def _projection_scopes(
    *,
    universe: ExpectedUniverseSnapshot,
    profile: DecisionProjectionProfile,
) -> dict[DatasetName, ProjectionScope]:
    universe_scope = create_projection_scope(
        kind=ProjectionScopeKind.EXPECTED_UNIVERSE_RECORDS,
        expected_universe_hash=universe.universe_hash,
        exchanges=universe.requested_exchanges,
    )
    market_scope = create_projection_scope(
        kind=ProjectionScopeKind.MARKET_HISTORY,
        expected_universe_hash=universe.universe_hash,
        exchanges=universe.requested_exchanges,
        start_date=profile.market_start_date,
        end_date=profile.market_end_date,
    )
    industry_scope = create_projection_scope(
        kind=ProjectionScopeKind.INDUSTRY_CLASSIFICATION,
        expected_universe_hash=universe.universe_hash,
        taxonomy=profile.taxonomy,
        taxonomy_version=profile.taxonomy_version,
        industry_level=profile.industry_level,
    )
    symbol_scope = create_projection_scope(
        kind=ProjectionScopeKind.SYMBOL_HISTORY,
        expected_universe_hash=universe.universe_hash,
        start_date=profile.symbol_history_start_date,
        end_date=profile.symbol_history_end_date,
    )
    return {
        DatasetName.SECURITY_MASTER: universe_scope,
        DatasetName.TRADING_CALENDAR: universe_scope,
        DatasetName.DAILY_BAR: market_scope,
        DatasetName.DAILY_INDICATOR: market_scope,
        DatasetName.ADJUSTMENT_FACTOR: market_scope,
        DatasetName.SUSPENSION: market_scope,
        DatasetName.INDUSTRY_TAXONOMY: industry_scope,
        DatasetName.INDUSTRY_MEMBERSHIP: industry_scope,
        DatasetName.FUNDAMENTAL_PIT: symbol_scope,
        DatasetName.CORPORATE_ACTION: symbol_scope,
        DatasetName.ANNOUNCEMENT: symbol_scope,
    }


def _domain_projections(
    *,
    silver_inputs: dict[DatasetName, _LoadedSilverInput],
    universe: ExpectedUniverseSnapshot,
    decision_time: datetime,
    profile: DecisionProjectionProfile,
) -> dict[DatasetName, ReplayedProjection]:
    security_input = silver_inputs[DatasetName.SECURITY_MASTER]
    if security_input.manifest.schema_version == OBSERVED_SECURITY_MASTER_SCHEMA:
        security_records = observed_master_records_at(
            cast(tuple[ObservedSecurityMasterRecord, ...], security_input.records), decision_time=decision_time)
    else:
        security_records = cast(tuple[SecurityMasterRecord, ...], security_input.records)
    calendar_records = cast(
        tuple[TradingSessionRecord, ...],
        silver_inputs[DatasetName.TRADING_CALENDAR].records,
    )
    taxonomy_records = cast(
        tuple[IndustryTaxonomyNode, ...],
        silver_inputs[DatasetName.INDUSTRY_TAXONOMY].records,
    )
    membership_records = cast(
        tuple[IndustryMembershipRecord, ...],
        silver_inputs[DatasetName.INDUSTRY_MEMBERSHIP].records,
    )
    fundamental_records = cast(
        tuple[FundamentalFactRecord, ...],
        silver_inputs[DatasetName.FUNDAMENTAL_PIT].records,
    )
    corporate_input = silver_inputs[DatasetName.CORPORATE_ACTION]
    corporate_selected: tuple[CorporateActionRecord, ...] | tuple[QualifiedCashActionRecord, ...]
    if corporate_input.manifest.schema_version == QUALIFIED_CASH_ACTION_HISTORY_SPEC.schema_version:
        corporate_selected = qualified_cash_actions_at(cast(tuple[QualifiedCashActionRecord, ...], corporate_input.records), decision_time, symbols=universe.symbols) if universe.symbols else ()
    else:
        corporate_selected = corporate_actions_at(cast(tuple[CorporateActionRecord, ...], corporate_input.records), decision_time, symbols=universe.symbols) if universe.symbols else ()
    announcement_records = cast(
        tuple[AnnouncementDocumentMetadata, ...],
        silver_inputs[DatasetName.ANNOUNCEMENT].records,
    )

    security_projection = tuple(universe.records)
    _require_projection_pit_cutoff(
        security_projection,
        decision_time=decision_time,
        artifact_created_at=silver_inputs[DatasetName.SECURITY_MASTER].manifest.created_at,
        dataset=DatasetName.SECURITY_MASTER,
    )
    security_history_by_symbol: dict[str, tuple[SecurityMasterRecord, ...]] = {}
    for symbol in tuple(sorted({record.symbol for record in security_records})):
        security_history_by_symbol[symbol] = tuple(
            record for record in security_records if record.symbol == symbol
        )
    if any(
        selected not in security_history_by_symbol.get(selected.symbol, ())
        for selected in security_projection
    ):
        raise DecisionSnapshotIntegrityError(
            "expected-universe record differs from exact security-master replay"
        )

    decision_date = decision_time.astimezone(_SHANGHAI).date()
    covered = set(universe.covered_exchanges)
    calendar_projection = tuple(
        sorted(
            (
                record
                for record in calendar_records
                if record.session_date == decision_date and record.exchange in covered
            ),
            key=lambda record: record.exchange.value,
        )
    )
    replayed_open = (
        open_exchanges_at(
            calendar_records,
            decision_time,
            exchanges=universe.covered_exchanges,
        )
        if universe.covered_exchanges
        else ()
    )
    if replayed_open != universe.open_exchanges:
        raise DecisionSnapshotIntegrityError(
            "calendar projection disagrees with expected-universe open exchanges"
        )
    _require_projection_pit_cutoff(
        calendar_projection,
        decision_time=decision_time,
        artifact_created_at=silver_inputs[DatasetName.TRADING_CALENDAR].manifest.created_at,
        dataset=DatasetName.TRADING_CALENDAR,
    )

    taxonomy_projection = industry_taxonomy_at(
        taxonomy_records,
        decision_time,
        taxonomy=profile.taxonomy,
        taxonomy_version=profile.taxonomy_version,
    )
    _require_projection_pit_cutoff(
        taxonomy_projection,
        decision_time=decision_time,
        artifact_created_at=silver_inputs[DatasetName.INDUSTRY_TAXONOMY].manifest.created_at,
        dataset=DatasetName.INDUSTRY_TAXONOMY,
    )
    universe_symbols = tuple(universe.symbols)
    membership_projection = _industry_membership_projection(
        membership_records,
        taxonomy_records=taxonomy_records,
        symbols=universe_symbols,
        decision_time=decision_time,
        profile=profile,
    )
    _require_projection_pit_cutoff(
        membership_projection,
        decision_time=decision_time,
        artifact_created_at=silver_inputs[DatasetName.INDUSTRY_MEMBERSHIP].manifest.created_at,
        dataset=DatasetName.INDUSTRY_MEMBERSHIP,
    )

    fundamental_projection = _fundamental_projection(
        fundamental_records,
        symbols=universe_symbols,
        decision_time=decision_time,
        start_date=profile.symbol_history_start_date,
        end_date=profile.symbol_history_end_date,
    )
    _require_projection_pit_cutoff(
        fundamental_projection,
        decision_time=decision_time,
        artifact_created_at=silver_inputs[DatasetName.FUNDAMENTAL_PIT].manifest.created_at,
        dataset=DatasetName.FUNDAMENTAL_PIT,
    )

    if universe_symbols:
        corporate_projection = tuple(
            record
            for record in corporate_selected
            if _in_shanghai_range(
                record.announced_at,
                profile.symbol_history_start_date,
                profile.symbol_history_end_date,
            )
        )
        announcement_projection = tuple(
            record
            for record in announcement_metadata_at(
                announcement_records,
                decision_time,
                symbols=universe_symbols,
            )
            if _in_shanghai_range(
                record.published_at,
                profile.symbol_history_start_date,
                profile.symbol_history_end_date,
            )
        )
    else:
        # ``announcement_metadata_at(..., symbols=None)`` means global, while an
        # empty expected universe means an intentionally empty projection.
        corporate_projection = ()
        announcement_projection = ()
    _require_projection_pit_cutoff(
        corporate_projection,
        decision_time=decision_time,
        artifact_created_at=silver_inputs[DatasetName.CORPORATE_ACTION].manifest.created_at,
        dataset=DatasetName.CORPORATE_ACTION,
    )
    _require_projection_pit_cutoff(
        announcement_projection,
        decision_time=decision_time,
        artifact_created_at=silver_inputs[DatasetName.ANNOUNCEMENT].manifest.created_at,
        dataset=DatasetName.ANNOUNCEMENT,
    )

    rows_by_dataset: dict[DatasetName, tuple[BaseModel, ...]] = {
        DatasetName.SECURITY_MASTER: cast(tuple[BaseModel, ...], security_projection),
        DatasetName.TRADING_CALENDAR: cast(tuple[BaseModel, ...], calendar_projection),
        DatasetName.INDUSTRY_TAXONOMY: cast(tuple[BaseModel, ...], taxonomy_projection),
        DatasetName.INDUSTRY_MEMBERSHIP: cast(tuple[BaseModel, ...], membership_projection),
        DatasetName.FUNDAMENTAL_PIT: cast(tuple[BaseModel, ...], fundamental_projection),
        DatasetName.CORPORATE_ACTION: cast(tuple[BaseModel, ...], corporate_projection),
        DatasetName.ANNOUNCEMENT: cast(tuple[BaseModel, ...], announcement_projection),
    }
    return {
        dataset: ReplayedProjection(
            _construction_token=_STORAGE_CONSTRUCTION_TOKEN,
            dataset=dataset,
            row_count=len(rows),
            content_sha256=_domain_projection_hash(
                dataset=dataset,
                schema_version=silver_inputs[dataset].manifest.schema_version,
                records=rows,
            ),
            rows=rows,
            schema_version=silver_inputs[dataset].manifest.schema_version,
        )
        for dataset, rows in rows_by_dataset.items()
    }


def _fundamental_projection(
    records: tuple[FundamentalFactRecord, ...],
    *,
    symbols: tuple[str, ...],
    decision_time: datetime,
    start_date: date,
    end_date: date,
) -> tuple[FundamentalFactRecord, ...]:
    if not symbols:
        return ()
    symbol_set = set(symbols)
    identities: dict[bytes, FundamentalStatementIdentity] = {}
    for record in records:
        available_at = record.pit.available_at
        if (
            record.symbol not in symbol_set
            or record.published_at > decision_time
            or available_at is None
            or available_at > decision_time
        ):
            continue
        identity = record.statement_identity
        key = _canonical_json_bytes(
            identity.model_dump(mode="json", exclude_none=False)
        )
        identities[key] = identity
    selected: list[FundamentalFactRecord] = []
    for key in sorted(identities):
        resolved = fundamental_statement_at(
            records,
            decision_time,
            identity=identities[key],
            expected_metrics=None,
        )
        selected.extend(
            record
            for record in resolved
            if start_date <= record.period_end <= end_date
        )
    return tuple(
        sorted(
            selected,
            key=lambda record: _canonical_json_bytes(
                record.model_dump(mode="json", exclude_none=False)
            ),
        )
    )


def _industry_membership_projection(
    records: tuple[IndustryMembershipRecord, ...],
    *,
    taxonomy_records: tuple[IndustryTaxonomyNode, ...],
    symbols: tuple[str, ...],
    decision_time: datetime,
    profile: DecisionProjectionProfile,
) -> tuple[IndustryMembershipRecord, ...]:
    """Resolve exact expected symbols while preserving an intentional empty set.

    The v1 domain resolver currently reports ``NO_EFFECTIVE_MEMBERSHIP`` after
    correctly resolving an empty ``expected_symbols=()`` scope.  An empty legal
    universe is nevertheless a valid closed projection (for example a BSE-only
    request under the current unsupported-exchange policy), so only that exact
    terminal query condition is translated to the empty projection.  All data
    quality and missing taxonomy-scope failures remain fatal.
    """

    try:
        return industry_membership_at(
            records,
            taxonomy_records,
            decision_time,
            taxonomy=profile.taxonomy,
            taxonomy_version=profile.taxonomy_version,
            level=profile.industry_level,
            expected_symbols=symbols,
        )
    except DataQualityError as error:
        error_codes = tuple(issue.code for issue in error.report.issues)
        if not symbols and error_codes == ("NO_EFFECTIVE_MEMBERSHIP",):
            return ()
        raise


def _market_projections(
    *,
    layout: LakeLayout,
    sources: dict[DatasetName, DecisionSnapshotSource],
    universe: ExpectedUniverseSnapshot,
    decision_time: datetime,
    profile: DecisionProjectionProfile,
    scopes: dict[DatasetName, ProjectionScope],
) -> tuple[
    dict[DatasetName, DatasetArtifactBinding],
    dict[DatasetName, ReplayedProjection],
]:
    heads = tuple(
        MarketHeadBinding(dataset=dataset, reference=sources[dataset].reference)
        for dataset in sorted(_MARKET_SPECS, key=lambda item: item.value)
    )
    bindings: dict[DatasetName, DatasetArtifactBinding] = {}
    projections: dict[DatasetName, ReplayedProjection] = {}
    try:
        with open_verified_market_catalog(
            layout.root,
            heads,
            decision_time=decision_time,
        ) as catalog:
            for head in heads:
                dataset = head.dataset
                spec = _MARKET_SPECS[dataset]
                attestation = catalog.attestation(dataset)
                if attestation.reference != head.reference:
                    raise DecisionSnapshotIntegrityError(
                        f"{dataset.value} market replay returned another head reference"
                    )
                if attestation.commit_created_at > decision_time:
                    raise DecisionSnapshotIntegrityError(
                        f"{dataset.value} market commit was created after decision_time"
                    )
                if universe.symbols:
                    projected = catalog.select_arrow(
                        dataset,
                        start_date=profile.market_start_date,
                        end_date=profile.market_end_date,
                        symbols=tuple(universe.symbols),
                    )
                else:
                    projected = pa.Table.from_pylist([], schema=spec.arrow_schema)
                projection_hash = canonical_market_table_content_hash(
                    projected,
                    spec=spec,
                )
                projection = ReplayedProjection(
                    _construction_token=_STORAGE_CONSTRUCTION_TOKEN,
                    dataset=dataset,
                    row_count=projected.num_rows,
                    content_sha256=projection_hash,
                    rows=projected,
                )
                projections[dataset] = projection
                bindings[dataset] = DatasetArtifactBinding(
                    dataset=dataset,
                    artifact_kind=DatasetArtifactKind.MARKET_DATASET_COMMIT,
                    manifest_format_version="dataset-commit-manifest.v1",
                    manifest_path=head.reference.path,
                    manifest_sha256=head.reference.sha256,
                    dataset_version=attestation.dataset_version,
                    schema_version=spec.schema_version,
                    reader_version=P3_DATASET_READER_VERSIONS[dataset],
                    artifact_created_at=attestation.commit_created_at,
                    effective_quality=attestation.effective_status,
                    projection=ResolvedProjectionBinding(
                        decision_time=decision_time,
                        resolver_version=P3_DATASET_RESOLVER_VERSIONS[dataset],
                        scope=scopes[dataset],
                        projected_row_count=projected.num_rows,
                        projected_content_sha256=projection_hash,
                    ),
                )
    except DecisionSnapshotIntegrityError:
        raise
    except (AnalyticsCatalogError, OSError, TypeError, ValueError) as error:
        raise DecisionSnapshotIntegrityError(
            f"market input closure failed complete replay: {error}"
        ) from error
    return bindings, projections


def _domain_projection_hash(
    *,
    dataset: DatasetName,
    schema_version: str,
    records: tuple[BaseModel, ...],
) -> str:
    canonical_rows = sorted(
        (
            record.model_dump(mode="json", exclude_none=False)
            for record in records
        ),
        key=_canonical_json_bytes,
    )
    envelope = {
        "algorithm": _DOMAIN_PROJECTION_HASH_VERSION,
        "dataset": dataset.value,
        "row_count": len(canonical_rows),
        "schema_version": schema_version,
        "rows": canonical_rows,
    }
    return hashlib.sha256(_canonical_json_bytes(envelope)).hexdigest()


def _require_history_causal_to_artifact(
    records: tuple[BaseModel, ...],
    *,
    artifact_created_at: datetime,
    dataset: DatasetName,
) -> None:
    for record in records:
        pits = _nested_pit_values(record)
        if not pits:
            raise DecisionSnapshotIntegrityError(
                f"{dataset.value} replay row has no canonical PIT lineage"
            )
        for pit in pits:
            if pit.observed_at > pit.ingested_at:
                raise DecisionSnapshotIntegrityError(
                    f"{dataset.value} PIT observation is later than ingestion"
                )
            if pit.ingested_at > artifact_created_at:
                raise DecisionSnapshotIntegrityError(
                    f"{dataset.value} PIT ingestion is later than owning artifact"
                )
            if (
                pit.source_updated_at is not None
                and pit.source_updated_at > artifact_created_at
            ):
                raise DecisionSnapshotIntegrityError(
                    f"{dataset.value} source update is later than owning artifact"
                )


def _require_projection_pit_cutoff(
    records: tuple[BaseModel, ...],
    *,
    decision_time: datetime,
    artifact_created_at: datetime,
    dataset: DatasetName,
) -> None:
    for record in records:
        pits = _nested_pit_values(record)
        if not pits:
            raise DecisionSnapshotIntegrityError(
                f"{dataset.value} selected row has no canonical PIT lineage"
            )
        for pit in pits:
            if pit.available_at is None or pit.available_at > decision_time:
                raise DecisionSnapshotIntegrityError(
                    f"{dataset.value} selected PIT was unavailable at decision_time"
                )
            if pit.observed_at > pit.ingested_at or pit.ingested_at > artifact_created_at:
                raise DecisionSnapshotIntegrityError(
                    f"{dataset.value} selected PIT violates artifact clock causality"
                )
            if pit.observed_at > decision_time or pit.ingested_at > decision_time:
                raise DecisionSnapshotIntegrityError(
                    f"{dataset.value} selected PIT was observed after decision_time"
                )
            if pit.source_updated_at is not None and (
                pit.source_updated_at > artifact_created_at
                or pit.source_updated_at > decision_time
            ):
                raise DecisionSnapshotIntegrityError(
                    f"{dataset.value} selected source update is after its cutoff"
                )


def _nested_pit_values(value: object) -> tuple[PITMetadata, ...]:
    found: list[PITMetadata] = []
    if isinstance(value, PITMetadata):
        found.append(value)
    elif isinstance(value, BaseModel):
        for field_name in type(value).model_fields:
            found.extend(_nested_pit_values(getattr(value, field_name)))
    elif isinstance(value, Mapping):
        for nested in value.values():
            found.extend(_nested_pit_values(nested))
    elif isinstance(value, (tuple, list)):
        for nested in value:
            found.extend(_nested_pit_values(nested))
    return tuple(found)


def _in_shanghai_range(value: datetime, start_date: date, end_date: date) -> bool:
    local_date = value.astimezone(_SHANGHAI).date()
    return start_date <= local_date <= end_date


def _canonical_sources(
    values: Iterable[DecisionSnapshotSource],
) -> tuple[DecisionSnapshotSource, ...]:
    if isinstance(values, (str, bytes)):
        raise TypeError("sources must be an iterable of DecisionSnapshotSource")
    materialized = tuple(values)
    if any(type(source) is not DecisionSnapshotSource for source in materialized):
        raise TypeError("sources must contain only exact DecisionSnapshotSource values")
    datasets = tuple(source.dataset for source in materialized)
    if len(datasets) != len(set(datasets)):
        raise ValueError("sources must not contain duplicate datasets")
    expected = P3_DECISION_INPUT_DATASETS
    if tuple(sorted(datasets, key=lambda item: item.value)) != expected:
        missing = tuple(dataset.value for dataset in expected if dataset not in set(datasets))
        extra = tuple(dataset.value for dataset in datasets if dataset not in set(expected))
        raise ValueError(
            f"sources must be the exact P3 dataset set; missing={missing}, extra={extra}"
        )
    references = tuple(
        (source.reference.path, source.reference.sha256) for source in materialized
    )
    if len(references) != len(set(references)):
        raise ValueError("sources must not reuse one exact manifest reference")
    return tuple(sorted(materialized, key=lambda source: source.dataset.value))


def _validate_profile_cutoff(
    profile: DecisionProjectionProfile,
    *,
    decision_time: datetime,
) -> None:
    if not isinstance(profile, DecisionProjectionProfile):
        raise TypeError("profile must be a DecisionProjectionProfile")
    decision_date = decision_time.astimezone(_SHANGHAI).date()
    if profile.market_end_date > decision_date:
        raise ValueError("market_end_date cannot be later than the Shanghai decision date")
    if profile.symbol_history_end_date > decision_date:
        raise ValueError(
            "symbol_history_end_date cannot be later than the Shanghai decision date"
        )


def _profile_from_snapshot(snapshot: DecisionInputSnapshot) -> DecisionProjectionProfile:
    by_dataset = {binding.dataset: binding for binding in snapshot.datasets}
    market_scope = by_dataset[DatasetName.DAILY_BAR].projection.scope
    symbol_scope = by_dataset[DatasetName.FUNDAMENTAL_PIT].projection.scope
    industry_scope = by_dataset[DatasetName.INDUSTRY_TAXONOMY].projection.scope
    if (
        market_scope.start_date is None
        or market_scope.end_date is None
        or symbol_scope.start_date is None
        or symbol_scope.end_date is None
        or industry_scope.taxonomy is None
        or industry_scope.taxonomy_version is None
        or industry_scope.industry_level is None
    ):
        raise DecisionSnapshotIntegrityError(
            "snapshot projection profile is incomplete"
        )
    profile = DecisionProjectionProfile(
        market_start_date=market_scope.start_date,
        market_end_date=market_scope.end_date,
        symbol_history_start_date=symbol_scope.start_date,
        symbol_history_end_date=symbol_scope.end_date,
        taxonomy=industry_scope.taxonomy,
        taxonomy_version=industry_scope.taxonomy_version,
        industry_level=industry_scope.industry_level,
    )
    _validate_profile_cutoff(profile, decision_time=snapshot.decision_time)
    return profile


def _p3_module_states() -> tuple[ModuleState, ...]:
    values = (
        ModuleState(
            module="announcements",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(DatasetName.ANNOUNCEMENT,),
        ),
        ModuleState(
            module="corporate_actions",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(DatasetName.CORPORATE_ACTION,),
        ),
        ModuleState(
            module="fundamentals",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(DatasetName.FUNDAMENTAL_PIT,),
        ),
        ModuleState(
            module="industry",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(
                DatasetName.INDUSTRY_MEMBERSHIP,
                DatasetName.INDUSTRY_TAXONOMY,
            ),
        ),
        ModuleState(
            module="legal_universe",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(
                DatasetName.SECURITY_MASTER,
                DatasetName.TRADING_CALENDAR,
            ),
        ),
        ModuleState(
            module="market_data",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(
                DatasetName.ADJUSTMENT_FACTOR,
                DatasetName.DAILY_BAR,
                DatasetName.DAILY_INDICATOR,
                DatasetName.SUSPENSION,
            ),
        ),
        ModuleState(
            module="market_rule",
            requirement=ModuleRequirement.OPTIONAL,
            status=ModuleInputStatus.DISABLED,
            input_datasets=(DatasetName.MARKET_RULE,),
            reason_code="P3_V1_INPUT_NOT_BOUND",
            reason="Market-rule history is outside the P3 v1 snapshot binding.",
        ),
        ModuleState(
            module="security_trading_event",
            requirement=ModuleRequirement.OPTIONAL,
            status=ModuleInputStatus.DISABLED,
            input_datasets=(DatasetName.SECURITY_TRADING_EVENT,),
            reason_code="P3_V1_INPUT_NOT_BOUND",
            reason="Security-trading-event history is outside the P3 v1 snapshot binding.",
        ),
    )
    return tuple(sorted(values, key=lambda state: state.module))

__all__ = [
    "DecisionProjectionProfile",
    "DecisionSnapshotSource",
    "ReplayedDecisionInputs",
    "ReplayedProjection",
]
