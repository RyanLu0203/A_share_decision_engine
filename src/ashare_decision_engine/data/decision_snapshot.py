"""Pure contracts for one immutable historical decision-input snapshot.

This module binds exact replay roots and the point-in-time projections derived
from them.  It deliberately performs no filesystem, database, clock, provider,
model, policy, or portfolio work.  A later storage boundary must replay every
manifest and resolver before treating the declared projection hashes as trusted.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Annotated, Final, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.expected_universe import UniverseCoverageStatus
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange

DECISION_INPUT_SNAPSHOT_FORMAT_VERSION: Final[
    Literal["decision-input-snapshot.v1"]
] = "decision-input-snapshot.v1"
_SHANGHAI = ZoneInfo("Asia/Shanghai")

type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type VersionIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]*$"),
]
type ModuleIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_.-]*$"),
]
type TaxonomyIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_.-]*$"),
]
type ReasonCode = Annotated[
    str,
    Field(min_length=2, max_length=64, pattern=r"^[A-Z][A-Z0-9_]*$"),
]


class DatasetArtifactKind(StrEnum):
    """Closed storage-root kinds admitted by the v1 snapshot."""

    SILVER_MANIFEST = "silver_manifest"
    MARKET_DATASET_COMMIT = "market_dataset_commit"


class ModuleRequirement(StrEnum):
    """Whether a module is mandatory for this snapshot profile."""

    REQUIRED = "required"
    OPTIONAL = "optional"


class ModuleInputStatus(StrEnum):
    """Input readiness only; this is not a model or policy result."""

    ENABLED = "enabled"
    DEGRADED = "degraded"
    DISABLED = "disabled"


class ProjectionScopeKind(StrEnum):
    """Closed resolver parameter shapes used by the v1 snapshot profile."""

    EXPECTED_UNIVERSE_RECORDS = "expected_universe_records"
    MARKET_HISTORY = "market_history"
    INDUSTRY_CLASSIFICATION = "industry_classification"
    SYMBOL_HISTORY = "symbol_history"


class SnapshotIntegrityStatus(StrEnum):
    """Snapshot binding/replay integrity, deliberately separate from readiness."""

    GREEN = "green"


class SnapshotReadinessStatus(StrEnum):
    """Whether known coverage and module limitations require degradation."""

    READY = "ready"
    DEGRADED = "degraded"


P3_DECISION_INPUT_DATASETS: Final[tuple[DatasetName, ...]] = tuple(
    sorted(
        (
            DatasetName.SECURITY_MASTER,
            DatasetName.TRADING_CALENDAR,
            DatasetName.DAILY_BAR,
            DatasetName.DAILY_INDICATOR,
            DatasetName.ADJUSTMENT_FACTOR,
            DatasetName.SUSPENSION,
            DatasetName.INDUSTRY_TAXONOMY,
            DatasetName.INDUSTRY_MEMBERSHIP,
            DatasetName.FUNDAMENTAL_PIT,
            DatasetName.CORPORATE_ACTION,
            DatasetName.ANNOUNCEMENT,
        ),
        key=lambda item: item.value,
    )
)

_MARKET_COMMIT_DATASETS: Final[frozenset[DatasetName]] = frozenset(
    {
        DatasetName.DAILY_BAR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.SUSPENSION,
    }
)
_EXPECTED_UNIVERSE_RECORD_DATASETS: Final[frozenset[DatasetName]] = frozenset(
    {DatasetName.SECURITY_MASTER, DatasetName.TRADING_CALENDAR}
)
_INDUSTRY_DATASETS: Final[frozenset[DatasetName]] = frozenset(
    {DatasetName.INDUSTRY_MEMBERSHIP, DatasetName.INDUSTRY_TAXONOMY}
)
_SYMBOL_HISTORY_DATASETS: Final[frozenset[DatasetName]] = frozenset(
    {
        DatasetName.FUNDAMENTAL_PIT,
        DatasetName.CORPORATE_ACTION,
        DatasetName.ANNOUNCEMENT,
    }
)
_REQUIRED_MODULE_DATASETS: Final[dict[str, tuple[DatasetName, ...]]] = {
    "announcements": (DatasetName.ANNOUNCEMENT,),
    "corporate_actions": (DatasetName.CORPORATE_ACTION,),
    "fundamentals": (DatasetName.FUNDAMENTAL_PIT,),
    "industry": (DatasetName.INDUSTRY_MEMBERSHIP, DatasetName.INDUSTRY_TAXONOMY),
    "legal_universe": (DatasetName.SECURITY_MASTER, DatasetName.TRADING_CALENDAR),
    "market_data": (
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.DAILY_BAR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.SUSPENSION,
    ),
}
_OPTIONAL_UNAVAILABLE_MODULE_DATASETS: Final[dict[str, tuple[DatasetName, ...]]] = {
    "market_rule": (DatasetName.MARKET_RULE,),
    "security_trading_event": (DatasetName.SECURITY_TRADING_EVENT,),
}
_P3_MODULE_NAMES: Final[tuple[str, ...]] = tuple(
    sorted({*_REQUIRED_MODULE_DATASETS, *_OPTIONAL_UNAVAILABLE_MODULE_DATASETS})
)
P3_DATASET_READER_VERSIONS: Final[Mapping[DatasetName, str]] = MappingProxyType(
    {
        dataset: f"decision-snapshot.{dataset.value}.reader.v1"
        for dataset in P3_DECISION_INPUT_DATASETS
    }
)
P3_DATASET_RESOLVER_VERSIONS: Final[Mapping[DatasetName, str]] = MappingProxyType(
    {
        dataset: f"decision-snapshot.{dataset.value}.resolver.v1"
        for dataset in P3_DECISION_INPUT_DATASETS
    }
)


def p3_dataset_versions(dataset: DatasetName, schema_version: str) -> tuple[str, str]:
    """Select explicitly registered source epochs without changing v1 hashes."""
    from ashare_decision_engine.data.observed_security_master import OBSERVED_SECURITY_MASTER_SCHEMA
    from ashare_decision_engine.data.qualified_cash_actions import QUALIFIED_CASH_SCHEMA_VERSION

    if dataset is DatasetName.SECURITY_MASTER and schema_version == OBSERVED_SECURITY_MASTER_SCHEMA:
        return ("decision-snapshot.security_master.observed-history.reader.v2",
                "decision-snapshot.security_master.observed-history.resolver.v2")

    if dataset is DatasetName.CORPORATE_ACTION and schema_version == QUALIFIED_CASH_SCHEMA_VERSION:
        return ("decision-snapshot.corporate_action.qualified-cash.reader.v2",
                "decision-snapshot.corporate_action.qualified-cash.resolver.v2")
    return P3_DATASET_READER_VERSIONS[dataset], P3_DATASET_RESOLVER_VERSIONS[dataset]


class _StrictFrozenContract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        revalidate_instances="always",
    )


class ProjectionScope(_StrictFrozenContract):
    """Explicit, content-addressed parameters for one closed resolver profile.

    Date ranges are inclusive.  The owning snapshot additionally requires the
    end date not to exceed its Shanghai decision date.
    """

    format_version: Literal["decision-projection-scope.v1"] = (
        "decision-projection-scope.v1"
    )
    kind: ProjectionScopeKind
    expected_universe_hash: Sha256
    exchanges: tuple[Exchange, ...] = ()
    start_date: date | None = None
    end_date: date | None = None
    taxonomy: TaxonomyIdentifier | None = None
    taxonomy_version: VersionIdentifier | None = None
    industry_level: Annotated[StrictInt, Field(ge=1)] | None = None
    scope_sha256: Sha256

    @field_validator("exchanges")
    @classmethod
    def validate_exchanges(cls, value: tuple[Exchange, ...]) -> tuple[Exchange, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.value)):
            raise ValueError("projection exchanges must be sorted and unique")
        return value

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def require_exact_dates(cls, value: object, info: ValidationInfo) -> object:
        if info.mode == "json" and isinstance(value, str):
            try:
                parsed = date.fromisoformat(value)
            except ValueError as error:
                raise ValueError("projection dates must use canonical YYYY-MM-DD") from error
            if parsed.isoformat() != value:
                raise ValueError("projection dates must use canonical YYYY-MM-DD")
            return parsed
        if value is not None and type(value) is not date:
            raise ValueError("projection date bounds must be exact dates")
        return value

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if (
            self.start_date is not None
            and self.end_date is not None
            and self.start_date > self.end_date
        ):
            raise ValueError("projection start_date cannot be later than end_date")

        has_dates = self.start_date is not None and self.end_date is not None
        has_taxonomy = (
            self.taxonomy is not None
            and self.taxonomy_version is not None
            and self.industry_level is not None
        )
        if self.kind is ProjectionScopeKind.EXPECTED_UNIVERSE_RECORDS:
            valid_shape = bool(self.exchanges) and not has_dates and not has_taxonomy
        elif self.kind is ProjectionScopeKind.MARKET_HISTORY:
            valid_shape = bool(self.exchanges) and has_dates and not has_taxonomy
        elif self.kind is ProjectionScopeKind.INDUSTRY_CLASSIFICATION:
            valid_shape = not self.exchanges and not has_dates and has_taxonomy
        else:
            valid_shape = not self.exchanges and has_dates and not has_taxonomy

        partial_dates = (self.start_date is None) is not (self.end_date is None)
        partial_taxonomy = any(
            item is not None
            for item in (self.taxonomy, self.taxonomy_version, self.industry_level)
        ) and not has_taxonomy
        if not valid_shape or partial_dates or partial_taxonomy:
            raise ValueError("projection scope fields do not match its closed kind")
        if self.scope_sha256 != _projection_scope_hash(self):
            raise ValueError("scope_sha256 does not match canonical projection scope")
        return self


class ResolvedProjectionBinding(_StrictFrozenContract):
    """Deterministic description of one manifest-derived PIT projection.

    The hashes are immutable declarations at this pure-domain layer.  They do
    not become replay attestations until a storage reader reruns the named
    resolver against the exact manifest and exact scope.
    """

    format_version: Literal["resolved-pit-projection.v1"] = "resolved-pit-projection.v1"
    decision_time: datetime
    resolver_version: VersionIdentifier
    scope: ProjectionScope
    projected_row_count: Annotated[StrictInt, Field(ge=0)]
    projected_content_sha256: Sha256

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="projection decision_time")

class DatasetArtifactBinding(_StrictFrozenContract):
    """One immutable dataset replay root plus its separately hashed PIT view."""

    format_version: Literal["decision-dataset-binding.v1"] = "decision-dataset-binding.v1"
    dataset: DatasetName
    artifact_kind: DatasetArtifactKind
    manifest_format_version: Literal["silver-manifest.v1", "dataset-commit-manifest.v1"]
    manifest_path: Annotated[str, Field(min_length=1, max_length=512)]
    manifest_sha256: Sha256
    dataset_version: Sha256
    schema_version: VersionIdentifier
    reader_version: VersionIdentifier
    artifact_created_at: datetime
    effective_quality: QualityStatus
    projection: ResolvedProjectionBinding

    @field_validator("manifest_path")
    @classmethod
    def validate_manifest_path_syntax(cls, value: str) -> str:
        return _safe_relative_posix_path(value)

    @field_validator("artifact_created_at")
    @classmethod
    def normalize_artifact_created_at(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="artifact_created_at")

    @model_validator(mode="after")
    def validate_artifact_identity(self) -> Self:
        if self.effective_quality is QualityStatus.RED:
            raise ValueError("a RED effective dataset cannot be bound into a decision snapshot")

        if self.artifact_kind is DatasetArtifactKind.SILVER_MANIFEST:
            if self.manifest_format_version != "silver-manifest.v1":
                raise ValueError("silver_manifest requires silver-manifest.v1")
            expected_path = PurePosixPath(
                f"dataset={self.dataset.value}",
                f"version={self.dataset_version}",
                "manifest.json",
            ).as_posix()
        else:
            if self.manifest_format_version != "dataset-commit-manifest.v1":
                raise ValueError(
                    "market_dataset_commit requires dataset-commit-manifest.v1"
                )
            if self.manifest_sha256 != self.dataset_version:
                raise ValueError(
                    "market dataset commit SHA-256 must equal its dataset_version"
                )
            expected_path = PurePosixPath(
                "_metadata",
                f"dataset={self.dataset.value}",
                "commits",
                f"dataset_version={self.dataset_version}",
                "manifest.json",
            ).as_posix()

        if self.manifest_path != expected_path:
            raise ValueError(
                "manifest_path must be the exact content-addressed path for its "
                "dataset, artifact kind, and version"
            )
        return self


class ExpectedUniverseBinding(_StrictFrozenContract):
    """Exact deterministic expected-universe evidence retained by the snapshot.

    ``expected-universe-artifact.v1`` has no creation clock.  It may therefore
    be materialized after the cutoff only as derived proof replayed from the two
    source manifests named here; it is never evidence that the derived JSON was
    itself present at ``decision_time``.
    """

    format_version: Literal["expected-universe-binding.v1"] = (
        "expected-universe-binding.v1"
    )
    artifact_format_version: Literal["expected-universe-artifact.v1"] = (
        "expected-universe-artifact.v1"
    )
    artifact_path: Annotated[str, Field(min_length=1, max_length=512)]
    artifact_sha256: Sha256
    universe_hash: Sha256
    decision_time: datetime
    universe_count: Annotated[StrictInt, Field(ge=0)]
    coverage_status: UniverseCoverageStatus
    warning_codes: tuple[str, ...]
    requested_exchanges: Annotated[tuple[Exchange, ...], Field(min_length=1)]
    covered_exchanges: tuple[Exchange, ...]
    unsupported_exchanges: tuple[Exchange, ...]
    security_master_version: Sha256
    security_master_manifest_path: Annotated[str, Field(min_length=1, max_length=512)]
    security_master_manifest_sha256: Sha256
    calendar_version: Sha256
    calendar_manifest_path: Annotated[str, Field(min_length=1, max_length=512)]
    calendar_manifest_sha256: Sha256

    @field_validator("artifact_path")
    @classmethod
    def validate_artifact_path_syntax(cls, value: str) -> str:
        return _safe_relative_posix_path(value)

    @field_validator("security_master_manifest_path", "calendar_manifest_path")
    @classmethod
    def validate_source_manifest_path_syntax(cls, value: str) -> str:
        return _safe_relative_posix_path(value)

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="expected-universe decision_time")

    @field_validator("warning_codes")
    @classmethod
    def validate_warning_codes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not code or code != code.strip() for code in value):
            raise ValueError("expected-universe warning codes must be nonblank and canonical")
        if value != tuple(sorted(set(value))):
            raise ValueError("expected-universe warning codes must be sorted and unique")
        return value

    @field_validator("requested_exchanges", "covered_exchanges", "unsupported_exchanges")
    @classmethod
    def validate_exchanges(cls, value: tuple[Exchange, ...]) -> tuple[Exchange, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.value)):
            raise ValueError("expected-universe exchanges must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_artifact_identity(self) -> Self:
        expected_path = PurePosixPath(
            "_metadata",
            "expected-universe",
            "snapshots",
            f"snapshot_sha256={self.artifact_sha256}",
            "snapshot.json",
        ).as_posix()
        if self.artifact_path != expected_path:
            raise ValueError(
                "expected-universe artifact_path must bind its exact content SHA-256"
            )
        expected_security_path = PurePosixPath(
            f"dataset={DatasetName.SECURITY_MASTER.value}",
            f"version={self.security_master_version}",
            "manifest.json",
        ).as_posix()
        if self.security_master_manifest_path != expected_security_path:
            raise ValueError("expected-universe security-master path does not bind its version")
        expected_calendar_path = PurePosixPath(
            f"dataset={DatasetName.TRADING_CALENDAR.value}",
            f"version={self.calendar_version}",
            "manifest.json",
        ).as_posix()
        if self.calendar_manifest_path != expected_calendar_path:
            raise ValueError("expected-universe calendar path does not bind its version")
        requested = set(self.requested_exchanges)
        covered = set(self.covered_exchanges)
        unsupported = set(self.unsupported_exchanges)
        if covered & unsupported or covered | unsupported != requested:
            raise ValueError(
                "covered and unsupported exchanges must partition requested exchanges"
            )
        expected_coverage_status = (
            UniverseCoverageStatus.DEGRADED
            if unsupported
            else UniverseCoverageStatus.FULL_A_SHARE
            if requested == set(Exchange)
            else UniverseCoverageStatus.SCOPED
        )
        if self.coverage_status is not expected_coverage_status:
            raise ValueError("coverage_status does not match the bound exchange scope")
        expected_warnings = (
            tuple(
                f"EXPECTED_UNIVERSE_UNSUPPORTED_EXCHANGE:{exchange.value}"
                for exchange in self.unsupported_exchanges
            )
            if self.coverage_status is UniverseCoverageStatus.DEGRADED
            else ("EXPECTED_UNIVERSE_SCOPED_COVERAGE",)
            if self.coverage_status is UniverseCoverageStatus.SCOPED
            else ()
        )
        if self.warning_codes != expected_warnings:
            raise ValueError("warning_codes do not match expected-universe coverage state")
        return self


class ModuleState(_StrictFrozenContract):
    """Versioned input-readiness state, without scores, weights, or actions."""

    format_version: Literal["decision-module-state.v1"] = "decision-module-state.v1"
    module: ModuleIdentifier
    requirement: ModuleRequirement
    status: ModuleInputStatus
    input_datasets: tuple[DatasetName, ...]
    reason_code: ReasonCode | None = None
    reason: Annotated[str, Field(min_length=1, max_length=256)] | None = None

    @field_validator("input_datasets")
    @classmethod
    def validate_input_datasets(
        cls,
        value: tuple[DatasetName, ...],
    ) -> tuple[DatasetName, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.value)):
            raise ValueError("module input_datasets must be sorted and unique")
        return value

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str | None) -> str | None:
        if value is not None and (value != value.strip() or "\n" in value or "\r" in value):
            raise ValueError("module reason must be canonical single-line text")
        return value

    @model_validator(mode="after")
    def validate_status(self) -> Self:
        if self.requirement is ModuleRequirement.REQUIRED:
            if self.status is not ModuleInputStatus.ENABLED:
                raise ValueError("a required module cannot be degraded or disabled")
            if not self.input_datasets:
                raise ValueError("an enabled required module must name its input datasets")

        if self.status is ModuleInputStatus.ENABLED:
            if self.reason_code is not None or self.reason is not None:
                raise ValueError("an enabled module cannot carry a disable/degradation reason")
        elif self.reason_code is None or self.reason is None:
            raise ValueError("a degraded or disabled module requires a reason code and reason")
        return self


class DecisionInputSnapshot(_StrictFrozenContract):
    """Content-addressed, immutable binding for one historical input cutoff."""

    format_version: Literal["decision-input-snapshot.v1"] = (
        DECISION_INPUT_SNAPSHOT_FORMAT_VERSION
    )
    decision_time: datetime
    created_at: datetime
    code_version: VersionIdentifier
    config_version: VersionIdentifier
    config_sha256: Sha256
    integrity_status: SnapshotIntegrityStatus
    readiness_status: SnapshotReadinessStatus
    readiness_warning_codes: tuple[str, ...]
    history_coverage_attested: Literal[False] = False
    expected_universe: ExpectedUniverseBinding
    datasets: Annotated[tuple[DatasetArtifactBinding, ...], Field(min_length=1)]
    module_states: Annotated[tuple[ModuleState, ...], Field(min_length=8, max_length=8)]
    supersedes_snapshot_id: Sha256 | None = None
    content_hash: Sha256
    snapshot_id: Sha256

    @field_validator("decision_time", "created_at")
    @classmethod
    def normalize_timestamps(cls, value: datetime, info: ValidationInfo) -> datetime:
        field_name = info.field_name or "snapshot timestamp"
        return _aware_utc(value, field_name=field_name)

    @field_validator("readiness_warning_codes")
    @classmethod
    def validate_readiness_warning_codes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not code or code != code.strip() for code in value):
            raise ValueError("readiness warning codes must be nonblank and canonical")
        if value != tuple(sorted(set(value))):
            raise ValueError("readiness warning codes must be sorted and unique")
        return value

    @field_validator("datasets")
    @classmethod
    def validate_dataset_order(
        cls,
        value: tuple[DatasetArtifactBinding, ...],
    ) -> tuple[DatasetArtifactBinding, ...]:
        keys = tuple(binding.dataset.value for binding in value)
        if keys != tuple(sorted(set(keys))):
            raise ValueError("dataset bindings must be sorted and dataset-unique")
        return value

    @field_validator("module_states")
    @classmethod
    def validate_module_order(cls, value: tuple[ModuleState, ...]) -> tuple[ModuleState, ...]:
        keys = tuple(state.module for state in value)
        if keys != tuple(sorted(set(keys))):
            raise ValueError("module states must be sorted and module-unique")
        return value

    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        if self.decision_time > self.created_at:
            raise ValueError("decision_time cannot be later than snapshot created_at")
        if self.expected_universe.decision_time != self.decision_time:
            raise ValueError("expected-universe decision_time must equal snapshot decision_time")

        by_dataset = {binding.dataset: binding for binding in self.datasets}
        if tuple(by_dataset) != P3_DECISION_INPUT_DATASETS:
            missing = tuple(
                dataset.value
                for dataset in P3_DECISION_INPUT_DATASETS
                if dataset not in by_dataset
            )
            extra = tuple(
                dataset.value
                for dataset in by_dataset
                if dataset not in set(P3_DECISION_INPUT_DATASETS)
            )
            raise ValueError(
                f"snapshot must bind the exact P3 input profile; missing={missing}, extra={extra}"
            )

        for binding in self.datasets:
            expected_kind = (
                DatasetArtifactKind.MARKET_DATASET_COMMIT
                if binding.dataset in _MARKET_COMMIT_DATASETS
                else DatasetArtifactKind.SILVER_MANIFEST
            )
            if binding.artifact_kind is not expected_kind:
                raise ValueError(
                    f"{binding.dataset.value} requires artifact kind {expected_kind.value}"
                )
            if binding.artifact_created_at > self.decision_time:
                raise ValueError(
                    f"{binding.dataset.value} artifact was created after decision_time"
                )
            reader, resolver = p3_dataset_versions(binding.dataset, binding.schema_version)
            if binding.reader_version != reader:
                raise ValueError(
                    f"{binding.dataset.value} reader_version is not admitted by v1"
                )
            if binding.projection.decision_time != self.decision_time:
                raise ValueError(
                    f"{binding.dataset.value} projection uses a different decision_time"
                )
            if (
                binding.projection.resolver_version != resolver
            ):
                raise ValueError(
                    f"{binding.dataset.value} resolver_version is not admitted by v1"
                )
            expected_scope_kind = _projection_scope_kind(binding.dataset)
            if binding.projection.scope.kind is not expected_scope_kind:
                raise ValueError(
                    f"{binding.dataset.value} requires projection scope "
                    f"{expected_scope_kind.value}"
                )
            if (
                binding.projection.scope.expected_universe_hash
                != self.expected_universe.universe_hash
            ):
                raise ValueError(
                    f"{binding.dataset.value} projection has the wrong universe binding"
                )
            if binding.projection.scope.kind in {
                ProjectionScopeKind.EXPECTED_UNIVERSE_RECORDS,
                ProjectionScopeKind.MARKET_HISTORY,
            } and (
                binding.projection.scope.exchanges
                != self.expected_universe.requested_exchanges
            ):
                raise ValueError(
                    f"{binding.dataset.value} projection exchange scope differs from universe"
                )
            scope_end = binding.projection.scope.end_date
            if (
                scope_end is not None
                and scope_end > self.decision_time.astimezone(_SHANGHAI).date()
            ):
                raise ValueError(
                    f"{binding.dataset.value} projection end_date exceeds the "
                    "Shanghai decision date"
                )

        _require_equal_family_scopes(
            by_dataset,
            (
                DatasetName.DAILY_BAR,
                DatasetName.DAILY_INDICATOR,
                DatasetName.ADJUSTMENT_FACTOR,
                DatasetName.SUSPENSION,
            ),
            family="market heads",
        )
        _require_equal_family_scopes(
            by_dataset,
            (DatasetName.INDUSTRY_TAXONOMY, DatasetName.INDUSTRY_MEMBERSHIP),
            family="industry taxonomy and membership",
        )
        _require_equal_family_scopes(
            by_dataset,
            (
                DatasetName.FUNDAMENTAL_PIT,
                DatasetName.CORPORATE_ACTION,
                DatasetName.ANNOUNCEMENT,
            ),
            family="fundamental and event histories",
        )

        if (
            by_dataset[DatasetName.SECURITY_MASTER].dataset_version
            != self.expected_universe.security_master_version
        ):
            raise ValueError(
                "expected-universe security_master_version does not match its dataset binding"
            )
        if (
            by_dataset[DatasetName.SECURITY_MASTER].manifest_path
            != self.expected_universe.security_master_manifest_path
            or by_dataset[DatasetName.SECURITY_MASTER].manifest_sha256
            != self.expected_universe.security_master_manifest_sha256
        ):
            raise ValueError(
                "expected-universe security-master source ref does not match its dataset binding"
            )
        if (
            by_dataset[DatasetName.TRADING_CALENDAR].dataset_version
            != self.expected_universe.calendar_version
        ):
            raise ValueError(
                "expected-universe calendar_version does not match its dataset binding"
            )
        if (
            by_dataset[DatasetName.TRADING_CALENDAR].manifest_path
            != self.expected_universe.calendar_manifest_path
            or by_dataset[DatasetName.TRADING_CALENDAR].manifest_sha256
            != self.expected_universe.calendar_manifest_sha256
        ):
            raise ValueError(
                "expected-universe calendar source ref does not match its dataset binding"
            )

        by_module = {state.module: state for state in self.module_states}
        if tuple(by_module) != _P3_MODULE_NAMES:
            raise ValueError("snapshot must retain the exact v1 module-state profile")
        for module, datasets in _REQUIRED_MODULE_DATASETS.items():
            state = by_module[module]
            if (
                state.requirement is not ModuleRequirement.REQUIRED
                or state.status is not ModuleInputStatus.ENABLED
                or state.input_datasets != datasets
            ):
                raise ValueError(
                    f"{module} must be enabled and bind its exact required datasets"
                )
        for module, datasets in _OPTIONAL_UNAVAILABLE_MODULE_DATASETS.items():
            state = by_module[module]
            if (
                state.requirement is not ModuleRequirement.OPTIONAL
                or state.status is ModuleInputStatus.ENABLED
                or state.input_datasets != datasets
            ):
                raise ValueError(
                    f"{module} must explicitly remain optional and unavailable"
                )

        expected_warnings = _readiness_warning_codes(
            expected_universe=self.expected_universe,
            datasets=self.datasets,
            module_states=self.module_states,
        )
        if self.readiness_warning_codes != expected_warnings:
            raise ValueError(
                "readiness_warning_codes do not match universe, manifest, and module state"
            )
        expected_readiness = (
            SnapshotReadinessStatus.DEGRADED
            if expected_warnings
            else SnapshotReadinessStatus.READY
        )
        if self.readiness_status is not expected_readiness:
            raise ValueError("readiness_status does not match its derived warning state")

        expected_hash = _snapshot_content_hash(self)
        if self.content_hash != expected_hash:
            raise ValueError("content_hash does not match canonical snapshot contents")
        if self.snapshot_id != self.content_hash:
            raise ValueError("snapshot_id must equal the content-addressed content_hash")
        if self.supersedes_snapshot_id == self.snapshot_id:
            raise ValueError("a snapshot cannot supersede itself")
        return self

    def require_integrity(self) -> None:
        """Defensively revalidate instances altered through unchecked copy APIs."""

        try:
            canonical = type(self).model_validate(
                self.model_dump(mode="python", exclude_none=False),
                strict=True,
            )
        except (ValidationError, ValueError) as error:
            raise ValueError(f"decision-input snapshot integrity failed: {error}") from error
        if canonical != self:
            raise ValueError("decision-input snapshot changed during defensive reconstruction")


def create_projection_scope(
    *,
    kind: ProjectionScopeKind,
    expected_universe_hash: str,
    exchanges: Iterable[Exchange] = (),
    start_date: date | None = None,
    end_date: date | None = None,
    taxonomy: str | None = None,
    taxonomy_version: str | None = None,
    industry_level: int | None = None,
) -> ProjectionScope:
    """Canonicalize resolver parameters and derive their exact scope hash."""

    materialized_exchanges = tuple(exchanges)
    if any(not isinstance(exchange, Exchange) for exchange in materialized_exchanges):
        raise TypeError("exchanges must contain only Exchange values")
    if len(materialized_exchanges) != len(set(materialized_exchanges)):
        raise ValueError("exchanges must not contain duplicates")
    canonical_exchanges = tuple(
        sorted(materialized_exchanges, key=lambda item: item.value)
    )
    fields: dict[str, object] = {
        "format_version": "decision-projection-scope.v1",
        "kind": kind,
        "expected_universe_hash": expected_universe_hash,
        "exchanges": canonical_exchanges,
        "start_date": start_date,
        "end_date": end_date,
        "taxonomy": taxonomy,
        "taxonomy_version": taxonomy_version,
        "industry_level": industry_level,
    }
    scope_sha256 = _projection_scope_hash_from_fields(fields)
    return ProjectionScope(
        format_version="decision-projection-scope.v1",
        kind=kind,
        expected_universe_hash=expected_universe_hash,
        exchanges=canonical_exchanges,
        start_date=start_date,
        end_date=end_date,
        taxonomy=taxonomy,
        taxonomy_version=taxonomy_version,
        industry_level=industry_level,
        scope_sha256=scope_sha256,
    )


def create_decision_input_snapshot(
    *,
    decision_time: datetime,
    created_at: datetime,
    code_version: str,
    config_version: str,
    config_sha256: str,
    expected_universe: ExpectedUniverseBinding,
    datasets: Iterable[DatasetArtifactBinding],
    module_states: Iterable[ModuleState],
    supersedes_snapshot_id: str | None = None,
) -> DecisionInputSnapshot:
    """Construct the sole canonical ordering and derive both deterministic IDs."""

    normalized_decision_time = _aware_utc(decision_time, field_name="decision_time")
    normalized_created_at = _aware_utc(created_at, field_name="created_at")
    canonical_datasets = _ordered_unique_datasets(datasets)
    canonical_modules = _ordered_unique_modules(module_states)
    readiness_warning_codes = _readiness_warning_codes(
        expected_universe=expected_universe,
        datasets=canonical_datasets,
        module_states=canonical_modules,
    )
    readiness_status = (
        SnapshotReadinessStatus.DEGRADED
        if readiness_warning_codes
        else SnapshotReadinessStatus.READY
    )
    fields: dict[str, object] = {
        "format_version": DECISION_INPUT_SNAPSHOT_FORMAT_VERSION,
        "decision_time": normalized_decision_time,
        "created_at": normalized_created_at,
        "code_version": code_version,
        "config_version": config_version,
        "config_sha256": config_sha256,
        "integrity_status": SnapshotIntegrityStatus.GREEN,
        "readiness_status": readiness_status,
        "readiness_warning_codes": readiness_warning_codes,
        "history_coverage_attested": False,
        "expected_universe": expected_universe,
        "datasets": canonical_datasets,
        "module_states": canonical_modules,
        "supersedes_snapshot_id": supersedes_snapshot_id,
    }
    content_hash = _snapshot_content_hash_from_fields(fields)
    return DecisionInputSnapshot(
        format_version=DECISION_INPUT_SNAPSHOT_FORMAT_VERSION,
        decision_time=normalized_decision_time,
        created_at=normalized_created_at,
        code_version=code_version,
        config_version=config_version,
        config_sha256=config_sha256,
        integrity_status=SnapshotIntegrityStatus.GREEN,
        readiness_status=readiness_status,
        readiness_warning_codes=readiness_warning_codes,
        history_coverage_attested=False,
        expected_universe=expected_universe,
        datasets=canonical_datasets,
        module_states=canonical_modules,
        supersedes_snapshot_id=supersedes_snapshot_id,
        content_hash=content_hash,
        snapshot_id=content_hash,
    )


def canonical_decision_input_snapshot_bytes(snapshot: DecisionInputSnapshot) -> bytes:
    """Return canonical JSON bytes after defensive integrity validation."""

    if not isinstance(snapshot, DecisionInputSnapshot):
        raise TypeError("snapshot must be a DecisionInputSnapshot")
    snapshot.require_integrity()
    return _canonical_json_bytes(snapshot.model_dump(mode="json", exclude_none=False))


def _ordered_unique_datasets(
    values: Iterable[DatasetArtifactBinding],
) -> tuple[DatasetArtifactBinding, ...]:
    materialized = tuple(values)
    if any(not isinstance(item, DatasetArtifactBinding) for item in materialized):
        raise TypeError("datasets must contain only DatasetArtifactBinding values")
    datasets = tuple(item.dataset for item in materialized)
    if len(datasets) != len(set(datasets)):
        raise ValueError("dataset bindings must not contain duplicate datasets")
    return tuple(sorted(materialized, key=lambda item: item.dataset.value))


def _ordered_unique_modules(values: Iterable[ModuleState]) -> tuple[ModuleState, ...]:
    materialized = tuple(values)
    if any(not isinstance(item, ModuleState) for item in materialized):
        raise TypeError("module_states must contain only ModuleState values")
    modules = tuple(item.module for item in materialized)
    if len(modules) != len(set(modules)):
        raise ValueError("module_states must not contain duplicate modules")
    return tuple(sorted(materialized, key=lambda item: item.module))


def _readiness_warning_codes(
    *,
    expected_universe: ExpectedUniverseBinding,
    datasets: tuple[DatasetArtifactBinding, ...],
    module_states: tuple[ModuleState, ...],
) -> tuple[str, ...]:
    warnings = {"HISTORY_COVERAGE_UNATTESTED", *expected_universe.warning_codes}
    warnings.update(
        f"DATASET_QUALITY_AMBER:{binding.dataset.value}"
        for binding in datasets
        if binding.effective_quality is QualityStatus.AMBER
    )
    warnings.update(
        f"MODULE_{state.status.value.upper()}:{state.module}:{state.reason_code}"
        for state in module_states
        if state.status is not ModuleInputStatus.ENABLED
    )
    return tuple(sorted(warnings))


def _projection_scope_kind(dataset: DatasetName) -> ProjectionScopeKind:
    if dataset in _EXPECTED_UNIVERSE_RECORD_DATASETS:
        return ProjectionScopeKind.EXPECTED_UNIVERSE_RECORDS
    if dataset in _MARKET_COMMIT_DATASETS:
        return ProjectionScopeKind.MARKET_HISTORY
    if dataset in _INDUSTRY_DATASETS:
        return ProjectionScopeKind.INDUSTRY_CLASSIFICATION
    if dataset in _SYMBOL_HISTORY_DATASETS:
        return ProjectionScopeKind.SYMBOL_HISTORY
    raise ValueError(f"dataset is outside the v1 projection profile: {dataset.value}")


def _require_equal_family_scopes(
    bindings: dict[DatasetName, DatasetArtifactBinding],
    datasets: tuple[DatasetName, ...],
    *,
    family: str,
) -> None:
    scopes = tuple(bindings[dataset].projection.scope for dataset in datasets)
    if any(scope != scopes[0] for scope in scopes[1:]):
        raise ValueError(f"{family} must use one exact shared projection scope")


def _projection_scope_hash(scope: ProjectionScope) -> str:
    fields = scope.model_dump(
        mode="json",
        exclude={"scope_sha256"},
        exclude_none=False,
    )
    return hashlib.sha256(_canonical_json_bytes(fields)).hexdigest()


def _projection_scope_hash_from_fields(fields: dict[str, object]) -> str:
    return hashlib.sha256(_canonical_json_bytes(_json_native(fields))).hexdigest()


def _snapshot_content_hash(snapshot: DecisionInputSnapshot) -> str:
    fields = snapshot.model_dump(
        mode="json",
        exclude={"content_hash", "snapshot_id"},
        exclude_none=False,
    )
    return hashlib.sha256(_canonical_json_bytes(fields)).hexdigest()


def _snapshot_content_hash_from_fields(fields: dict[str, object]) -> str:
    payload = _json_native(fields)
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _json_native(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=False)
    if isinstance(value, dict):
        return {str(key): _json_native(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_native(item) for item in value]
    if isinstance(value, datetime):
        return _canonical_utc_timestamp(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    return value


def _canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _canonical_utc_timestamp(value: datetime) -> str:
    return _aware_utc(value, field_name="timestamp").isoformat().replace("+00:00", "Z")


def _safe_relative_posix_path(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("artifact path must be a string")
    if value != value.strip() or "\\" in value or "\x00" in value:
        raise ValueError("artifact paths must use canonical safe POSIX relative syntax")
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    parts = value.split("/")
    if (
        not value
        or posix.is_absolute()
        or windows.is_absolute()
        or windows.drive
        or "//" in value
        or value.endswith("/")
        or any(part in {"", ".", ".."} for part in parts)
        or posix.as_posix() != value
    ):
        raise ValueError("artifact paths must use canonical safe POSIX relative syntax")
    if any(part.casefold() == "latest" or part.casefold().startswith("latest=") for part in parts):
        raise ValueError("artifact paths cannot use mutable latest pointers")
    return value


__all__ = [
    "DECISION_INPUT_SNAPSHOT_FORMAT_VERSION",
    "P3_DATASET_READER_VERSIONS",
    "P3_DATASET_RESOLVER_VERSIONS",
    "P3_DECISION_INPUT_DATASETS",
    "DatasetArtifactBinding",
    "DatasetArtifactKind",
    "DecisionInputSnapshot",
    "ExpectedUniverseBinding",
    "ModuleInputStatus",
    "ModuleRequirement",
    "ModuleState",
    "ProjectionScope",
    "ProjectionScopeKind",
    "ResolvedProjectionBinding",
    "SnapshotIntegrityStatus",
    "SnapshotReadinessStatus",
    "canonical_decision_input_snapshot_bytes",
    "create_decision_input_snapshot",
    "create_projection_scope",
]
