"""End-to-end read-only replay verification for partitioned market datasets.

The lower storage modules deliberately expose separate trust boundaries.  This
module composes them without publishing or mutating anything: it verifies the
complete commit history, every unique physical market partition, all quality
evidence, each full-universe batch's expected-universe artifact, and every
provider-result byte cited through Bronze lineage.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pyarrow as pa

from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.bronze import LoadedBronzeResult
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
from ashare_decision_engine.storage.market_bronze_lineage import (
    MarketBronzeLineageError,
    verify_market_bronze_lineage,
)
from ashare_decision_engine.storage.market_normalization import (
    MarketNormalizationIntegrityError,
    ReplayedMarketNormalization,
    verify_market_batch_normalization,
)
from ashare_decision_engine.storage.market_quality_replay import (
    DailyMarketCompletenessIntegrityError,
    ReplayedDailyMarketCompleteness,
    verify_daily_market_completeness_binding,
)
from ashare_decision_engine.storage.market_reconciliation import (
    MarketReconciliationIntegrityError,
    ReplayedMarketReconciliation,
    verify_market_reconciliation_replay,
)
from ashare_decision_engine.storage.market_transition import (
    MarketTransitionIntegrityError,
    VerifiedMarketTransitionBatch,
    verify_market_transition,
)
from ashare_decision_engine.storage.partitioned_io import (
    VerifiedDatasetCommitHistory,
    verify_dataset_commit_history,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    DatasetCommitManifest,
    ManifestRef,
    PartitionKey,
    PartitionManifest,
    PartitionRef,
    QualityEvidence,
    ReconciledBatchManifest,
)
from ashare_decision_engine.storage.partitioned_market import (
    LoadedMarketPartition,
    MarketPartitionStorageError,
    load_market_partition,
)
from ashare_decision_engine.storage.quality_artifact import (
    LoadedQualityReport,
    verify_quality_evidence,
)
from ashare_decision_engine.storage.universe_artifact import (
    load_expected_universe_artifact,
)

_REGISTERED_SPECS: Final[tuple[MarketDatasetSpec, ...]] = (
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    ADJUSTMENT_FACTOR_SPEC,
    SUSPENSION_SPEC,
)


class MarketDatasetReplayIntegrityError(ManifestIntegrityError):
    """Raised when any boundary of a market dataset replay is untrustworthy."""


@dataclass(frozen=True, slots=True)
class VerifiedExpectedUniverseReplay:
    """One exact expected-universe artifact and its attested replay result."""

    reference: ManifestRef
    snapshot: ExpectedUniverseSnapshot


@dataclass(frozen=True, slots=True)
class VerifiedMarketNormalizationReplay:
    """One exact batch reference and its deterministic Bronze replay proof."""

    reference: ManifestRef
    attestation: ReplayedMarketNormalization


@dataclass(frozen=True, slots=True)
class VerifiedMarketReconciliationReplay:
    """One exact v3 batch and its two-Bronze reconciliation proof."""

    reference: ManifestRef
    attestation: ReplayedMarketReconciliation


@dataclass(frozen=True, slots=True)
class VerifiedDailyMarketCompletenessReplay:
    """One exact daily-bar batch and its deterministic completeness proof."""

    reference: ManifestRef
    attestation: ReplayedDailyMarketCompleteness


@dataclass(frozen=True, slots=True)
class VerifiedMarketDatasetReplay:
    """A byte-verified market replay from Bronze inputs through Silver state."""

    history: VerifiedDatasetCommitHistory
    partitions: tuple[LoadedMarketPartition, ...]
    quality_reports: tuple[LoadedQualityReport, ...]
    expected_universe_snapshots: tuple[VerifiedExpectedUniverseReplay, ...]
    bronze_results: tuple[LoadedBronzeResult, ...]
    normalization_attestations: tuple[VerifiedMarketNormalizationReplay, ...]
    reconciliation_attestations: tuple[VerifiedMarketReconciliationReplay, ...]
    daily_completeness_attestations: tuple[VerifiedDailyMarketCompletenessReplay, ...]


def verify_market_batch_reconciliation(
    data_root: Path,
    *,
    spec: MarketDatasetSpec,
    batch_reference: ManifestRef,
    manifest: BatchManifest,
    bronze_results: tuple[LoadedBronzeResult, ...],
    expected_universe: ExpectedUniverseSnapshot | None,
    supplied_table: pa.Table,
) -> VerifiedMarketReconciliationReplay | None:
    """Replay and bind one v3 reconciliation artifact to primary-only rows.

    Version-2 batches return immediately and retain their existing trust path.
    A version-3 batch must reproduce its exact reconciliation artifact from the
    same two Bronze inputs and must expose only the Tushare primary table as
    canonical accepted data.
    """

    if not isinstance(data_root, Path):
        raise TypeError("data_root must be a Path")
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if not isinstance(batch_reference, ManifestRef):
        raise TypeError("batch_reference must be a ManifestRef")
    if not isinstance(manifest, BatchManifest):
        raise TypeError("manifest must be a BatchManifest")
    if type(bronze_results) is not tuple or any(
        not isinstance(result, LoadedBronzeResult) for result in bronze_results
    ):
        raise TypeError("bronze_results must be a tuple of LoadedBronzeResult values")
    if expected_universe is not None and not isinstance(
        expected_universe,
        ExpectedUniverseSnapshot,
    ):
        raise TypeError("expected_universe must be an ExpectedUniverseSnapshot or None")
    if not isinstance(supplied_table, pa.Table):
        raise TypeError("supplied_table must be a pyarrow.Table")
    if not isinstance(manifest, ReconciledBatchManifest):
        return None

    try:
        if spec is not DAILY_BAR_SPEC:
            raise MarketDatasetReplayIntegrityError(
                "reconciled batches require the identity-registered daily_bar spec"
            )
        if batch_reference.sha256 != manifest.batch_version:
            raise MarketDatasetReplayIntegrityError(
                "reconciled batch reference does not reproduce batch_version"
            )
        evidence = manifest.reconciliation
        replayed = verify_market_reconciliation_replay(
            data_root,
            evidence.artifact,
        )
        if replayed.reference != evidence.artifact:
            raise MarketDatasetReplayIntegrityError(
                "reconciliation replay reference differs from batch evidence"
            )
        artifact = replayed.artifact
        source_runs = tuple(
            sorted(
                (artifact.primary_source, artifact.secondary_source),
                key=lambda source: source.sort_key,
            )
        )
        if source_runs != manifest.source_runs:
            raise MarketDatasetReplayIntegrityError(
                "reconciliation artifact source runs differ from the batch"
            )
        if (
            artifact.primary_source.run_id != evidence.primary_run_id
            or artifact.secondary_source.run_id != evidence.secondary_run_id
        ):
            raise MarketDatasetReplayIntegrityError(
                "reconciliation artifact source roles differ from batch evidence"
            )
        bronze_by_reference = {result.reference: result for result in bronze_results}
        if len(bronze_by_reference) != len(bronze_results) or set(bronze_by_reference) != {
            source.source_manifest for source in manifest.source_runs
        }:
            raise MarketDatasetReplayIntegrityError(
                "verified batch Bronze inputs do not exactly cover source runs"
            )
        canonical_bronze_results = tuple(
            bronze_by_reference[source.source_manifest] for source in manifest.source_runs
        )
        if replayed.bronze_results != canonical_bronze_results:
            raise MarketDatasetReplayIntegrityError(
                "reconciliation replay Bronze inputs differ from verified batch lineage"
            )
        if replayed.expected_universe != expected_universe:
            raise MarketDatasetReplayIntegrityError(
                "reconciliation replay universe differs from the batch universe"
            )
        if (
            artifact.dataset != manifest.dataset
            or artifact.table != manifest.table
            or artifact.schema_version != manifest.schema_version
            or artifact.canonical_schema_fingerprint != manifest.canonical_schema_fingerprint
            or artifact.primary_normalizer_version != manifest.normalizer_version
        ):
            raise MarketDatasetReplayIntegrityError(
                "reconciliation artifact identity differs from the batch"
            )
        if (
            artifact.created_at != manifest.created_at
            or artifact.scope != manifest.scope
            or artifact.parent_dataset_version != manifest.parent_dataset_version
            or artifact.code_commit != manifest.code_commit
            or artifact.config_hash != manifest.config_hash
        ):
            raise MarketDatasetReplayIntegrityError(
                "reconciliation artifact invocation context differs from the batch"
            )

        report = replayed.derived.report
        if (
            artifact.accepted_content_hash != manifest.accepted_content_hash
            or artifact.accepted_content_hash != evidence.accepted_content_hash
            or artifact.accepted_content_hash != replayed.derived.primary.accepted_content_hash
        ):
            raise MarketDatasetReplayIntegrityError(
                "reconciliation accepted content hash differs from primary-only batch data"
            )
        if (
            artifact.primary_content_sha256 != evidence.primary_content_sha256
            or artifact.primary_content_sha256 != report.primary_content_sha256
            or artifact.secondary_content_sha256 != evidence.secondary_content_sha256
            or artifact.secondary_content_sha256 != report.secondary_content_sha256
        ):
            raise MarketDatasetReplayIntegrityError(
                "reconciliation source content hashes differ from batch evidence"
            )
        if (
            artifact.profile_version != evidence.profile_version
            or artifact.profile_version != report.profile_version
            or artifact.policy.format_version != evidence.policy_version
            or artifact.policy != report.policy
            or report.status is not evidence.status
        ):
            raise MarketDatasetReplayIntegrityError(
                "reconciliation profile, policy, or status differs from batch evidence"
            )

        canonical = strict_cast_market_table(supplied_table, spec=spec)
        supplied_hash = canonical_market_table_content_hash(canonical, spec=spec)
        if supplied_hash != artifact.accepted_content_hash:
            raise MarketDatasetReplayIntegrityError(
                "supplied canonical table hash differs from reconciliation primary rows"
            )
        if not canonical.equals(replayed.derived.primary.table, check_metadata=True):
            raise MarketDatasetReplayIntegrityError(
                "supplied canonical table is not exactly the reconciliation primary table"
            )
    except MarketDatasetReplayIntegrityError:
        raise
    except (MarketReconciliationIntegrityError, MarketStorageError, TypeError, ValueError) as error:
        raise MarketDatasetReplayIntegrityError(
            f"market reconciliation replay verification failed: {error}"
        ) from error

    return VerifiedMarketReconciliationReplay(
        reference=batch_reference,
        attestation=replayed,
    )


def verify_market_dataset_replay(
    data_root: Path,
    head_reference: ManifestRef,
    *,
    spec: MarketDatasetSpec,
) -> VerifiedMarketDatasetReplay:
    """Verify a canonical market dataset head from Bronze through Silver.

    Verification is read-only and ordered from authority to leaves:

    1. verify the canonical head and complete commit/partition/batch JSON graph;
    2. bind every generation to the exact registered market spec;
    3. load every unique historical ``PartitionRef`` through the strict
       Parquet/Arrow/logical-content reader;
    4. verify every commit, partition and batch ``QualityEvidence`` against its
       exact quality-report bytes;
    5. verify every batch owner's exact Bronze ``ProviderResult`` lineage;
    6. replay every full-universe batch's exact expected-universe artifact and
       enforce its single-session and decision-time relationship to that batch.
    7. deterministically re-run the versioned primary normalizer and require
       equality with the batch attestation and its physical canonical rows.
    8. reproduce every v3 reconciliation artifact from both exact Bronze inputs
       and require the canonical physical rows to remain primary-only;
    9. for every full-universe daily trigger, recompute completeness from the
       exact universe, bar rows and suspension batch before accepting history.

    Owner validation is deliberately repeated for every historical batch
    occurrence, while returned Bronze results and reconciliation attestations
    are de-duplicated by exact ``(path, sha256)`` reference.
    """

    if not isinstance(data_root, Path):
        raise TypeError("data_root must be a Path")
    if not isinstance(head_reference, ManifestRef):
        raise TypeError("head_reference must be a ManifestRef")
    _require_registered_spec(spec)
    # Keep the public ``data_root`` contract stable for both absolute and
    # relative paths. Strict readers below still reject symlinked roots.
    silver_root = (data_root / "silver").absolute()

    try:
        history = verify_dataset_commit_history(silver_root, head_reference)
        _verify_history_identity(history, spec=spec)

        partition_refs: dict[tuple[str, str], PartitionRef] = {}
        quality_evidence: list[QualityEvidence] = []
        universe_replays: dict[tuple[str, str], VerifiedExpectedUniverseReplay] = {}
        bronze_results: dict[tuple[str, str], LoadedBronzeResult] = {}
        normalization_attestations: dict[tuple[str, str], VerifiedMarketNormalizationReplay] = {}
        reconciliation_attestations: dict[tuple[str, str], VerifiedMarketReconciliationReplay] = {}
        daily_completeness_attestations: dict[
            tuple[str, str], VerifiedDailyMarketCompletenessReplay
        ] = {}
        batch_generations: list[tuple[VerifiedMarketTransitionBatch, ...]] = []
        universe_generations: list[dict[tuple[str, str], ExpectedUniverseSnapshot | None]] = []

        for generation in history.generations:
            commit = generation.commit.manifest
            if not isinstance(commit, DatasetCommitManifest):
                raise MarketDatasetReplayIntegrityError(
                    "verified history generation does not contain a dataset commit"
                )
            quality_evidence.append(commit.quality)
            for partition_reference in commit.partitions:
                partition_refs.setdefault(
                    _reference_key(partition_reference.manifest),
                    partition_reference,
                )

            for loaded_partition in generation.partitions:
                partition = loaded_partition.manifest
                if not isinstance(partition, PartitionManifest):
                    raise MarketDatasetReplayIntegrityError(
                        "verified history generation contains a non-partition manifest"
                    )
                quality_evidence.append(partition.quality)

            generation_batches: list[VerifiedMarketTransitionBatch] = []
            generation_universes: dict[tuple[str, str], ExpectedUniverseSnapshot | None] = {}
            for loaded_batch in generation.batches:
                batch = loaded_batch.manifest
                if not isinstance(batch, BatchManifest):
                    raise MarketDatasetReplayIntegrityError(
                        "verified history generation contains a non-batch manifest"
                    )
                quality_evidence.append(batch.quality)
                expected_universe = _verify_batch_universe(
                    silver_root,
                    batch,
                    collected=universe_replays,
                )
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
                generation_universes[_reference_key(batch_reference)] = expected_universe
                generation_batches.append(
                    VerifiedMarketTransitionBatch(
                        reference=batch_reference,
                        manifest=batch,
                        bronze_results=verified_bronze.results,
                    )
                )
                for loaded_bronze in verified_bronze.results:
                    bronze_results.setdefault(
                        _reference_key(loaded_bronze.reference),
                        loaded_bronze,
                    )
            batch_generations.append(tuple(generation_batches))
            universe_generations.append(generation_universes)

        loaded_partitions = {
            key: load_market_partition(silver_root, partition_refs[key], spec=spec)
            for key in sorted(partition_refs)
        }
        physical_generations: list[dict[PartitionKey, LoadedMarketPartition]] = []
        for generation in history.generations:
            commit = generation.commit.manifest
            if not isinstance(commit, DatasetCommitManifest):
                raise MarketDatasetReplayIntegrityError(
                    "verified history generation does not contain a dataset commit"
                )
            physical_generations.append(
                {
                    reference.partition: loaded_partitions[_reference_key(reference.manifest)]
                    for reference in commit.partitions
                }
            )
        for index, generation in enumerate(history.generations):
            commit = generation.commit.manifest
            if not isinstance(commit, DatasetCommitManifest):
                raise MarketDatasetReplayIntegrityError(
                    "verified history generation does not contain a dataset commit"
                )
            verify_market_transition(
                spec=spec,
                operation=commit.operation,
                parent_partitions=(
                    None
                    if index + 1 == len(history.generations)
                    else physical_generations[index + 1]
                ),
                current_partitions=physical_generations[index],
                changed_partitions=commit.changed_partitions,
                trigger_batches=commit.trigger_batches,
                batches=batch_generations[index],
            )
            for batch_evidence in batch_generations[index]:
                if batch_evidence.reference not in commit.trigger_batches:
                    continue
                key = _reference_key(batch_evidence.reference)
                batch_table = _batch_owned_table(
                    physical_generations[index],
                    batch=batch_evidence.manifest,
                    spec=spec,
                )
                attestation = verify_market_batch_normalization(
                    spec=spec,
                    batch_reference=batch_evidence.reference,
                    manifest=batch_evidence.manifest,
                    bronze_results=batch_evidence.bronze_results,
                    expected_universe=universe_generations[index][key],
                    supplied_table=batch_table,
                )
                replayed = VerifiedMarketNormalizationReplay(
                    reference=batch_evidence.reference,
                    attestation=attestation,
                )
                existing = normalization_attestations.get(key)
                if existing is not None and existing != replayed:
                    raise MarketDatasetReplayIntegrityError(
                        "one exact batch reference produced conflicting normalization attestations"
                    )
                normalization_attestations[key] = replayed
                reconciliation = verify_market_batch_reconciliation(
                    data_root,
                    spec=spec,
                    batch_reference=batch_evidence.reference,
                    manifest=batch_evidence.manifest,
                    bronze_results=batch_evidence.bronze_results,
                    expected_universe=universe_generations[index][key],
                    supplied_table=batch_table,
                )
                if reconciliation is not None:
                    reconciliation_key = _reference_key(reconciliation.attestation.reference)
                    existing_reconciliation = reconciliation_attestations.get(reconciliation_key)
                    if (
                        existing_reconciliation is not None
                        and existing_reconciliation != reconciliation
                    ):
                        raise MarketDatasetReplayIntegrityError(
                            "one exact reconciliation artifact produced conflicting "
                            "batch attestations"
                        )
                    reconciliation_attestations[reconciliation_key] = reconciliation
                if batch_evidence.manifest.daily_completeness is not None:
                    declared_quality = verify_quality_evidence(
                        silver_root,
                        batch_evidence.manifest.quality,
                    )
                    completeness = verify_daily_market_completeness_binding(
                        data_root=data_root,
                        bar_batch_reference=batch_evidence.reference,
                        bar_manifest=batch_evidence.manifest,
                        bar_table=batch_table,
                        declared_report=declared_quality.report,
                    )
                    if completeness.recomputed_report.status is QualityStatus.RED:
                        raise MarketDatasetReplayIntegrityError(
                            "RED daily completeness cannot appear in committed history"
                        )
                    replayed_completeness = VerifiedDailyMarketCompletenessReplay(
                        reference=batch_evidence.reference,
                        attestation=completeness,
                    )
                    existing_completeness = daily_completeness_attestations.get(key)
                    if (
                        existing_completeness is not None
                        and existing_completeness != replayed_completeness
                    ):
                        raise MarketDatasetReplayIntegrityError(
                            "one exact batch reference produced conflicting daily "
                            "completeness attestations"
                        )
                    daily_completeness_attestations[key] = replayed_completeness
        partitions = tuple(loaded_partitions[key] for key in sorted(loaded_partitions))

        quality_reports: dict[tuple[str, str], LoadedQualityReport] = {}
        for evidence in quality_evidence:
            _verify_and_collect_quality(
                silver_root,
                evidence,
                collected=quality_reports,
            )
    except MarketDatasetReplayIntegrityError:
        raise
    except (
        DailyMarketCompletenessIntegrityError,
        ManifestIntegrityError,
        MarketBronzeLineageError,
        MarketNormalizationIntegrityError,
        MarketPartitionStorageError,
        MarketTransitionIntegrityError,
        OSError,
    ) as error:
        raise MarketDatasetReplayIntegrityError(
            f"market dataset replay verification failed: {error}"
        ) from error

    return VerifiedMarketDatasetReplay(
        history=history,
        partitions=partitions,
        quality_reports=tuple(quality_reports[key] for key in sorted(quality_reports)),
        expected_universe_snapshots=tuple(
            universe_replays[key] for key in sorted(universe_replays)
        ),
        bronze_results=tuple(bronze_results[key] for key in sorted(bronze_results)),
        normalization_attestations=tuple(
            normalization_attestations[key] for key in sorted(normalization_attestations)
        ),
        reconciliation_attestations=tuple(
            reconciliation_attestations[key] for key in sorted(reconciliation_attestations)
        ),
        daily_completeness_attestations=tuple(
            daily_completeness_attestations[key] for key in sorted(daily_completeness_attestations)
        ),
    )


def _require_registered_spec(spec: MarketDatasetSpec) -> None:
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if all(spec is not registered for registered in _REGISTERED_SPECS):
        raise ValueError("spec must be one of the identity-registered market specs")


def _verify_history_identity(
    history: VerifiedDatasetCommitHistory,
    *,
    spec: MarketDatasetSpec,
) -> None:
    if not history.generations:
        raise MarketDatasetReplayIntegrityError("verified dataset history is empty")
    expected = (
        spec.dataset,
        spec.table,
        spec.schema_version,
        spec.schema_fingerprint,
    )
    for generation in history.generations:
        commit = generation.commit.manifest
        if not isinstance(commit, DatasetCommitManifest):
            raise MarketDatasetReplayIntegrityError(
                "verified history generation does not contain a dataset commit"
            )
        actual = (
            commit.dataset,
            commit.table,
            commit.schema_version,
            commit.canonical_schema_fingerprint,
        )
        if actual != expected:
            raise MarketDatasetReplayIntegrityError(
                "dataset commit identity does not match the registered market spec"
            )


def _verify_and_collect_quality(
    silver_root: Path,
    evidence: QualityEvidence,
    *,
    collected: dict[tuple[str, str], LoadedQualityReport],
) -> None:
    # Deliberately call the verifier for every owner, even if report bytes were
    # seen before.  The same report ref paired with different row accounting or
    # summary must fail at the owner whose evidence disagrees.
    loaded = verify_quality_evidence(silver_root, evidence)
    collected.setdefault(_reference_key(evidence.report), loaded)


def _verify_batch_universe(
    silver_root: Path,
    batch: BatchManifest,
    *,
    collected: dict[tuple[str, str], VerifiedExpectedUniverseReplay],
) -> ExpectedUniverseSnapshot | None:
    reference = batch.scope.expected_universe_snapshot
    if not batch.scope.full_expected_universe:
        if reference is not None:
            raise MarketDatasetReplayIntegrityError(
                "bounded-symbol batch must not carry an expected-universe reference"
            )
        return None
    if reference is None:
        raise MarketDatasetReplayIntegrityError(
            "full-universe batch is missing its expected-universe reference"
        )

    snapshot = load_expected_universe_artifact(silver_root, reference)
    try:
        snapshot.require_manifest_attestation()
    except ValueError as error:
        raise MarketDatasetReplayIntegrityError(
            "expected-universe replay did not return a manifest-attested snapshot"
        ) from error
    if not (batch.scope.start_date == batch.scope.end_date == snapshot.trade_date):
        raise MarketDatasetReplayIntegrityError(
            "full-universe batch scope must be exactly the snapshot trade_date"
        )
    if snapshot.decision_time > batch.created_at:
        raise MarketDatasetReplayIntegrityError(
            "expected-universe decision_time cannot be later than batch created_at"
        )
    collected.setdefault(
        _reference_key(reference),
        VerifiedExpectedUniverseReplay(reference=reference, snapshot=snapshot),
    )
    return snapshot


def _batch_owned_table(
    partitions: dict[PartitionKey, LoadedMarketPartition],
    *,
    batch: BatchManifest,
    spec: MarketDatasetSpec,
) -> pa.Table:
    """Select the physical canonical rows owned by any source in one batch."""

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


def _reference_key(reference: ManifestRef) -> tuple[str, str]:
    return reference.path, reference.sha256


__all__ = [
    "MarketDatasetReplayIntegrityError",
    "VerifiedDailyMarketCompletenessReplay",
    "VerifiedExpectedUniverseReplay",
    "VerifiedMarketDatasetReplay",
    "VerifiedMarketNormalizationReplay",
    "VerifiedMarketReconciliationReplay",
    "verify_market_batch_reconciliation",
    "verify_market_dataset_replay",
]
