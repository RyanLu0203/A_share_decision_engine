"""Immutable evidence for deterministic market-normalizer failures.

The artifact is deliberately separate from ``BatchManifest``.  It can prove
that one exact, fully preflighted Bronze invocation failed under one frozen
normalizer, but it cannot create quality, batch, partition, commit or registry
state.  Publication performs no filesystem mutation until the failure has
been derived twice in memory and compared structurally.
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
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.normalizers.tushare_market import (
    TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.storage.bronze import LoadedBronzeResult, load_bronze_result
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestIntegrityError, sha256_bytes
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
)
from ashare_decision_engine.storage.market_normalization import (
    DerivedMarketNormalizationFailure,
    MarketNormalizationIntegrityError,
    NormalizationFailureKind,
    NormalizationFailureStage,
    derive_primary_market_normalization_failure,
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

MARKET_NORMALIZATION_FAILURE_FORMAT_VERSION: Final[Literal["market-normalization-failure.v1"]] = (
    "market-normalization-failure.v1"
)

type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]*$")]
type RunId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
    ),
]


class MarketNormalizationFailureIntegrityError(ManifestIntegrityError):
    """Raised when deterministic failure evidence cannot be trusted exactly."""


class MarketNormalizationFailureWriteConflictError(MarketNormalizationFailureIntegrityError):
    """Raised when an immutable failure target contains unsafe/different bytes."""


class _StrictFrozenContract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )


class MarketNormalizationFailureDiagnostic(_StrictFrozenContract):
    """Non-sensitive failure classification, not a raw failure-site hash."""

    stage: NormalizationFailureStage
    kind: NormalizationFailureKind
    exception_type: Annotated[
        str,
        Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.]*$"),
    ]
    diagnostic_sha256: Sha256


class MarketNormalizationFailureArtifact(_StrictFrozenContract):
    """Strict JSON contract binding one exact failed normalizer invocation."""

    format_version: Literal["market-normalization-failure.v1"]
    dataset: DatasetName
    table: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    schema_version: Identifier
    canonical_schema_fingerprint: Sha256
    normalizer_version: Identifier
    created_at: datetime
    primary_run_id: RunId
    source_runs: Annotated[tuple[SourceRunLineage, ...], Field(min_length=1)]
    parent_dataset_version: Sha256 | None
    scope: BatchScope
    code_commit: Annotated[str, Field(min_length=1)]
    config_hash: Annotated[str, Field(min_length=1)]
    outcome: Literal["normalization_failed"]
    observed_rows: Annotated[StrictInt, Field(ge=0)]
    accepted_rows: Literal[0]
    rejected_rows: Annotated[StrictInt, Field(ge=0)]
    failure: MarketNormalizationFailureDiagnostic

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("source_runs")
    @classmethod
    def require_canonical_source_runs(
        cls,
        value: tuple[SourceRunLineage, ...],
    ) -> tuple[SourceRunLineage, ...]:
        if value != tuple(sorted(value, key=lambda item: item.sort_key)):
            raise ValueError("source_runs must be in canonical order")
        if len({item.source_manifest for item in value}) != len(value):
            raise ValueError("source_runs must not repeat a Bronze manifest reference")
        if len({item.run_id for item in value}) != len(value):
            raise ValueError("source_runs must not repeat a run_id")
        if len({(item.provider, item.run_id) for item in value}) != len(value):
            raise ValueError("source_runs must not repeat a provider/run_id pair")
        return value

    @model_validator(mode="after")
    def validate_exact_profile_and_counts(self) -> Self:
        spec, normalizer_version = _profile_for_dataset(self.dataset)
        if (
            self.table != spec.table
            or self.schema_version != spec.schema_version
            or self.canonical_schema_fingerprint != spec.schema_fingerprint
            or self.normalizer_version != normalizer_version
        ):
            raise ValueError("failure artifact does not bind the immutable dataset profile")
        if sum(item.run_id == self.primary_run_id for item in self.source_runs) != 1:
            raise ValueError("primary_run_id must identify exactly one source run")
        source_paths = tuple(item.source_manifest.path for item in self.source_runs)
        if len(set(source_paths)) != len(source_paths):
            raise ValueError("source_runs must not repeat a Bronze manifest path")
        dataset_component = f"dataset={self.dataset.value}"
        if any(dataset_component not in PurePosixPath(path).parts for path in source_paths):
            raise ValueError("every source manifest path must belong to the artifact dataset")
        if self.accepted_rows != 0 or self.rejected_rows != self.observed_rows:
            raise ValueError(
                "failed normalization requires accepted_rows=0 and rejected_rows=observed_rows"
            )
        return self


@dataclass(frozen=True, slots=True)
class LoadedMarketNormalizationFailure:
    """One hash-checked canonical failure artifact."""

    artifact: MarketNormalizationFailureArtifact
    reference: ManifestRef
    path: Path


@dataclass(frozen=True, slots=True)
class ReplayedMarketNormalizationFailure:
    """One artifact structurally matched to exact Bronze/universe replay."""

    loaded: LoadedMarketNormalizationFailure
    derived: DerivedMarketNormalizationFailure
    bronze_results: tuple[LoadedBronzeResult, ...]
    expected_universe: ExpectedUniverseSnapshot | None


@dataclass(frozen=True, slots=True)
class PublishedMarketNormalizationFailure:
    """The immutable artifact selected by one publication attempt."""

    artifact: MarketNormalizationFailureArtifact
    reference: ManifestRef
    path: Path
    created: bool
    replayed: ReplayedMarketNormalizationFailure


class _DuplicateJsonKeyError(ValueError):
    pass


def canonical_market_normalization_failure_bytes(
    artifact: MarketNormalizationFailureArtifact,
) -> bytes:
    """Serialize failure evidence to its only accepted UTF-8 representation."""

    if not isinstance(artifact, MarketNormalizationFailureArtifact):
        raise TypeError("artifact must be a MarketNormalizationFailureArtifact")
    return json.dumps(
        artifact.model_dump(mode="json", exclude_none=False),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def market_normalization_failure_reference(
    artifact: MarketNormalizationFailureArtifact,
) -> ManifestRef:
    """Return the exact content-addressed canonical Silver reference."""

    digest = sha256_bytes(canonical_market_normalization_failure_bytes(artifact))
    return ManifestRef(
        path=PurePosixPath(
            "_metadata",
            f"dataset={artifact.dataset.value}",
            "normalization-failures",
            f"run_id={artifact.primary_run_id}",
            f"failure_sha256={digest}",
            "failure.json",
        ).as_posix(),
        sha256=digest,
    )


def publish_market_normalization_failure(
    *,
    layout: LakeLayout,
    spec: MarketDatasetSpec,
    normalizer_version: str,
    created_at: datetime,
    primary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    parent_dataset_version: str | None,
    scope: BatchScope,
    code_commit: str,
    config_hash: str,
) -> PublishedMarketNormalizationFailure:
    """Preflight, fail, replay in memory, then atomically publish exact bytes.

    This follows the repository's local single-writer threat model. A successful
    no-replace hard link is the immutable publish point. If a later fsync or
    exact readback fails, the valid linked artifact can remain; an idempotent
    retry verifies the same bytes and converges without replacement.
    """

    _validate_publish_inputs(
        layout=layout,
        spec=spec,
        normalizer_version=normalizer_version,
        created_at=created_at,
        primary_run_id=primary_run_id,
        source_runs=source_runs,
        parent_dataset_version=parent_dataset_version,
        scope=scope,
        code_commit=code_commit,
        config_hash=config_hash,
    )

    # These are exact, read-only loads. No artifact directory exists yet.
    bronze_results, expected_universe = _load_exact_replay_inputs(
        layout=layout,
        source_runs=source_runs,
        scope=scope,
    )
    derived = derive_primary_market_normalization_failure(
        spec=spec,
        normalizer_version=normalizer_version,
        primary_run_id=primary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
        created_at=created_at,
        expected_universe_reference=scope.expected_universe_snapshot,
    )
    artifact = _artifact_from_derived(
        spec=spec,
        normalizer_version=normalizer_version,
        created_at=created_at,
        source_runs=source_runs,
        parent_dataset_version=parent_dataset_version,
        scope=scope,
        code_commit=code_commit,
        config_hash=config_hash,
        derived=derived,
    )
    _verify_in_memory_replay(
        artifact=artifact,
        spec=spec,
        bronze_results=bronze_results,
        expected_universe=expected_universe,
    )
    payload = canonical_market_normalization_failure_bytes(artifact)
    reference = market_normalization_failure_reference(artifact)

    # Filesystem mutation begins only after both deterministic derivations agree.
    silver_root = _require_existing_directory_without_symlinks(layout.silver, name="Silver root")
    staging_root = _require_existing_directory_without_symlinks(
        layout.staging,
        name="staging root",
    )
    target = _resolve_failure_candidate(silver_root, reference)
    if staging_root.stat().st_dev != silver_root.stat().st_dev:
        raise MarketNormalizationFailureIntegrityError(
            "staging and normalization-failure targets must share one filesystem"
        )
    _create_safe_parent_directories(silver_root, target.parent)

    created = False
    if target.is_symlink() or target.exists():
        _require_existing_target_matches(target, payload)
    else:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=staging_root,
            prefix="market-normalization-failure-",
            suffix=".json.tmp",
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                # Publication becomes externally durable/immutable here. Never
                # delete this target merely because a later durability/readback
                # check fails; an exact retry must converge on these bytes.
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

    replayed = verify_market_normalization_failure_replay(
        layout=layout,
        reference=reference,
        spec=spec,
    )
    if replayed.loaded.artifact != artifact or replayed.loaded.path != target.resolve(strict=True):
        raise MarketNormalizationFailureIntegrityError(
            "published failure exact readback differs from its in-memory artifact"
        )
    return PublishedMarketNormalizationFailure(
        artifact=artifact,
        reference=reference,
        path=replayed.loaded.path,
        created=created,
        replayed=replayed,
    )


def load_market_normalization_failure(
    *,
    layout: LakeLayout,
    reference: ManifestRef,
) -> LoadedMarketNormalizationFailure:
    """Hash-first load one strict, canonical failure artifact."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    silver_root = _require_existing_directory_without_symlinks(layout.silver, name="Silver root")
    target = _resolve_failure_candidate(silver_root, reference)
    path, payload = _read_regular_file_without_symlinks(target)

    exact_digest = sha256_bytes(payload)
    if exact_digest != reference.sha256:
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure byte checksum does not match its exact reference"
        )
    raw_object = _strict_json_object(payload)
    if raw_object.get("format_version") != MARKET_NORMALIZATION_FAILURE_FORMAT_VERSION:
        raise MarketNormalizationFailureIntegrityError(
            "unknown market-normalization failure format_version"
        )
    try:
        artifact = MarketNormalizationFailureArtifact.model_validate_json(payload, strict=True)
    except (ValidationError, ValueError) as error:
        raise MarketNormalizationFailureIntegrityError(
            f"normalization-failure contract validation failed: {error}"
        ) from error
    if payload != canonical_market_normalization_failure_bytes(artifact):
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure bytes are not canonical JSON"
        )
    if market_normalization_failure_reference(artifact) != reference:
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure content does not reproduce its exact reference"
        )
    return LoadedMarketNormalizationFailure(
        artifact=artifact,
        reference=reference,
        path=path,
    )


def verify_market_normalization_failure_replay(
    *,
    layout: LakeLayout,
    reference: ManifestRef,
    spec: MarketDatasetSpec,
) -> ReplayedMarketNormalizationFailure:
    """Replay exact Bronze/universe inputs and require structural equality."""

    loaded = load_market_normalization_failure(layout=layout, reference=reference)
    artifact = loaded.artifact
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if artifact.dataset is not spec.dataset:
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure dataset differs from the supplied market spec"
        )
    bronze_results, expected_universe = _load_exact_replay_inputs(
        layout=layout,
        source_runs=artifact.source_runs,
        scope=artifact.scope,
    )
    try:
        derived = derive_primary_market_normalization_failure(
            spec=spec,
            normalizer_version=artifact.normalizer_version,
            primary_run_id=artifact.primary_run_id,
            source_runs=artifact.source_runs,
            bronze_results=bronze_results,
            scope=artifact.scope,
            expected_universe=expected_universe,
            created_at=artifact.created_at,
            expected_universe_reference=artifact.scope.expected_universe_snapshot,
        )
    except MarketNormalizationIntegrityError as error:
        raise MarketNormalizationFailureIntegrityError(
            f"normalization-failure replay failed: {error}"
        ) from error
    expected = _artifact_from_derived(
        spec=spec,
        normalizer_version=artifact.normalizer_version,
        created_at=artifact.created_at,
        source_runs=artifact.source_runs,
        parent_dataset_version=artifact.parent_dataset_version,
        scope=artifact.scope,
        code_commit=artifact.code_commit,
        config_hash=artifact.config_hash,
        derived=derived,
    )
    if artifact != expected:
        raise MarketNormalizationFailureIntegrityError(
            "declared normalization failure differs from exact deterministic replay"
        )
    return ReplayedMarketNormalizationFailure(
        loaded=loaded,
        derived=derived,
        bronze_results=bronze_results,
        expected_universe=expected_universe,
    )


def _verify_in_memory_replay(
    *,
    artifact: MarketNormalizationFailureArtifact,
    spec: MarketDatasetSpec,
    bronze_results: tuple[LoadedBronzeResult, ...],
    expected_universe: ExpectedUniverseSnapshot | None,
) -> None:
    replayed = derive_primary_market_normalization_failure(
        spec=spec,
        normalizer_version=artifact.normalizer_version,
        primary_run_id=artifact.primary_run_id,
        source_runs=artifact.source_runs,
        bronze_results=bronze_results,
        scope=artifact.scope,
        expected_universe=expected_universe,
        created_at=artifact.created_at,
        expected_universe_reference=artifact.scope.expected_universe_snapshot,
    )
    expected = _artifact_from_derived(
        spec=spec,
        normalizer_version=artifact.normalizer_version,
        created_at=artifact.created_at,
        source_runs=artifact.source_runs,
        parent_dataset_version=artifact.parent_dataset_version,
        scope=artifact.scope,
        code_commit=artifact.code_commit,
        config_hash=artifact.config_hash,
        derived=replayed,
    )
    if artifact != expected:
        raise MarketNormalizationFailureIntegrityError(
            "in-memory normalization-failure replay was not deterministic"
        )


def _artifact_from_derived(
    *,
    spec: MarketDatasetSpec,
    normalizer_version: str,
    created_at: datetime,
    source_runs: tuple[SourceRunLineage, ...],
    parent_dataset_version: str | None,
    scope: BatchScope,
    code_commit: str,
    config_hash: str,
    derived: DerivedMarketNormalizationFailure,
) -> MarketNormalizationFailureArtifact:
    return MarketNormalizationFailureArtifact(
        format_version=MARKET_NORMALIZATION_FAILURE_FORMAT_VERSION,
        dataset=spec.dataset,
        table=spec.table,
        schema_version=spec.schema_version,
        canonical_schema_fingerprint=spec.schema_fingerprint,
        normalizer_version=normalizer_version,
        created_at=created_at,
        primary_run_id=derived.primary_run_id,
        source_runs=source_runs,
        parent_dataset_version=parent_dataset_version,
        scope=scope,
        code_commit=code_commit,
        config_hash=config_hash,
        outcome="normalization_failed",
        observed_rows=derived.observed_rows,
        accepted_rows=0,
        rejected_rows=derived.observed_rows,
        failure=MarketNormalizationFailureDiagnostic(
            stage=derived.stage,
            kind=derived.kind,
            exception_type=derived.exception_type,
            diagnostic_sha256=derived.diagnostic_sha256,
        ),
    )


def _load_exact_replay_inputs(
    *,
    layout: LakeLayout,
    source_runs: tuple[SourceRunLineage, ...],
    scope: BatchScope,
) -> tuple[tuple[LoadedBronzeResult, ...], ExpectedUniverseSnapshot | None]:
    try:
        bronze_results = tuple(
            load_bronze_result(layout.root, lineage.source_manifest) for lineage in source_runs
        )
    except (ManifestIntegrityError, OSError, TypeError, ValueError) as error:
        raise MarketNormalizationFailureIntegrityError(
            f"normalization-failure Bronze replay failed: {error}"
        ) from error
    expected_universe: ExpectedUniverseSnapshot | None = None
    if scope.full_expected_universe:
        reference = scope.expected_universe_snapshot
        if reference is None:  # BatchScope validation makes this defensive.
            raise MarketNormalizationFailureIntegrityError(
                "full-universe failure scope has no expected-universe reference"
            )
        try:
            expected_universe = load_expected_universe_artifact(layout.silver, reference)
        except ExpectedUniverseArtifactIntegrityError as error:
            raise MarketNormalizationFailureIntegrityError(
                f"normalization-failure expected-universe replay failed: {error}"
            ) from error
    return bronze_results, expected_universe


def _validate_publish_inputs(
    *,
    layout: LakeLayout,
    spec: MarketDatasetSpec,
    normalizer_version: str,
    created_at: datetime,
    primary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    parent_dataset_version: str | None,
    scope: BatchScope,
    code_commit: str,
    config_hash: str,
) -> None:
    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if not isinstance(normalizer_version, str) or not normalizer_version:
        raise TypeError("normalizer_version must be a nonblank string")
    if not isinstance(created_at, datetime):
        raise TypeError("created_at must be a datetime")
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise MarketNormalizationFailureIntegrityError("created_at must be timezone-aware")
    if not isinstance(primary_run_id, str) or not primary_run_id:
        raise TypeError("primary_run_id must be a nonblank string")
    if not isinstance(source_runs, tuple) or not source_runs:
        raise TypeError("source_runs must be a non-empty tuple")
    if any(not isinstance(item, SourceRunLineage) for item in source_runs):
        raise TypeError("source_runs must contain only SourceRunLineage values")
    if source_runs != tuple(sorted(source_runs, key=lambda item: item.sort_key)):
        raise MarketNormalizationFailureIntegrityError("source_runs must be in canonical order")
    if len({item.source_manifest for item in source_runs}) != len(source_runs):
        raise MarketNormalizationFailureIntegrityError(
            "source_runs must not repeat a Bronze manifest reference"
        )
    if len({item.run_id for item in source_runs}) != len(source_runs):
        raise MarketNormalizationFailureIntegrityError("source_runs must not repeat a run_id")
    source_paths = tuple(item.source_manifest.path for item in source_runs)
    if len(set(source_paths)) != len(source_paths):
        raise MarketNormalizationFailureIntegrityError(
            "source_runs must not repeat a Bronze manifest path"
        )
    dataset_component = f"dataset={spec.dataset.value}"
    if any(dataset_component not in PurePosixPath(path).parts for path in source_paths):
        raise MarketNormalizationFailureIntegrityError(
            "every source manifest path must belong to the supplied dataset"
        )
    if sum(item.run_id == primary_run_id for item in source_runs) != 1:
        raise MarketNormalizationFailureIntegrityError(
            "primary_run_id must identify exactly one source run"
        )
    if parent_dataset_version is not None and (
        not isinstance(parent_dataset_version, str)
        or len(parent_dataset_version) != 64
        or any(character not in "0123456789abcdef" for character in parent_dataset_version)
    ):
        raise TypeError("parent_dataset_version must be a lower-case SHA-256 or None")
    if not isinstance(scope, BatchScope):
        raise TypeError("scope must be a BatchScope")
    if not isinstance(code_commit, str) or not code_commit:
        raise TypeError("code_commit must be a nonblank string")
    if not isinstance(config_hash, str) or not config_hash:
        raise TypeError("config_hash must be a nonblank string")
    expected_spec, expected_normalizer = _profile_for_dataset(spec.dataset)
    if spec is not expected_spec or normalizer_version != expected_normalizer:
        raise MarketNormalizationFailureIntegrityError(
            "publication inputs do not bind an immutable market normalizer profile"
        )


def _profile_for_dataset(dataset: DatasetName) -> tuple[MarketDatasetSpec, str]:
    profiles: dict[DatasetName, tuple[MarketDatasetSpec, str]] = {
        DatasetName.DAILY_BAR: (DAILY_BAR_SPEC, TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1),
        DatasetName.DAILY_INDICATOR: (
            DAILY_INDICATOR_SPEC,
            TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
        ),
        DatasetName.ADJUSTMENT_FACTOR: (
            ADJUSTMENT_FACTOR_SPEC,
            TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
        ),
        DatasetName.SUSPENSION: (
            SUSPENSION_SPEC,
            TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
        ),
    }
    try:
        return profiles[dataset]
    except KeyError as error:
        raise ValueError("dataset has no immutable market normalizer profile") from error


def _resolve_failure_candidate(root: Path, reference: ManifestRef) -> Path:
    _require_failure_reference(reference)
    candidate = root.joinpath(*PurePosixPath(reference.path).parts)
    if not candidate.is_relative_to(root):
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure reference escapes the Silver root"
        )
    _reject_existing_symlink_components(candidate)
    return candidate


def _require_failure_reference(reference: ManifestRef) -> None:
    parts = PurePosixPath(reference.path).parts
    if (
        len(parts) != 6
        or parts[0] != "_metadata"
        or not parts[1].startswith("dataset=")
        or parts[2] != "normalization-failures"
        or not parts[3].startswith("run_id=")
        or parts[4] != f"failure_sha256={reference.sha256}"
        or parts[5] != "failure.json"
    ):
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure reference is not the canonical content-addressed path"
        )
    try:
        DatasetName(parts[1].removeprefix("dataset="))
    except ValueError as error:
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure reference contains an unknown dataset"
        ) from error
    run_id = parts[3].removeprefix("run_id=")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", run_id) is None:
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure reference contains an invalid run_id"
        )


def _require_existing_directory_without_symlinks(path: Path, *, name: str) -> Path:
    supplied = path.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as error:
        raise MarketNormalizationFailureIntegrityError(f"{name} is missing: {supplied}") from error
    if not resolved.is_dir():
        raise MarketNormalizationFailureIntegrityError(f"{name} is not a directory: {supplied}")
    return resolved


def _create_safe_parent_directories(root: Path, parent: Path) -> None:
    if not parent.is_relative_to(root):
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure parent escapes the Silver root"
        )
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
            raise MarketNormalizationFailureIntegrityError(
                f"normalization-failure directory cannot be inspected: {candidate}"
            ) from error
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise MarketNormalizationFailureIntegrityError(
                f"normalization-failure path component is not a real directory: {candidate}"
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
        raise MarketNormalizationFailureIntegrityError(
            f"normalization-failure artifact cannot be inspected: {supplied}"
        ) from error
    if not stat.S_ISREG(mode):
        raise MarketNormalizationFailureIntegrityError(
            f"normalization-failure artifact is not a regular file: {supplied}"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(supplied, flags)
    except OSError as error:
        raise MarketNormalizationFailureIntegrityError(
            f"normalization-failure artifact cannot be opened safely: {supplied}"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise MarketNormalizationFailureIntegrityError(
                f"normalization-failure artifact is not a regular file: {supplied}"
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
    except MarketNormalizationFailureIntegrityError as error:
        raise MarketNormalizationFailureWriteConflictError(
            "immutable normalization-failure target is unsafe or not a regular file"
        ) from error
    if existing != payload:
        raise MarketNormalizationFailureWriteConflictError(
            "immutable normalization-failure target already contains different bytes"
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
        raise MarketNormalizationFailureIntegrityError(
            f"normalization-failure artifact is not strict JSON: {error}"
        ) from error
    if not isinstance(value, dict):
        raise MarketNormalizationFailureIntegrityError(
            "normalization-failure JSON root must be an object"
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
            raise MarketNormalizationFailureIntegrityError(
                f"normalization-failure path does not exist: {current}"
            ) from error
        except OSError as error:
            raise MarketNormalizationFailureIntegrityError(
                f"normalization-failure path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise MarketNormalizationFailureIntegrityError(
                f"normalization-failure path contains a symbolic link: {current}"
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
            raise MarketNormalizationFailureIntegrityError(
                f"normalization-failure path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise MarketNormalizationFailureIntegrityError(
                f"normalization-failure path contains a symbolic link: {current}"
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
    "MARKET_NORMALIZATION_FAILURE_FORMAT_VERSION",
    "LoadedMarketNormalizationFailure",
    "MarketNormalizationFailureArtifact",
    "MarketNormalizationFailureDiagnostic",
    "MarketNormalizationFailureIntegrityError",
    "MarketNormalizationFailureWriteConflictError",
    "PublishedMarketNormalizationFailure",
    "ReplayedMarketNormalizationFailure",
    "canonical_market_normalization_failure_bytes",
    "load_market_normalization_failure",
    "market_normalization_failure_reference",
    "publish_market_normalization_failure",
    "verify_market_normalization_failure_replay",
]
