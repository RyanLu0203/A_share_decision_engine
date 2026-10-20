"""Fail-closed publication of immutable partitioned market dataset commits.

The caller materializes every changed monthly partition first.  This module
then verifies the complete parent replay, exact trigger batches, changed
Parquet partitions, quality artifacts and expected-universe artifacts before
making a dataset commit visible.  Every historical and current batch is also
bound to its exact immutable Bronze provider-result bytes.
"""

from __future__ import annotations

import os
import stat
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Final

import pyarrow as pa
from pydantic import ValidationError

from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.quality import QualityReport, QualityStatus
from ashare_decision_engine.storage.bronze import LoadedBronzeResult
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestIntegrityError
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    strict_cast_market_table,
)
from ashare_decision_engine.storage.market_bronze_lineage import (
    verify_market_bronze_lineage,
)
from ashare_decision_engine.storage.market_normalization import (
    verify_market_batch_normalization,
)
from ashare_decision_engine.storage.market_quality_replay import (
    DailyMarketCompletenessIntegrityError,
    verify_daily_market_completeness_binding,
)
from ashare_decision_engine.storage.market_replay import (
    verify_market_batch_reconciliation,
)
from ashare_decision_engine.storage.market_transition import (
    VerifiedMarketTransitionBatch,
    verify_market_transition,
)
from ashare_decision_engine.storage.partitioned_io import (
    LoadedPartitionedManifest,
    PartitionedManifestIntegrityError,
    PartitionedManifestWriteConflictError,
    VerifiedDatasetCommitHistory,
    load_referenced_manifest,
    verify_dataset_commit_history,
    write_partitioned_manifest,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    DatasetCommitManifest,
    DatasetOperation,
    ManifestRef,
    PartitionKey,
    PartitionRef,
    QualityEvidence,
    dataset_content_hash,
)
from ashare_decision_engine.storage.partitioned_market import (
    LoadedMarketPartition,
    MarketPartitionStorageError,
    PublishedMarketPartition,
    load_market_partition,
)
from ashare_decision_engine.storage.quality_artifact import (
    QualityArtifactIntegrityError,
    QualityArtifactWriteConflictError,
    QualityReportArtifact,
    quality_report_summary,
    verify_quality_evidence,
    write_quality_report,
)
from ashare_decision_engine.storage.universe_artifact import (
    ExpectedUniverseArtifactIntegrityError,
    load_expected_universe_artifact,
)

_REGISTERED_SPECS: Final[tuple[MarketDatasetSpec, ...]] = (
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    ADJUSTMENT_FACTOR_SPEC,
    SUSPENSION_SPEC,
)


class MarketDatasetCommitStorageError(ValueError):
    """Raised when a dataset commit cannot be safely published."""


class MarketDatasetCommitIntegrityError(MarketDatasetCommitStorageError):
    """Raised when any dependency or proposed transition is untrustworthy."""


class MarketDatasetCommitConflictError(MarketDatasetCommitIntegrityError):
    """Raised when an immutable target already contains conflicting bytes."""


@dataclass(frozen=True, slots=True)
class MarketDatasetCommitWriteContext:
    """Identity, transition and causality inputs for one dataset commit."""

    operation: DatasetOperation
    parent_commit: ManifestRef | None
    trigger_batches: tuple[ManifestRef, ...]
    created_at: datetime
    normalizer_version: str
    code_commit: str
    config_hash: str
    removed_partitions: tuple[PartitionKey, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.operation, DatasetOperation):
            raise TypeError("operation must be a DatasetOperation")
        if self.parent_commit is not None and not isinstance(self.parent_commit, ManifestRef):
            raise TypeError("parent_commit must be a ManifestRef or None")
        if not isinstance(self.trigger_batches, tuple) or any(
            not isinstance(reference, ManifestRef) for reference in self.trigger_batches
        ):
            raise TypeError("trigger_batches must be a tuple of ManifestRef values")
        trigger_paths = tuple(reference.path for reference in self.trigger_batches)
        if trigger_paths != tuple(sorted(set(trigger_paths))):
            raise ValueError("trigger_batches must be ordered and path-unique")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))
        for name in ("normalizer_version", "code_commit", "config_hash"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must not be blank")
        if not isinstance(self.removed_partitions, tuple) or any(
            not isinstance(partition, PartitionKey) for partition in self.removed_partitions
        ):
            raise TypeError("removed_partitions must be a tuple of PartitionKey values")


@dataclass(frozen=True, slots=True)
class PublishedMarketDatasetCommit:
    """The exact verified dataset head selected by a publication attempt.

    ``created`` records whether this attempt observed the target before its
    immutable write.  It is useful telemetry, not a concurrency/CAS result.
    """

    ref: ManifestRef
    path: Path
    manifest: DatasetCommitManifest
    created: bool
    quality_report_path: Path
    bronze_results: tuple[LoadedBronzeResult, ...]


@dataclass(frozen=True, slots=True)
class _VerifiedReplay:
    history: VerifiedDatasetCommitHistory
    head: DatasetCommitManifest
    head_partitions: dict[PartitionKey, LoadedMarketPartition]
    head_batches: tuple[VerifiedMarketTransitionBatch, ...]
    bronze_results: tuple[LoadedBronzeResult, ...]


@dataclass(frozen=True, slots=True)
class _VerifiedBatch:
    loaded: LoadedPartitionedManifest
    manifest: BatchManifest
    expected_universe: ExpectedUniverseSnapshot | None
    bronze_results: tuple[LoadedBronzeResult, ...]
    quality_report: QualityReportArtifact | None


def publish_market_dataset_commit(
    *,
    layout: LakeLayout,
    spec: MarketDatasetSpec,
    changed_partitions: tuple[PublishedMarketPartition, ...],
    quality_report: QualityReport,
    context: MarketDatasetCommitWriteContext,
) -> PublishedMarketDatasetCommit:
    """Verify dependencies and publish one full-map dataset commit last.

    Partition removals are deliberately unsupported until a per-session
    tombstone contract exists.  An initial zero-row APPEND is accepted only
    with a valid zero-row trigger batch.  Every non-initial publication must
    produce a real partition-map change.
    """

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    _require_registered_spec(spec)
    if not isinstance(changed_partitions, tuple) or any(
        not isinstance(partition, PublishedMarketPartition) for partition in changed_partitions
    ):
        raise TypeError("changed_partitions must be a tuple of PublishedMarketPartition values")
    if not isinstance(quality_report, QualityReport):
        raise TypeError("quality_report must be a QualityReport")
    if not isinstance(context, MarketDatasetCommitWriteContext):
        raise TypeError("context must be a MarketDatasetCommitWriteContext")
    if context.removed_partitions:
        raise MarketDatasetCommitStorageError(
            "partition removal is unsupported without per-session tombstone evidence"
        )

    changed_keys = tuple(item.reference.partition for item in changed_partitions)
    if changed_keys != tuple(sorted(set(changed_keys), key=lambda item: item.sort_key)):
        raise MarketDatasetCommitStorageError(
            "changed_partitions must be ordered and partition-unique"
        )

    # Quality is validated before any new report or commit path is created.
    try:
        quality_artifact = QualityReportArtifact.from_quality_report(quality_report)
    except (TypeError, ValueError, ValidationError) as error:
        raise MarketDatasetCommitIntegrityError(
            f"commit quality report is invalid: {error}"
        ) from error
    if quality_report.dataset is not spec.dataset:
        raise MarketDatasetCommitIntegrityError(
            "commit quality report dataset does not match the market spec"
        )
    if quality_artifact.status is QualityStatus.RED:
        raise MarketDatasetCommitIntegrityError("RED quality cannot publish a dataset commit")

    layout.ensure()
    data_root = _require_existing_safe_directory(layout.root)
    silver_root = _require_existing_safe_directory(data_root / "silver")
    try:
        parent = _load_parent_replay(
            data_root,
            spec=spec,
            context=context,
        )
        parent_map = (
            {}
            if parent is None
            else {reference.partition: reference for reference in parent.head.partitions}
        )
        parent_loaded = {} if parent is None else parent.head_partitions

        verified_changed = _verify_changed_partitions(
            silver_root,
            spec=spec,
            proposed=changed_partitions,
            parent_map=parent_map,
            context=context,
        )
        trigger_batches = _verify_trigger_batches(
            data_root,
            silver_root,
            spec=spec,
            context=context,
            parent_created_at=None if parent is None else parent.head.created_at,
        )
        _verify_transition_before_publication(
            silver_root=silver_root,
            spec=spec,
            context=context,
            parent_map=parent_map,
            parent_loaded=parent_loaded,
            changed=verified_changed,
            triggers=trigger_batches,
        )
        current_loaded = dict(parent_loaded)
        current_loaded.update(verified_changed)
        inherited_batch_evidence = () if parent is None else parent.head_batches
        current_batch_evidence = tuple(
            _as_transition_batch(
                reference,
                trigger_batches[(reference.path, reference.sha256)],
            )
            for reference in context.trigger_batches
        )
        verify_market_transition(
            spec=spec,
            operation=context.operation,
            parent_partitions=None if parent is None else parent_loaded,
            current_partitions=current_loaded,
            changed_partitions=changed_keys,
            trigger_batches=context.trigger_batches,
            batches=(*inherited_batch_evidence, *current_batch_evidence),
        )
        _verify_batch_normalizations(
            data_root=data_root,
            spec=spec,
            partitions=current_loaded,
            references=context.trigger_batches,
            batches=trigger_batches,
        )
        _verify_batch_daily_completeness(
            data_root=data_root,
            spec=spec,
            partitions=current_loaded,
            references=context.trigger_batches,
            batches=trigger_batches,
        )

        full_map = dict(parent_map)
        full_map.update(
            (partition.reference.partition, partition.reference)
            for partition in verified_changed.values()
        )
        ordered_map = tuple(
            full_map[key] for key in sorted(full_map, key=lambda item: item.sort_key)
        )
        total_rows = sum(reference.row_count for reference in ordered_map)
        if quality_report.row_count != total_rows:
            raise MarketDatasetCommitIntegrityError(
                "commit quality report row_count must equal the new full-map total"
            )

        # The report is a new immutable dependency.  It is published only after
        # every existing dependency and transition has passed verification.
        published_quality = write_quality_report(silver_root, quality_report)
        commit_quality = QualityEvidence(
            summary=quality_report_summary(published_quality.report),
            report=published_quality.ref,
            expected_rows=total_rows,
            observed_rows=total_rows,
            accepted_rows=total_rows,
            rejected_rows=0,
        )
        min_date = min((item.min_date for item in ordered_map), default=None)
        max_date = max((item.max_date for item in ordered_map), default=None)
        commit = DatasetCommitManifest(
            format_version="dataset-commit-manifest.v1",
            partition_map_kind="FULL",
            dataset=spec.dataset,
            table=spec.table,
            schema_version=spec.schema_version,
            normalizer_version=context.normalizer_version,
            canonical_schema_fingerprint=spec.schema_fingerprint,
            operation=context.operation,
            parent_commit=context.parent_commit,
            created_at=context.created_at,
            trigger_batches=context.trigger_batches,
            changed_partitions=changed_keys,
            removed_partitions=(),
            partitions=ordered_map,
            dataset_content_hash=dataset_content_hash(
                dataset=spec.dataset,
                canonical_schema_fingerprint=spec.schema_fingerprint,
                partitions=ordered_map,
            ),
            total_row_count=total_rows,
            min_date=min_date,
            max_date=max_date,
            quality=commit_quality,
            code_commit=context.code_commit,
            config_hash=context.config_hash,
        )

        commit_reference = _commit_reference(commit)
        target = _ensure_commit_parent(silver_root, commit_reference) / "manifest.json"
        existed_before = target.is_symlink() or target.exists()
        digest = write_partitioned_manifest(target, commit)
        if digest != commit.dataset_version or digest != commit_reference.sha256:
            raise MarketDatasetCommitIntegrityError(
                "written dataset commit hash does not equal its computed version"
            )

        # Re-enter through the public readers after the commit is visible.  A
        # dependency race or tamper is detected; immutable output is never
        # destructively rolled back.
        replay = _verify_complete_replay(data_root, commit_reference, spec=spec)
        if replay.head != commit:
            raise MarketDatasetCommitIntegrityError(
                "published commit does not replay as the proposed manifest"
            )
        loaded_commit_quality = verify_quality_evidence(silver_root, replay.head.quality)
        return PublishedMarketDatasetCommit(
            ref=commit_reference,
            path=replay.history.generations[0].commit.path,
            manifest=replay.head,
            created=not existed_before,
            quality_report_path=loaded_commit_quality.path,
            bronze_results=replay.bronze_results,
        )
    except MarketDatasetCommitConflictError:
        raise
    except (PartitionedManifestWriteConflictError, QualityArtifactWriteConflictError) as error:
        raise MarketDatasetCommitConflictError(str(error)) from error
    except MarketDatasetCommitIntegrityError:
        raise
    except (
        ExpectedUniverseArtifactIntegrityError,
        DailyMarketCompletenessIntegrityError,
        ManifestIntegrityError,
        MarketPartitionStorageError,
        PartitionedManifestIntegrityError,
        QualityArtifactIntegrityError,
        ValidationError,
        OSError,
        ValueError,
    ) as error:
        raise MarketDatasetCommitIntegrityError(
            f"market dataset commit publication failed: {error}"
        ) from error


def _load_parent_replay(
    data_root: Path,
    *,
    spec: MarketDatasetSpec,
    context: MarketDatasetCommitWriteContext,
) -> _VerifiedReplay | None:
    if context.parent_commit is None:
        if context.operation is not DatasetOperation.APPEND:
            raise MarketDatasetCommitIntegrityError("only an initial APPEND may omit parent_commit")
        return None
    replay = _verify_complete_replay(data_root, context.parent_commit, spec=spec)
    expected = (
        spec.dataset,
        spec.table,
        spec.schema_version,
        context.normalizer_version,
        spec.schema_fingerprint,
    )
    actual = (
        replay.head.dataset,
        replay.head.table,
        replay.head.schema_version,
        replay.head.normalizer_version,
        replay.head.canonical_schema_fingerprint,
    )
    if actual != expected:
        raise MarketDatasetCommitIntegrityError(
            "parent commit identity does not match the proposed dataset context"
        )
    if replay.head.created_at > context.created_at:
        raise MarketDatasetCommitIntegrityError(
            "new commit created_at cannot precede its parent commit"
        )
    return replay


def _verify_complete_replay(
    data_root: Path,
    head_reference: ManifestRef,
    *,
    spec: MarketDatasetSpec,
) -> _VerifiedReplay:
    data_root = _require_existing_safe_directory(data_root)
    silver_root = _require_existing_safe_directory(data_root / "silver")
    history = verify_dataset_commit_history(silver_root, head_reference)
    if not history.generations:
        raise MarketDatasetCommitIntegrityError("verified commit history is empty")

    head_manifest = history.generations[0].commit.manifest
    if not isinstance(head_manifest, DatasetCommitManifest):
        raise MarketDatasetCommitIntegrityError("history head is not a dataset commit")

    head_partitions: dict[PartitionKey, LoadedMarketPartition] = {}
    physical_generations: list[dict[PartitionKey, LoadedMarketPartition]] = []
    batch_generations: list[tuple[VerifiedMarketTransitionBatch, ...]] = []
    bronze: dict[tuple[str, str], LoadedBronzeResult] = {}
    expected_identity = (
        spec.dataset,
        spec.table,
        spec.schema_version,
        spec.schema_fingerprint,
    )
    for generation_index, generation in enumerate(history.generations):
        commit = generation.commit.manifest
        if not isinstance(commit, DatasetCommitManifest):
            raise MarketDatasetCommitIntegrityError(
                "verified history generation does not contain a dataset commit"
            )
        if (
            commit.dataset,
            commit.table,
            commit.schema_version,
            commit.canonical_schema_fingerprint,
        ) != expected_identity:
            raise MarketDatasetCommitIntegrityError(
                "dataset history identity does not match the registered market spec"
            )
        verify_quality_evidence(silver_root, commit.quality)
        physical_generation: dict[PartitionKey, LoadedMarketPartition] = {}
        for partition_reference in commit.partitions:
            loaded_partition = load_market_partition(
                silver_root,
                partition_reference,
                spec=spec,
            )
            verify_quality_evidence(silver_root, loaded_partition.manifest.quality)
            physical_generation[partition_reference.partition] = loaded_partition
            if generation_index == 0:
                head_partitions[partition_reference.partition] = loaded_partition
        physical_generations.append(physical_generation)
        generation_batches: list[VerifiedMarketTransitionBatch] = []
        for loaded_batch in generation.batches:
            batch = loaded_batch.manifest
            if not isinstance(batch, BatchManifest):
                raise MarketDatasetCommitIntegrityError(
                    "verified history generation contains a non-batch manifest"
                )
            loaded_batch_quality = verify_quality_evidence(silver_root, batch.quality)
            expected_universe = _verify_expected_universe(silver_root, batch)
            verified_bronze = verify_market_bronze_lineage(
                data_root,
                dataset=batch.dataset,
                owner_created_at=batch.created_at,
                source_runs=batch.source_runs,
            )
            batch_reference = ManifestRef(
                path=loaded_batch.path.relative_to(silver_root).as_posix(),
                sha256=loaded_batch.sha256,
            )
            generation_batches.append(
                VerifiedMarketTransitionBatch(
                    reference=batch_reference,
                    manifest=batch,
                    bronze_results=verified_bronze.results,
                )
            )
            if batch_reference in commit.trigger_batches:
                batch_table = _batch_owned_table(
                    physical_generation,
                    batch=batch,
                    spec=spec,
                )
                verify_market_batch_normalization(
                    spec=spec,
                    batch_reference=batch_reference,
                    manifest=batch,
                    bronze_results=verified_bronze.results,
                    expected_universe=expected_universe,
                    supplied_table=batch_table,
                )
                verify_market_batch_reconciliation(
                    data_root,
                    spec=spec,
                    batch_reference=batch_reference,
                    manifest=batch,
                    bronze_results=verified_bronze.results,
                    expected_universe=expected_universe,
                    supplied_table=batch_table,
                )
                if batch.daily_completeness is not None:
                    completeness = verify_daily_market_completeness_binding(
                        data_root=data_root,
                        bar_batch_reference=batch_reference,
                        bar_manifest=batch,
                        bar_table=_batch_owned_table(
                            physical_generation,
                            batch=batch,
                            spec=spec,
                        ),
                        declared_report=loaded_batch_quality.report,
                    )
                    if completeness.recomputed_report.status is QualityStatus.RED:
                        raise MarketDatasetCommitIntegrityError(
                            "RED daily completeness cannot appear in committed history"
                        )
            for result in verified_bronze.results:
                bronze.setdefault(
                    (result.reference.path, result.reference.sha256),
                    result,
                )
        batch_generations.append(tuple(generation_batches))

    # Re-prove every historical physical transition in generation context.
    for index, generation in enumerate(history.generations):
        commit = generation.commit.manifest
        if not isinstance(commit, DatasetCommitManifest):
            raise MarketDatasetCommitIntegrityError(
                "verified history generation does not contain a dataset commit"
            )
        verify_market_transition(
            spec=spec,
            operation=commit.operation,
            parent_partitions=(
                None if index + 1 == len(history.generations) else physical_generations[index + 1]
            ),
            current_partitions=physical_generations[index],
            changed_partitions=commit.changed_partitions,
            trigger_batches=commit.trigger_batches,
            batches=batch_generations[index],
        )

    return _VerifiedReplay(
        history=history,
        head=head_manifest,
        head_partitions=head_partitions,
        head_batches=batch_generations[0],
        bronze_results=tuple(bronze[key] for key in sorted(bronze)),
    )


def _verify_changed_partitions(
    silver_root: Path,
    *,
    spec: MarketDatasetSpec,
    proposed: tuple[PublishedMarketPartition, ...],
    parent_map: dict[PartitionKey, PartitionRef],
    context: MarketDatasetCommitWriteContext,
) -> dict[PartitionKey, LoadedMarketPartition]:
    verified: dict[PartitionKey, LoadedMarketPartition] = {}
    for published in proposed:
        reference = published.reference
        loaded = load_market_partition(silver_root, reference, spec=spec)
        expected_parent_version = (
            None
            if reference.partition not in parent_map
            else parent_map[reference.partition].partition_version
        )
        manifest = loaded.manifest
        if manifest.parent_partition_version != expected_parent_version:
            raise MarketDatasetCommitIntegrityError(
                "changed partition does not link to its exact parent partition version"
            )
        if manifest.created_at > context.created_at:
            raise MarketDatasetCommitIntegrityError(
                "changed partition cannot be created after its dataset commit"
            )
        expected_identity = (
            spec.dataset,
            spec.table,
            spec.schema_version,
            context.normalizer_version,
            spec.schema_fingerprint,
            context.code_commit,
            context.config_hash,
        )
        actual_identity = (
            manifest.dataset,
            manifest.table,
            manifest.schema_version,
            manifest.normalizer_version,
            manifest.canonical_schema_fingerprint,
            manifest.code_commit,
            manifest.config_hash,
        )
        if actual_identity != expected_identity:
            raise MarketDatasetCommitIntegrityError(
                "changed partition identity does not match the dataset context"
            )
        _require_published_partition_matches(published, loaded)
        verify_quality_evidence(silver_root, manifest.quality)
        verified[reference.partition] = loaded
    return verified


def _verify_trigger_batches(
    data_root: Path,
    silver_root: Path,
    *,
    spec: MarketDatasetSpec,
    context: MarketDatasetCommitWriteContext,
    parent_created_at: datetime | None,
) -> dict[tuple[str, str], _VerifiedBatch]:
    if context.operation is DatasetOperation.COMPACTION:
        if context.trigger_batches:
            raise MarketDatasetCommitIntegrityError(
                "COMPACTION must not claim provider trigger batches"
            )
    elif not context.trigger_batches:
        raise MarketDatasetCommitIntegrityError(
            "APPEND, UPSERT and CORRECTION require trigger batches"
        )

    expected_parent = None if context.parent_commit is None else context.parent_commit.sha256
    verified: dict[tuple[str, str], _VerifiedBatch] = {}
    for reference in context.trigger_batches:
        batch = _load_batch(silver_root, reference)
        manifest = batch.manifest
        expected_identity = (
            spec.dataset,
            spec.table,
            spec.schema_version,
            context.normalizer_version,
            spec.schema_fingerprint,
            context.code_commit,
            context.config_hash,
        )
        actual_identity = (
            manifest.dataset,
            manifest.table,
            manifest.schema_version,
            manifest.normalizer_version,
            manifest.canonical_schema_fingerprint,
            manifest.code_commit,
            manifest.config_hash,
        )
        if actual_identity != expected_identity:
            raise MarketDatasetCommitIntegrityError(
                "trigger batch identity does not match the dataset context"
            )
        if manifest.parent_dataset_version != expected_parent:
            raise MarketDatasetCommitIntegrityError(
                "trigger batch parent_dataset_version does not match parent_commit"
            )
        if parent_created_at is not None and manifest.created_at < parent_created_at:
            raise MarketDatasetCommitIntegrityError(
                "trigger batch cannot be created before its parent commit"
            )
        if manifest.created_at > context.created_at:
            raise MarketDatasetCommitIntegrityError(
                "trigger batch cannot be created after its dataset commit"
            )
        loaded_quality = verify_quality_evidence(silver_root, manifest.quality)
        universe = _verify_expected_universe(silver_root, manifest)
        bronze = verify_market_bronze_lineage(
            data_root,
            dataset=manifest.dataset,
            owner_created_at=manifest.created_at,
            source_runs=manifest.source_runs,
        )
        verified[(reference.path, reference.sha256)] = _VerifiedBatch(
            loaded=batch.loaded,
            manifest=manifest,
            expected_universe=universe,
            bronze_results=bronze.results,
            quality_report=loaded_quality.report,
        )
    return verified


def _verify_transition_before_publication(
    *,
    silver_root: Path,
    spec: MarketDatasetSpec,
    context: MarketDatasetCommitWriteContext,
    parent_map: dict[PartitionKey, PartitionRef],
    parent_loaded: dict[PartitionKey, LoadedMarketPartition],
    changed: dict[PartitionKey, LoadedMarketPartition],
    triggers: dict[tuple[str, str], _VerifiedBatch],
) -> None:
    changed_keys = set(changed)
    parent_keys = set(parent_map)
    if context.parent_commit is not None and not changed_keys:
        raise MarketDatasetCommitIntegrityError("a child commit must not be a no-op")

    if context.operation is DatasetOperation.APPEND and changed_keys & parent_keys:
        raise MarketDatasetCommitIntegrityError("APPEND may only add entirely new partitions")
    if context.operation is DatasetOperation.COMPACTION:
        if context.parent_commit is None:
            raise MarketDatasetCommitIntegrityError("COMPACTION requires a parent commit")
        if not changed_keys.issubset(parent_keys):
            raise MarketDatasetCommitIntegrityError(
                "COMPACTION may rewrite only existing parent partitions"
            )

    trigger_refs = {key: ManifestRef(path=key[0], sha256=key[1]) for key in triggers}
    trigger_owners: dict[tuple[str, str], set[PartitionKey]] = {key: set() for key in triggers}
    for key, loaded in changed.items():
        manifest = loaded.manifest
        if key in parent_loaded and manifest.created_at < parent_loaded[key].manifest.created_at:
            raise MarketDatasetCommitIntegrityError(
                "changed partition cannot precede its parent partition"
            )
        relevant_triggers = {
            trigger_key: trigger
            for trigger_key, trigger in triggers.items()
            if key in trigger.manifest.scope.affected_partitions
        }
        for trigger_key in relevant_triggers:
            trigger_owners[trigger_key].add(key)

        if context.operation is DatasetOperation.COMPACTION:
            expected_applied = (
                () if key not in parent_loaded else parent_loaded[key].manifest.applied_batches
            )
        else:
            inherited = (
                () if key not in parent_loaded else parent_loaded[key].manifest.applied_batches
            )
            expected_refs = {
                (reference.path, reference.sha256): reference for reference in inherited
            }
            expected_refs.update(
                (trigger_key, trigger_refs[trigger_key]) for trigger_key in relevant_triggers
            )
            expected_applied = tuple(
                expected_refs[item] for item in sorted(expected_refs, key=lambda item: item[0])
            )
        if manifest.applied_batches != expected_applied:
            raise MarketDatasetCommitIntegrityError(
                "changed partition applied_batches must equal inherited lineage plus "
                "in-scope trigger batches"
            )
        for reference in manifest.applied_batches:
            loaded_batch = _load_batch(silver_root, reference)
            if loaded_batch.manifest.created_at > manifest.created_at:
                raise MarketDatasetCommitIntegrityError(
                    "applied batch cannot be created after its partition manifest"
                )

    if context.operation is not DatasetOperation.COMPACTION:
        initial_empty = context.parent_commit is None and not changed
        for trigger_key, trigger in triggers.items():
            owners = trigger_owners[trigger_key]
            if not owners and not initial_empty:
                raise MarketDatasetCommitIntegrityError(
                    "every trigger batch must be consumed by a changed partition"
                )
            if not owners:
                quality = trigger.manifest.quality
                if (
                    quality.expected_rows not in {None, 0}
                    or quality.observed_rows != 0
                    or quality.accepted_rows != 0
                    or quality.rejected_rows != 0
                ):
                    raise MarketDatasetCommitIntegrityError(
                        "an initial empty trigger batch must evidence a zero-row result"
                    )
        for key in changed:
            if not any(
                key in trigger.manifest.scope.affected_partitions for trigger in triggers.values()
            ):
                raise MarketDatasetCommitIntegrityError(
                    "every changed partition must be explained by an in-scope trigger batch"
                )

    if context.operation is DatasetOperation.COMPACTION:
        for key in changed_keys:
            parent = parent_loaded[key]
            child = changed[key]
            if (
                child.reference.partition_content_hash,
                child.reference.row_count,
                child.reference.min_date,
                child.reference.max_date,
                child.manifest.primary_key,
                child.manifest.sort_key,
                child.manifest.event_date_column,
                child.manifest.applied_batches,
            ) != (
                parent.reference.partition_content_hash,
                parent.reference.row_count,
                parent.reference.min_date,
                parent.reference.max_date,
                parent.manifest.primary_key,
                parent.manifest.sort_key,
                parent.manifest.event_date_column,
                parent.manifest.applied_batches,
            ):
                raise MarketDatasetCommitIntegrityError(
                    "COMPACTION must preserve exact logical partition contents and lineage"
                )


def _load_batch(silver_root: Path, reference: ManifestRef) -> _VerifiedBatch:
    loaded = load_referenced_manifest(
        silver_root,
        reference,
        expected_type=BatchManifest,
    )
    if not isinstance(loaded.manifest, BatchManifest):
        raise MarketDatasetCommitIntegrityError("batch ref did not load a BatchManifest")
    if loaded.sha256 != loaded.manifest.batch_version:
        raise MarketDatasetCommitIntegrityError(
            "batch exact hash does not equal its computed batch_version"
        )
    return _VerifiedBatch(
        loaded=loaded,
        manifest=loaded.manifest,
        expected_universe=None,
        bronze_results=(),
        quality_report=None,
    )


def _as_transition_batch(
    reference: ManifestRef,
    verified: _VerifiedBatch,
) -> VerifiedMarketTransitionBatch:
    return VerifiedMarketTransitionBatch(
        reference=reference,
        manifest=verified.manifest,
        bronze_results=verified.bronze_results,
    )


def _verify_batch_normalizations(
    *,
    data_root: Path,
    spec: MarketDatasetSpec,
    partitions: dict[PartitionKey, LoadedMarketPartition],
    references: tuple[ManifestRef, ...],
    batches: dict[tuple[str, str], _VerifiedBatch],
) -> None:
    """Replay exact primary Bronze bytes against each trigger's physical rows."""

    for reference in references:
        verified = batches[(reference.path, reference.sha256)]
        batch_table = _batch_owned_table(
            partitions,
            batch=verified.manifest,
            spec=spec,
        )
        verify_market_batch_normalization(
            spec=spec,
            batch_reference=reference,
            manifest=verified.manifest,
            bronze_results=verified.bronze_results,
            expected_universe=verified.expected_universe,
            supplied_table=batch_table,
        )
        verify_market_batch_reconciliation(
            data_root,
            spec=spec,
            batch_reference=reference,
            manifest=verified.manifest,
            bronze_results=verified.bronze_results,
            expected_universe=verified.expected_universe,
            supplied_table=batch_table,
        )


def _batch_owned_table(
    partitions: dict[PartitionKey, LoadedMarketPartition],
    *,
    batch: BatchManifest,
    spec: MarketDatasetSpec,
) -> pa.Table:
    """Select all physical canonical rows owned by any source in one batch."""

    source_pairs = {(source.provider, source.run_id) for source in batch.source_runs}
    rows: list[dict[str, object]] = []
    for partition in sorted(partitions, key=lambda item: item.sort_key):
        for row in partitions[partition].table.to_pylist():
            pit = row.get("pit")
            if not isinstance(pit, dict):
                continue
            pair = row.get("provider"), pit.get("ingestion_run_id")
            if pair in source_pairs:
                rows.append(row)
    return strict_cast_market_table(
        pa.Table.from_pylist(rows, schema=spec.arrow_schema),
        spec=spec,
    )


def _verify_batch_daily_completeness(
    *,
    data_root: Path,
    spec: MarketDatasetSpec,
    partitions: dict[PartitionKey, LoadedMarketPartition],
    references: tuple[ManifestRef, ...],
    batches: dict[tuple[str, str], _VerifiedBatch],
) -> None:
    """Replay each exact full-universe daily trigger's completeness proof."""

    for reference in references:
        verified = batches[(reference.path, reference.sha256)]
        if verified.manifest.daily_completeness is None:
            continue
        if verified.quality_report is None:
            raise MarketDatasetCommitIntegrityError(
                "daily completeness is missing its exact declared quality report"
            )
        completeness = verify_daily_market_completeness_binding(
            data_root=data_root,
            bar_batch_reference=reference,
            bar_manifest=verified.manifest,
            bar_table=_batch_owned_table(
                partitions,
                batch=verified.manifest,
                spec=spec,
            ),
            declared_report=verified.quality_report,
        )
        if completeness.recomputed_report.status is QualityStatus.RED:
            raise MarketDatasetCommitIntegrityError(
                "RED daily completeness cannot publish a dataset commit"
            )


def _verify_expected_universe(
    silver_root: Path,
    batch: BatchManifest,
) -> ExpectedUniverseSnapshot | None:
    reference = batch.scope.expected_universe_snapshot
    if not batch.scope.full_expected_universe:
        if reference is not None:
            raise MarketDatasetCommitIntegrityError(
                "bounded-symbol batch must not carry expected-universe evidence"
            )
        return None
    if reference is None:
        raise MarketDatasetCommitIntegrityError(
            "full-universe batch is missing expected-universe evidence"
        )
    snapshot = load_expected_universe_artifact(silver_root, reference)
    snapshot.require_manifest_attestation()
    if not (batch.scope.start_date == batch.scope.end_date == snapshot.trade_date):
        raise MarketDatasetCommitIntegrityError(
            "full-universe batch scope must equal the snapshot trade_date"
        )
    if snapshot.decision_time > batch.created_at:
        raise MarketDatasetCommitIntegrityError(
            "expected-universe decision_time cannot be later than batch created_at"
        )
    return snapshot


def _require_published_partition_matches(
    published: PublishedMarketPartition,
    loaded: LoadedMarketPartition,
) -> None:
    expected_directory = loaded.manifest_path.parent
    expected_parquet = tuple(
        expected_directory / reference.path for reference in loaded.manifest.files
    )
    try:
        supplied_directory = published.version_directory.resolve(strict=True)
        supplied_manifest = published.manifest_path.resolve(strict=True)
        supplied_parquet = tuple(path.resolve(strict=True) for path in published.parquet_paths)
    except OSError as error:
        raise MarketDatasetCommitIntegrityError(
            "published partition paths cannot be resolved safely"
        ) from error
    if (
        published.reference != loaded.reference
        or published.manifest != loaded.manifest
        or supplied_directory != expected_directory
        or supplied_manifest != loaded.manifest_path
        or supplied_parquet != expected_parquet
    ):
        raise MarketDatasetCommitIntegrityError(
            "PublishedMarketPartition object does not match exact physical replay"
        )


def _commit_reference(commit: DatasetCommitManifest) -> ManifestRef:
    version = commit.dataset_version
    return ManifestRef(
        path=PurePosixPath(
            "_metadata",
            f"dataset={commit.dataset.value}",
            "commits",
            f"dataset_version={version}",
            "manifest.json",
        ).as_posix(),
        sha256=version,
    )


def _ensure_commit_parent(root: Path, reference: ManifestRef) -> Path:
    parts = PurePosixPath(reference.path).parts
    expected_file = parts[-1]
    if expected_file != "manifest.json":
        raise MarketDatasetCommitIntegrityError("commit reference path is not canonical")
    current = _require_existing_safe_directory(root)
    resolved_root = current
    for component in parts[:-1]:
        if not component or component in {".", ".."} or "/" in component or "\\" in component:
            raise MarketDatasetCommitIntegrityError("unsafe commit directory component")
        candidate = current / component
        created = False
        with suppress(FileExistsError):
            candidate.mkdir()
            created = True
        try:
            mode = candidate.lstat().st_mode
        except OSError as error:
            raise MarketDatasetCommitIntegrityError(
                f"commit directory cannot be inspected safely: {candidate}"
            ) from error
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise MarketDatasetCommitIntegrityError(
                f"commit path component is not a real directory: {candidate}"
            )
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(resolved_root):
            raise MarketDatasetCommitIntegrityError("commit directory escapes Silver root")
        if created:
            _fsync_directory(current)
        current = resolved
    return current


def _require_existing_safe_directory(path: Path) -> Path:
    supplied = path.absolute()
    current = Path(supplied.anchor)
    for component in supplied.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except OSError as error:
            raise MarketDatasetCommitIntegrityError(
                f"required path does not exist safely: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise MarketDatasetCommitIntegrityError(
                f"required path contains a symbolic link: {current}"
            )
    resolved = supplied.resolve(strict=True)
    if not resolved.is_dir():
        raise MarketDatasetCommitIntegrityError(f"required path is not a directory: {supplied}")
    return resolved


def _require_registered_spec(spec: MarketDatasetSpec) -> None:
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if all(spec is not registered for registered in _REGISTERED_SPECS):
        raise MarketDatasetCommitStorageError(
            "dataset commits accept only identity-registered market specs"
        )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "MarketDatasetCommitConflictError",
    "MarketDatasetCommitIntegrityError",
    "MarketDatasetCommitStorageError",
    "MarketDatasetCommitWriteContext",
    "PublishedMarketDatasetCommit",
    "publish_market_dataset_commit",
]
