"""Pure physical-evidence verification for Bronze-to-Silver transitions.

The JSON graph verifier proves references and manifest relationships.  This
module closes the remaining physical boundary: every canonical Silver row is
owned by exactly one applied batch source run, is causally bound to that run's
verified Bronze result, and every current trigger is attested by the exact
canonical rows it contributed across all changed partitions.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

import pyarrow as pa

from ashare_decision_engine.storage.bronze import LoadedBronzeResult
from ashare_decision_engine.storage.market import (
    MarketDatasetSpec,
    canonical_market_table_content_hash,
    market_table_to_records,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    DatasetOperation,
    ManifestRef,
    PartitionKey,
)
from ashare_decision_engine.storage.partitioned_market import LoadedMarketPartition


class MarketTransitionIntegrityError(ValueError):
    """Raised when physical rows do not prove their batch transition."""


@dataclass(frozen=True, slots=True)
class VerifiedMarketTransitionBatch:
    """One exact batch manifest paired with its verified Bronze results."""

    reference: ManifestRef
    manifest: BatchManifest
    bronze_results: tuple[LoadedBronzeResult, ...]


@dataclass(frozen=True, slots=True)
class _RowOwner:
    batch: VerifiedMarketTransitionBatch
    bronze: LoadedBronzeResult


def verify_market_transition(
    *,
    spec: MarketDatasetSpec,
    operation: DatasetOperation,
    parent_partitions: Mapping[PartitionKey, LoadedMarketPartition] | None,
    current_partitions: Mapping[PartitionKey, LoadedMarketPartition],
    changed_partitions: tuple[PartitionKey, ...],
    trigger_batches: tuple[ManifestRef, ...],
    batches: tuple[VerifiedMarketTransitionBatch, ...],
) -> None:
    """Verify one complete generation or one proposed pre-write transition.

    All inputs are already byte-verified objects.  The function performs no
    I/O and has no side effects, which keeps commit and replay enforcement
    identical.
    """

    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if not isinstance(operation, DatasetOperation):
        raise TypeError("operation must be a DatasetOperation")
    if not isinstance(changed_partitions, tuple) or any(
        not isinstance(item, PartitionKey) for item in changed_partitions
    ):
        raise TypeError("changed_partitions must be a tuple of PartitionKey values")
    if not isinstance(trigger_batches, tuple) or any(
        not isinstance(item, ManifestRef) for item in trigger_batches
    ):
        raise TypeError("trigger_batches must be a tuple of ManifestRef values")
    if not isinstance(batches, tuple) or any(
        not isinstance(item, VerifiedMarketTransitionBatch) for item in batches
    ):
        raise TypeError("batches must contain VerifiedMarketTransitionBatch values")

    parent = {} if parent_partitions is None else dict(parent_partitions)
    current = dict(current_partitions)
    changed = set(changed_partitions)
    trigger_keys = {_reference_key(reference) for reference in trigger_batches}

    _verify_map_transition(
        operation=operation,
        has_parent=parent_partitions is not None,
        parent=parent,
        current=current,
        changed=changed,
        trigger_batches=trigger_batches,
    )

    needed_keys = trigger_keys | {
        _reference_key(reference)
        for loaded in current.values()
        for reference in loaded.manifest.applied_batches
    }
    batch_by_key = _verified_batch_map(batches, needed_keys=needed_keys)
    _require_unique_source_pair_owners(batch_by_key)
    _verify_changed_applied_batches(
        operation=operation,
        parent=parent,
        current=current,
        changed=changed,
        trigger_batches=trigger_batches,
        batch_by_key=batch_by_key,
    )

    contributed_rows: dict[tuple[str, str], list[dict[str, object]]] = {
        key: [] for key in trigger_keys
    }
    for partition_key in sorted(current, key=lambda item: item.sort_key):
        loaded = current[partition_key]
        partition_owners = _partition_source_owners(
            loaded,
            batch_by_key=batch_by_key,
        )
        rows = loaded.table.to_pylist()
        records = market_table_to_records(loaded.table, spec=spec)
        if len(rows) != len(records):  # defensive against an impossible Arrow mismatch
            raise MarketTransitionIntegrityError(
                "canonical market row reconstruction changed the physical row count"
            )

        parent_rows = (
            {}
            if partition_key not in parent
            else _rows_by_primary_key(parent[partition_key], spec=spec)
        )
        child_rows: dict[tuple[object, ...], dict[str, object]] = {}
        for row, record in zip(rows, records, strict=True):
            primary_key = _primary_key(row, spec=spec)
            child_rows[primary_key] = row
            owner = _verify_row_owner(
                row=row,
                record=record,
                partition=partition_key,
                owners=partition_owners,
                spec=spec,
            )
            owner_key = _reference_key(owner.batch.reference)
            if partition_key not in changed:
                continue
            if owner_key in trigger_keys:
                contributed_rows[owner_key].append(row)
                continue
            parent_row = parent_rows.get(primary_key)
            if parent_row is None:
                raise MarketTransitionIntegrityError(
                    "a changed partition contains a non-trigger row with no parent primary key"
                )
            if row != parent_row:
                raise MarketTransitionIntegrityError(
                    "a non-trigger inherited row is not canonically identical to its parent row"
                )

        if partition_key in changed and partition_key in parent:
            missing = set(parent_rows) - set(child_rows)
            if missing:
                raise MarketTransitionIntegrityError(
                    "a changed partition deleted a parent primary key"
                )
            if (
                operation is DatasetOperation.COMPACTION
                and rows != parent[partition_key].table.to_pylist()
            ):
                raise MarketTransitionIntegrityError(
                    "COMPACTION must preserve full canonical logical partition content"
                )

    for trigger in trigger_batches:
        key = _reference_key(trigger)
        evidence = batch_by_key[key]
        rows = contributed_rows[key]
        table = pa.Table.from_pylist(rows, schema=spec.arrow_schema)
        if len(rows) != evidence.manifest.quality.accepted_rows:
            raise MarketTransitionIntegrityError(
                "trigger-owned canonical row count does not match batch accepted_rows"
            )
        content_hash = canonical_market_table_content_hash(table, spec=spec)
        if content_hash != evidence.manifest.accepted_content_hash:
            raise MarketTransitionIntegrityError(
                "trigger-owned canonical rows do not match batch accepted_content_hash"
            )


def _verify_map_transition(
    *,
    operation: DatasetOperation,
    has_parent: bool,
    parent: dict[PartitionKey, LoadedMarketPartition],
    current: dict[PartitionKey, LoadedMarketPartition],
    changed: set[PartitionKey],
    trigger_batches: tuple[ManifestRef, ...],
) -> None:
    parent_keys = set(parent)
    current_keys = set(current)
    if parent_keys - current_keys:
        raise MarketTransitionIntegrityError("a market transition removed a parent partition")
    actual_changed = {
        key
        for key, loaded in current.items()
        if key not in parent or loaded.reference != parent[key].reference
    }
    if changed != actual_changed:
        raise MarketTransitionIntegrityError(
            "changed_partitions does not equal the physical parent/current map diff"
        )
    if not has_parent:
        if operation is not DatasetOperation.APPEND:
            raise MarketTransitionIntegrityError("only a root APPEND may omit a parent")
        if changed != current_keys:
            raise MarketTransitionIntegrityError(
                "a root APPEND must mark every physical partition as changed"
            )
    elif not changed:
        raise MarketTransitionIntegrityError("a child transition must not be a no-op")
    if operation is DatasetOperation.APPEND and changed & parent_keys:
        raise MarketTransitionIntegrityError("APPEND may only add new partitions")
    if operation is DatasetOperation.COMPACTION:
        if not has_parent:
            raise MarketTransitionIntegrityError("COMPACTION requires a parent")
        if trigger_batches:
            raise MarketTransitionIntegrityError("COMPACTION must not have trigger batches")
        if current_keys != parent_keys or not changed.issubset(parent_keys):
            raise MarketTransitionIntegrityError(
                "COMPACTION must preserve the parent partition key set"
            )
    elif not trigger_batches:
        raise MarketTransitionIntegrityError(
            "APPEND, UPSERT and CORRECTION require trigger batches"
        )


def _verified_batch_map(
    batches: tuple[VerifiedMarketTransitionBatch, ...],
    *,
    needed_keys: set[tuple[str, str]],
) -> dict[tuple[str, str], VerifiedMarketTransitionBatch]:
    collected: dict[tuple[str, str], VerifiedMarketTransitionBatch] = {}
    for evidence in batches:
        key = _reference_key(evidence.reference)
        if key not in needed_keys:
            continue
        if evidence.reference.sha256 != evidence.manifest.batch_version:
            raise MarketTransitionIntegrityError(
                "batch evidence reference does not equal its computed batch version"
            )
        existing = collected.get(key)
        if existing is not None and existing != evidence:
            raise MarketTransitionIntegrityError(
                "one exact batch reference resolved to conflicting verified evidence"
            )
        collected[key] = evidence

        source_refs = {
            _reference_key(item.source_manifest) for item in evidence.manifest.source_runs
        }
        bronze_refs = {_reference_key(item.reference) for item in evidence.bronze_results}
        if source_refs != bronze_refs:
            raise MarketTransitionIntegrityError(
                "verified Bronze results do not exactly cover batch source_runs"
            )
        bronze_by_ref = {_reference_key(item.reference): item for item in evidence.bronze_results}
        for source in evidence.manifest.source_runs:
            bronze = bronze_by_ref[_reference_key(source.source_manifest)]
            if bronze.source_lineage != source:
                raise MarketTransitionIntegrityError(
                    "verified Bronze lineage does not exactly match its batch owner"
                )
    missing = needed_keys - set(collected)
    if missing:
        raise MarketTransitionIntegrityError(
            "physical transition is missing verified batch/Bronze evidence"
        )
    return collected


def _verify_changed_applied_batches(
    *,
    operation: DatasetOperation,
    parent: Mapping[PartitionKey, LoadedMarketPartition],
    current: Mapping[PartitionKey, LoadedMarketPartition],
    changed: set[PartitionKey],
    trigger_batches: tuple[ManifestRef, ...],
    batch_by_key: Mapping[tuple[str, str], VerifiedMarketTransitionBatch],
) -> None:
    trigger_by_key = {_reference_key(reference): reference for reference in trigger_batches}
    for key in changed:
        inherited = () if key not in parent else parent[key].manifest.applied_batches
        expected = {_reference_key(reference): reference for reference in inherited}
        if operation is not DatasetOperation.COMPACTION:
            for trigger_key, trigger in trigger_by_key.items():
                if key in batch_by_key[trigger_key].manifest.scope.affected_partitions:
                    expected[trigger_key] = trigger
        expected_applied = tuple(
            expected[item] for item in sorted(expected, key=lambda item: item[0])
        )
        if current[key].manifest.applied_batches != expected_applied:
            if key not in parent:
                raise MarketTransitionIntegrityError(
                    "root/new partition applied_batches must exactly equal its in-scope "
                    "trigger batches"
                )
            raise MarketTransitionIntegrityError(
                "changed partition applied_batches must exactly preserve inherited lineage "
                "and add its in-scope trigger batches"
            )


def _require_unique_source_pair_owners(
    batches: Mapping[tuple[str, str], VerifiedMarketTransitionBatch],
) -> None:
    owners: dict[tuple[str, str], tuple[str, str]] = {}
    for batch_key, evidence in batches.items():
        for source in evidence.manifest.source_runs:
            pair = source.provider, source.run_id
            previous = owners.get(pair)
            if previous is not None and previous != batch_key:
                raise MarketTransitionIntegrityError(
                    "provider/run source pair is ambiguous across applied batches"
                )
            owners[pair] = batch_key


def _partition_source_owners(
    loaded: LoadedMarketPartition,
    *,
    batch_by_key: Mapping[tuple[str, str], VerifiedMarketTransitionBatch],
) -> dict[tuple[str, str], _RowOwner]:
    owners: dict[tuple[str, str], _RowOwner] = {}
    for reference in loaded.manifest.applied_batches:
        evidence = batch_by_key[_reference_key(reference)]
        bronze_by_ref = {_reference_key(item.reference): item for item in evidence.bronze_results}
        for source in evidence.manifest.source_runs:
            pair = source.provider, source.run_id
            if pair in owners:
                raise MarketTransitionIntegrityError(
                    "provider/run source pair is ambiguous within partition applied_batches"
                )
            owners[pair] = _RowOwner(
                batch=evidence,
                bronze=bronze_by_ref[_reference_key(source.source_manifest)],
            )
    return owners


def _verify_row_owner(
    *,
    row: dict[str, object],
    record: object,
    partition: PartitionKey,
    owners: Mapping[tuple[str, str], _RowOwner],
    spec: MarketDatasetSpec,
) -> _RowOwner:
    provider = row.get("provider")
    pit = row.get("pit")
    if not isinstance(provider, str) or not isinstance(pit, Mapping):
        raise MarketTransitionIntegrityError("canonical row has invalid provider/PIT lineage")
    run_id = pit.get("ingestion_run_id")
    if not isinstance(run_id, str):
        raise MarketTransitionIntegrityError("canonical row has an invalid PIT ingestion_run_id")
    owner = owners.get((provider, run_id))
    if owner is None:
        raise MarketTransitionIntegrityError(
            "physical row lineage is orphaned from partition applied_batches"
        )

    record_pit = getattr(record, "pit", None)
    if (
        record_pit is None
        or record_pit.provider != provider
        or record_pit.ingestion_run_id != run_id
    ):
        raise MarketTransitionIntegrityError(
            "canonical row provider and reconstructed PIT lineage are inconsistent"
        )
    if record_pit.observed_at != owner.bronze.manifest.observed_at:
        raise MarketTransitionIntegrityError(
            "row PIT observed_at does not equal its owning Bronze manifest observed_at"
        )
    if record_pit.ingested_at > owner.batch.manifest.created_at:
        raise MarketTransitionIntegrityError(
            "row PIT ingested_at is later than its owning batch created_at"
        )

    event_date = row.get(spec.date_column)
    if not isinstance(event_date, date):
        raise MarketTransitionIntegrityError("canonical row event date has an invalid type")
    scope = owner.batch.manifest.scope
    if not partition.contains(event_date):
        raise MarketTransitionIntegrityError("physical row date does not belong to its partition")
    if not (scope.start_date <= event_date <= scope.end_date):
        raise MarketTransitionIntegrityError("physical row date is outside its owner batch scope")
    if partition not in scope.affected_partitions:
        raise MarketTransitionIntegrityError("physical row partition is outside owner batch scope")
    symbol = row.get("symbol")
    if not isinstance(symbol, str):
        raise MarketTransitionIntegrityError("canonical row symbol has an invalid type")
    if not scope.full_expected_universe and symbol not in scope.symbols:
        raise MarketTransitionIntegrityError(
            "physical row symbol is outside its bounded owner batch scope"
        )
    return owner


def _rows_by_primary_key(
    loaded: LoadedMarketPartition,
    *,
    spec: MarketDatasetSpec,
) -> dict[tuple[object, ...], dict[str, object]]:
    return {_primary_key(row, spec=spec): row for row in loaded.table.to_pylist()}


def _primary_key(
    row: Mapping[str, object],
    *,
    spec: MarketDatasetSpec,
) -> tuple[object, ...]:
    return tuple(row[column] for column in spec.primary_key)


def _reference_key(reference: ManifestRef) -> tuple[str, str]:
    return reference.path, reference.sha256


__all__ = [
    "MarketTransitionIntegrityError",
    "VerifiedMarketTransitionBatch",
    "verify_market_transition",
]
