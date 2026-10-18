"""Replay-safe orchestration from one accepted market batch to a dataset commit.

The lower storage layers intentionally expose separate publication boundaries:
batch evidence, quality artifacts, physical monthly partitions, and the final
full-map dataset commit.  This module composes those boundaries.  It validates
all caller-supplied objects and all existing immutable dependencies before it
writes a new quality artifact or partition, and publishes the dataset commit
only after every changed partition has been durably materialized.

Only APPEND and key-preserving UPSERT are supported here.  CORRECTION needs an
explicit correction/tombstone policy, while COMPACTION must not be driven by a
provider batch; both therefore fail closed at this boundary.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Final

import pyarrow as pa
from pydantic import ValidationError

from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.quality import QualityReport, QualityStatus
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestIntegrityError
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    MarketStorageError,
    canonical_market_table_content_hash,
    strict_cast_market_table,
)
from ashare_decision_engine.storage.market_batch import PublishedMarketBatch
from ashare_decision_engine.storage.market_bronze_lineage import (
    MarketBronzeLineageError,
    verify_market_bronze_lineage,
)
from ashare_decision_engine.storage.market_commit import (
    MarketDatasetCommitStorageError,
    MarketDatasetCommitWriteContext,
    PublishedMarketDatasetCommit,
    publish_market_dataset_commit,
)
from ashare_decision_engine.storage.market_normalization import (
    MarketNormalizationIntegrityError,
    verify_market_batch_normalization,
)
from ashare_decision_engine.storage.market_quality_replay import (
    DailyMarketCompletenessIntegrityError,
    verify_daily_market_completeness_binding,
)
from ashare_decision_engine.storage.market_replay import (
    MarketDatasetReplayIntegrityError,
    verify_market_batch_reconciliation,
    verify_market_dataset_replay,
)
from ashare_decision_engine.storage.partitioned_io import (
    PartitionedManifestIntegrityError,
    load_referenced_manifest,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    DatasetCommitManifest,
    DatasetOperation,
    ManifestRef,
    PartitionKey,
    QualityEvidence,
)
from ashare_decision_engine.storage.partitioned_market import (
    LoadedMarketPartition,
    MarketPartitionStorageError,
    MarketPartitionWriteContext,
    PublishedMarketPartition,
    publish_market_partition,
)
from ashare_decision_engine.storage.quality_artifact import (
    QualityArtifactIntegrityError,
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


class MarketMaterializationError(ValueError):
    """Raised when a requested batch materialization is unsupported or invalid."""


class MarketMaterializationIntegrityError(MarketMaterializationError):
    """Raised when supplied or replayed evidence cannot be trusted exactly."""


@dataclass(frozen=True, slots=True)
class MaterializedMarketBatchCommit:
    """One verified batch, its changed monthly partitions, and visible commit."""

    batch: PublishedMarketBatch
    changed_partitions: tuple[PublishedMarketPartition, ...]
    commit: PublishedMarketDatasetCommit


@dataclass(frozen=True, slots=True)
class _ParentState:
    reference: ManifestRef
    commit: DatasetCommitManifest
    partitions: dict[PartitionKey, LoadedMarketPartition]


@dataclass(frozen=True, slots=True)
class _PendingPartition:
    key: PartitionKey
    table: pa.Table
    parent: LoadedMarketPartition | None


def materialize_market_batch_commit(
    *,
    layout: LakeLayout,
    spec: MarketDatasetSpec,
    batch: PublishedMarketBatch,
    accepted_table: pa.Table,
    operation: DatasetOperation,
    partition_quality_reports: Mapping[PartitionKey, QualityReport],
    commit_quality_report: QualityReport,
    partition_created_at: datetime,
    commit_created_at: datetime,
) -> MaterializedMarketBatchCommit:
    """Materialize one accepted batch and publish its dataset commit last.

    The batch's own ``parent_dataset_version`` is the sole parent authority.
    Callers cannot inject a sibling or stale parent reference.  Incoming rows
    are split by event month. APPEND may only create new months. UPSERT merges
    by the registered primary key, gives the incoming row precedence, and
    retains every other parent row. Logical no-op months are not republished;
    a child batch that is entirely a no-op is rejected.

    ``partition_quality_reports`` must contain exactly the months that will be
    published after no-op elimination. A partition report may account for
    rejected observations, but its observed row count cannot be below the final
    accepted partition row count. The caller-provided commit report must account
    for the complete resulting partition map; the commit publisher recomputes
    and verifies that total independently before making the root visible.
    """

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    _require_registered_spec(spec)
    if not isinstance(batch, PublishedMarketBatch):
        raise TypeError("batch must be a PublishedMarketBatch")
    if not isinstance(operation, DatasetOperation):
        raise TypeError("operation must be a DatasetOperation")
    if operation not in {DatasetOperation.APPEND, DatasetOperation.UPSERT}:
        raise MarketMaterializationError(
            "market batch materialization supports only APPEND and UPSERT"
        )
    if not isinstance(partition_quality_reports, Mapping):
        raise TypeError("partition_quality_reports must be a mapping")
    if not isinstance(commit_quality_report, QualityReport):
        raise TypeError("commit_quality_report must be a QualityReport")

    partition_time = _aware_utc(partition_created_at, name="partition_created_at")
    commit_time = _aware_utc(commit_created_at, name="commit_created_at")
    if partition_time > commit_time:
        raise MarketMaterializationError(
            "partition_created_at cannot be later than commit_created_at"
        )

    try:
        canonical = _canonical_accepted_table(accepted_table, spec=spec)
        verified_batch = _verify_published_batch(
            layout,
            spec=spec,
            supplied=batch,
            accepted_table=canonical,
        )
        if verified_batch.manifest.created_at > partition_time:
            raise MarketMaterializationIntegrityError(
                "partition_created_at cannot precede the accepted batch"
            )

        parent = _load_parent_state(
            layout,
            spec=spec,
            batch=verified_batch,
        )
        _verify_operation_parent(operation, parent=parent)
        if parent is not None and parent.commit.created_at > verified_batch.manifest.created_at:
            raise MarketMaterializationIntegrityError(
                "accepted batch cannot precede its exact parent commit"
            )
        if parent is not None and parent.commit.created_at > commit_time:
            raise MarketMaterializationIntegrityError(
                "commit_created_at cannot precede the exact parent commit"
            )

        incoming = _split_by_month(canonical, spec=spec)
        pending = _build_pending_partitions(
            incoming,
            operation=operation,
            parent=parent,
            spec=spec,
        )
        if parent is not None and not pending:
            raise MarketMaterializationError("child batch produced no logical partition change")

        quality_reports = _validate_partition_quality_reports(
            partition_quality_reports,
            pending=pending,
            spec=spec,
        )
        expected_total_rows = _resulting_total_rows(parent=parent, pending=pending)
        _validate_commit_quality_report(
            commit_quality_report,
            spec=spec,
            expected_total_rows=expected_total_rows,
        )

        published_partitions: list[PublishedMarketPartition] = []
        for item in pending:
            quality_report = quality_reports[item.key]
            published_quality = write_quality_report(layout.silver, quality_report)
            quality = QualityEvidence(
                summary=quality_report_summary(published_quality.report),
                report=published_quality.ref,
                expected_rows=item.table.num_rows,
                observed_rows=quality_report.row_count,
                accepted_rows=item.table.num_rows,
                rejected_rows=quality_report.row_count - item.table.num_rows,
            )
            applied_batches = _applied_batches(
                item.parent,
                trigger=verified_batch.reference,
            )
            published_partitions.append(
                publish_market_partition(
                    layout=layout,
                    spec=spec,
                    partition=item.key,
                    table=item.table,
                    context=MarketPartitionWriteContext(
                        normalizer_version=verified_batch.manifest.normalizer_version,
                        parent_partition_version=(
                            None if item.parent is None else item.parent.reference.partition_version
                        ),
                        created_at=partition_time,
                        applied_batches=applied_batches,
                        quality=quality,
                        code_commit=verified_batch.manifest.code_commit,
                        config_hash=verified_batch.manifest.config_hash,
                    ),
                )
            )

        context = MarketDatasetCommitWriteContext(
            operation=operation,
            parent_commit=None if parent is None else parent.reference,
            trigger_batches=(verified_batch.reference,),
            created_at=commit_time,
            normalizer_version=verified_batch.manifest.normalizer_version,
            code_commit=verified_batch.manifest.code_commit,
            config_hash=verified_batch.manifest.config_hash,
            removed_partitions=(),
        )
        published_commit = publish_market_dataset_commit(
            layout=layout,
            spec=spec,
            changed_partitions=tuple(published_partitions),
            quality_report=commit_quality_report,
            context=context,
        )
    except MarketMaterializationError:
        raise
    except (
        ExpectedUniverseArtifactIntegrityError,
        DailyMarketCompletenessIntegrityError,
        ManifestIntegrityError,
        MarketDatasetCommitStorageError,
        MarketDatasetReplayIntegrityError,
        MarketBronzeLineageError,
        MarketNormalizationIntegrityError,
        MarketPartitionStorageError,
        MarketStorageError,
        PartitionedManifestIntegrityError,
        QualityArtifactIntegrityError,
        ValidationError,
        OSError,
        TypeError,
        ValueError,
    ) as error:
        raise MarketMaterializationIntegrityError(
            f"market batch materialization failed: {error}"
        ) from error

    return MaterializedMarketBatchCommit(
        batch=verified_batch,
        changed_partitions=tuple(published_partitions),
        commit=published_commit,
    )


def _require_registered_spec(spec: MarketDatasetSpec) -> None:
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if all(spec is not registered for registered in _REGISTERED_SPECS):
        raise MarketMaterializationError(
            "materialization accepts only identity-registered market specs"
        )


def _aware_utc(value: datetime, *, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def _canonical_accepted_table(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
) -> pa.Table:
    if not isinstance(table, pa.Table):
        raise TypeError("accepted_table must be a pyarrow.Table")
    canonical = strict_cast_market_table(table, spec=spec)
    if not table.combine_chunks().equals(
        canonical.combine_chunks(),
        check_metadata=True,
    ):
        raise MarketMaterializationIntegrityError(
            "accepted_table must already be in exact canonical row order and form"
        )
    return canonical


def _verify_published_batch(
    layout: LakeLayout,
    *,
    spec: MarketDatasetSpec,
    supplied: PublishedMarketBatch,
    accepted_table: pa.Table,
) -> PublishedMarketBatch:
    loaded = load_referenced_manifest(
        layout.silver,
        supplied.reference,
        expected_type=BatchManifest,
    )
    if not isinstance(loaded.manifest, BatchManifest):
        raise MarketMaterializationIntegrityError("batch reference did not replay a BatchManifest")
    manifest = loaded.manifest
    expected_identity = (
        spec.dataset,
        spec.table,
        spec.schema_version,
        spec.schema_fingerprint,
    )
    actual_identity = (
        manifest.dataset,
        manifest.table,
        manifest.schema_version,
        manifest.canonical_schema_fingerprint,
    )
    if actual_identity != expected_identity:
        raise MarketMaterializationIntegrityError(
            "batch identity does not match the registered market spec"
        )
    if supplied.reference.sha256 != manifest.batch_version:
        raise MarketMaterializationIntegrityError(
            "batch reference hash does not reproduce batch_version"
        )
    _require_canonical_batch_reference(manifest, supplied.reference)
    try:
        supplied_path = supplied.manifest_path.resolve(strict=True)
    except OSError as error:
        raise MarketMaterializationIntegrityError(
            "supplied batch manifest path cannot be resolved safely"
        ) from error
    if (
        loaded.manifest != supplied.manifest
        or loaded.sha256 != supplied.reference.sha256
        or loaded.path != supplied_path
    ):
        raise MarketMaterializationIntegrityError(
            "PublishedMarketBatch object differs from exact immutable replay"
        )

    verified_bronze = verify_market_bronze_lineage(
        layout.root,
        dataset=spec.dataset,
        owner_created_at=manifest.created_at,
        source_runs=manifest.source_runs,
    )
    if verified_bronze.results != supplied.bronze_results:
        raise MarketMaterializationIntegrityError(
            "PublishedMarketBatch Bronze results differ from exact artifact replay"
        )

    quality = verify_quality_evidence(layout.silver, manifest.quality)
    if quality != supplied.quality_report:
        raise MarketMaterializationIntegrityError(
            "PublishedMarketBatch quality object differs from exact artifact replay"
        )
    if quality.report.status is QualityStatus.RED:
        raise MarketMaterializationIntegrityError(
            "RED-quality batch cannot be materialized into a dataset commit"
        )
    if manifest.quality.accepted_rows != accepted_table.num_rows:
        raise MarketMaterializationIntegrityError(
            "accepted_table row count does not match batch accepted_rows"
        )
    universe = _verify_batch_universe(
        layout.silver,
        manifest,
        accepted_table=accepted_table,
    )
    if universe != supplied.expected_universe:
        raise MarketMaterializationIntegrityError(
            "PublishedMarketBatch expected universe differs from exact artifact replay"
        )
    verify_market_batch_normalization(
        spec=spec,
        batch_reference=supplied.reference,
        manifest=manifest,
        bronze_results=verified_bronze.results,
        expected_universe=universe,
        supplied_table=accepted_table,
    )
    reconciliation = verify_market_batch_reconciliation(
        layout.root,
        spec=spec,
        batch_reference=supplied.reference,
        manifest=manifest,
        bronze_results=verified_bronze.results,
        expected_universe=universe,
        supplied_table=accepted_table,
    )
    if reconciliation is None:
        if supplied.reconciliation is not None:
            raise MarketMaterializationIntegrityError(
                "v2 PublishedMarketBatch must not carry reconciliation evidence"
            )
    else:
        supplied_reconciliation = supplied.reconciliation
        if supplied_reconciliation is None:
            raise MarketMaterializationIntegrityError(
                "v3 PublishedMarketBatch is missing reconciliation evidence"
            )
        replayed = reconciliation.attestation
        try:
            supplied_reconciliation_path = supplied_reconciliation.path.resolve(strict=True)
        except OSError as error:
            raise MarketMaterializationIntegrityError(
                "supplied reconciliation path cannot be resolved safely"
            ) from error
        if (
            supplied_reconciliation.artifact != replayed.artifact
            or supplied_reconciliation.reference != replayed.reference
            or supplied_reconciliation_path != replayed.path
            or supplied_reconciliation.bronze_results != replayed.bronze_results
            or supplied_reconciliation.expected_universe != replayed.expected_universe
            or supplied_reconciliation.derived.report != replayed.derived.report
            or supplied_reconciliation.derived.result != replayed.derived.result
            or supplied_reconciliation.derived.secondary_source != replayed.derived.secondary_source
            or supplied_reconciliation.derived.secondary_records
            != replayed.derived.secondary_records
            or supplied_reconciliation.derived.primary.primary_run_id
            != replayed.derived.primary.primary_run_id
            or supplied_reconciliation.derived.primary.primary_source
            != replayed.derived.primary.primary_source
            or supplied_reconciliation.derived.primary.observed_rows
            != replayed.derived.primary.observed_rows
            or supplied_reconciliation.derived.primary.outcome != replayed.derived.primary.outcome
            or supplied_reconciliation.derived.primary.accepted_content_hash
            != replayed.derived.primary.accepted_content_hash
            or not supplied_reconciliation.derived.primary.table.equals(
                replayed.derived.primary.table,
                check_metadata=True,
            )
        ):
            raise MarketMaterializationIntegrityError(
                "PublishedMarketBatch reconciliation differs from exact replay"
            )
    if spec is DAILY_BAR_SPEC and manifest.scope.full_expected_universe:
        verify_daily_market_completeness_binding(
            data_root=layout.root,
            bar_batch_reference=supplied.reference,
            bar_manifest=manifest,
            bar_table=accepted_table,
            declared_report=quality.report,
        )
    _verify_batch_rows(manifest, accepted_table, universe=universe, spec=spec)
    if manifest.accepted_content_hash != canonical_market_table_content_hash(
        accepted_table,
        spec=spec,
    ):
        raise MarketMaterializationIntegrityError(
            "accepted_table content hash does not match the immutable batch"
        )
    return PublishedMarketBatch(
        manifest_path=loaded.path,
        manifest=manifest,
        reference=supplied.reference,
        bronze_results=verified_bronze.results,
        quality_report=quality,
        expected_universe=universe,
        reconciliation=supplied.reconciliation,
        created=supplied.created,
    )


def _require_canonical_batch_reference(
    manifest: BatchManifest,
    reference: ManifestRef,
) -> None:
    candidates = {
        PurePosixPath(
            "_metadata",
            f"dataset={manifest.dataset.value}",
            "batches",
            f"run_id={source.run_id}",
            "manifest.json",
        ).as_posix()
        for source in manifest.source_runs
    }
    if reference.path not in candidates:
        raise MarketMaterializationIntegrityError(
            "batch reference path is not canonical for any declared source run"
        )


def _verify_batch_universe(
    silver_root: Path,
    manifest: BatchManifest,
    *,
    accepted_table: pa.Table,
) -> ExpectedUniverseSnapshot | None:
    reference = manifest.scope.expected_universe_snapshot
    if not manifest.scope.full_expected_universe:
        if reference is not None:
            raise MarketMaterializationIntegrityError(
                "bounded batch unexpectedly carries expected-universe evidence"
            )
        return None
    if reference is None:
        raise MarketMaterializationIntegrityError(
            "full-universe batch is missing expected-universe evidence"
        )
    snapshot = load_expected_universe_artifact(silver_root, reference)
    snapshot.require_manifest_attestation()
    if not (manifest.scope.start_date == manifest.scope.end_date == snapshot.trade_date):
        raise MarketMaterializationIntegrityError(
            "full-universe batch scope does not equal snapshot trade_date"
        )
    if snapshot.decision_time > manifest.created_at:
        raise MarketMaterializationIntegrityError(
            "expected-universe decision_time cannot follow batch creation"
        )
    unexpected = sorted(
        set(accepted_table.column("symbol").to_pylist()).difference(snapshot.symbols)
    )
    if unexpected:
        raise MarketMaterializationIntegrityError(
            f"accepted_table contains symbols outside expected universe: {unexpected}"
        )
    return snapshot


def _verify_batch_rows(
    manifest: BatchManifest,
    table: pa.Table,
    *,
    universe: ExpectedUniverseSnapshot | None,
    spec: MarketDatasetSpec,
) -> None:
    declared_lineage = {(source.provider, source.run_id) for source in manifest.source_runs}
    allowed_symbols = set(universe.symbols) if universe is not None else set(manifest.scope.symbols)
    for index, row in enumerate(
        table.select((spec.date_column, "symbol", "provider", "pit")).to_pylist()
    ):
        event_date = row[spec.date_column]
        symbol = row["symbol"]
        pit = row["pit"]
        if not manifest.scope.start_date <= event_date <= manifest.scope.end_date:
            raise MarketMaterializationIntegrityError(
                f"accepted row {index} date escapes batch scope"
            )
        partition = PartitionKey(year=event_date.year, month=event_date.month)
        if partition not in manifest.scope.affected_partitions:
            raise MarketMaterializationIntegrityError(
                f"accepted row {index} month escapes affected_partitions"
            )
        if symbol not in allowed_symbols:
            raise MarketMaterializationIntegrityError(
                f"accepted row {index} symbol escapes batch scope"
            )
        if not isinstance(pit, Mapping):
            raise MarketMaterializationIntegrityError(
                f"accepted row {index} PIT lineage is not a struct mapping"
            )
        if (row["provider"], pit.get("ingestion_run_id")) not in declared_lineage:
            raise MarketMaterializationIntegrityError(
                f"accepted row {index} provider/run lineage is absent from the batch"
            )


def _load_parent_state(
    layout: LakeLayout,
    *,
    spec: MarketDatasetSpec,
    batch: PublishedMarketBatch,
) -> _ParentState | None:
    version = batch.manifest.parent_dataset_version
    if version is None:
        return None
    reference = ManifestRef(
        path=PurePosixPath(
            "_metadata",
            f"dataset={spec.dataset.value}",
            "commits",
            f"dataset_version={version}",
            "manifest.json",
        ).as_posix(),
        sha256=version,
    )
    replay = verify_market_dataset_replay(layout.root, reference, spec=spec)
    if not replay.history.generations:
        raise MarketMaterializationIntegrityError("parent replay is unexpectedly empty")
    loaded_commit = replay.history.generations[0].commit
    if not isinstance(loaded_commit.manifest, DatasetCommitManifest):
        raise MarketMaterializationIntegrityError("parent replay head is not a dataset commit")
    commit = loaded_commit.manifest
    if loaded_commit.sha256 != reference.sha256 or commit.dataset_version != reference.sha256:
        raise MarketMaterializationIntegrityError(
            "parent replay head does not match the batch-pinned dataset version"
        )
    expected_path = (layout.silver / reference.path).resolve(strict=True)
    if loaded_commit.path != expected_path:
        raise MarketMaterializationIntegrityError(
            "parent replay head path is not the canonical batch-pinned path"
        )
    if commit.normalizer_version != batch.manifest.normalizer_version:
        raise MarketMaterializationIntegrityError(
            "parent commit normalizer differs from the accepted batch context"
        )

    loaded_by_ref = {
        (item.reference.manifest.path, item.reference.manifest.sha256): item
        for item in replay.partitions
    }
    partitions: dict[PartitionKey, LoadedMarketPartition] = {}
    for partition_reference in commit.partitions:
        key = (
            partition_reference.manifest.path,
            partition_reference.manifest.sha256,
        )
        try:
            loaded_partition = loaded_by_ref[key]
        except KeyError as error:
            raise MarketMaterializationIntegrityError(
                "parent head partition is absent from complete physical replay"
            ) from error
        if loaded_partition.reference != partition_reference:
            raise MarketMaterializationIntegrityError(
                "parent head PartitionRef differs from physical replay"
            )
        partitions[partition_reference.partition] = loaded_partition
    return _ParentState(reference=reference, commit=commit, partitions=partitions)


def _verify_operation_parent(
    operation: DatasetOperation,
    *,
    parent: _ParentState | None,
) -> None:
    if parent is None and operation is not DatasetOperation.APPEND:
        raise MarketMaterializationError("UPSERT requires an exact parent dataset commit")


def _split_by_month(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
) -> dict[PartitionKey, pa.Table]:
    indices: dict[PartitionKey, list[int]] = {}
    for index, event_date in enumerate(table.column(spec.date_column).to_pylist()):
        key = PartitionKey(year=event_date.year, month=event_date.month)
        indices.setdefault(key, []).append(index)
    return {
        key: strict_cast_market_table(
            table.take(pa.array(indices[key], type=pa.int64())),
            spec=spec,
        )
        for key in sorted(indices, key=lambda item: item.sort_key)
    }


def _build_pending_partitions(
    incoming: dict[PartitionKey, pa.Table],
    *,
    operation: DatasetOperation,
    parent: _ParentState | None,
    spec: MarketDatasetSpec,
) -> tuple[_PendingPartition, ...]:
    parent_partitions = {} if parent is None else parent.partitions
    pending: list[_PendingPartition] = []
    for key in sorted(incoming, key=lambda item: item.sort_key):
        parent_partition = parent_partitions.get(key)
        if operation is DatasetOperation.APPEND:
            if parent_partition is not None:
                raise MarketMaterializationError(
                    f"APPEND cannot rewrite existing partition {key.year:04d}-{key.month:02d}"
                )
            final_table = incoming[key]
        else:
            final_table = (
                incoming[key]
                if parent_partition is None
                else _merge_upsert(
                    parent_partition.table,
                    incoming[key],
                    spec=spec,
                )
            )
            if parent_partition is not None:
                content_hash = canonical_market_table_content_hash(final_table, spec=spec)
                if content_hash == parent_partition.reference.partition_content_hash:
                    if not final_table.combine_chunks().equals(
                        parent_partition.table.combine_chunks(),
                        check_metadata=True,
                    ):
                        raise MarketMaterializationIntegrityError(
                            "equal logical partition hashes conceal unequal canonical rows"
                        )
                    continue
        pending.append(
            _PendingPartition(
                key=key,
                table=final_table,
                parent=parent_partition,
            )
        )
    return tuple(pending)


def _merge_upsert(
    parent: pa.Table,
    incoming: pa.Table,
    *,
    spec: MarketDatasetSpec,
) -> pa.Table:
    rows = {_row_primary_key(row, spec.primary_key): row for row in parent.to_pylist()}
    rows.update((_row_primary_key(row, spec.primary_key), row) for row in incoming.to_pylist())
    merged = pa.Table.from_pylist(list(rows.values()), schema=spec.arrow_schema)
    return strict_cast_market_table(merged, spec=spec)


def _row_primary_key(
    row: Mapping[str, object],
    columns: tuple[str, ...],
) -> tuple[object, ...]:
    return tuple(row[column] for column in columns)


def _validate_partition_quality_reports(
    reports: Mapping[PartitionKey, QualityReport],
    *,
    pending: tuple[_PendingPartition, ...],
    spec: MarketDatasetSpec,
) -> dict[PartitionKey, QualityReport]:
    materialized = dict(reports)
    if any(not isinstance(key, PartitionKey) for key in materialized):
        raise TypeError("partition quality keys must be PartitionKey values")
    expected = {item.key for item in pending}
    actual = set(materialized)
    if actual != expected:
        missing = sorted(expected - actual, key=lambda item: item.sort_key)
        extra = sorted(actual - expected, key=lambda item: item.sort_key)
        raise MarketMaterializationError(
            "partition quality keys must exactly match changed partitions "
            f"(missing={missing}, extra={extra})"
        )
    rows_by_key = {item.key: item.table.num_rows for item in pending}
    for key in sorted(materialized, key=lambda item: item.sort_key):
        report = materialized[key]
        if not isinstance(report, QualityReport):
            raise TypeError("partition quality values must be QualityReport values")
        artifact = QualityReportArtifact.from_quality_report(report)
        if report.dataset is not spec.dataset:
            raise MarketMaterializationError(
                "partition quality report dataset must match the market spec"
            )
        if artifact.status is QualityStatus.RED:
            raise MarketMaterializationError(
                "RED partition quality cannot publish a materialized partition"
            )
        if report.row_count < rows_by_key[key]:
            raise MarketMaterializationError(
                "partition quality observed row_count cannot be below final accepted rows"
            )
    return materialized


def _validate_commit_quality_report(
    report: QualityReport,
    *,
    spec: MarketDatasetSpec,
    expected_total_rows: int,
) -> None:
    artifact = QualityReportArtifact.from_quality_report(report)
    if report.dataset is not spec.dataset:
        raise MarketMaterializationError("commit quality report dataset must match the market spec")
    if artifact.status is QualityStatus.RED:
        raise MarketMaterializationError("RED quality cannot publish a dataset commit")
    if report.row_count != expected_total_rows:
        raise MarketMaterializationError(
            "commit quality report row_count must equal the resulting full-map total"
        )


def _resulting_total_rows(
    *,
    parent: _ParentState | None,
    pending: tuple[_PendingPartition, ...],
) -> int:
    total = 0 if parent is None else parent.commit.total_row_count
    for item in pending:
        if item.parent is not None:
            total -= item.parent.table.num_rows
        total += item.table.num_rows
    return total


def _applied_batches(
    parent: LoadedMarketPartition | None,
    *,
    trigger: ManifestRef,
) -> tuple[ManifestRef, ...]:
    inherited = () if parent is None else parent.manifest.applied_batches
    by_path = {reference.path: reference for reference in inherited}
    existing = by_path.get(trigger.path)
    if existing is not None and existing.sha256 != trigger.sha256:
        raise MarketMaterializationIntegrityError(
            "batch path collides with inherited partition lineage at a different hash"
        )
    by_path[trigger.path] = trigger
    return tuple(by_path[path] for path in sorted(by_path))


__all__ = [
    "MarketMaterializationError",
    "MarketMaterializationIntegrityError",
    "MaterializedMarketBatchCommit",
    "materialize_market_batch_commit",
]
