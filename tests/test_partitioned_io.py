from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.manifest import ManifestQualitySummary, sha256_bytes
from ashare_decision_engine.storage.partitioned_io import (
    PartitionedManifestIntegrityError,
    PartitionedManifestWriteConflictError,
    load_partitioned_manifest,
    resolve_manifest_ref,
    verify_dataset_commit_history,
    verify_dataset_commit_manifests,
    write_partitioned_manifest,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    BatchScope,
    DailyCompletenessEvidence,
    DatasetCommitManifest,
    DatasetOperation,
    ManifestRef,
    MarketReconciliationEvidence,
    ParquetFileRef,
    PartitionKey,
    PartitionManifest,
    PartitionRef,
    QualityEvidence,
    ReconciledBatchManifest,
    SourceRunLineage,
    canonical_json_bytes,
    dataset_content_hash,
)

_CREATED_AT = datetime(2026, 9, 2, 8, tzinfo=UTC)
_SCHEMA_FINGERPRINT = "b" * 64


def _expected_universe_snapshot(character: str = "6") -> ManifestRef:
    digest = character * 64
    return ManifestRef(
        path=(f"_metadata/expected-universe/snapshots/snapshot_sha256={digest}/snapshot.json"),
        sha256=digest,
    )


def _quality(
    row_count: int,
    *,
    dataset: DatasetName = DatasetName.DAILY_BAR,
    report_character: str = "a",
    status: QualityStatus = QualityStatus.GREEN,
    rejected_rows: int = 0,
) -> QualityEvidence:
    warning_count = 0
    error_count = 1 if status is QualityStatus.RED else 0
    return QualityEvidence(
        summary=ManifestQualitySummary(
            status=status,
            warning_count=warning_count,
            error_count=error_count,
            issue_codes=() if status is QualityStatus.GREEN else ("fixture.issue",),
        ),
        report=ManifestRef(
            path=(
                f"_metadata/dataset={dataset.value}/quality/"
                f"report_sha256={report_character * 64}/report.json"
            ),
            sha256=report_character * 64,
        ),
        expected_rows=row_count,
        observed_rows=row_count + rejected_rows,
        accepted_rows=row_count,
        rejected_rows=rejected_rows,
    )


def _batch(
    *,
    dataset: DatasetName = DatasetName.DAILY_BAR,
    table: str = "daily_bar",
    schema_version: str = "daily_bar.v1",
    normalizer_version: str = "daily_bar.normalizer.v1",
    fingerprint: str = _SCHEMA_FINGERPRINT,
    run_id: str = "run-primary",
    parent_dataset_version: str | None = None,
    month: int = 1,
    source_path: str | None = None,
    source_sha256: str = "c" * 64,
    quality_status: QualityStatus = QualityStatus.GREEN,
    accepted_rows: int = 2,
    rejected_rows: int = 0,
    full_expected_universe: bool = True,
    start_day: int = 2,
    end_day: int = 3,
    created_at: datetime = _CREATED_AT,
    code_commit: str = "commit-abc",
    config_hash: str = "config-abc",
) -> BatchManifest:
    resolved_source_path = source_path or (
        f"bronze/provider=fixture/dataset={dataset.value}/run_id={run_id}/manifest.json"
    )
    return BatchManifest(
        format_version="partitioned-batch-manifest.v2",
        dataset=dataset,
        table=table,
        schema_version=schema_version,
        normalizer_version=normalizer_version,
        canonical_schema_fingerprint=fingerprint,
        created_at=created_at,
        source_runs=(
            SourceRunLineage(
                run_id=run_id,
                provider="fixture",
                request_fingerprint="1" * 64,
                source_schema_fingerprint="2" * 64,
                source_manifest=ManifestRef(
                    path=resolved_source_path,
                    sha256=source_sha256,
                ),
            ),
        ),
        parent_dataset_version=parent_dataset_version,
        scope=BatchScope(
            start_date=date(2026, month, start_day),
            end_date=date(2026, month, end_day),
            affected_partitions=(PartitionKey(year=2026, month=month),),
            expected_universe_snapshot=(
                _expected_universe_snapshot() if full_expected_universe else None
            ),
            symbols=() if full_expected_universe else ("600000.SH",),
            full_expected_universe=full_expected_universe,
        ),
        quality=_quality(
            accepted_rows,
            dataset=dataset,
            report_character="3",
            status=quality_status,
            rejected_rows=rejected_rows,
        ),
        daily_completeness=(
            DailyCompletenessEvidence(
                format_version="daily-completeness-evidence.v1",
                policy_version="daily-market-completeness.v1",
                suspension_batch=ManifestRef(
                    path=(
                        "_metadata/dataset=suspension/batches/"
                        "run_id=suspension-primary/manifest.json"
                    ),
                    sha256="7" * 64,
                ),
            )
            if dataset is DatasetName.DAILY_BAR and full_expected_universe
            else None
        ),
        accepted_content_hash="e" * 64,
        code_commit=code_commit,
        config_hash=config_hash,
    )


def _reconciled_batch() -> ReconciledBatchManifest:
    normalizer = "tushare.daily.unadjusted.primary-all-in-scope.v1"
    base = _batch(normalizer_version=normalizer)
    artifact_sha256 = "9" * 64
    values = base.model_dump(mode="python")
    values.update(
        format_version="partitioned-batch-manifest.v3",
        source_runs=(
            SourceRunLineage(
                run_id="run-primary",
                provider="tushare",
                request_fingerprint="1" * 64,
                source_schema_fingerprint="2" * 64,
                source_manifest=ManifestRef(
                    path=(
                        "bronze/provider=tushare/dataset=daily_bar/run_id=run-primary/manifest.json"
                    ),
                    sha256="c" * 64,
                ),
            ),
            SourceRunLineage(
                run_id="run-secondary",
                provider="baostock",
                request_fingerprint="4" * 64,
                source_schema_fingerprint="5" * 64,
                source_manifest=ManifestRef(
                    path=(
                        "bronze/provider=baostock/dataset=daily_bar/"
                        "run_id=run-secondary/manifest.json"
                    ),
                    sha256="d" * 64,
                ),
            ),
        ),
        reconciliation=MarketReconciliationEvidence(
            format_version="market-reconciliation-evidence.v1",
            profile_version=("daily-bar.tushare-primary.baostock-crosscheck.primary-only.v1"),
            policy_version="daily-bar-reconciliation.tushare-baostock.v1",
            primary_run_id="run-primary",
            secondary_run_id="run-secondary",
            artifact=ManifestRef(
                path=(
                    "_metadata/dataset=daily_bar/reconciliations/"
                    "primary_run_id=run-primary/secondary_run_id=run-secondary/"
                    f"reconciliation_sha256={artifact_sha256}/reconciliation.json"
                ),
                sha256=artifact_sha256,
            ),
            accepted_content_hash=base.accepted_content_hash,
            primary_content_sha256="6" * 64,
            secondary_content_sha256="8" * 64,
            status=QualityStatus.GREEN,
        ),
    )
    return ReconciledBatchManifest.model_validate(values)


def _partition(
    batch_ref: ManifestRef,
    *,
    dataset: DatasetName = DatasetName.DAILY_BAR,
    table: str = "daily_bar",
    schema_version: str = "daily_bar.v1",
    normalizer_version: str = "daily_bar.normalizer.v1",
    fingerprint: str = _SCHEMA_FINGERPRINT,
    month: int = 1,
    content_hash: str = "9" * 64,
    row_count: int = 2,
    parent_partition_version: str | None = None,
    created_at: datetime = _CREATED_AT,
    code_commit: str = "commit-abc",
    config_hash: str = "config-abc",
    applied_batches: tuple[ManifestRef, ...] | None = None,
) -> PartitionManifest:
    return PartitionManifest(
        format_version="partition-manifest.v1",
        dataset=dataset,
        table=table,
        schema_version=schema_version,
        normalizer_version=normalizer_version,
        writer_version="parquet-writer.v1",
        canonical_schema_fingerprint=fingerprint,
        partition=PartitionKey(year=2026, month=month),
        partition_content_hash=content_hash,
        parent_partition_version=parent_partition_version,
        created_at=created_at,
        primary_key=("symbol", "trade_date", "provider"),
        sort_key=("trade_date", "symbol", "provider"),
        event_date_column="trade_date",
        row_count=row_count,
        min_date=date(2026, month, 2),
        max_date=date(2026, month, 3),
        files=(
            ParquetFileRef(
                path="part-00000.parquet",
                size_bytes=128,
                row_count=row_count,
                sha256="d" * 64,
            ),
        ),
        applied_batches=(batch_ref,) if applied_batches is None else applied_batches,
        quality=_quality(row_count, dataset=dataset, report_character="4"),
        code_commit=code_commit,
        config_hash=config_hash,
    )


def _partition_ref(
    partition: PartitionManifest,
    *,
    path_dataset: DatasetName = DatasetName.DAILY_BAR,
) -> PartitionRef:
    version = partition.partition_version
    return PartitionRef(
        partition=partition.partition,
        partition_version=version,
        partition_content_hash=partition.partition_content_hash,
        manifest=ManifestRef(
            path=(
                f"dataset={path_dataset.value}/year={partition.partition.year}/"
                f"month={partition.partition.month:02d}/partition_version={version}/"
                "partition-manifest.json"
            ),
            sha256=version,
        ),
        row_count=partition.row_count,
        min_date=partition.min_date,
        max_date=partition.max_date,
    )


def _parent_commit_ref(dataset_version: str) -> ManifestRef:
    return ManifestRef(
        path=(
            f"_metadata/dataset=daily_bar/commits/dataset_version={dataset_version}/manifest.json"
        ),
        sha256=dataset_version,
    )


def _commit(
    partition_ref: PartitionRef,
    trigger_ref: ManifestRef,
    *,
    schema_version: str = "daily_bar.v1",
    normalizer_version: str = "daily_bar.normalizer.v1",
    fingerprint: str = _SCHEMA_FINGERPRINT,
    operation: DatasetOperation = DatasetOperation.APPEND,
    parent_dataset_version: str | None = None,
    changed_partitions: tuple[PartitionKey, ...] | None = None,
    removed_partitions: tuple[PartitionKey, ...] = (),
) -> DatasetCommitManifest:
    partitions = (partition_ref,)
    changed = (partition_ref.partition,) if changed_partitions is None else changed_partitions
    return DatasetCommitManifest(
        format_version="dataset-commit-manifest.v1",
        partition_map_kind="FULL",
        dataset=DatasetName.DAILY_BAR,
        table="daily_bar",
        schema_version=schema_version,
        normalizer_version=normalizer_version,
        canonical_schema_fingerprint=fingerprint,
        operation=operation,
        parent_commit=(
            None if parent_dataset_version is None else _parent_commit_ref(parent_dataset_version)
        ),
        created_at=_CREATED_AT,
        trigger_batches=(trigger_ref,),
        changed_partitions=changed,
        removed_partitions=removed_partitions,
        partitions=partitions,
        dataset_content_hash=dataset_content_hash(
            dataset=DatasetName.DAILY_BAR,
            canonical_schema_fingerprint=fingerprint,
            partitions=partitions,
        ),
        total_row_count=partition_ref.row_count,
        min_date=partition_ref.min_date,
        max_date=partition_ref.max_date,
        quality=_quality(partition_ref.row_count, report_character="5"),
        code_commit="commit-abc",
        config_hash="config-abc",
    )


def _empty_commit(
    trigger_ref: ManifestRef,
    *,
    operation: DatasetOperation = DatasetOperation.APPEND,
    parent_dataset_version: str | None = None,
    removed_partitions: tuple[PartitionKey, ...] = (),
) -> DatasetCommitManifest:
    return DatasetCommitManifest(
        format_version="dataset-commit-manifest.v1",
        partition_map_kind="FULL",
        dataset=DatasetName.DAILY_BAR,
        table="daily_bar",
        schema_version="daily_bar.v1",
        normalizer_version="daily_bar.normalizer.v1",
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        operation=operation,
        parent_commit=(
            None if parent_dataset_version is None else _parent_commit_ref(parent_dataset_version)
        ),
        created_at=_CREATED_AT,
        trigger_batches=(trigger_ref,),
        changed_partitions=(),
        removed_partitions=removed_partitions,
        partitions=(),
        dataset_content_hash=dataset_content_hash(
            dataset=DatasetName.DAILY_BAR,
            canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
            partitions=(),
        ),
        total_row_count=0,
        min_date=None,
        max_date=None,
        quality=_quality(0, report_character="5"),
        code_commit="commit-abc",
        config_hash="config-abc",
    )


def _commit_map(
    partitions: tuple[PartitionRef, ...],
    *,
    trigger_batches: tuple[ManifestRef, ...],
    parent_commit: ManifestRef,
    operation: DatasetOperation,
    changed_partitions: tuple[PartitionKey, ...],
    removed_partitions: tuple[PartitionKey, ...] = (),
    created_at: datetime = _CREATED_AT,
    table: str = "daily_bar",
    code_commit: str = "commit-abc",
    config_hash: str = "config-abc",
) -> DatasetCommitManifest:
    total = sum(item.row_count for item in partitions)
    return DatasetCommitManifest(
        format_version="dataset-commit-manifest.v1",
        partition_map_kind="FULL",
        dataset=DatasetName.DAILY_BAR,
        table=table,
        schema_version="daily_bar.v1",
        normalizer_version="daily_bar.normalizer.v1",
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        operation=operation,
        parent_commit=parent_commit,
        created_at=created_at,
        trigger_batches=trigger_batches,
        changed_partitions=changed_partitions,
        removed_partitions=removed_partitions,
        partitions=partitions,
        dataset_content_hash=dataset_content_hash(
            dataset=DatasetName.DAILY_BAR,
            canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
            partitions=partitions,
        ),
        total_row_count=total,
        min_date=min((item.min_date for item in partitions), default=None),
        max_date=max((item.max_date for item in partitions), default=None),
        quality=_quality(total, report_character="5"),
        code_commit=code_commit,
        config_hash=config_hash,
    )


def _write_commit(root: Path, commit: DatasetCommitManifest) -> ManifestRef:
    path = (
        "_metadata/dataset=daily_bar/commits/"
        f"dataset_version={commit.dataset_version}/manifest.json"
    )
    return ManifestRef(path=path, sha256=_write_at(root, path, commit))


def _batch_path(dataset: DatasetName, run_id: str = "run-primary") -> str:
    return f"_metadata/dataset={dataset.value}/batches/run_id={run_id}/manifest.json"


def _write_at(root: Path, relative_path: str, manifest: object) -> str:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    assert isinstance(manifest, (BatchManifest, PartitionManifest, DatasetCommitManifest))
    return write_partitioned_manifest(path, manifest)


@dataclass(frozen=True)
class _Graph:
    root: Path
    batch: BatchManifest
    batch_ref: ManifestRef
    partition: PartitionManifest
    partition_ref: PartitionRef
    commit: DatasetCommitManifest
    commit_ref: ManifestRef


def _write_graph(root: Path) -> _Graph:
    root.mkdir()
    batch = _batch()
    batch_path = _batch_path(batch.dataset)
    batch_ref = ManifestRef(
        path=batch_path,
        sha256=_write_at(root, batch_path, batch),
    )
    partition = _partition(batch_ref)
    partition_ref = _partition_ref(partition)
    _write_at(root, partition_ref.manifest.path, partition)
    commit = _commit(partition_ref, batch_ref)
    commit_path = (
        "_metadata/dataset=daily_bar/commits/"
        f"dataset_version={commit.dataset_version}/manifest.json"
    )
    commit_ref = ManifestRef(
        path=commit_path,
        sha256=_write_at(root, commit_path, commit),
    )
    return _Graph(
        root=root,
        batch=batch,
        batch_ref=batch_ref,
        partition=partition,
        partition_ref=partition_ref,
        commit=commit,
        commit_ref=commit_ref,
    )


def _write_reconciled_graph(
    root: Path,
    *,
    commit_path: str | None = None,
) -> _Graph:
    root.mkdir()
    batch = _reconciled_batch()
    batch_path = _batch_path(batch.dataset)
    batch_ref = ManifestRef(
        path=batch_path,
        sha256=_write_at(root, batch_path, batch),
    )
    partition = _partition(
        batch_ref,
        normalizer_version=batch.normalizer_version,
    )
    partition_ref = _partition_ref(partition)
    _write_at(root, partition_ref.manifest.path, partition)
    commit = _commit(
        partition_ref,
        batch_ref,
        normalizer_version=batch.normalizer_version,
    )
    resolved_commit_path = commit_path or (
        "_metadata/dataset=daily_bar/commits/"
        f"dataset_version={commit.dataset_version}/manifest.json"
    )
    commit_ref = ManifestRef(
        path=resolved_commit_path,
        sha256=_write_at(root, resolved_commit_path, commit),
    )
    return _Graph(
        root=root,
        batch=batch,
        batch_ref=batch_ref,
        partition=partition,
        partition_ref=partition_ref,
        commit=commit,
        commit_ref=commit_ref,
    )


def test_atomic_immutable_write_is_exactly_idempotent_and_conflict_safe(tmp_path: Path) -> None:
    target = tmp_path / "manifest.json"
    batch = _batch()

    digest = write_partitioned_manifest(target, batch)
    original_stat = target.stat()
    assert target.read_bytes() == canonical_json_bytes(batch)
    assert digest == sha256_bytes(target.read_bytes())

    assert write_partitioned_manifest(target, batch) == digest
    repeated_stat = target.stat()
    assert (repeated_stat.st_ino, repeated_stat.st_mtime_ns) == (
        original_stat.st_ino,
        original_stat.st_mtime_ns,
    )
    with pytest.raises(PartitionedManifestWriteConflictError, match="different bytes"):
        write_partitioned_manifest(target, _batch(run_id="run-other"))
    assert target.read_bytes() == canonical_json_bytes(batch)
    assert not tuple(tmp_path.glob(".manifest.json.*.tmp"))


def test_write_refuses_missing_or_symlinked_parent_without_side_effects(tmp_path: Path) -> None:
    missing_target = tmp_path / "missing" / "manifest.json"
    with pytest.raises(PartitionedManifestIntegrityError, match="does not exist"):
        write_partitioned_manifest(missing_target, _batch())
    assert not missing_target.parent.exists()

    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(outside, target_is_directory=True)
    linked_target = linked / "created-by-mistake" / "manifest.json"
    with pytest.raises(PartitionedManifestIntegrityError, match="symbolic link"):
        write_partitioned_manifest(linked_target, _batch())
    assert not (outside / "created-by-mistake").exists()

    real_target = tmp_path / "real.json"
    real_payload = b"existing-content"
    real_target.write_bytes(real_payload)
    target_link = tmp_path / "target-link.json"
    target_link.symlink_to(real_target)
    with pytest.raises(PartitionedManifestWriteConflictError, match="unsafe"):
        write_partitioned_manifest(target_link, _batch())
    assert real_target.read_bytes() == real_payload


def test_load_hashes_before_strict_versioned_type_dispatch(tmp_path: Path) -> None:
    batch = _batch()
    target = tmp_path / "batch.json"
    digest = write_partitioned_manifest(target, batch)

    loaded = load_partitioned_manifest(
        target,
        expected_sha256=digest,
        expected_type=BatchManifest,
    )
    assert loaded.manifest == batch
    assert loaded.sha256 == digest
    with pytest.raises(PartitionedManifestIntegrityError, match="checksum"):
        load_partitioned_manifest(target, expected_sha256="0" * 64)
    with pytest.raises(PartitionedManifestIntegrityError, match="type mismatch"):
        load_partitioned_manifest(
            target,
            expected_sha256=digest,
            expected_type=PartitionManifest,
        )

    invalid = tmp_path / "invalid.json"
    invalid.write_bytes(b"not-json")
    with pytest.raises(PartitionedManifestIntegrityError, match="checksum"):
        load_partitioned_manifest(invalid, expected_sha256="0" * 64)


def test_v2_batch_canonical_hash_remains_a_golden_compatibility_boundary() -> None:
    batch = _batch()
    payload = canonical_json_bytes(batch)

    assert batch.batch_version == (
        "1b3dc5317162f9beaef42a200889b4905daf9374f4f304304e59030a0e7f63f1"
    )
    assert sha256_bytes(payload) == batch.batch_version
    assert b'"format_version":"partitioned-batch-manifest.v2"' in payload
    assert b'"reconciliation"' not in payload


def test_v3_dispatch_is_batch_compatible_but_cannot_downgrade_to_v2(
    tmp_path: Path,
) -> None:
    v2 = _batch()
    v3 = _reconciled_batch()
    v2_path = tmp_path / "batch-v2.json"
    v3_path = tmp_path / "batch-v3.json"
    v2_digest = write_partitioned_manifest(v2_path, v2)
    v3_digest = write_partitioned_manifest(v3_path, v3)

    loaded_as_batch = load_partitioned_manifest(
        v3_path,
        expected_sha256=v3_digest,
        expected_type=BatchManifest,
    )
    loaded_as_v3 = load_partitioned_manifest(
        v3_path,
        expected_sha256=v3_digest,
        expected_type=ReconciledBatchManifest,
    )

    assert loaded_as_batch.manifest == v3
    assert type(loaded_as_batch.manifest) is ReconciledBatchManifest
    assert loaded_as_v3.manifest == v3
    with pytest.raises(PartitionedManifestIntegrityError, match="type mismatch"):
        load_partitioned_manifest(
            v2_path,
            expected_sha256=v2_digest,
            expected_type=ReconciledBatchManifest,
        )

    forged_raw = json.loads(canonical_json_bytes(v2))
    forged_raw["format_version"] = "partitioned-batch-manifest.v3"
    forged_payload = json.dumps(
        forged_raw,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    forged_path = tmp_path / "v2-shaped-as-v3.json"
    forged_path.write_bytes(forged_payload)
    with pytest.raises(PartitionedManifestIntegrityError, match="contract validation"):
        load_partitioned_manifest(
            forged_path,
            expected_sha256=sha256_bytes(forged_payload),
            expected_type=BatchManifest,
        )


def test_legacy_batch_v1_is_not_silently_parsed_as_v2(tmp_path: Path) -> None:
    payload = canonical_json_bytes(_batch()).replace(
        b'"partitioned-batch-manifest.v2"',
        b'"partitioned-batch-manifest.v1"',
        1,
    )
    target = tmp_path / "legacy-v1.json"
    target.write_bytes(payload)

    with pytest.raises(PartitionedManifestIntegrityError, match="unknown"):
        load_partitioned_manifest(target, expected_sha256=sha256_bytes(payload))


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"[]", "must be an object"),
        (b'{"format_version":"unknown.v1"}', "unknown"),
        (
            b'{"format_version":"partitioned-batch-manifest.v2",'
            b'"format_version":"partitioned-batch-manifest.v2"}',
            "duplicate JSON key",
        ),
        (b'{"format_version":"partitioned-batch-manifest.v2","x":NaN}', "non-finite"),
    ],
)
def test_load_rejects_non_object_unknown_duplicate_and_nan_json(
    tmp_path: Path,
    payload: bytes,
    message: str,
) -> None:
    target = tmp_path / "unsafe.json"
    target.write_bytes(payload)
    with pytest.raises(PartitionedManifestIntegrityError, match=message):
        load_partitioned_manifest(target, expected_sha256=sha256_bytes(payload))


@pytest.mark.parametrize("mutation", ["extra", "coercion"])
def test_load_rejects_extra_fields_and_json_coercion(tmp_path: Path, mutation: str) -> None:
    raw = json.loads(canonical_json_bytes(_batch()))
    if mutation == "extra":
        raw["unexpected"] = True
    else:
        raw["quality"]["observed_rows"] = "2"
    payload = json.dumps(
        raw,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    target = tmp_path / f"{mutation}.json"
    target.write_bytes(payload)
    with pytest.raises(PartitionedManifestIntegrityError, match="contract validation"):
        load_partitioned_manifest(target, expected_sha256=sha256_bytes(payload))


def test_load_rejects_noncanonical_and_symbolic_link_bytes(tmp_path: Path) -> None:
    canonical = canonical_json_bytes(_batch())
    noncanonical = canonical + b"\n"
    target = tmp_path / "noncanonical.json"
    target.write_bytes(noncanonical)
    with pytest.raises(PartitionedManifestIntegrityError, match="canonical JSON"):
        load_partitioned_manifest(target, expected_sha256=sha256_bytes(noncanonical))

    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(PartitionedManifestIntegrityError, match="symbolic link"):
        load_partitioned_manifest(link, expected_sha256=sha256_bytes(noncanonical))


def test_root_relative_resolver_rejects_escape_and_symlink_components(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    safe = ManifestRef(path="nested/manifest.json", sha256="a" * 64)
    assert resolve_manifest_ref(root, safe) == root / "nested/manifest.json"

    escaped = ManifestRef.model_construct(path="../outside.json", sha256="a" * 64)
    with pytest.raises(PartitionedManifestIntegrityError, match="root-relative"):
        resolve_manifest_ref(root, escaped)

    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "nested").symlink_to(outside, target_is_directory=True)
    with pytest.raises(PartitionedManifestIntegrityError, match="symbolic link"):
        resolve_manifest_ref(root, safe)

    root_link = tmp_path / "lake-link"
    root_link.symlink_to(root, target_is_directory=True)
    with pytest.raises(PartitionedManifestIntegrityError, match="symbolic link"):
        resolve_manifest_ref(root_link, safe)


def test_recursive_verifier_checks_json_graph_and_exposes_unverified_boundaries(
    tmp_path: Path,
) -> None:
    graph = _write_graph(tmp_path / "lake")

    verified = verify_dataset_commit_manifests(graph.root, graph.commit_ref)

    assert verified.commit.manifest == graph.commit
    assert tuple(item.manifest for item in verified.partitions) == (graph.partition,)
    assert tuple(item.manifest for item in verified.batches) == (graph.batch,)
    assert verified.unverified_bronze_source_manifests == (
        graph.batch.source_runs[0].source_manifest,
    )
    assert verified.unverified_expected_universe_snapshots == (
        graph.batch.scope.expected_universe_snapshot,
    )
    assert verified.unverified_daily_completeness_batches == (
        graph.batch.daily_completeness.suspension_batch,
    )
    assert verified.unverified_quality_report_manifests == tuple(
        sorted(
            (
                graph.batch.quality.report,
                graph.partition.quality.report,
                graph.commit.quality.report,
            ),
            key=lambda item: item.path,
        )
    )
    assert verified.unverified_parquet_files[0].reference == graph.partition.files[0]
    assert not (graph.root / graph.batch.source_runs[0].source_manifest.path).exists()
    assert all(
        not (graph.root / report.path).exists()
        for report in verified.unverified_quality_report_manifests
    )
    assert all(
        not (graph.root / snapshot.path).exists()
        for snapshot in verified.unverified_expected_universe_snapshots
    )
    assert (
        not (graph.root / graph.partition_ref.manifest.path)
        .parent.joinpath(graph.partition.files[0].path)
        .exists()
    )


def test_recursive_verifier_dispatches_v3_and_exposes_reconciliation_artifact(
    tmp_path: Path,
) -> None:
    graph = _write_reconciled_graph(tmp_path / "reconciled")
    batch = graph.batch
    assert isinstance(batch, ReconciledBatchManifest)

    verified = verify_dataset_commit_manifests(graph.root, graph.commit_ref)

    loaded_batch = verified.batches[0].manifest
    assert type(loaded_batch) is ReconciledBatchManifest
    assert loaded_batch == batch
    assert verified.unverified_market_reconciliation_artifacts == (batch.reconciliation.artifact,)
    assert verified.unverified_bronze_source_manifests == tuple(
        sorted(
            (source.source_manifest for source in batch.source_runs),
            key=lambda reference: reference.path,
        )
    )
    assert not (graph.root / batch.reconciliation.artifact.path).exists()


def test_reconciliation_artifact_participates_in_low_level_graph_path_conflicts(
    tmp_path: Path,
) -> None:
    artifact_path = _reconciled_batch().reconciliation.artifact.path
    graph = _write_reconciled_graph(
        tmp_path / "conflict",
        commit_path=artifact_path,
    )
    assert graph.commit_ref.sha256 != graph.batch.reconciliation.artifact.sha256

    with pytest.raises(PartitionedManifestIntegrityError, match="conflicting SHA-256"):
        verify_dataset_commit_manifests(graph.root, graph.commit_ref)


def test_recursive_verifier_supports_initial_empty_and_removal_only_commits(
    tmp_path: Path,
) -> None:
    initial_root = tmp_path / "initial-empty"
    initial_root.mkdir()
    empty_batch = _batch(accepted_rows=0)
    empty_batch_path = _batch_path(empty_batch.dataset)
    empty_batch_ref = ManifestRef(
        path=empty_batch_path,
        sha256=_write_at(initial_root, empty_batch_path, empty_batch),
    )
    initial_commit = _empty_commit(empty_batch_ref)
    initial_path = f"_metadata/commit-{initial_commit.dataset_version}.json"
    initial_ref = ManifestRef(
        path=initial_path,
        sha256=_write_at(initial_root, initial_path, initial_commit),
    )

    initial_verified = verify_dataset_commit_manifests(initial_root, initial_ref)
    assert initial_verified.partitions == ()
    assert tuple(item.manifest for item in initial_verified.batches) == (empty_batch,)

    removal_root = tmp_path / "removal-only"
    removal_root.mkdir()
    removal_batch = _batch(accepted_rows=0, parent_dataset_version="9" * 64)
    removal_batch_path = _batch_path(removal_batch.dataset)
    removal_batch_ref = ManifestRef(
        path=removal_batch_path,
        sha256=_write_at(removal_root, removal_batch_path, removal_batch),
    )
    removed = (PartitionKey(year=2026, month=1),)
    removal_commit = _empty_commit(
        removal_batch_ref,
        operation=DatasetOperation.CORRECTION,
        parent_dataset_version="9" * 64,
        removed_partitions=removed,
    )
    removal_path = f"_metadata/commit-{removal_commit.dataset_version}.json"
    removal_ref = ManifestRef(
        path=removal_path,
        sha256=_write_at(removal_root, removal_path, removal_commit),
    )

    removal_verified = verify_dataset_commit_manifests(removal_root, removal_ref)
    assert removal_verified.commit.manifest == removal_commit
    assert removal_commit.removed_partitions == removed
    assert removal_verified.partitions == ()


def test_recursive_verifier_rejects_unsafe_ownerless_and_red_trigger_batches(
    tmp_path: Path,
) -> None:
    for case, batch in (
        ("rejected", _batch(accepted_rows=0, rejected_rows=1)),
        ("accepted", _batch(accepted_rows=1)),
    ):
        root = tmp_path / case
        root.mkdir()
        batch_path = _batch_path(batch.dataset)
        batch_ref = ManifestRef(
            path=batch_path,
            sha256=_write_at(root, batch_path, batch),
        )
        commit = _empty_commit(batch_ref)
        commit_path = f"_metadata/commit-{commit.dataset_version}.json"
        commit_ref = ManifestRef(
            path=commit_path,
            sha256=_write_at(root, commit_path, commit),
        )
        with pytest.raises(PartitionedManifestIntegrityError, match="zero-row result"):
            verify_dataset_commit_manifests(root, commit_ref)

    red_root = tmp_path / "red"
    red_root.mkdir()
    red_batch = _batch(quality_status=QualityStatus.RED)
    red_batch_path = _batch_path(red_batch.dataset)
    red_batch_ref = ManifestRef(
        path=red_batch_path,
        sha256=_write_at(red_root, red_batch_path, red_batch),
    )
    red_partition = _partition(red_batch_ref)
    red_partition_ref = _partition_ref(red_partition)
    _write_at(red_root, red_partition_ref.manifest.path, red_partition)
    red_commit = _commit(red_partition_ref, red_batch_ref)
    red_commit_path = f"_metadata/commit-{red_commit.dataset_version}.json"
    red_commit_ref = ManifestRef(
        path=red_commit_path,
        sha256=_write_at(red_root, red_commit_path, red_commit),
    )
    with pytest.raises(PartitionedManifestIntegrityError, match="RED-quality"):
        verify_dataset_commit_manifests(red_root, red_commit_ref)

    uncovered_root = tmp_path / "uncovered-removal"
    uncovered_root.mkdir()
    january_batch = _batch(
        accepted_rows=0,
        month=1,
        parent_dataset_version="9" * 64,
    )
    january_path = _batch_path(january_batch.dataset)
    january_ref = ManifestRef(
        path=january_path,
        sha256=_write_at(uncovered_root, january_path, january_batch),
    )
    uncovered_commit = _empty_commit(
        january_ref,
        operation=DatasetOperation.CORRECTION,
        parent_dataset_version="9" * 64,
        removed_partitions=(PartitionKey(year=2026, month=2),),
    )
    uncovered_path = f"_metadata/commit-{uncovered_commit.dataset_version}.json"
    uncovered_ref = ManifestRef(
        path=uncovered_path,
        sha256=_write_at(uncovered_root, uncovered_path, uncovered_commit),
    )
    with pytest.raises(PartitionedManifestIntegrityError, match="not consumed"):
        verify_dataset_commit_manifests(uncovered_root, uncovered_ref)


def test_recursive_verifier_rejects_quality_report_path_hash_conflict(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    graph = _write_graph(root)
    conflicting_path = graph.commit.quality.report.path
    conflicting_ref = ManifestRef(
        path=conflicting_path,
        sha256=_write_at(root, conflicting_path, graph.commit),
    )

    with pytest.raises(PartitionedManifestIntegrityError, match="conflicting SHA-256"):
        verify_dataset_commit_manifests(root, conflicting_ref)


def test_recursive_verifier_detects_tampered_child_bytes_and_reference_hash(
    tmp_path: Path,
) -> None:
    graph = _write_graph(tmp_path / "lake")
    partition_path = graph.root / graph.partition_ref.manifest.path
    partition_path.write_bytes(partition_path.read_bytes() + b"\n")
    with pytest.raises(PartitionedManifestIntegrityError, match="checksum"):
        verify_dataset_commit_manifests(graph.root, graph.commit_ref)

    wrong_commit_ref = ManifestRef(path=graph.commit_ref.path, sha256="0" * 64)
    with pytest.raises(PartitionedManifestIntegrityError, match="checksum"):
        verify_dataset_commit_manifests(graph.root, wrong_commit_ref)

    partition_path.write_bytes(canonical_json_bytes(graph.partition))
    conflicting_batch_ref = ManifestRef(path=graph.batch_ref.path, sha256="7" * 64)
    conflicting_commit = _commit(graph.partition_ref, conflicting_batch_ref)
    conflicting_path = f"_metadata/commit-{conflicting_commit.dataset_version}.json"
    conflicting_ref = ManifestRef(
        path=conflicting_path,
        sha256=_write_at(graph.root, conflicting_path, conflicting_commit),
    )
    with pytest.raises(PartitionedManifestIntegrityError, match="conflicting SHA-256"):
        verify_dataset_commit_manifests(graph.root, conflicting_ref)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("table", "other_table"),
        ("schema_version", "daily_bar.v2"),
        ("normalizer_version", "daily_bar.normalizer.v2"),
        ("canonical_schema_fingerprint", "e" * 64),
        ("code_commit", "commit-other"),
        ("config_hash", "config-other"),
    ],
)
def test_recursive_verifier_rejects_partition_identity_cross_splicing(
    tmp_path: Path,
    field: str,
    value: str,
) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    batch = _batch()
    batch_path = _batch_path(batch.dataset)
    batch_ref = ManifestRef(path=batch_path, sha256=_write_at(root, batch_path, batch))
    values = {
        "table": "daily_bar",
        "schema_version": "daily_bar.v1",
        "normalizer_version": "daily_bar.normalizer.v1",
        "fingerprint": _SCHEMA_FINGERPRINT,
        "code_commit": "commit-abc",
        "config_hash": "config-abc",
    }
    values[field if field != "canonical_schema_fingerprint" else "fingerprint"] = value
    partition = _partition(batch_ref, **values)
    partition_ref = _partition_ref(partition)
    _write_at(root, partition_ref.manifest.path, partition)
    commit = _commit(partition_ref, batch_ref)
    commit_path = f"_metadata/commit-{commit.dataset_version}.json"
    commit_ref = ManifestRef(path=commit_path, sha256=_write_at(root, commit_path, commit))

    with pytest.raises(PartitionedManifestIntegrityError, match=r"identity|mismatch"):
        verify_dataset_commit_manifests(root, commit_ref)


def test_recursive_verifier_rejects_cross_dataset_partition(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    trigger = _batch()
    trigger_path = _batch_path(trigger.dataset)
    trigger_ref = ManifestRef(
        path=trigger_path,
        sha256=_write_at(root, trigger_path, trigger),
    )
    indicator_batch = _batch(
        dataset=DatasetName.DAILY_INDICATOR,
        table="daily_indicator",
        schema_version="daily_indicator.v1",
        normalizer_version="daily_indicator.normalizer.v1",
        run_id="run-indicator",
    )
    indicator_path = _batch_path(indicator_batch.dataset, "run-indicator")
    indicator_ref = ManifestRef(
        path=indicator_path,
        sha256=_write_at(root, indicator_path, indicator_batch),
    )
    partition = _partition(
        indicator_ref,
        dataset=DatasetName.DAILY_INDICATOR,
        table="daily_indicator",
        schema_version="daily_indicator.v1",
        normalizer_version="daily_indicator.normalizer.v1",
    )
    partition_ref = _partition_ref(partition, path_dataset=DatasetName.DAILY_BAR)
    _write_at(root, partition_ref.manifest.path, partition)
    commit = _commit(partition_ref, trigger_ref)
    commit_path = f"_metadata/commit-{commit.dataset_version}.json"
    commit_ref = ManifestRef(path=commit_path, sha256=_write_at(root, commit_path, commit))

    with pytest.raises(PartitionedManifestIntegrityError, match=r"identity|mismatch"):
        verify_dataset_commit_manifests(root, commit_ref)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("partition_content_hash", "8" * 64),
        ("row_count", 3),
        ("min_date", date(2026, 1, 1)),
    ],
)
def test_recursive_verifier_rejects_partition_ref_content_row_and_date_mismatch(
    tmp_path: Path,
    field: str,
    replacement: object,
) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    batch = _batch()
    batch_path = _batch_path(batch.dataset)
    batch_ref = ManifestRef(path=batch_path, sha256=_write_at(root, batch_path, batch))
    partition = _partition(batch_ref)
    original_ref = _partition_ref(partition)
    ref_values = original_ref.model_dump(mode="python")
    ref_values[field] = replacement
    partition_ref = PartitionRef.model_validate(ref_values)
    _write_at(root, partition_ref.manifest.path, partition)
    commit = _commit(partition_ref, batch_ref)
    commit_path = f"_metadata/commit-{commit.dataset_version}.json"
    commit_ref = ManifestRef(path=commit_path, sha256=_write_at(root, commit_path, commit))

    with pytest.raises(PartitionedManifestIntegrityError, match="content/row/date"):
        verify_dataset_commit_manifests(root, commit_ref)


def test_recursive_verifier_rejects_partition_key_and_exact_version_mismatch(
    tmp_path: Path,
) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    batch = _batch()
    batch_path = _batch_path(batch.dataset)
    batch_ref = ManifestRef(path=batch_path, sha256=_write_at(root, batch_path, batch))
    january = _partition(batch_ref)
    january_version = january.partition_version
    february_ref = PartitionRef(
        partition=PartitionKey(year=2026, month=2),
        partition_version=january_version,
        partition_content_hash=january.partition_content_hash,
        manifest=ManifestRef(
            path=(
                "dataset=daily_bar/year=2026/month=02/"
                f"partition_version={january_version}/partition-manifest.json"
            ),
            sha256=january_version,
        ),
        row_count=january.row_count,
        min_date=date(2026, 2, 2),
        max_date=date(2026, 2, 3),
    )
    _write_at(root, february_ref.manifest.path, january)
    commit = _commit(february_ref, batch_ref)
    commit_path = f"_metadata/commit-{commit.dataset_version}.json"
    commit_ref = ManifestRef(path=commit_path, sha256=_write_at(root, commit_path, commit))
    with pytest.raises(PartitionedManifestIntegrityError, match="partition/content/row/date"):
        verify_dataset_commit_manifests(root, commit_ref)

    wrong_version = "0" * 64
    wrong_ref = PartitionRef(
        partition=january.partition,
        partition_version=wrong_version,
        partition_content_hash=january.partition_content_hash,
        manifest=ManifestRef(
            path=(
                "dataset=daily_bar/year=2026/month=01/"
                f"partition_version={wrong_version}/partition-manifest.json"
            ),
            sha256=wrong_version,
        ),
        row_count=january.row_count,
        min_date=january.min_date,
        max_date=january.max_date,
    )
    _write_at(root, wrong_ref.manifest.path, january)
    wrong_commit = _commit(wrong_ref, batch_ref)
    wrong_commit_path = f"_metadata/commit-{wrong_commit.dataset_version}.json"
    wrong_commit_ref = ManifestRef(
        path=wrong_commit_path,
        sha256=_write_at(root, wrong_commit_path, wrong_commit),
    )
    with pytest.raises(PartitionedManifestIntegrityError, match="checksum"):
        verify_dataset_commit_manifests(root, wrong_commit_ref)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", "daily_bar.v2"),
        ("code_commit", "commit-other"),
        ("config_hash", "config-other"),
    ],
)
def test_recursive_verifier_rejects_batch_identity(
    tmp_path: Path,
    field: str,
    value: str,
) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    batch_values = {
        "schema_version": "daily_bar.v1",
        "code_commit": "commit-abc",
        "config_hash": "config-abc",
    }
    batch_values[field] = value
    wrong_batch = _batch(**batch_values)
    wrong_path = _batch_path(wrong_batch.dataset)
    wrong_ref = ManifestRef(path=wrong_path, sha256=_write_at(root, wrong_path, wrong_batch))
    partition = _partition(wrong_ref)
    partition_ref = _partition_ref(partition)
    _write_at(root, partition_ref.manifest.path, partition)
    commit = _commit(partition_ref, wrong_ref)
    commit_path = f"_metadata/commit-{commit.dataset_version}.json"
    commit_ref = ManifestRef(path=commit_path, sha256=_write_at(root, commit_path, commit))
    with pytest.raises(PartitionedManifestIntegrityError, match=r"batch .*mismatch"):
        verify_dataset_commit_manifests(root, commit_ref)


def test_recursive_verifier_rejects_applied_scope_parent_and_unconsumed_trigger(
    tmp_path: Path,
) -> None:
    scope_root = tmp_path / "scope-lake"
    scope_root.mkdir()
    february_batch = _batch(month=2)
    february_path = _batch_path(february_batch.dataset)
    february_ref = ManifestRef(
        path=february_path,
        sha256=_write_at(scope_root, february_path, february_batch),
    )
    january_partition = _partition(february_ref)
    january_ref = _partition_ref(january_partition)
    _write_at(scope_root, january_ref.manifest.path, january_partition)
    scope_commit = _commit(january_ref, february_ref)
    scope_commit_path = f"_metadata/commit-{scope_commit.dataset_version}.json"
    scope_commit_ref = ManifestRef(
        path=scope_commit_path,
        sha256=_write_at(scope_root, scope_commit_path, scope_commit),
    )
    with pytest.raises(PartitionedManifestIntegrityError, match="scope"):
        verify_dataset_commit_manifests(scope_root, scope_commit_ref)

    parent_root = tmp_path / "parent-lake"
    parent_root.mkdir()
    parent_batch = _batch(parent_dataset_version="f" * 64)
    parent_path = _batch_path(parent_batch.dataset)
    parent_ref = ManifestRef(
        path=parent_path,
        sha256=_write_at(parent_root, parent_path, parent_batch),
    )
    parent_partition = _partition(parent_ref)
    parent_partition_ref = _partition_ref(parent_partition)
    _write_at(parent_root, parent_partition_ref.manifest.path, parent_partition)
    parent_commit = _commit(parent_partition_ref, parent_ref)
    parent_commit_path = f"_metadata/commit-{parent_commit.dataset_version}.json"
    parent_commit_ref = ManifestRef(
        path=parent_commit_path,
        sha256=_write_at(parent_root, parent_commit_path, parent_commit),
    )
    with pytest.raises(PartitionedManifestIntegrityError, match="parent_dataset_version"):
        verify_dataset_commit_manifests(parent_root, parent_commit_ref)

    trigger_root = tmp_path / "trigger-lake"
    trigger_root.mkdir()
    applied_batch = _batch(run_id="run-applied")
    applied_path = _batch_path(applied_batch.dataset, "run-applied")
    applied_ref = ManifestRef(
        path=applied_path,
        sha256=_write_at(trigger_root, applied_path, applied_batch),
    )
    trigger_batch = _batch(run_id="run-trigger")
    trigger_path = _batch_path(trigger_batch.dataset, "run-trigger")
    trigger_ref = ManifestRef(
        path=trigger_path,
        sha256=_write_at(trigger_root, trigger_path, trigger_batch),
    )
    trigger_partition = _partition(applied_ref)
    trigger_partition_ref = _partition_ref(trigger_partition)
    _write_at(trigger_root, trigger_partition_ref.manifest.path, trigger_partition)
    trigger_commit = _commit(trigger_partition_ref, trigger_ref)
    trigger_commit_path = f"_metadata/commit-{trigger_commit.dataset_version}.json"
    trigger_commit_ref = ManifestRef(
        path=trigger_commit_path,
        sha256=_write_at(trigger_root, trigger_commit_path, trigger_commit),
    )
    with pytest.raises(PartitionedManifestIntegrityError, match="not consumed"):
        verify_dataset_commit_manifests(trigger_root, trigger_commit_ref)


def test_manifest_ref_contract_rejects_path_escape_before_io(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match=r"relative|normalized"):
        ManifestRef(path="../manifest.json", sha256="a" * 64)
    assert not (tmp_path.parent / "manifest.json").exists()


def test_history_verifier_accepts_three_generations_and_exact_full_map_diffs(
    tmp_path: Path,
) -> None:
    root = tmp_path / "history"
    root.mkdir()
    root_batch = _batch(run_id="run-root")
    root_batch_path = _batch_path(root_batch.dataset, "run-root")
    root_batch_ref = ManifestRef(
        path=root_batch_path,
        sha256=_write_at(root, root_batch_path, root_batch),
    )
    january = _partition(root_batch_ref, content_hash="1" * 64)
    january_ref = _partition_ref(january)
    _write_at(root, january_ref.manifest.path, january)
    root_commit = _commit(january_ref, root_batch_ref)
    root_ref = _write_commit(root, root_commit)

    append_batch = _batch(
        run_id="run-append",
        month=2,
        parent_dataset_version=root_ref.sha256,
        code_commit="commit-append",
        config_hash="config-append",
    )
    append_batch_path = _batch_path(append_batch.dataset, "run-append")
    append_batch_ref = ManifestRef(
        path=append_batch_path,
        sha256=_write_at(root, append_batch_path, append_batch),
    )
    february = _partition(
        append_batch_ref,
        month=2,
        content_hash="2" * 64,
        created_at=_CREATED_AT + timedelta(days=1),
        code_commit="commit-append",
        config_hash="config-append",
    )
    february_ref = _partition_ref(february)
    _write_at(root, february_ref.manifest.path, february)
    append_commit = _commit_map(
        (january_ref, february_ref),
        trigger_batches=(append_batch_ref,),
        parent_commit=root_ref,
        operation=DatasetOperation.APPEND,
        changed_partitions=(february.partition,),
        created_at=_CREATED_AT + timedelta(days=1),
        code_commit="commit-append",
        config_hash="config-append",
    )
    append_ref = _write_commit(root, append_commit)

    correction_batch = _batch(
        run_id="run-correction",
        parent_dataset_version=append_ref.sha256,
        created_at=_CREATED_AT + timedelta(days=1),
        code_commit="commit-correction",
        config_hash="config-correction",
    )
    correction_batch_path = _batch_path(correction_batch.dataset, "run-correction")
    correction_batch_ref = ManifestRef(
        path=correction_batch_path,
        sha256=_write_at(root, correction_batch_path, correction_batch),
    )
    corrected_january = _partition(
        correction_batch_ref,
        content_hash="3" * 64,
        parent_partition_version=january_ref.partition_version,
        created_at=_CREATED_AT + timedelta(days=2),
        code_commit="commit-correction",
        config_hash="config-correction",
        applied_batches=tuple(
            sorted(
                (root_batch_ref, correction_batch_ref),
                key=lambda reference: reference.path,
            )
        ),
    )
    corrected_january_ref = _partition_ref(corrected_january)
    _write_at(root, corrected_january_ref.manifest.path, corrected_january)
    correction_commit = _commit_map(
        (corrected_january_ref, february_ref),
        trigger_batches=(correction_batch_ref,),
        parent_commit=append_ref,
        operation=DatasetOperation.CORRECTION,
        changed_partitions=(corrected_january.partition,),
        created_at=_CREATED_AT + timedelta(days=2),
        code_commit="commit-correction",
        config_hash="config-correction",
    )
    correction_ref = _write_commit(root, correction_commit)

    verified = verify_dataset_commit_history(root, correction_ref)
    assert tuple(item.commit.sha256 for item in verified.generations) == (
        correction_commit.dataset_version,
        append_commit.dataset_version,
        root_commit.dataset_version,
    )


def test_history_verifier_rejects_false_removal_broken_parent_and_time_regression(
    tmp_path: Path,
) -> None:
    root = tmp_path / "history"
    root.mkdir()
    root_batch = _batch(run_id="run-root")
    root_batch_path = _batch_path(root_batch.dataset, "run-root")
    root_batch_ref = ManifestRef(
        path=root_batch_path,
        sha256=_write_at(root, root_batch_path, root_batch),
    )
    january = _partition(root_batch_ref)
    january_ref = _partition_ref(january)
    _write_at(root, january_ref.manifest.path, january)
    root_commit = _commit(january_ref, root_batch_ref)
    root_ref = _write_commit(root, root_commit)

    removal_batch = _batch(
        run_id="run-false-removal",
        month=3,
        accepted_rows=0,
        parent_dataset_version=root_ref.sha256,
    )
    removal_batch_path = _batch_path(removal_batch.dataset, "run-false-removal")
    removal_batch_ref = ManifestRef(
        path=removal_batch_path,
        sha256=_write_at(root, removal_batch_path, removal_batch),
    )
    false_removal = _commit_map(
        (january_ref,),
        trigger_batches=(removal_batch_ref,),
        parent_commit=root_ref,
        operation=DatasetOperation.CORRECTION,
        changed_partitions=(),
        removed_partitions=(PartitionKey(year=2026, month=3),),
        created_at=_CREATED_AT + timedelta(days=1),
    )
    false_removal_ref = _write_commit(root, false_removal)
    with pytest.raises(PartitionedManifestIntegrityError, match="removed_partitions"):
        verify_dataset_commit_history(root, false_removal_ref)

    bounded_batch = _batch(
        run_id="run-bounded-removal",
        accepted_rows=0,
        full_expected_universe=False,
        parent_dataset_version=root_ref.sha256,
    )
    bounded_batch_path = _batch_path(bounded_batch.dataset, "run-bounded-removal")
    bounded_batch_ref = ManifestRef(
        path=bounded_batch_path,
        sha256=_write_at(root, bounded_batch_path, bounded_batch),
    )
    bounded_removal = _empty_commit(
        bounded_batch_ref,
        operation=DatasetOperation.CORRECTION,
        parent_dataset_version=root_ref.sha256,
        removed_partitions=(january.partition,),
    )
    bounded_removal_ref = _write_commit(root, bounded_removal)
    with pytest.raises(PartitionedManifestIntegrityError, match="full-universe"):
        verify_dataset_commit_history(root, bounded_removal_ref)

    partial_batch = _batch(
        run_id="run-partial-removal",
        accepted_rows=0,
        start_day=2,
        end_day=2,
        parent_dataset_version=root_ref.sha256,
    )
    partial_batch_path = _batch_path(partial_batch.dataset, "run-partial-removal")
    partial_batch_ref = ManifestRef(
        path=partial_batch_path,
        sha256=_write_at(root, partial_batch_path, partial_batch),
    )
    partial_removal = _empty_commit(
        partial_batch_ref,
        operation=DatasetOperation.CORRECTION,
        parent_dataset_version=root_ref.sha256,
        removed_partitions=(january.partition,),
    )
    partial_removal_ref = _write_commit(root, partial_removal)
    with pytest.raises(PartitionedManifestIntegrityError, match="complete parent date bounds"):
        verify_dataset_commit_history(root, partial_removal_ref)

    full_removal_batch = _batch(
        run_id="run-full-removal",
        accepted_rows=0,
        parent_dataset_version=root_ref.sha256,
    )
    full_removal_batch_path = _batch_path(
        full_removal_batch.dataset,
        "run-full-removal",
    )
    full_removal_batch_ref = ManifestRef(
        path=full_removal_batch_path,
        sha256=_write_at(root, full_removal_batch_path, full_removal_batch),
    )
    full_removal = _empty_commit(
        full_removal_batch_ref,
        operation=DatasetOperation.CORRECTION,
        parent_dataset_version=root_ref.sha256,
        removed_partitions=(january.partition,),
    )
    full_removal_ref = _write_commit(root, full_removal)
    with pytest.raises(PartitionedManifestIntegrityError, match="per-session evidence"):
        verify_dataset_commit_history(root, full_removal_ref)

    broken_parent = _parent_commit_ref("0" * 64)
    broken_batch = _batch(
        run_id="run-broken",
        parent_dataset_version=broken_parent.sha256,
    )
    broken_batch_path = _batch_path(broken_batch.dataset, "run-broken")
    broken_batch_ref = ManifestRef(
        path=broken_batch_path,
        sha256=_write_at(root, broken_batch_path, broken_batch),
    )
    broken_partition = _partition(
        broken_batch_ref,
        content_hash="7" * 64,
        parent_partition_version=january_ref.partition_version,
    )
    broken_partition_ref = _partition_ref(broken_partition)
    _write_at(root, broken_partition_ref.manifest.path, broken_partition)
    broken_commit = _commit_map(
        (broken_partition_ref,),
        trigger_batches=(broken_batch_ref,),
        parent_commit=broken_parent,
        operation=DatasetOperation.CORRECTION,
        changed_partitions=(broken_partition.partition,),
    )
    broken_ref = _write_commit(root, broken_commit)
    with pytest.raises(PartitionedManifestIntegrityError, match="does not exist"):
        verify_dataset_commit_history(root, broken_ref)

    time_batch = _batch(
        run_id="run-time",
        parent_dataset_version=root_ref.sha256,
        created_at=_CREATED_AT - timedelta(days=2),
    )
    time_batch_path = _batch_path(time_batch.dataset, "run-time")
    time_batch_ref = ManifestRef(
        path=time_batch_path,
        sha256=_write_at(root, time_batch_path, time_batch),
    )
    time_partition = _partition(
        time_batch_ref,
        content_hash="8" * 64,
        parent_partition_version=january_ref.partition_version,
        created_at=_CREATED_AT - timedelta(days=1),
    )
    time_partition_ref = _partition_ref(time_partition)
    _write_at(root, time_partition_ref.manifest.path, time_partition)
    time_commit = _commit_map(
        (time_partition_ref,),
        trigger_batches=(time_batch_ref,),
        parent_commit=root_ref,
        operation=DatasetOperation.CORRECTION,
        changed_partitions=(time_partition.partition,),
        created_at=_CREATED_AT - timedelta(days=1),
    )
    time_ref = _write_commit(root, time_commit)
    with pytest.raises(PartitionedManifestIntegrityError, match="cannot precede"):
        verify_dataset_commit_history(root, time_ref)


def test_history_verifier_enforces_compaction_append_and_identity_invariants(
    tmp_path: Path,
) -> None:
    root = tmp_path / "history"
    root.mkdir()
    root_batch = _batch(run_id="run-root")
    root_batch_path = _batch_path(root_batch.dataset, "run-root")
    root_batch_ref = ManifestRef(
        path=root_batch_path,
        sha256=_write_at(root, root_batch_path, root_batch),
    )
    january = _partition(root_batch_ref, content_hash="1" * 64)
    january_ref = _partition_ref(january)
    _write_at(root, january_ref.manifest.path, january)
    root_commit = _commit(january_ref, root_batch_ref)
    root_ref = _write_commit(root, root_commit)

    compacted = _partition(
        root_batch_ref,
        content_hash=january.partition_content_hash,
        parent_partition_version=january_ref.partition_version,
        created_at=_CREATED_AT + timedelta(days=1),
    )
    compacted_ref = _partition_ref(compacted)
    _write_at(root, compacted_ref.manifest.path, compacted)
    compaction_commit = _commit_map(
        (compacted_ref,),
        trigger_batches=(),
        parent_commit=root_ref,
        operation=DatasetOperation.COMPACTION,
        changed_partitions=(compacted.partition,),
        created_at=_CREATED_AT + timedelta(days=1),
    )
    compaction_ref = _write_commit(root, compaction_commit)
    assert len(verify_dataset_commit_history(root, compaction_ref).generations) == 2

    bad_compacted = _partition(
        root_batch_ref,
        content_hash="2" * 64,
        parent_partition_version=january_ref.partition_version,
        created_at=_CREATED_AT + timedelta(days=1),
    )
    bad_compacted_ref = _partition_ref(bad_compacted)
    _write_at(root, bad_compacted_ref.manifest.path, bad_compacted)
    bad_compaction = _commit_map(
        (bad_compacted_ref,),
        trigger_batches=(),
        parent_commit=root_ref,
        operation=DatasetOperation.COMPACTION,
        changed_partitions=(bad_compacted.partition,),
        created_at=_CREATED_AT + timedelta(days=1),
    )
    bad_compaction_ref = _write_commit(root, bad_compaction)
    with pytest.raises(PartitionedManifestIntegrityError, match="COMPACTION"):
        verify_dataset_commit_history(root, bad_compaction_ref)

    rogue_batch = _batch(run_id="run-rogue")
    rogue_batch_path = _batch_path(rogue_batch.dataset, "run-rogue")
    rogue_batch_ref = ManifestRef(
        path=rogue_batch_path,
        sha256=_write_at(root, rogue_batch_path, rogue_batch),
    )
    rogue_compacted = _partition(
        rogue_batch_ref,
        content_hash=january.partition_content_hash,
        parent_partition_version=january_ref.partition_version,
        created_at=_CREATED_AT + timedelta(days=1),
    )
    rogue_compacted_ref = _partition_ref(rogue_compacted)
    _write_at(root, rogue_compacted_ref.manifest.path, rogue_compacted)
    rogue_compaction = _commit_map(
        (rogue_compacted_ref,),
        trigger_batches=(),
        parent_commit=root_ref,
        operation=DatasetOperation.COMPACTION,
        changed_partitions=(rogue_compacted.partition,),
        created_at=_CREATED_AT + timedelta(days=1),
    )
    rogue_compaction_ref = _write_commit(root, rogue_compaction)
    with pytest.raises(PartitionedManifestIntegrityError, match="lineage"):
        verify_dataset_commit_history(root, rogue_compaction_ref)

    append_batch = _batch(
        run_id="run-shrink",
        parent_dataset_version=root_ref.sha256,
    )
    append_batch_path = _batch_path(append_batch.dataset, "run-shrink")
    append_batch_ref = ManifestRef(
        path=append_batch_path,
        sha256=_write_at(root, append_batch_path, append_batch),
    )
    shrunken = _partition(
        append_batch_ref,
        content_hash="3" * 64,
        parent_partition_version=january_ref.partition_version,
        created_at=_CREATED_AT + timedelta(days=1),
        applied_batches=tuple(
            sorted((root_batch_ref, append_batch_ref), key=lambda item: item.path)
        ),
    )
    shrunken_ref = _partition_ref(shrunken)
    _write_at(root, shrunken_ref.manifest.path, shrunken)
    shrinking_append = _commit_map(
        (shrunken_ref,),
        trigger_batches=(append_batch_ref,),
        parent_commit=root_ref,
        operation=DatasetOperation.APPEND,
        changed_partitions=(shrunken.partition,),
        created_at=_CREATED_AT + timedelta(days=1),
    )
    shrinking_ref = _write_commit(root, shrinking_append)
    with pytest.raises(PartitionedManifestIntegrityError, match="only add"):
        verify_dataset_commit_history(root, shrinking_ref)

    upsert_commit = _commit_map(
        (shrunken_ref,),
        trigger_batches=(append_batch_ref,),
        parent_commit=root_ref,
        operation=DatasetOperation.UPSERT,
        changed_partitions=(shrunken.partition,),
        created_at=_CREATED_AT + timedelta(days=1),
    )
    upsert_ref = _write_commit(root, upsert_commit)
    assert len(verify_dataset_commit_history(root, upsert_ref).generations) == 2

    identity_batch = _batch(
        run_id="run-identity",
        table="other_table",
        parent_dataset_version=root_ref.sha256,
    )
    identity_batch_path = _batch_path(identity_batch.dataset, "run-identity")
    identity_batch_ref = ManifestRef(
        path=identity_batch_path,
        sha256=_write_at(root, identity_batch_path, identity_batch),
    )
    identity_partition = _partition(
        identity_batch_ref,
        table="other_table",
        content_hash="4" * 64,
        parent_partition_version=january_ref.partition_version,
    )
    identity_partition_ref = _partition_ref(identity_partition)
    _write_at(root, identity_partition_ref.manifest.path, identity_partition)
    identity_commit = _commit_map(
        (identity_partition_ref,),
        trigger_batches=(identity_batch_ref,),
        parent_commit=root_ref,
        operation=DatasetOperation.CORRECTION,
        changed_partitions=(identity_partition.partition,),
        table="other_table",
        created_at=_CREATED_AT + timedelta(days=1),
    )
    identity_ref = _write_commit(root, identity_commit)
    with pytest.raises(PartitionedManifestIntegrityError, match="parent/child"):
        verify_dataset_commit_history(root, identity_ref)


def test_graph_time_causality_and_history_head_canonical_path_are_fail_closed(
    tmp_path: Path,
) -> None:
    future_batch_root = tmp_path / "future-batch"
    future_batch_root.mkdir()
    future_batch = _batch(created_at=_CREATED_AT + timedelta(days=1))
    future_batch_path = _batch_path(future_batch.dataset)
    future_batch_ref = ManifestRef(
        path=future_batch_path,
        sha256=_write_at(future_batch_root, future_batch_path, future_batch),
    )
    partition = _partition(future_batch_ref)
    partition_ref = _partition_ref(partition)
    _write_at(future_batch_root, partition_ref.manifest.path, partition)
    commit = _commit(partition_ref, future_batch_ref)
    commit_ref = _write_commit(future_batch_root, commit)
    with pytest.raises(PartitionedManifestIntegrityError, match=r"applied batch|trigger batch"):
        verify_dataset_commit_manifests(future_batch_root, commit_ref)

    future_partition_root = tmp_path / "future-partition"
    future_partition_root.mkdir()
    batch = _batch()
    batch_path = _batch_path(batch.dataset)
    batch_ref = ManifestRef(
        path=batch_path,
        sha256=_write_at(future_partition_root, batch_path, batch),
    )
    future_partition = _partition(
        batch_ref,
        created_at=_CREATED_AT + timedelta(days=1),
    )
    future_partition_ref = _partition_ref(future_partition)
    _write_at(future_partition_root, future_partition_ref.manifest.path, future_partition)
    future_commit = _commit(future_partition_ref, batch_ref)
    future_commit_ref = _write_commit(future_partition_root, future_commit)
    with pytest.raises(PartitionedManifestIntegrityError, match="partition manifest"):
        verify_dataset_commit_manifests(future_partition_root, future_commit_ref)

    alias_root = tmp_path / "alias"
    alias_root.mkdir()
    alias_batch = _batch()
    alias_batch_path = _batch_path(alias_batch.dataset)
    alias_batch_ref = ManifestRef(
        path=alias_batch_path,
        sha256=_write_at(alias_root, alias_batch_path, alias_batch),
    )
    alias_partition = _partition(alias_batch_ref)
    alias_partition_ref = _partition_ref(alias_partition)
    _write_at(alias_root, alias_partition_ref.manifest.path, alias_partition)
    alias_commit = _commit(alias_partition_ref, alias_batch_ref)
    alias_path = "aliases/head.json"
    alias_ref = ManifestRef(
        path=alias_path,
        sha256=_write_at(alias_root, alias_path, alias_commit),
    )
    with pytest.raises(PartitionedManifestIntegrityError, match="canonical dataset/version"):
        verify_dataset_commit_history(alias_root, alias_ref)
