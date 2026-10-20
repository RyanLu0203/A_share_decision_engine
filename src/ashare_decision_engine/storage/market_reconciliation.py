"""Immutable, content-addressed daily-bar reconciliation evidence.

The artifact is deliberately separate from partitioned batch/commit manifests.
Publication reloads both exact Bronze results, reruns the frozen Tushare and
BaoStock normalizers, reruns the immutable primary-only reconciliation policy,
and requires the caller-supplied report to match exactly before any filesystem
mutation.  The persisted report contains only controlled conflict summaries;
raw source values remain in their exact Bronze artifacts.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Final, Literal, Never, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.market_reconciliation import (
    DAILY_BAR_RECONCILIATION_POLICY_V1,
    DAILY_BAR_RECONCILIATION_PROFILE_V1,
    DailyBarReconciliationPolicy,
    DailyBarReconciliationReport,
    daily_bar_reconciliation_report_sha256,
)
from ashare_decision_engine.data.normalizers.baostock import (
    BAOSTOCK_DAILY_CROSS_CHECK_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.data.normalizers.tushare_market import (
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.bronze import LoadedBronzeResult, load_bronze_result
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestIntegrityError, sha256_bytes
from ashare_decision_engine.storage.market import DAILY_BAR_SPEC
from ashare_decision_engine.storage.market_normalization import (
    MarketNormalizationIntegrityError,
    ReplayedReconciledDailyBarNormalization,
    derive_daily_bar_reconciliation,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    ManifestRef,
    SourceRunLineage,
)
from ashare_decision_engine.storage.universe_artifact import (
    ExpectedUniverseArtifactIntegrityError,
    load_expected_universe_artifact,
)

MARKET_RECONCILIATION_FORMAT_VERSION: Final[Literal["market-reconciliation.v1"]] = (
    "market-reconciliation.v1"
)

type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]*$")]

_RUN_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class MarketReconciliationIntegrityError(ManifestIntegrityError):
    """Raised when reconciliation evidence cannot be trusted exactly."""


class MarketReconciliationWriteConflictError(MarketReconciliationIntegrityError):
    """Raised when an immutable reconciliation target is unsafe or different."""


class _StrictFrozenContract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )


class MarketReconciliationArtifact(_StrictFrozenContract):
    """Strict wrapper around one exact two-source reconciliation report."""

    format_version: Literal["market-reconciliation.v1"]
    dataset: Literal[DatasetName.DAILY_BAR]
    table: Literal["daily_bar"]
    schema_version: Literal["daily_bar.v1"]
    canonical_schema_fingerprint: Sha256
    created_at: datetime
    primary_source: SourceRunLineage
    secondary_source: SourceRunLineage
    primary_normalizer_version: Identifier
    secondary_normalizer_version: Identifier
    profile_version: Identifier
    policy: DailyBarReconciliationPolicy
    scope: BatchScope
    accepted_content_hash: Sha256
    primary_content_sha256: Sha256
    secondary_content_sha256: Sha256
    report_sha256: Sha256
    report: DailyBarReconciliationReport
    parent_dataset_version: Sha256 | None
    code_commit: Annotated[str, Field(min_length=1)]
    config_hash: Annotated[str, Field(min_length=1)]

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_exact_profile_and_bindings(self) -> Self:
        if self.canonical_schema_fingerprint != DAILY_BAR_SPEC.schema_fingerprint:
            raise ValueError("reconciliation artifact schema fingerprint is not daily_bar.v1")
        if self.primary_normalizer_version != TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1:
            raise ValueError("unknown primary daily-bar normalizer version")
        if self.secondary_normalizer_version != BAOSTOCK_DAILY_CROSS_CHECK_ALL_IN_SCOPE_V1:
            raise ValueError("unknown secondary daily-bar normalizer version")
        if self.profile_version != DAILY_BAR_RECONCILIATION_PROFILE_V1:
            raise ValueError("unknown daily-bar reconciliation profile")
        if self.policy != DAILY_BAR_RECONCILIATION_POLICY_V1:
            raise ValueError("reconciliation artifact policy is not the immutable v1 policy")

        source_runs = tuple(
            sorted(
                (self.primary_source, self.secondary_source),
                key=lambda source: source.sort_key,
            )
        )
        _require_source_role_bindings(
            primary_run_id=self.primary_source.run_id,
            secondary_run_id=self.secondary_source.run_id,
            source_runs=source_runs,
        )
        report = self.report
        if (
            report.profile_version != self.profile_version
            or report.policy != self.policy
            or report.primary_content_sha256 != self.primary_content_sha256
            or report.secondary_content_sha256 != self.secondary_content_sha256
        ):
            raise ValueError("reconciliation report differs from its top-level bindings")
        if daily_bar_reconciliation_report_sha256(report) != self.report_sha256:
            raise ValueError("reconciliation report_sha256 is invalid")
        if not (self.scope.start_date == self.scope.end_date == report.scope.trade_date):
            raise ValueError("batch and reconciliation scopes must name the same trade date")
        if not self.scope.full_expected_universe and self.scope.symbols != report.scope.symbols:
            raise ValueError(
                "bounded batch symbols must exactly equal reconciliation report symbols"
            )
        if self.created_at != report.scope.decision_time:
            raise ValueError("created_at must equal reconciliation decision_time")
        if report.status is QualityStatus.RED:
            raise ValueError("RED reconciliation reports cannot become durable evidence")
        return self

    @property
    def report_summary(self) -> DailyBarReconciliationReport:
        """Compatibility alias emphasizing that raw source values are omitted."""

        return self.report


@dataclass(frozen=True, slots=True)
class LoadedMarketReconciliation:
    """One exact-hash, canonical reconciliation artifact."""

    artifact: MarketReconciliationArtifact
    reference: ManifestRef
    path: Path


@dataclass(frozen=True, slots=True)
class ReplayedMarketReconciliation:
    """One artifact exactly reproduced from both pinned Bronze results."""

    artifact: MarketReconciliationArtifact
    reference: ManifestRef
    path: Path
    derived: ReplayedReconciledDailyBarNormalization
    bronze_results: tuple[LoadedBronzeResult, LoadedBronzeResult]
    expected_universe: ExpectedUniverseSnapshot | None

    @property
    def primary_bronze(self) -> LoadedBronzeResult:
        return next(
            result
            for result in self.bronze_results
            if result.source_lineage.run_id == self.derived.primary.primary_run_id
        )

    @property
    def secondary_bronze(self) -> LoadedBronzeResult:
        return self.derived.secondary_source


@dataclass(frozen=True, slots=True)
class PublishedMarketReconciliation:
    """The immutable artifact selected by one publication attempt."""

    artifact: MarketReconciliationArtifact
    reference: ManifestRef
    path: Path
    created: bool
    derived: ReplayedReconciledDailyBarNormalization
    bronze_results: tuple[LoadedBronzeResult, LoadedBronzeResult]
    expected_universe: ExpectedUniverseSnapshot | None


class _DuplicateJsonKeyError(ValueError):
    pass


def canonical_market_reconciliation_bytes(
    artifact: MarketReconciliationArtifact,
) -> bytes:
    """Serialize an artifact to its sole accepted UTF-8 representation."""

    if not isinstance(artifact, MarketReconciliationArtifact):
        raise TypeError("artifact must be a MarketReconciliationArtifact")
    return json.dumps(
        artifact.model_dump(mode="json", exclude_none=False),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def market_reconciliation_reference(
    artifact: MarketReconciliationArtifact,
) -> ManifestRef:
    """Return the canonical content-addressed Silver reference."""

    digest = sha256_bytes(canonical_market_reconciliation_bytes(artifact))
    return ManifestRef(
        path=PurePosixPath(
            "_metadata",
            "dataset=daily_bar",
            "reconciliations",
            f"primary_run_id={artifact.primary_source.run_id}",
            f"secondary_run_id={artifact.secondary_source.run_id}",
            f"reconciliation_sha256={digest}",
            "reconciliation.json",
        ).as_posix(),
        sha256=digest,
    )


def derive_market_reconciliation_artifact(
    *,
    created_at: datetime,
    primary_run_id: str,
    secondary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
    supplied_report: DailyBarReconciliationReport,
    parent_dataset_version: str | None,
    code_commit: str,
    config_hash: str,
) -> MarketReconciliationArtifact:
    """Purely derive one artifact from exact in-memory replay inputs."""

    artifact, _ = _derive_artifact_and_reconciliation(
        created_at=created_at,
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
        supplied_report=supplied_report,
        parent_dataset_version=parent_dataset_version,
        code_commit=code_commit,
        config_hash=config_hash,
    )
    return artifact


def publish_market_reconciliation(
    *,
    layout: LakeLayout,
    created_at: datetime,
    primary_run_id: str,
    secondary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    scope: BatchScope,
    supplied_report: DailyBarReconciliationReport,
    parent_dataset_version: str | None,
    code_commit: str,
    config_hash: str,
) -> PublishedMarketReconciliation:
    """Double-derive exact evidence, then publish it at one immutable link point."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    _validate_invocation_context(
        created_at=created_at,
        parent_dataset_version=parent_dataset_version,
        code_commit=code_commit,
        config_hash=config_hash,
    )
    _require_source_role_bindings(
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
    )
    bronze_results = _load_exact_sources(
        data_root=layout.root,
        source_runs=source_runs,
    )
    expected_universe = _load_expected_universe(data_root=layout.root, scope=scope)
    artifact, derived = _derive_artifact_and_reconciliation(
        created_at=created_at,
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
        supplied_report=supplied_report,
        parent_dataset_version=parent_dataset_version,
        code_commit=code_commit,
        config_hash=config_hash,
    )
    repeated_artifact, repeated_derived = _derive_artifact_and_reconciliation(
        created_at=created_at,
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
        supplied_report=supplied_report,
        parent_dataset_version=parent_dataset_version,
        code_commit=code_commit,
        config_hash=config_hash,
    )
    if artifact != repeated_artifact or not _derived_replays_equal(derived, repeated_derived):
        raise MarketReconciliationIntegrityError(
            "market reconciliation derivation is not exactly deterministic"
        )
    payload = canonical_market_reconciliation_bytes(artifact)
    reference = market_reconciliation_reference(artifact)

    # No filesystem mutation occurs until both exact normalizations and the
    # complete supplied-report comparison above have succeeded.
    silver_root = _require_existing_directory_without_symlinks(layout.silver, name="Silver root")
    staging_root = _require_existing_directory_without_symlinks(
        layout.staging,
        name="staging root",
    )
    target = _resolve_reconciliation_candidate(silver_root, reference)
    if staging_root.stat().st_dev != silver_root.stat().st_dev:
        raise MarketReconciliationIntegrityError(
            "staging and reconciliation targets must share one filesystem"
        )
    _create_safe_parent_directories(silver_root, target.parent)

    created = False
    if target.is_symlink() or target.exists():
        _require_existing_target_matches(target, payload)
    else:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=staging_root,
            prefix="market-reconciliation-",
            suffix=".json.tmp",
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                # This hard link is the immutable publication point. A later
                # fsync/readback failure must retain the target so exact retry
                # can converge rather than destructively rolling it back.
                os.link(temporary, target, follow_symlinks=False)
                created = True
            except FileExistsError:
                _require_existing_target_matches(target, payload)
            finally:
                temporary.unlink(missing_ok=True)
            _fsync_directory(target.parent)
            _fsync_directory(staging_root)
        except BaseException:
            temporary.unlink(missing_ok=True)
            if created:
                _fsync_directory_best_effort(target.parent)
            raise

    replayed = verify_market_reconciliation_replay(
        layout.root,
        reference,
        expected_artifact=artifact,
    )
    if (
        replayed.artifact != artifact
        or replayed.path != target.resolve(strict=True)
        or not _derived_replays_equal(replayed.derived, derived)
        or replayed.bronze_results != bronze_results
        or replayed.expected_universe != expected_universe
    ):
        raise MarketReconciliationIntegrityError(
            "published reconciliation exact readback differs from prepublication replay"
        )
    return PublishedMarketReconciliation(
        artifact=artifact,
        reference=reference,
        path=replayed.path,
        created=created,
        derived=replayed.derived,
        bronze_results=replayed.bronze_results,
        expected_universe=replayed.expected_universe,
    )


def load_market_reconciliation(
    data_root: Path,
    reference: ManifestRef,
) -> LoadedMarketReconciliation:
    """Hash-check exact bytes before parsing the strict versioned artifact."""

    if not isinstance(data_root, Path):
        raise TypeError("data_root must be a Path")
    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    root = _require_existing_directory_without_symlinks(data_root, name="data root")
    silver_root = _require_existing_directory_without_symlinks(root / "silver", name="Silver root")
    target = _resolve_reconciliation_candidate(silver_root, reference)
    path, payload = _read_regular_file_without_symlinks(target)

    exact_digest = sha256_bytes(payload)
    if exact_digest != reference.sha256:
        raise MarketReconciliationIntegrityError(
            "reconciliation byte checksum does not match its exact reference"
        )
    raw_object = _strict_json_object(payload)
    if raw_object.get("format_version") != MARKET_RECONCILIATION_FORMAT_VERSION:
        raise MarketReconciliationIntegrityError("unknown market reconciliation format_version")
    try:
        artifact = MarketReconciliationArtifact.model_validate_json(payload, strict=True)
    except (ValidationError, ValueError) as error:
        raise MarketReconciliationIntegrityError(
            f"reconciliation contract validation failed: {error}"
        ) from error
    if payload != canonical_market_reconciliation_bytes(artifact):
        raise MarketReconciliationIntegrityError("reconciliation bytes are not canonical JSON")
    if market_reconciliation_reference(artifact) != reference:
        raise MarketReconciliationIntegrityError(
            "reconciliation content does not reproduce its exact reference"
        )
    return LoadedMarketReconciliation(
        artifact=artifact,
        reference=reference,
        path=path,
    )


def verify_market_reconciliation_replay(
    data_root: Path,
    reference: ManifestRef,
    *,
    expected_artifact: MarketReconciliationArtifact | None = None,
) -> ReplayedMarketReconciliation:
    """Reload both exact Bronze inputs and reproduce the complete artifact."""

    loaded = load_market_reconciliation(data_root, reference)
    artifact = loaded.artifact
    if expected_artifact is not None and not isinstance(
        expected_artifact,
        MarketReconciliationArtifact,
    ):
        raise TypeError("expected_artifact must be a MarketReconciliationArtifact or None")
    if expected_artifact is not None and artifact != expected_artifact:
        raise MarketReconciliationIntegrityError(
            "loaded reconciliation artifact differs from the expected invocation artifact"
        )
    source_runs = tuple(
        sorted(
            (artifact.primary_source, artifact.secondary_source),
            key=lambda source: source.sort_key,
        )
    )
    bronze_results = _load_exact_sources(data_root=data_root, source_runs=source_runs)
    expected_universe = _load_expected_universe(data_root=data_root, scope=artifact.scope)
    reproduced, derived = _derive_artifact_and_reconciliation(
        created_at=artifact.created_at,
        primary_run_id=artifact.primary_source.run_id,
        secondary_run_id=artifact.secondary_source.run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=artifact.scope,
        expected_universe=expected_universe,
        supplied_report=artifact.report,
        parent_dataset_version=artifact.parent_dataset_version,
        code_commit=artifact.code_commit,
        config_hash=artifact.config_hash,
    )
    if reproduced != artifact:
        raise MarketReconciliationIntegrityError(
            "declared reconciliation artifact differs from exact deterministic replay"
        )
    return ReplayedMarketReconciliation(
        artifact=artifact,
        reference=reference,
        path=loaded.path,
        derived=derived,
        bronze_results=cast(
            tuple[LoadedBronzeResult, LoadedBronzeResult],
            bronze_results,
        ),
        expected_universe=expected_universe,
    )


def _derive_artifact_and_reconciliation(
    *,
    created_at: datetime,
    primary_run_id: str,
    secondary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
    supplied_report: DailyBarReconciliationReport,
    parent_dataset_version: str | None,
    code_commit: str,
    config_hash: str,
) -> tuple[MarketReconciliationArtifact, ReplayedReconciledDailyBarNormalization]:
    _validate_derivation_inputs(
        created_at=created_at,
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
        supplied_report=supplied_report,
        parent_dataset_version=parent_dataset_version,
        code_commit=code_commit,
        config_hash=config_hash,
    )
    try:
        derived = derive_daily_bar_reconciliation(
            primary_run_id=primary_run_id,
            secondary_run_id=secondary_run_id,
            source_runs=source_runs,
            bronze_results=bronze_results,
            scope=scope,
            expected_universe=expected_universe,
            created_at=created_at,
        )
    except (MarketNormalizationIntegrityError, TypeError, ValueError) as error:
        raise MarketReconciliationIntegrityError(
            f"market reconciliation deterministic replay failed: {error}"
        ) from error
    if derived.report.status is QualityStatus.RED:
        raise MarketReconciliationIntegrityError(
            "RED reconciliation reports cannot become durable evidence"
        )
    if derived.report != supplied_report:
        raise MarketReconciliationIntegrityError(
            "supplied reconciliation report differs from exact source replay"
        )
    primary_source, secondary_source = _role_sources(
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
    )
    artifact = MarketReconciliationArtifact(
        format_version=MARKET_RECONCILIATION_FORMAT_VERSION,
        dataset=DatasetName.DAILY_BAR,
        table="daily_bar",
        schema_version="daily_bar.v1",
        canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
        created_at=created_at,
        primary_source=primary_source,
        secondary_source=secondary_source,
        primary_normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
        secondary_normalizer_version=BAOSTOCK_DAILY_CROSS_CHECK_ALL_IN_SCOPE_V1,
        profile_version=DAILY_BAR_RECONCILIATION_PROFILE_V1,
        policy=DAILY_BAR_RECONCILIATION_POLICY_V1,
        scope=scope,
        accepted_content_hash=derived.primary.accepted_content_hash,
        primary_content_sha256=derived.report.primary_content_sha256,
        secondary_content_sha256=derived.report.secondary_content_sha256,
        report_sha256=daily_bar_reconciliation_report_sha256(derived.report),
        report=derived.report,
        parent_dataset_version=parent_dataset_version,
        code_commit=code_commit,
        config_hash=config_hash,
    )
    return artifact, derived


def _load_exact_sources(
    *,
    data_root: Path,
    source_runs: tuple[SourceRunLineage, ...],
) -> tuple[LoadedBronzeResult, ...]:
    try:
        loaded = tuple(
            load_bronze_result(data_root, source.source_manifest) for source in source_runs
        )
    except (ManifestIntegrityError, OSError, TypeError, ValueError) as error:
        raise MarketReconciliationIntegrityError(
            f"market reconciliation Bronze replay failed: {error}"
        ) from error
    if tuple(result.source_lineage for result in loaded) != source_runs:
        raise MarketReconciliationIntegrityError(
            "loaded Bronze lineage differs from reconciliation source references"
        )
    if any(result.manifest.dataset is not DatasetName.DAILY_BAR for result in loaded):
        raise MarketReconciliationIntegrityError(
            "reconciliation Bronze sources must both belong to daily_bar"
        )
    return loaded


def _load_expected_universe(
    *,
    data_root: Path,
    scope: BatchScope,
) -> ExpectedUniverseSnapshot | None:
    if not scope.full_expected_universe:
        return None
    reference = scope.expected_universe_snapshot
    if reference is None:  # BatchScope validation makes this defensive.
        raise MarketReconciliationIntegrityError(
            "full-universe reconciliation scope has no expected-universe reference"
        )
    try:
        return load_expected_universe_artifact(data_root / "silver", reference)
    except ExpectedUniverseArtifactIntegrityError as error:
        raise MarketReconciliationIntegrityError(
            f"market reconciliation expected-universe replay failed: {error}"
        ) from error


def _require_source_role_bindings(
    *,
    primary_run_id: str,
    secondary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
) -> None:
    if not isinstance(primary_run_id, str) or not primary_run_id:
        raise TypeError("primary_run_id must be a nonblank string")
    if not isinstance(secondary_run_id, str) or not secondary_run_id:
        raise TypeError("secondary_run_id must be a nonblank string")
    if type(source_runs) is not tuple or any(
        not isinstance(source, SourceRunLineage) for source in source_runs
    ):
        raise TypeError("source_runs must be a tuple of SourceRunLineage values")
    if len(source_runs) != 2:
        raise MarketReconciliationIntegrityError(
            "daily-bar reconciliation requires exactly two source runs"
        )
    if source_runs != tuple(sorted(source_runs, key=lambda source: source.sort_key)):
        raise MarketReconciliationIntegrityError(
            "reconciliation source_runs must use canonical lineage order"
        )
    if primary_run_id == secondary_run_id:
        raise MarketReconciliationIntegrityError(
            "primary and secondary reconciliation run_id values must differ"
        )
    if {source.run_id for source in source_runs} != {primary_run_id, secondary_run_id}:
        raise MarketReconciliationIntegrityError(
            "primary and secondary run ids must exactly cover source_runs"
        )
    if len({source.run_id for source in source_runs}) != 2:
        raise MarketReconciliationIntegrityError(
            "primary and secondary reconciliation run ids must be unique"
        )
    primary_source, secondary_source = _role_sources(
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
    )
    if primary_source.provider != "tushare" or secondary_source.provider != "baostock":
        raise MarketReconciliationIntegrityError(
            "reconciliation sources must be Tushare primary and BaoStock secondary"
        )
    if primary_source.source_manifest == secondary_source.source_manifest:
        raise MarketReconciliationIntegrityError(
            "primary and secondary reconciliation source references must differ"
        )
    if primary_source.source_manifest.path == secondary_source.source_manifest.path:
        raise MarketReconciliationIntegrityError(
            "primary and secondary reconciliation source paths must differ"
        )
    for source in source_runs:
        parts = PurePosixPath(source.source_manifest.path).parts
        if "dataset=daily_bar" not in parts:
            raise MarketReconciliationIntegrityError(
                "every reconciliation source manifest path must belong to daily_bar"
            )
        if f"provider={source.provider}" not in parts or f"run_id={source.run_id}" not in parts:
            raise MarketReconciliationIntegrityError(
                "reconciliation source manifest path does not bind provider/run_id"
            )


def _role_sources(
    *,
    primary_run_id: str,
    secondary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
) -> tuple[SourceRunLineage, SourceRunLineage]:
    by_run_id = {source.run_id: source for source in source_runs}
    try:
        return by_run_id[primary_run_id], by_run_id[secondary_run_id]
    except KeyError as error:
        raise MarketReconciliationIntegrityError(
            "reconciliation run ids do not bind exact source lineages"
        ) from error


def _validate_derivation_inputs(
    *,
    created_at: datetime,
    primary_run_id: str,
    secondary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
    supplied_report: DailyBarReconciliationReport,
    parent_dataset_version: str | None,
    code_commit: str,
    config_hash: str,
) -> None:
    normalized_created_at = _validate_invocation_context(
        created_at=created_at,
        parent_dataset_version=parent_dataset_version,
        code_commit=code_commit,
        config_hash=config_hash,
    )
    _require_source_role_bindings(
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
    )
    if type(bronze_results) is not tuple or any(
        not isinstance(result, LoadedBronzeResult) for result in bronze_results
    ):
        raise TypeError("bronze_results must be a tuple of LoadedBronzeResult values")
    if len(bronze_results) != 2:
        raise MarketReconciliationIntegrityError(
            "daily-bar reconciliation requires exactly two loaded Bronze results"
        )
    if tuple(result.source_lineage for result in bronze_results) != source_runs:
        raise MarketReconciliationIntegrityError(
            "loaded Bronze results must exactly follow canonical source_runs order"
        )
    if any(result.manifest.observed_at > normalized_created_at for result in bronze_results):
        raise MarketReconciliationIntegrityError(
            "reconciliation created_at precedes a pinned Bronze observation"
        )
    if not isinstance(scope, BatchScope):
        raise TypeError("scope must be a BatchScope")
    if expected_universe is not None and not isinstance(
        expected_universe,
        ExpectedUniverseSnapshot,
    ):
        raise TypeError("expected_universe must be an ExpectedUniverseSnapshot or None")
    if scope.full_expected_universe != (expected_universe is not None):
        raise MarketReconciliationIntegrityError(
            "expected_universe presence must exactly match full_expected_universe scope"
        )
    if not isinstance(supplied_report, DailyBarReconciliationReport):
        raise TypeError("supplied_report must be a DailyBarReconciliationReport")


def _validate_invocation_context(
    *,
    created_at: datetime,
    parent_dataset_version: str | None,
    code_commit: str,
    config_hash: str,
) -> datetime:
    normalized_created_at = _aware_utc(created_at, field_name="created_at")
    if parent_dataset_version is not None and not _is_sha256(parent_dataset_version):
        raise TypeError("parent_dataset_version must be a lower-case SHA-256 or None")
    if not isinstance(code_commit, str) or not code_commit:
        raise TypeError("code_commit must be a nonblank string")
    if not isinstance(config_hash, str) or not config_hash:
        raise TypeError("config_hash must be a nonblank string")
    return normalized_created_at


def _derived_replays_equal(
    left: ReplayedReconciledDailyBarNormalization,
    right: ReplayedReconciledDailyBarNormalization,
) -> bool:
    return (
        left.primary.primary_run_id == right.primary.primary_run_id
        and left.primary.primary_source == right.primary.primary_source
        and left.primary.table.equals(right.primary.table)
        and left.primary.observed_rows == right.primary.observed_rows
        and left.primary.outcome == right.primary.outcome
        and left.primary.accepted_content_hash == right.primary.accepted_content_hash
        and left.secondary_source == right.secondary_source
        and left.secondary_records == right.secondary_records
        and left.result == right.result
        and left.report == right.report
    )


def _resolve_reconciliation_candidate(root: Path, reference: ManifestRef) -> Path:
    _require_reconciliation_reference(reference)
    candidate = root.joinpath(*PurePosixPath(reference.path).parts)
    if not candidate.is_relative_to(root):
        raise MarketReconciliationIntegrityError("reconciliation reference escapes the Silver root")
    _reject_existing_symlink_components(candidate)
    return candidate


def _require_reconciliation_reference(reference: ManifestRef) -> None:
    parts = PurePosixPath(reference.path).parts
    primary_run_id = (
        parts[3].removeprefix("primary_run_id=")
        if len(parts) == 7 and parts[3].startswith("primary_run_id=")
        else ""
    )
    secondary_run_id = (
        parts[4].removeprefix("secondary_run_id=")
        if len(parts) == 7 and parts[4].startswith("secondary_run_id=")
        else ""
    )
    if (
        len(parts) != 7
        or parts[:3] != ("_metadata", "dataset=daily_bar", "reconciliations")
        or _RUN_ID_PATTERN.fullmatch(primary_run_id) is None
        or _RUN_ID_PATTERN.fullmatch(secondary_run_id) is None
        or primary_run_id == secondary_run_id
        or parts[5] != f"reconciliation_sha256={reference.sha256}"
        or parts[6] != "reconciliation.json"
    ):
        raise MarketReconciliationIntegrityError(
            "reconciliation reference is not the canonical content-addressed path"
        )


def _require_existing_directory_without_symlinks(path: Path, *, name: str) -> Path:
    supplied = path.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as error:
        raise MarketReconciliationIntegrityError(f"{name} is missing: {supplied}") from error
    if not resolved.is_dir():
        raise MarketReconciliationIntegrityError(f"{name} is not a directory: {supplied}")
    return resolved


def _create_safe_parent_directories(root: Path, parent: Path) -> None:
    if not parent.is_relative_to(root):
        raise MarketReconciliationIntegrityError("reconciliation parent escapes the Silver root")
    current = root
    for component in parent.relative_to(root).parts:
        candidate = current / component
        created = False
        try:
            candidate.mkdir()
            created = True
        except FileExistsError:
            pass
        try:
            mode = candidate.lstat().st_mode
        except OSError as error:
            raise MarketReconciliationIntegrityError(
                f"reconciliation directory cannot be inspected: {candidate}"
            ) from error
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise MarketReconciliationIntegrityError(
                f"reconciliation path component is not a real directory: {candidate}"
            )
        if created:
            _fsync_directory(current)
        current = candidate


def _read_regular_file_without_symlinks(path: Path) -> tuple[Path, bytes]:
    supplied = path.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        mode = supplied.lstat().st_mode
    except OSError as error:
        raise MarketReconciliationIntegrityError(
            f"reconciliation artifact cannot be inspected: {supplied}"
        ) from error
    if not stat.S_ISREG(mode):
        raise MarketReconciliationIntegrityError(
            f"reconciliation artifact is not a regular file: {supplied}"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(supplied, flags)
    except OSError as error:
        raise MarketReconciliationIntegrityError(
            f"reconciliation artifact cannot be opened safely: {supplied}"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise MarketReconciliationIntegrityError(
                f"reconciliation artifact is not a regular file: {supplied}"
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            payload = handle.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return supplied.resolve(strict=True), payload


def _require_existing_target_matches(target: Path, payload: bytes) -> None:
    try:
        _, existing = _read_regular_file_without_symlinks(target)
    except MarketReconciliationIntegrityError as error:
        raise MarketReconciliationWriteConflictError(
            "immutable reconciliation target is unsafe or not a regular file"
        ) from error
    if existing != payload:
        raise MarketReconciliationWriteConflictError(
            "immutable reconciliation target already contains different bytes"
        )


def _strict_json_object(payload: bytes) -> dict[str, object]:
    try:
        value = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
            parse_float=_reject_json_float,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, _DuplicateJsonKeyError) as error:
        raise MarketReconciliationIntegrityError(
            f"reconciliation artifact is not strict JSON: {error}"
        ) from error
    if not isinstance(value, dict):
        raise MarketReconciliationIntegrityError(
            "reconciliation artifact JSON root must be an object"
        )
    return cast(dict[str, object], value)


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKeyError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> Never:
    raise _DuplicateJsonKeyError(f"non-finite JSON constant is forbidden: {value}")


def _reject_json_float(value: str) -> Never:
    raise _DuplicateJsonKeyError(
        f"floating-point JSON numbers are forbidden in this contract: {value}"
    )


def _require_existing_path_without_symlinks(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError as error:
            raise MarketReconciliationIntegrityError(
                f"reconciliation path does not exist: {current}"
            ) from error
        except OSError as error:
            raise MarketReconciliationIntegrityError(
                f"reconciliation path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise MarketReconciliationIntegrityError(
                f"reconciliation path contains a symbolic link: {current}"
            )


def _reject_existing_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            break
        except OSError as error:
            raise MarketReconciliationIntegrityError(
                f"reconciliation path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise MarketReconciliationIntegrityError(
                f"reconciliation path contains a symbolic link: {current}"
            )


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise MarketReconciliationIntegrityError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory_best_effort(path: Path) -> None:
    with suppress(OSError):
        _fsync_directory(path)


__all__ = [
    "MARKET_RECONCILIATION_FORMAT_VERSION",
    "LoadedMarketReconciliation",
    "MarketReconciliationArtifact",
    "MarketReconciliationIntegrityError",
    "MarketReconciliationWriteConflictError",
    "PublishedMarketReconciliation",
    "ReplayedMarketReconciliation",
    "canonical_market_reconciliation_bytes",
    "derive_market_reconciliation_artifact",
    "load_market_reconciliation",
    "market_reconciliation_reference",
    "publish_market_reconciliation",
    "verify_market_reconciliation_replay",
]
