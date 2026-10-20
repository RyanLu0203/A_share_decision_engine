"""Safe exact-byte I/O and JSON-manifest graph verification.

This module verifies immutable JSON graphs rooted at a
``DatasetCommitManifest``. ``verify_dataset_commit_manifests`` checks one
generation, while ``verify_dataset_commit_history`` follows every exact parent
reference and validates transitions back to the root. Neither function reads
Parquet/Arrow data, quality-report bytes, expected-universe payloads, Bronze
payloads, or SQLite registry state; higher-level readers compose those
boundaries before claiming complete replay.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Never, cast

from pydantic import ValidationError

from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.manifest import ManifestIntegrityError, sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    DatasetCommitManifest,
    DatasetOperation,
    ManifestRef,
    ParquetFileRef,
    PartitionedManifest,
    PartitionKey,
    PartitionManifest,
    PartitionRef,
    ReconciledBatchManifest,
    canonical_json_bytes,
)

type PartitionedManifestClass = (
    type[BatchManifest] | type[PartitionManifest] | type[DatasetCommitManifest]
)

_MANIFEST_TYPES: dict[str, PartitionedManifestClass] = {
    "partitioned-batch-manifest.v2": BatchManifest,
    "partitioned-batch-manifest.v3": ReconciledBatchManifest,
    "partition-manifest.v1": PartitionManifest,
    "dataset-commit-manifest.v1": DatasetCommitManifest,
}


class PartitionedManifestIntegrityError(ManifestIntegrityError):
    """Raised when an immutable partitioned-manifest graph cannot be trusted."""


class PartitionedManifestWriteConflictError(PartitionedManifestIntegrityError):
    """Raised when immutable publication finds different bytes at its target."""


@dataclass(frozen=True, slots=True)
class LoadedPartitionedManifest:
    """A strict manifest plus the SHA-256 of its exact canonical file bytes."""

    manifest: PartitionedManifest
    path: Path
    sha256: str


@dataclass(frozen=True, slots=True)
class UnverifiedParquetFile:
    """A pinned Parquet ref deliberately left to a future data-file reader."""

    partition: PartitionKey
    reference: ParquetFileRef


@dataclass(frozen=True, slots=True)
class VerifiedDatasetCommitManifests:
    """A verified JSON graph with non-JSON verification boundaries exposed.

    This low-level JSON-graph verifier deliberately does not cross artifact
    boundaries. ``unverified_bronze_source_manifests`` are therefore retained
    as lineage for the higher-level market replay to load through the strict
    Bronze reader. Quality-report refs are hash-pinned and checked for path
    conflicts but their bytes are likewise not loaded here.
    ``unverified_parquet_files`` remain declarations until a higher-level
    reader verifies their exact bytes, Arrow contract, rows, keys, order,
    dates, and logical content hash.
    """

    commit: LoadedPartitionedManifest
    partitions: tuple[LoadedPartitionedManifest, ...]
    batches: tuple[LoadedPartitionedManifest, ...]
    unverified_bronze_source_manifests: tuple[ManifestRef, ...]
    unverified_expected_universe_snapshots: tuple[ManifestRef, ...]
    unverified_daily_completeness_batches: tuple[ManifestRef, ...]
    unverified_market_reconciliation_artifacts: tuple[ManifestRef, ...]
    unverified_quality_report_manifests: tuple[ManifestRef, ...]
    unverified_parquet_files: tuple[UnverifiedParquetFile, ...]


@dataclass(frozen=True, slots=True)
class VerifiedDatasetCommitHistory:
    """A head-to-root sequence whose JSON graphs and transitions were verified."""

    generations: tuple[VerifiedDatasetCommitManifests, ...]


class _DuplicateJsonKeyError(ValueError):
    pass


def write_partitioned_manifest(path: Path, manifest: PartitionedManifest) -> str:
    """Publish canonical bytes atomically with immutable, idempotent semantics.

    A same-directory, fsynced temporary inode is linked into place atomically.
    An existing target is a no-op only when its exact bytes equal the canonical
    payload. Any different, non-regular, or symbolic-link target is a conflict;
    this function never replaces it.
    """

    if not isinstance(manifest, (BatchManifest, PartitionManifest, DatasetCommitManifest)):
        raise TypeError("manifest must be a partitioned-manifest contract")
    payload = canonical_json_bytes(manifest)
    digest = sha256_bytes(payload)
    target = path.absolute()
    # Directory creation belongs to the managed lake-layout/publisher layer.
    # Refusing it here avoids traversing an untrusted symlink before the
    # component-by-component safety check has run.
    _require_existing_directory_without_symlinks(target.parent)

    if target.is_symlink() or target.exists():
        _require_existing_target_matches(target, payload)
        return digest

    descriptor, temporary_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    linked = False
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, target, follow_symlinks=False)
            linked = True
        except FileExistsError:
            _require_existing_target_matches(target, payload)
        finally:
            temporary.unlink(missing_ok=True)
        _fsync_directory(target.parent)
    except BaseException:
        temporary.unlink(missing_ok=True)
        if linked:
            # Publication has already completed atomically. Do not remove the
            # target merely because a later durability operation failed.
            _fsync_directory_best_effort(target.parent)
        raise
    return digest


def load_partitioned_manifest(
    path: Path,
    *,
    expected_sha256: str | None = None,
    expected_type: PartitionedManifestClass | None = None,
) -> LoadedPartitionedManifest:
    """Hash-check exact bytes before dispatching to a strict versioned model."""

    if expected_sha256 is not None:
        _require_sha256(expected_sha256, name="expected_sha256")
    manifest_path, payload = _read_regular_file_without_symlinks(path)
    exact_digest = sha256_bytes(payload)
    if expected_sha256 is not None and exact_digest != expected_sha256:
        raise PartitionedManifestIntegrityError(
            "manifest byte checksum does not match expected SHA-256"
        )

    raw_object = _strict_json_object(payload)
    format_version = raw_object.get("format_version")
    if not isinstance(format_version, str) or format_version not in _MANIFEST_TYPES:
        raise PartitionedManifestIntegrityError("unknown partitioned manifest format_version")
    manifest_type = _MANIFEST_TYPES[format_version]
    if expected_type is not None and not issubclass(manifest_type, expected_type):
        raise PartitionedManifestIntegrityError(
            f"manifest type mismatch: expected {expected_type.__name__}"
        )

    try:
        parsed = manifest_type.model_validate_json(payload, strict=True)
    except (ValidationError, ValueError) as error:
        raise PartitionedManifestIntegrityError(
            f"partitioned manifest contract validation failed: {error}"
        ) from error
    manifest = parsed
    if payload != canonical_json_bytes(manifest):
        raise PartitionedManifestIntegrityError(
            "partitioned manifest bytes are not in canonical JSON form"
        )
    return LoadedPartitionedManifest(
        manifest=manifest,
        path=manifest_path,
        sha256=exact_digest,
    )


def resolve_manifest_ref(root: Path, reference: ManifestRef) -> Path:
    """Resolve one safe POSIX reference beneath a real, non-symlink root."""

    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    _validate_safe_relative_path(reference.path)
    supplied_root = root.absolute()
    _require_existing_directory_without_symlinks(supplied_root)
    resolved_root = supplied_root.resolve(strict=True)
    candidate = resolved_root.joinpath(*PurePosixPath(reference.path).parts)
    if not candidate.is_relative_to(resolved_root):
        raise PartitionedManifestIntegrityError("manifest reference escapes its root")
    _reject_existing_symlink_components(candidate)
    return candidate


def load_referenced_manifest(
    root: Path,
    reference: ManifestRef,
    *,
    expected_type: PartitionedManifestClass | None = None,
) -> LoadedPartitionedManifest:
    """Resolve and exact-hash-load one root-relative manifest reference."""

    return load_partitioned_manifest(
        resolve_manifest_ref(root, reference),
        expected_sha256=reference.sha256,
        expected_type=expected_type,
    )


def verify_dataset_commit_manifests(
    root: Path,
    commit_reference: ManifestRef,
) -> VerifiedDatasetCommitManifests:
    """Recursively verify the current commit, partition, and batch JSON graph.

    This one-generation reader deliberately does not traverse ``parent_commit``;
    callers that need ancestry must use ``verify_dataset_commit_history``.
    Bronze, expected-universe, quality-report and Parquet contents are also
    outside this function's verification boundary.
    """

    loaded_commit = load_referenced_manifest(
        root,
        commit_reference,
        expected_type=DatasetCommitManifest,
    )
    if not isinstance(loaded_commit.manifest, DatasetCommitManifest):
        raise AssertionError("version dispatch returned the wrong commit type")
    commit = loaded_commit.manifest
    if loaded_commit.sha256 != commit.dataset_version:
        raise PartitionedManifestIntegrityError(
            "dataset commit version does not equal its exact manifest hash"
        )

    seen_reference_hashes: dict[str, str] = {commit_reference.path: commit_reference.sha256}
    unverified_quality: dict[str, ManifestRef] = {}
    _register_unverified_reference(
        commit.quality.report,
        seen=seen_reference_hashes,
        collected=unverified_quality,
    )
    loaded_partitions: list[LoadedPartitionedManifest] = []
    applied_owners: dict[tuple[str, str], set[PartitionKey]] = {}
    all_batch_refs: dict[tuple[str, str], ManifestRef] = {}
    unverified_parquet: list[UnverifiedParquetFile] = []

    for partition_ref in commit.partitions:
        _register_reference(partition_ref.manifest, seen_reference_hashes)
        loaded_partition = load_referenced_manifest(
            root,
            partition_ref.manifest,
            expected_type=PartitionManifest,
        )
        if not isinstance(loaded_partition.manifest, PartitionManifest):
            raise AssertionError("version dispatch returned the wrong partition type")
        partition = loaded_partition.manifest
        _verify_partition_against_commit(
            commit=commit,
            loaded=loaded_partition,
            partition=partition,
            reference=partition_ref,
        )
        _register_unverified_reference(
            partition.quality.report,
            seen=seen_reference_hashes,
            collected=unverified_quality,
        )
        loaded_partitions.append(loaded_partition)
        unverified_parquet.extend(
            UnverifiedParquetFile(partition=partition.partition, reference=file_ref)
            for file_ref in partition.files
        )
        for batch_ref in partition.applied_batches:
            _register_reference(batch_ref, seen_reference_hashes)
            key = (batch_ref.path, batch_ref.sha256)
            all_batch_refs[key] = batch_ref
            applied_owners.setdefault(key, set()).add(partition.partition)

    trigger_keys: set[tuple[str, str]] = set()
    for batch_ref in commit.trigger_batches:
        _register_reference(batch_ref, seen_reference_hashes)
        key = (batch_ref.path, batch_ref.sha256)
        trigger_keys.add(key)
        all_batch_refs[key] = batch_ref

    loaded_batches: list[LoadedPartitionedManifest] = []
    batch_models: dict[tuple[str, str], BatchManifest] = {}
    unverified_bronze: dict[str, ManifestRef] = {}
    unverified_expected_universe: dict[str, ManifestRef] = {}
    unverified_daily_completeness: dict[str, ManifestRef] = {}
    unverified_market_reconciliation: dict[str, ManifestRef] = {}
    for key, batch_ref in sorted(all_batch_refs.items()):
        loaded_batch = load_referenced_manifest(
            root,
            batch_ref,
            expected_type=BatchManifest,
        )
        if not isinstance(loaded_batch.manifest, BatchManifest):
            raise AssertionError("version dispatch returned the wrong batch type")
        batch = loaded_batch.manifest
        _verify_batch_identity(
            commit,
            loaded_batch,
            batch,
            is_trigger=key in trigger_keys,
        )
        if batch.quality.summary.status is QualityStatus.RED:
            raise PartitionedManifestIntegrityError(
                "RED-quality batch cannot be applied or trigger a dataset commit"
            )
        _register_unverified_reference(
            batch.quality.report,
            seen=seen_reference_hashes,
            collected=unverified_quality,
        )
        if batch.scope.expected_universe_snapshot is not None:
            _register_unverified_reference(
                batch.scope.expected_universe_snapshot,
                seen=seen_reference_hashes,
                collected=unverified_expected_universe,
            )
        if batch.daily_completeness is not None:
            _register_unverified_reference(
                batch.daily_completeness.suspension_batch,
                seen=seen_reference_hashes,
                collected=unverified_daily_completeness,
            )
        if isinstance(batch, ReconciledBatchManifest):
            _register_unverified_reference(
                batch.reconciliation.artifact,
                seen=seen_reference_hashes,
                collected=unverified_market_reconciliation,
            )
        for source_run in batch.source_runs:
            source_ref = source_run.source_manifest
            if PurePosixPath(source_ref.path).parts[0] != "bronze":
                raise PartitionedManifestIntegrityError(
                    "batch source manifest reference must belong to the Bronze root"
                )
            _register_unverified_reference(
                source_ref,
                seen=seen_reference_hashes,
                collected=unverified_bronze,
            )
        for owner in applied_owners.get(key, set()):
            if owner not in batch.scope.affected_partitions:
                raise PartitionedManifestIntegrityError(
                    "applied batch scope does not contain its partition"
                )
        if key in trigger_keys and batch.parent_dataset_version != commit.parent_dataset_version:
            raise PartitionedManifestIntegrityError(
                "trigger batch parent_dataset_version does not match the commit parent"
            )
        batch_models[key] = batch
        loaded_batches.append(loaded_batch)

    _verify_trigger_consumption(
        commit=commit,
        trigger_keys=trigger_keys,
        applied_owners=applied_owners,
        batch_models=batch_models,
    )
    _verify_current_graph_time_causality(
        commit=commit,
        partitions=loaded_partitions,
        batches=batch_models,
    )
    return VerifiedDatasetCommitManifests(
        commit=loaded_commit,
        partitions=tuple(loaded_partitions),
        batches=tuple(loaded_batches),
        unverified_bronze_source_manifests=tuple(
            unverified_bronze[path] for path in sorted(unverified_bronze)
        ),
        unverified_expected_universe_snapshots=tuple(
            unverified_expected_universe[path] for path in sorted(unverified_expected_universe)
        ),
        unverified_daily_completeness_batches=tuple(
            unverified_daily_completeness[path] for path in sorted(unverified_daily_completeness)
        ),
        unverified_market_reconciliation_artifacts=tuple(
            unverified_market_reconciliation[path]
            for path in sorted(unverified_market_reconciliation)
        ),
        unverified_quality_report_manifests=tuple(
            unverified_quality[path] for path in sorted(unverified_quality)
        ),
        unverified_parquet_files=tuple(unverified_parquet),
    )


def verify_dataset_commit_history(
    root: Path,
    head_reference: ManifestRef,
) -> VerifiedDatasetCommitHistory:
    """Verify every head-to-root JSON graph and the exact partition-map diffs.

    This adds parent-link, identity, time, operation and map-transition checks
    to :func:`verify_dataset_commit_manifests`. It still does not verify
    Parquet/Arrow rows, Bronze or quality-report bytes, or registry state.
    """

    seen_commit_versions: set[str] = set()
    seen_references: dict[str, str] = {}
    generations: list[VerifiedDatasetCommitManifests] = []
    _register_reference(head_reference, seen_references)
    current = verify_dataset_commit_manifests(root, head_reference)
    _require_canonical_commit_reference(head_reference, _as_commit(current))
    _register_graph_references(current, seen_references)
    generations.append(current)
    seen_commit_versions.add(head_reference.sha256)

    while _as_commit(current).parent_commit is not None:
        parent_reference = _as_commit(current).parent_commit
        assert parent_reference is not None
        _register_reference(parent_reference, seen_references)
        if parent_reference.sha256 in seen_commit_versions:
            raise PartitionedManifestIntegrityError("dataset commit history contains a cycle")
        parent = verify_dataset_commit_manifests(root, parent_reference)
        _register_graph_references(parent, seen_references)
        _verify_commit_transition(child=current, parent=parent)
        generations.append(parent)
        seen_commit_versions.add(parent_reference.sha256)
        current = parent

    _verify_initial_partition_parents(current)

    return VerifiedDatasetCommitHistory(generations=tuple(generations))


def _as_commit(verified: VerifiedDatasetCommitManifests) -> DatasetCommitManifest:
    if not isinstance(verified.commit.manifest, DatasetCommitManifest):
        raise AssertionError("verified graph does not contain a dataset commit")
    return verified.commit.manifest


def _require_canonical_commit_reference(
    reference: ManifestRef,
    commit: DatasetCommitManifest,
) -> None:
    expected = PurePosixPath(
        "_metadata",
        f"dataset={commit.dataset.value}",
        "commits",
        f"dataset_version={reference.sha256}",
        "manifest.json",
    ).as_posix()
    if reference.path != expected:
        raise PartitionedManifestIntegrityError(
            "dataset commit history head must use its canonical dataset/version path"
        )


def _register_graph_references(
    verified: VerifiedDatasetCommitManifests,
    seen: dict[str, str],
) -> None:
    commit = _as_commit(verified)
    for partition in commit.partitions:
        _register_reference(partition.manifest, seen)
    for batch in commit.trigger_batches:
        _register_reference(batch, seen)
    for loaded_partition in verified.partitions:
        if not isinstance(loaded_partition.manifest, PartitionManifest):
            raise AssertionError("verified partition graph contains the wrong type")
        for batch in loaded_partition.manifest.applied_batches:
            _register_reference(batch, seen)
    for reference in verified.unverified_bronze_source_manifests:
        _register_reference(reference, seen)
    for reference in verified.unverified_expected_universe_snapshots:
        _register_reference(reference, seen)
    for reference in verified.unverified_daily_completeness_batches:
        _register_reference(reference, seen)
    for reference in verified.unverified_market_reconciliation_artifacts:
        _register_reference(reference, seen)
    for reference in verified.unverified_quality_report_manifests:
        _register_reference(reference, seen)


def _verify_initial_partition_parents(
    verified: VerifiedDatasetCommitManifests,
) -> None:
    for loaded in verified.partitions:
        if not isinstance(loaded.manifest, PartitionManifest):
            raise AssertionError("verified partition graph contains the wrong type")
        if loaded.manifest.parent_partition_version is not None:
            raise PartitionedManifestIntegrityError(
                "an initial partition must not claim a parent partition version"
            )


def _verify_commit_transition(
    *,
    child: VerifiedDatasetCommitManifests,
    parent: VerifiedDatasetCommitManifests,
) -> None:
    child_commit = _as_commit(child)
    parent_commit = _as_commit(parent)
    expected_identity = (
        parent_commit.dataset,
        parent_commit.table,
        parent_commit.schema_version,
        parent_commit.normalizer_version,
        parent_commit.canonical_schema_fingerprint,
    )
    actual_identity = (
        child_commit.dataset,
        child_commit.table,
        child_commit.schema_version,
        child_commit.normalizer_version,
        child_commit.canonical_schema_fingerprint,
    )
    if actual_identity != expected_identity:
        raise PartitionedManifestIntegrityError(
            "parent/child dataset, table, schema, normalizer, or fingerprint changed"
        )
    if child_commit.created_at < parent_commit.created_at:
        raise PartitionedManifestIntegrityError("child commit created_at cannot precede its parent")

    child_batches_by_sha = {
        loaded.sha256: loaded.manifest
        for loaded in child.batches
        if isinstance(loaded.manifest, BatchManifest)
    }
    for trigger in child_commit.trigger_batches:
        batch = child_batches_by_sha[trigger.sha256]
        if batch.created_at < parent_commit.created_at:
            raise PartitionedManifestIntegrityError(
                "child trigger batch cannot precede its parent commit"
            )

    child_map = {item.partition: item for item in child_commit.partitions}
    parent_map = {item.partition: item for item in parent_commit.partitions}
    actual_changed = tuple(
        sorted(
            (
                key
                for key, reference in child_map.items()
                if key not in parent_map or reference != parent_map[key]
            ),
            key=lambda item: item.sort_key,
        )
    )
    actual_removed = tuple(
        sorted(
            set(parent_map) - set(child_map),
            key=lambda item: item.sort_key,
        )
    )
    if child_commit.changed_partitions != actual_changed:
        raise PartitionedManifestIntegrityError(
            "changed_partitions does not equal the real parent/current map diff"
        )
    if child_commit.removed_partitions != actual_removed:
        raise PartitionedManifestIntegrityError(
            "removed_partitions does not equal the real parent/current map diff"
        )

    child_partition_models: dict[PartitionKey, PartitionManifest] = {}
    for loaded in child.partitions:
        if not isinstance(loaded.manifest, PartitionManifest):
            raise AssertionError("verified partition graph contains the wrong type")
        child_partition_models[loaded.manifest.partition] = loaded.manifest
    parent_partition_models: dict[PartitionKey, PartitionManifest] = {}
    for loaded in parent.partitions:
        if not isinstance(loaded.manifest, PartitionManifest):
            raise AssertionError("verified partition graph contains the wrong type")
        parent_partition_models[loaded.manifest.partition] = loaded.manifest
    for key in actual_changed:
        expected_parent_version = (
            None if key not in parent_map else parent_map[key].partition_version
        )
        if child_partition_models[key].parent_partition_version != expected_parent_version:
            raise PartitionedManifestIntegrityError(
                "changed partition does not link to its exact parent partition version"
            )
        if child_partition_models[key].created_at < parent_commit.created_at:
            raise PartitionedManifestIntegrityError(
                "changed partition cannot precede its parent commit"
            )
        if (
            key in parent_partition_models
            and child_partition_models[key].created_at < parent_partition_models[key].created_at
        ):
            raise PartitionedManifestIntegrityError(
                "changed partition cannot precede its parent partition"
            )

    for key in actual_removed:
        parent_reference = parent_map[key]
        removal_batches = tuple(
            child_batches_by_sha[trigger.sha256]
            for trigger in child_commit.trigger_batches
            if key in child_batches_by_sha[trigger.sha256].scope.affected_partitions
        )
        if not removal_batches:
            raise PartitionedManifestIntegrityError(
                "removed partition has no covering trigger batch"
            )
        for batch in removal_batches:
            if (
                not batch.scope.full_expected_universe
                or batch.scope.expected_universe_snapshot is None
                or batch.quality.accepted_rows != 0
                or batch.scope.start_date > parent_reference.min_date
                or batch.scope.end_date < parent_reference.max_date
            ):
                raise PartitionedManifestIntegrityError(
                    "removed partition requires a full-universe zero-row trigger "
                    "covering the complete parent date bounds"
                )
    if actual_removed:
        raise PartitionedManifestIntegrityError(
            "removed partitions cannot be proven by one expected-universe snapshot; "
            "per-session evidence or an explicit tombstone contract is required"
        )

    if child_commit.operation is DatasetOperation.COMPACTION:
        if set(child_map) != set(parent_map):
            raise PartitionedManifestIntegrityError(
                "COMPACTION must preserve the exact logical partition key set"
            )
        if (
            child_commit.dataset_content_hash != parent_commit.dataset_content_hash
            or child_commit.total_row_count != parent_commit.total_row_count
            or child_commit.min_date != parent_commit.min_date
            or child_commit.max_date != parent_commit.max_date
        ):
            raise PartitionedManifestIntegrityError(
                "COMPACTION must preserve logical content, rows, and date bounds"
            )
        for key in actual_changed:
            child_reference = child_map[key]
            parent_reference = parent_map[key]
            if (
                child_reference.partition_content_hash,
                child_reference.row_count,
                child_reference.min_date,
                child_reference.max_date,
                child_partition_models[key].primary_key,
                child_partition_models[key].sort_key,
                child_partition_models[key].event_date_column,
                child_partition_models[key].applied_batches,
            ) != (
                parent_reference.partition_content_hash,
                parent_reference.row_count,
                parent_reference.min_date,
                parent_reference.max_date,
                parent_partition_models[key].primary_key,
                parent_partition_models[key].sort_key,
                parent_partition_models[key].event_date_column,
                parent_partition_models[key].applied_batches,
            ):
                raise PartitionedManifestIntegrityError(
                    "COMPACTION changed logical partition metadata or lineage"
                )
    if child_commit.operation is DatasetOperation.APPEND:
        if actual_removed:
            raise PartitionedManifestIntegrityError("APPEND must not remove parent partitions")
        if set(actual_changed) & set(parent_map):
            raise PartitionedManifestIntegrityError("APPEND may only add entirely new partitions")
        if child_commit.total_row_count < parent_commit.total_row_count:
            raise PartitionedManifestIntegrityError("APPEND must not reduce total row_count")
    if child_commit.operation is DatasetOperation.UPSERT:
        if actual_removed:
            raise PartitionedManifestIntegrityError("UPSERT must not remove parent partitions")
        for key in set(actual_changed) & set(parent_map):
            if child_map[key].row_count < parent_map[key].row_count:
                raise PartitionedManifestIntegrityError(
                    "UPSERT must not reduce an existing partition row_count; "
                    "parent primary-key subset verification remains a physical-reader check"
                )

    if child_commit.operation is not DatasetOperation.COMPACTION:
        for key in actual_changed:
            inherited = (
                ()
                if key not in parent_partition_models
                else parent_partition_models[key].applied_batches
            )
            expected_refs = {
                (reference.path, reference.sha256): reference for reference in inherited
            }
            for trigger in child_commit.trigger_batches:
                batch = child_batches_by_sha[trigger.sha256]
                if key in batch.scope.affected_partitions:
                    expected_refs[(trigger.path, trigger.sha256)] = trigger
            expected_applied = tuple(
                expected_refs[item] for item in sorted(expected_refs, key=lambda item: item[0])
            )
            if child_partition_models[key].applied_batches != expected_applied:
                raise PartitionedManifestIntegrityError(
                    "changed partition applied_batches must exactly preserve inherited "
                    "lineage and add every in-scope trigger batch"
                )


def _verify_partition_against_commit(
    *,
    commit: DatasetCommitManifest,
    loaded: LoadedPartitionedManifest,
    partition: PartitionManifest,
    reference: PartitionRef,
) -> None:
    # Kept independent of batch-lineage representation so SourceRunLineage can
    # replace the current parallel sets without changing partition verification.
    _verify_common_dataset_identity(commit, partition, child_kind="partition")
    if partition.partition in commit.changed_partitions and (
        partition.code_commit,
        partition.config_hash,
    ) != (
        commit.code_commit,
        commit.config_hash,
    ):
        raise PartitionedManifestIntegrityError(
            "changed partition code/config mismatch with its owning commit"
        )
    expected = (
        reference.partition,
        reference.partition_content_hash,
        reference.row_count,
        reference.min_date,
        reference.max_date,
    )
    actual = (
        partition.partition,
        partition.partition_content_hash,
        partition.row_count,
        partition.min_date,
        partition.max_date,
    )
    if actual != expected:
        raise PartitionedManifestIntegrityError(
            "partition manifest disagrees with commit partition/content/row/date metadata"
        )
    if loaded.sha256 != reference.partition_version:
        raise PartitionedManifestIntegrityError(
            "partition manifest exact hash does not match partition_version"
        )
    if partition.partition_version != loaded.sha256:
        raise PartitionedManifestIntegrityError(
            "computed partition version does not match exact manifest hash"
        )


def _verify_batch_identity(
    commit: DatasetCommitManifest,
    loaded: LoadedPartitionedManifest,
    batch: BatchManifest,
    *,
    is_trigger: bool,
) -> None:
    _verify_common_dataset_identity(commit, batch, child_kind="batch")
    if is_trigger and (batch.code_commit, batch.config_hash) != (
        commit.code_commit,
        commit.config_hash,
    ):
        raise PartitionedManifestIntegrityError(
            "trigger batch code/config mismatch with its owning commit"
        )
    if batch.batch_version != loaded.sha256:
        raise PartitionedManifestIntegrityError(
            "computed batch version does not match exact manifest hash"
        )


def _verify_common_dataset_identity(
    commit: DatasetCommitManifest,
    child: BatchManifest | PartitionManifest,
    *,
    child_kind: str,
) -> None:
    expected = (
        commit.dataset,
        commit.table,
        commit.schema_version,
        commit.normalizer_version,
        commit.canonical_schema_fingerprint,
    )
    actual = (
        child.dataset,
        child.table,
        child.schema_version,
        child.normalizer_version,
        child.canonical_schema_fingerprint,
    )
    if actual != expected:
        raise PartitionedManifestIntegrityError(
            f"{child_kind} dataset/table/schema/normalizer/fingerprint mismatch"
        )


def _verify_trigger_consumption(
    *,
    commit: DatasetCommitManifest,
    trigger_keys: set[tuple[str, str]],
    applied_owners: dict[tuple[str, str], set[PartitionKey]],
    batch_models: dict[tuple[str, str], BatchManifest],
) -> None:
    changed = set(commit.changed_partitions)
    removed = set(commit.removed_partitions)
    initial_empty = commit.parent_dataset_version is None and not commit.partitions
    for key in trigger_keys:
        owners = applied_owners.get(key, set())
        changed_owners = owners & changed
        removed_coverage = removed & set(batch_models[key].scope.affected_partitions)
        if not changed_owners and not removed_coverage and not initial_empty:
            raise PartitionedManifestIntegrityError(
                "trigger batch is not consumed by a changed or removed partition"
            )
        if owners - changed:
            raise PartitionedManifestIntegrityError(
                "trigger batch is applied to a partition not marked changed"
            )
        if not changed_owners.issubset(set(batch_models[key].scope.affected_partitions)):
            raise PartitionedManifestIntegrityError(
                "trigger batch scope does not contain its changed partition"
            )
        if removed_coverage and (
            not batch_models[key].scope.full_expected_universe
            or batch_models[key].scope.expected_universe_snapshot is None
            or batch_models[key].quality.accepted_rows != 0
        ):
            raise PartitionedManifestIntegrityError(
                "partition removal requires a full-universe zero-accepted-row trigger"
            )
        if not changed_owners:
            quality = batch_models[key].quality
            if (
                quality.expected_rows not in {None, 0}
                or quality.observed_rows != 0
                or quality.accepted_rows != 0
                or quality.rejected_rows != 0
            ):
                raise PartitionedManifestIntegrityError(
                    "an ownerless removal/empty trigger batch must evidence a zero-row result"
                )
    if commit.operation is not DatasetOperation.COMPACTION:
        for partition in changed:
            if not any(partition in applied_owners.get(key, set()) for key in trigger_keys):
                raise PartitionedManifestIntegrityError(
                    "changed partition is not explained by a trigger batch"
                )
    for partition in removed:
        if not any(
            partition in batch_models[key].scope.affected_partitions for key in trigger_keys
        ):
            raise PartitionedManifestIntegrityError(
                "removed partition is not explained by a trigger batch scope"
            )


def _verify_current_graph_time_causality(
    *,
    commit: DatasetCommitManifest,
    partitions: list[LoadedPartitionedManifest],
    batches: dict[tuple[str, str], BatchManifest],
) -> None:
    for trigger in commit.trigger_batches:
        batch = batches[(trigger.path, trigger.sha256)]
        if batch.created_at > commit.created_at:
            raise PartitionedManifestIntegrityError(
                "trigger batch cannot be created after its dataset commit"
            )
    for loaded in partitions:
        if not isinstance(loaded.manifest, PartitionManifest):
            raise AssertionError("verified partition graph contains the wrong type")
        partition = loaded.manifest
        if partition.created_at > commit.created_at:
            raise PartitionedManifestIntegrityError(
                "partition manifest cannot be created after its dataset commit"
            )
        for applied in partition.applied_batches:
            batch = batches[(applied.path, applied.sha256)]
            if batch.created_at > partition.created_at:
                raise PartitionedManifestIntegrityError(
                    "applied batch cannot be created after its partition manifest"
                )


def _register_reference(reference: ManifestRef, seen: dict[str, str]) -> None:
    previous = seen.get(reference.path)
    if previous is not None and previous != reference.sha256:
        raise PartitionedManifestIntegrityError(
            "one manifest path is referenced with conflicting SHA-256 values"
        )
    seen[reference.path] = reference.sha256


def _register_unverified_reference(
    reference: ManifestRef,
    *,
    seen: dict[str, str],
    collected: dict[str, ManifestRef],
) -> None:
    _register_reference(reference, seen)
    collected[reference.path] = reference


def _strict_json_object(payload: bytes) -> dict[str, object]:
    try:
        parsed: object = json.loads(
            payload,
            object_pairs_hook=_object_without_duplicate_keys,
            parse_constant=_reject_non_finite_json_number,
        )
    except (UnicodeDecodeError, ValueError) as error:
        raise PartitionedManifestIntegrityError(f"manifest is not strict JSON: {error}") from error
    if not isinstance(parsed, dict):
        raise PartitionedManifestIntegrityError("partitioned manifest JSON must be an object")
    return cast(dict[str, object], parsed)


def _object_without_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKeyError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_non_finite_json_number(value: str) -> Never:
    raise ValueError(f"non-finite JSON number is forbidden: {value}")


def _read_regular_file_without_symlinks(path: Path) -> tuple[Path, bytes]:
    supplied = path.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as error:
        raise PartitionedManifestIntegrityError(f"manifest does not exist: {supplied}") from error
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(resolved, flags)
    except OSError as error:
        raise PartitionedManifestIntegrityError(
            f"manifest cannot be opened safely: {supplied}"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise PartitionedManifestIntegrityError(f"manifest is not a regular file: {supplied}")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            payload = handle.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return resolved, payload


def _require_existing_target_matches(target: Path, payload: bytes) -> None:
    try:
        _, existing = _read_regular_file_without_symlinks(target)
    except PartitionedManifestIntegrityError as error:
        raise PartitionedManifestWriteConflictError(
            "immutable manifest target is unsafe or not a regular file"
        ) from error
    if existing != payload:
        raise PartitionedManifestWriteConflictError(
            "immutable manifest target already contains different bytes"
        )


def _require_existing_directory_without_symlinks(path: Path) -> None:
    _require_existing_path_without_symlinks(path)
    if not path.is_dir():
        raise PartitionedManifestIntegrityError(f"manifest root is not a directory: {path}")


def _require_existing_path_without_symlinks(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        if current.is_symlink():
            raise PartitionedManifestIntegrityError(
                f"manifest path contains a symbolic link: {current}"
            )
        if not current.exists():
            raise PartitionedManifestIntegrityError(f"manifest path does not exist: {current}")


def _reject_existing_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        if current.is_symlink():
            raise PartitionedManifestIntegrityError(
                f"manifest reference contains a symbolic link: {current}"
            )
        if not current.exists():
            break


def _validate_safe_relative_path(value: str) -> None:
    if "\\" in value or "\x00" in value:
        raise PartitionedManifestIntegrityError(
            "manifest reference must use safe POSIX relative syntax"
        )
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    parts = value.split("/")
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or any(part in {"", ".", ".."} for part in parts)
        or posix.as_posix() != value
    ):
        raise PartitionedManifestIntegrityError(
            "manifest reference must be normalized and root-relative"
        )


def _require_sha256(value: str, *, name: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise PartitionedManifestIntegrityError(f"{name} must be a lower-case SHA-256")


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
    "LoadedPartitionedManifest",
    "PartitionedManifestIntegrityError",
    "PartitionedManifestWriteConflictError",
    "UnverifiedParquetFile",
    "VerifiedDatasetCommitHistory",
    "VerifiedDatasetCommitManifests",
    "load_partitioned_manifest",
    "load_referenced_manifest",
    "resolve_manifest_ref",
    "verify_dataset_commit_history",
    "verify_dataset_commit_manifests",
    "write_partitioned_manifest",
]
