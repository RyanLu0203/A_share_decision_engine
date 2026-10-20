from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from pydantic import BaseModel, ValidationError

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.manifest import ManifestQualitySummary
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
    deterministic_manifest_hash,
)

_CREATED_AT = datetime(2026, 9, 2, 8, tzinfo=UTC)
_SCHEMA_FINGERPRINT = "b" * 64
_REQUEST_FINGERPRINT = "1" * 64
_SOURCE_SCHEMA_FINGERPRINT = "2" * 64


def _expected_universe_snapshot(character: str = "6") -> ManifestRef:
    digest = character * 64
    return ManifestRef(
        path=(f"_metadata/expected-universe/snapshots/snapshot_sha256={digest}/snapshot.json"),
        sha256=digest,
    )


def _quality(
    row_count: int,
    *,
    status: QualityStatus = QualityStatus.GREEN,
    dataset: DatasetName = DatasetName.DAILY_BAR,
    report_character: str = "a",
) -> QualityEvidence:
    warning_count = 1 if status is QualityStatus.AMBER else 0
    error_count = 1 if status is QualityStatus.RED else 0
    issue_codes = () if status is QualityStatus.GREEN else ("fixture.issue",)
    return QualityEvidence(
        summary=ManifestQualitySummary(
            status=status,
            warning_count=warning_count,
            error_count=error_count,
            issue_codes=issue_codes,
        ),
        report=ManifestRef(
            path=(
                f"_metadata/dataset={dataset.value}/quality/"
                f"report_sha256={report_character * 64}/report.json"
            ),
            sha256=report_character * 64,
        ),
        expected_rows=row_count,
        observed_rows=row_count,
        accepted_rows=row_count,
        rejected_rows=0,
    )


def _source_run(
    run_id: str,
    *,
    provider: str = "fixture",
    dataset: DatasetName = DatasetName.DAILY_BAR,
    request_fingerprint: str = _REQUEST_FINGERPRINT,
    source_schema_fingerprint: str = _SOURCE_SCHEMA_FINGERPRINT,
    source_sha256: str = "c" * 64,
) -> SourceRunLineage:
    return SourceRunLineage(
        run_id=run_id,
        provider=provider,
        request_fingerprint=request_fingerprint,
        source_schema_fingerprint=source_schema_fingerprint,
        source_manifest=ManifestRef(
            path=(
                f"bronze/provider={provider}/dataset={dataset.value}/run_id={run_id}/manifest.json"
            ),
            sha256=source_sha256,
        ),
    )


def _batch(*, created_at: datetime = _CREATED_AT) -> BatchManifest:
    return BatchManifest(
        format_version="partitioned-batch-manifest.v2",
        dataset=DatasetName.DAILY_BAR,
        table="daily_bar",
        schema_version="daily_bar.v1",
        normalizer_version="daily_bar.normalizer.v1",
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        created_at=created_at,
        source_runs=(_source_run("run-primary"),),
        parent_dataset_version=None,
        scope=BatchScope(
            start_date=date(2026, 1, 2),
            end_date=date(2026, 2, 3),
            affected_partitions=(
                PartitionKey(year=2026, month=1),
                PartitionKey(year=2026, month=2),
            ),
            expected_universe_snapshot=_expected_universe_snapshot(),
            symbols=(),
            full_expected_universe=True,
        ),
        quality=_quality(4, report_character="3"),
        daily_completeness=DailyCompletenessEvidence(
            format_version="daily-completeness-evidence.v1",
            policy_version="daily-market-completeness.v1",
            suspension_batch=ManifestRef(
                path=(
                    "_metadata/dataset=suspension/batches/run_id=suspension-primary/manifest.json"
                ),
                sha256="7" * 64,
            ),
        ),
        accepted_content_hash="e" * 64,
        code_commit="commit-abc",
        config_hash="config-abc",
    )


def _reconciled_batch() -> ReconciledBatchManifest:
    base = _batch()
    artifact_sha256 = "9" * 64
    values = base.model_dump(mode="python")
    values.update(
        format_version="partitioned-batch-manifest.v3",
        normalizer_version="tushare.daily.unadjusted.primary-all-in-scope.v1",
        source_runs=(
            _source_run(
                "run-primary",
                provider="tushare",
                source_sha256="c" * 64,
            ),
            _source_run(
                "run-secondary",
                provider="baostock",
                request_fingerprint="4" * 64,
                source_schema_fingerprint="5" * 64,
                source_sha256="d" * 64,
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
            accepted_content_hash="e" * 64,
            primary_content_sha256="e" * 64,
            secondary_content_sha256="f" * 64,
            status=QualityStatus.GREEN,
        ),
    )
    return ReconciledBatchManifest.model_validate(values)


def _partition(
    *,
    month: int,
    content_character: str,
    created_at: datetime = _CREATED_AT,
) -> PartitionManifest:
    start = date(2026, month, 2)
    end = date(2026, month, 3)
    return PartitionManifest(
        format_version="partition-manifest.v1",
        dataset=DatasetName.DAILY_BAR,
        table="daily_bar",
        schema_version="daily_bar.v1",
        normalizer_version="daily_bar.normalizer.v1",
        writer_version="parquet-writer.v1",
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        partition=PartitionKey(year=2026, month=month),
        partition_content_hash=content_character * 64,
        parent_partition_version=None,
        created_at=created_at,
        primary_key=("symbol", "trade_date", "provider"),
        sort_key=("trade_date", "symbol", "provider"),
        event_date_column="trade_date",
        row_count=2,
        min_date=start,
        max_date=end,
        files=(
            ParquetFileRef(
                path="part-00000.parquet",
                size_bytes=128,
                row_count=2,
                sha256=("d" if month == 1 else "e") * 64,
            ),
        ),
        applied_batches=(
            ManifestRef(
                path="_metadata/dataset=daily_bar/batches/run_id=run-primary/manifest.json",
                sha256="f" * 64,
            ),
        ),
        quality=_quality(2, report_character="4"),
        code_commit="commit-abc",
        config_hash="config-abc",
    )


def _partition_ref(partition: PartitionManifest) -> PartitionRef:
    version = partition.partition_version
    return PartitionRef(
        partition=partition.partition,
        partition_version=version,
        partition_content_hash=partition.partition_content_hash,
        manifest=ManifestRef(
            path=(
                f"dataset=daily_bar/year={partition.partition.year}/"
                f"month={partition.partition.month:02d}/"
                f"partition_version={version}/partition-manifest.json"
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
    partitions: tuple[PartitionRef, ...],
    *,
    operation: DatasetOperation = DatasetOperation.APPEND,
    parent_dataset_version: str | None = None,
    trigger_batches: tuple[ManifestRef, ...] | None = None,
    changed_partitions: tuple[PartitionKey, ...] | None = None,
    removed_partitions: tuple[PartitionKey, ...] = (),
) -> DatasetCommitManifest:
    batches = (
        (
            ManifestRef(
                path="_metadata/dataset=daily_bar/batches/run_id=run-primary/manifest.json",
                sha256="f" * 64,
            ),
        )
        if trigger_batches is None
        else trigger_batches
    )
    changed = (
        tuple(item.partition for item in partitions)
        if changed_partitions is None
        else changed_partitions
    )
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
        trigger_batches=batches,
        changed_partitions=changed,
        removed_partitions=removed_partitions,
        partitions=partitions,
        dataset_content_hash=dataset_content_hash(
            dataset=DatasetName.DAILY_BAR,
            canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
            partitions=partitions,
        ),
        total_row_count=sum(item.row_count for item in partitions),
        min_date=min((item.min_date for item in partitions), default=None),
        max_date=max((item.max_date for item in partitions), default=None),
        quality=_quality(sum(item.row_count for item in partitions), report_character="5"),
        code_commit="commit-abc",
        config_hash="config-abc",
    )


def _revalidate[ModelT: BaseModel](model: ModelT, **updates: object) -> ModelT:
    values = model.model_dump(mode="python")
    values.update(updates)
    return model.__class__.model_validate(values)


def test_batch_manifest_is_strict_frozen_and_hashes_canonical_utc_bytes() -> None:
    batch = _batch()
    same_in_shanghai = _batch(
        created_at=datetime(2026, 9, 2, 16, tzinfo=timezone(timedelta(hours=8)))
    )

    assert batch == same_in_shanghai
    assert canonical_json_bytes(batch) == canonical_json_bytes(same_in_shanghai)
    assert batch.batch_version == deterministic_manifest_hash(batch)
    assert len(batch.batch_version) == 64
    assert _revalidate(batch, accepted_content_hash="f" * 64).batch_version != batch.batch_version
    assert json.loads(canonical_json_bytes(batch))["created_at"].endswith("Z")
    assert BatchManifest.model_validate_json(canonical_json_bytes(batch)) == batch
    with pytest.raises(ValidationError, match="frozen"):
        batch.table = "changed"
    values = batch.model_dump(mode="python")
    values["unexpected"] = True
    with pytest.raises(ValidationError, match="Extra inputs"):
        BatchManifest.model_validate(values)


def test_reconciled_batch_v3_is_distinct_and_v2_bytes_remain_unchanged() -> None:
    v2 = _batch()
    v3 = _reconciled_batch()

    assert "reconciliation" not in json.loads(canonical_json_bytes(v2))
    assert json.loads(canonical_json_bytes(v3))["format_version"] == (
        "partitioned-batch-manifest.v3"
    )
    assert ReconciledBatchManifest.model_validate_json(canonical_json_bytes(v3)) == v3
    base_values = v3.model_dump(mode="python")
    base_values.pop("reconciliation")
    with pytest.raises(ValidationError, match="BatchManifest requires"):
        BatchManifest.model_validate(base_values)
    with pytest.raises(ValidationError, match="ReconciledBatchManifest requires"):
        _revalidate(v3, format_version="partitioned-batch-manifest.v2")


def test_reconciled_batch_v3_rejects_cross_spliced_evidence() -> None:
    batch = _reconciled_batch()

    with pytest.raises(ValidationError, match="provided by tushare"):
        _revalidate(
            batch,
            source_runs=(
                _source_run("run-primary", provider="baostock"),
                batch.source_runs[1],
            ),
        )
    with pytest.raises(ValidationError, match="bind both runs"):
        _revalidate(
            batch.reconciliation,
            artifact=ManifestRef(
                path=(
                    "_metadata/dataset=daily_bar/reconciliations/"
                    "primary_run_id=run-secondary/secondary_run_id=run-primary/"
                    f"reconciliation_sha256={'9' * 64}/reconciliation.json"
                ),
                sha256="9" * 64,
            ),
        )

    with pytest.raises(ValidationError, match="provided by baostock"):
        _revalidate(
            batch,
            source_runs=(
                batch.source_runs[0],
                _source_run("run-secondary", provider="tushare"),
            ),
        )
    with pytest.raises(ValidationError, match="exactly cover"):
        _revalidate(
            batch,
            source_runs=(
                batch.source_runs[0],
                _source_run("run-tertiary", provider="baostock"),
            ),
        )
    with pytest.raises(ValidationError, match="must differ"):
        _revalidate(
            batch.reconciliation,
            secondary_run_id=batch.reconciliation.primary_run_id,
        )


def test_reconciled_batch_v3_binds_arrow_hash_and_status_without_crossing_hash_domains() -> None:
    batch = _reconciled_batch()

    mismatched_arrow = _revalidate(
        batch.reconciliation,
        accepted_content_hash="8" * 64,
    )
    with pytest.raises(ValidationError, match="batch Arrow content hash"):
        _revalidate(batch, reconciliation=mismatched_arrow)

    independent_domains = _revalidate(
        batch.reconciliation,
        primary_content_sha256="1" * 64,
        secondary_content_sha256="2" * 64,
    )
    assert _revalidate(batch, reconciliation=independent_domains).reconciliation == (
        independent_domains
    )

    amber_evidence = _revalidate(
        batch.reconciliation,
        status=QualityStatus.AMBER,
    )
    with pytest.raises(ValidationError, match="cannot be hidden"):
        _revalidate(batch, reconciliation=amber_evidence)
    assert (
        _revalidate(
            batch,
            reconciliation=amber_evidence,
            quality=_quality(4, status=QualityStatus.AMBER, report_character="3"),
        ).quality.summary.status
        is QualityStatus.AMBER
    )


def test_daily_completeness_evidence_is_required_only_for_full_universe_bars() -> None:
    batch = _batch()
    assert batch.daily_completeness is not None
    assert batch.daily_completeness.policy_version == "daily-market-completeness.v1"

    with pytest.raises(ValidationError, match="requires daily completeness"):
        _revalidate(batch, daily_completeness=None)
    with pytest.raises(ValidationError, match="canonical suspension primary-run path"):
        _revalidate(
            batch.daily_completeness,
            suspension_batch=ManifestRef(
                path="_metadata/dataset=daily_bar/batches/run_id=x/manifest.json",
                sha256="7" * 64,
            ),
        )
    with pytest.raises(ValidationError, match="canonical suspension primary-run path"):
        _revalidate(
            batch.daily_completeness,
            suspension_batch=ManifestRef(
                path=("_metadata/dataset=suspension/batches/run_id=unsafe run/manifest.json"),
                sha256="7" * 64,
            ),
        )

    bounded_scope = BatchScope(
        start_date=date(2026, 1, 2),
        end_date=date(2026, 2, 3),
        affected_partitions=(
            PartitionKey(year=2026, month=1),
            PartitionKey(year=2026, month=2),
        ),
        expected_universe_snapshot=None,
        symbols=("600000.SH",),
        full_expected_universe=False,
    )
    with pytest.raises(ValidationError, match="forbidden"):
        _revalidate(batch, scope=bounded_scope)


def test_strict_contracts_reject_python_coercion_but_accept_json_temporals() -> None:
    batch = _batch()
    scope_values = batch.scope.model_dump(mode="python")
    scope_values["full_expected_universe"] = 1
    with pytest.raises(ValidationError, match="valid boolean"):
        BatchScope.model_validate(scope_values)

    with pytest.raises(ValidationError, match="valid integer"):
        PartitionKey.model_validate({"year": "2026", "month": 1})
    with pytest.raises(ValidationError, match="valid integer"):
        _revalidate(batch.quality, observed_rows="4")
    with pytest.raises(ValidationError, match="match pattern"):
        _revalidate(
            batch,
            source_runs=(_source_run("run-primary", request_fingerprint="not-a-sha256"),),
        )
    with pytest.raises(ValidationError, match="match pattern"):
        _source_run("Unsafe Run")
    assert _revalidate(
        batch,
        source_runs=(_source_run("Provider:Run.2026-09-02"),),
    ).source_runs[0].run_id == ("Provider:Run.2026-09-02")

    json_values = json.loads(canonical_json_bytes(batch))
    replayed = BatchManifest.model_validate_json(json.dumps(json_values))
    assert replayed.created_at == _CREATED_AT
    assert replayed.scope.start_date == date(2026, 1, 2)
    values = batch.model_dump(mode="python")
    values.pop("created_at")
    with pytest.raises(ValidationError, match="Field required"):
        BatchManifest.model_validate(values)
    values = batch.model_dump(mode="python")
    values.pop("accepted_content_hash")
    with pytest.raises(ValidationError, match="Field required"):
        BatchManifest.model_validate(values)
    with pytest.raises(ValidationError, match="match pattern"):
        _revalidate(batch, accepted_content_hash="E" * 64)


@pytest.mark.parametrize(
    "unsafe_path",
    ["../manifest.json", "/tmp/manifest.json", "nested/../../x.json", "C:\\x.json"],
)
def test_all_references_reject_unsafe_paths(unsafe_path: str) -> None:
    with pytest.raises(ValidationError, match=r"relative|POSIX"):
        ManifestRef(path=unsafe_path, sha256="a" * 64)

    parquet_path = unsafe_path.removesuffix(".json") + ".parquet"
    with pytest.raises(ValidationError, match=r"relative|POSIX"):
        ParquetFileRef(
            path=parquet_path,
            size_bytes=1,
            row_count=1,
            sha256="a" * 64,
        )


def test_batch_scope_and_lineage_must_be_complete_ordered_and_consistent() -> None:
    batch = _batch()
    with pytest.raises(ValidationError, match="complete ordered month range"):
        _revalidate(
            batch.scope,
            affected_partitions=(PartitionKey(year=2026, month=1),),
        )
    with pytest.raises(ValidationError, match="ordered and unique"):
        _revalidate(
            batch,
            source_runs=(
                _source_run("run-zeta", provider="zeta"),
                _source_run("run-alpha", provider="alpha"),
            ),
        )
    with pytest.raises(ValidationError, match="must not also enumerate symbols"):
        _revalidate(batch.scope, symbols=("600000.SH",))
    with pytest.raises(ValidationError, match="requires an expected-universe"):
        _revalidate(batch.scope, expected_universe_snapshot=None)
    with pytest.raises(ValidationError, match="must not bind"):
        _revalidate(
            batch.scope,
            full_expected_universe=False,
            symbols=("600000.SH",),
        )
    with pytest.raises(ValidationError, match="canonical and content-addressed"):
        _revalidate(
            batch.scope,
            expected_universe_snapshot=ManifestRef(
                path="_metadata/expected-universe/snapshots/wrong/snapshot.json",
                sha256="6" * 64,
            ),
        )
    with pytest.raises(ValidationError, match="must equal observed_rows"):
        _revalidate(batch.quality, accepted_rows=3)


def test_structured_source_runs_bind_each_provider_request_schema_and_bronze_ref() -> None:
    batch = _batch()
    alpha = _source_run(
        "run-alpha",
        provider="alpha",
        request_fingerprint="3" * 64,
        source_schema_fingerprint="4" * 64,
        source_sha256="5" * 64,
    )
    zeta = _source_run(
        "run-zeta",
        provider="zeta",
        request_fingerprint="6" * 64,
        source_schema_fingerprint="7" * 64,
        source_sha256="8" * 64,
    )

    structured = _revalidate(batch, source_runs=(alpha, zeta))
    assert structured.source_runs == (alpha, zeta)
    assert structured.source_runs[0].source_manifest.sha256 == "5" * 64
    with pytest.raises(ValidationError, match="ordered and unique"):
        _revalidate(batch, source_runs=(zeta, alpha))

    wrong_path_values = alpha.model_dump(mode="python")
    wrong_path_values["source_manifest"] = ManifestRef(
        path=("bronze/provider=zeta/dataset=daily_bar/run_id=run-other/manifest.json"),
        sha256="5" * 64,
    )
    with pytest.raises(ValidationError, match=r"provider|run_id"):
        SourceRunLineage.model_validate(wrong_path_values)

    non_bronze_values = alpha.model_dump(mode="python")
    non_bronze_values["source_manifest"] = ManifestRef(
        path="silver/provider=alpha/run_id=run-alpha/manifest.json",
        sha256="5" * 64,
    )
    with pytest.raises(ValidationError, match="Bronze root"):
        SourceRunLineage.model_validate(non_bronze_values)

    wrong_dataset = _source_run(
        "run-indicator",
        dataset=DatasetName.DAILY_INDICATOR,
    )
    with pytest.raises(ValidationError, match="batch dataset"):
        _revalidate(batch, source_runs=(wrong_dataset,))

    old_parallel_values = batch.model_dump(mode="python")
    old_parallel_values["run_ids"] = ("run-primary",)
    with pytest.raises(ValidationError, match="Extra inputs"):
        BatchManifest.model_validate(old_parallel_values)


def test_quality_evidence_uses_content_addressed_dataset_scoped_manifest_ref() -> None:
    quality = _quality(2)
    assert quality.report.path.endswith(f"report_sha256={quality.report.sha256}/report.json")

    mismatched_hash_values = quality.model_dump(mode="python")
    mismatched_hash_values["report"] = ManifestRef(
        path=(f"_metadata/dataset=daily_bar/quality/report_sha256={'0' * 64}/report.json"),
        sha256="1" * 64,
    )
    with pytest.raises(ValidationError, match="content-addressed"):
        QualityEvidence.model_validate(mismatched_hash_values)

    cross_dataset_quality = _quality(4, dataset=DatasetName.DAILY_INDICATOR)
    with pytest.raises(ValidationError, match="owning dataset"):
        _revalidate(_batch(), quality=cross_dataset_quality)

    old_quality_values = quality.model_dump(mode="python")
    old_quality_values.pop("report")
    old_quality_values["report_sha256"] = "a" * 64
    with pytest.raises(ValidationError, match=r"Field required|Extra inputs"):
        QualityEvidence.model_validate(old_quality_values)


def test_manifest_reference_sequences_are_unique_by_path_not_checksum() -> None:
    batch = _batch()
    source_run = batch.source_runs[0]
    duplicate_values = source_run.model_dump(mode="python")
    duplicate_values["request_fingerprint"] = "3" * 64
    duplicate_values["source_manifest"] = ManifestRef(
        path=source_run.source_manifest.path,
        sha256="9" * 64,
    )
    duplicate_source = SourceRunLineage.model_validate(duplicate_values)
    with pytest.raises(ValidationError, match=r"unique run_id|source manifest paths"):
        _revalidate(batch, source_runs=(source_run, duplicate_source))

    duplicate_run_id = _source_run("run-primary", provider="secondary")
    with pytest.raises(ValidationError, match="unique run_id"):
        _revalidate(batch, source_runs=(source_run, duplicate_run_id))

    partition = _partition(month=1, content_character="1")
    applied = partition.applied_batches[0]
    duplicate_applied = ManifestRef(path=applied.path, sha256="8" * 64)
    with pytest.raises(ValidationError, match="ordered and unique"):
        _revalidate(partition, applied_batches=(applied, duplicate_applied))

    commit = _commit((_partition_ref(partition),))
    trigger = commit.trigger_batches[0]
    duplicate_trigger = ManifestRef(path=trigger.path, sha256="7" * 64)
    with pytest.raises(ValidationError, match="ordered and unique"):
        _revalidate(commit, trigger_batches=(trigger, duplicate_trigger))


def test_partition_manifest_pins_complete_sorted_files_and_quality() -> None:
    partition = _partition(month=1, content_character="1")

    assert partition.partition_version == deterministic_manifest_hash(partition)
    assert partition.partition.contains(partition.min_date)
    with pytest.raises(ValidationError, match="file row counts"):
        _revalidate(partition, row_count=3)
    with pytest.raises(ValidationError, match="year/month"):
        _revalidate(partition, max_date=date(2026, 2, 1))
    with pytest.raises(ValidationError, match="every primary-key"):
        _revalidate(partition, sort_key=("trade_date", "symbol"))
    with pytest.raises(ValidationError, match="RED quality"):
        _revalidate(partition, quality=_quality(2, status=QualityStatus.RED))
    wrong_batch = ManifestRef(
        path="_metadata/dataset=daily_indicator/batches/run_id=x/manifest.json",
        sha256="f" * 64,
    )
    with pytest.raises(ValidationError, match="belong to the partition dataset"):
        _revalidate(partition, applied_batches=(wrong_batch,))


def test_initial_commit_is_a_complete_ordered_replay_root() -> None:
    january = _partition_ref(_partition(month=1, content_character="1"))
    february = _partition_ref(_partition(month=2, content_character="2"))
    commit = _commit((january, february))

    assert commit.partition_map_kind == "FULL"
    assert commit.total_row_count == 4
    assert commit.dataset_content_hash == dataset_content_hash(
        dataset=commit.dataset,
        canonical_schema_fingerprint=commit.canonical_schema_fingerprint,
        partitions=commit.partitions,
    )
    assert commit.dataset_version == deterministic_manifest_hash(commit)
    assert commit.min_date == january.min_date
    assert commit.max_date == february.max_date


def test_commit_operation_rules_distinguish_correction_and_compaction() -> None:
    january = _partition_ref(_partition(month=1, content_character="1"))
    february = _partition_ref(_partition(month=2, content_character="2"))
    partitions = (january, february)
    parent = "9" * 64
    correction = _commit(
        partitions,
        operation=DatasetOperation.CORRECTION,
        parent_dataset_version=parent,
        changed_partitions=(january.partition,),
    )
    compaction = _commit(
        partitions,
        operation=DatasetOperation.COMPACTION,
        parent_dataset_version=parent,
        trigger_batches=(),
        changed_partitions=(february.partition,),
    )
    upsert = _commit(
        partitions,
        operation=DatasetOperation.UPSERT,
        parent_dataset_version=parent,
        changed_partitions=(january.partition,),
    )

    assert correction.operation is DatasetOperation.CORRECTION
    assert compaction.operation is DatasetOperation.COMPACTION
    assert upsert.operation is DatasetOperation.UPSERT
    assert correction.parent_commit == _parent_commit_ref(parent)
    assert correction.parent_dataset_version == parent
    with pytest.raises(ValidationError, match="parent commit path"):
        _revalidate(
            correction,
            parent_commit=ManifestRef(
                path=f"_metadata/dataset=daily_indicator/commits/{parent}/manifest.json",
                sha256=parent,
            ),
        )
    old_parent_values = correction.model_dump(mode="python")
    old_parent_values["parent_dataset_version"] = parent
    with pytest.raises(ValidationError, match="Extra inputs"):
        DatasetCommitManifest.model_validate(old_parent_values)
    with pytest.raises(ValidationError, match="only an initial APPEND"):
        _commit(
            partitions,
            operation=DatasetOperation.CORRECTION,
            parent_dataset_version=None,
        )
    with pytest.raises(ValidationError, match="must not claim provider batch"):
        _commit(
            partitions,
            operation=DatasetOperation.COMPACTION,
            parent_dataset_version=parent,
        )
    with pytest.raises(ValidationError, match="require at least one trigger"):
        _commit(
            partitions,
            operation=DatasetOperation.APPEND,
            parent_dataset_version=parent,
            trigger_batches=(),
        )
    with pytest.raises(ValidationError, match="UPSERT must not remove"):
        _commit(
            (february,),
            operation=DatasetOperation.UPSERT,
            parent_dataset_version=parent,
            changed_partitions=(february.partition,),
            removed_partitions=(january.partition,),
        )


def test_initial_empty_and_removal_only_correction_are_explicit_replay_roots() -> None:
    initial_empty = _commit(())
    january = PartitionKey(year=2026, month=1)
    removal_only = _commit(
        (),
        operation=DatasetOperation.CORRECTION,
        parent_dataset_version="9" * 64,
        changed_partitions=(),
        removed_partitions=(january,),
    )

    assert initial_empty.changed_partitions == ()
    assert initial_empty.removed_partitions == ()
    assert initial_empty.partitions == ()
    assert initial_empty.total_row_count == 0
    assert initial_empty.min_date is None
    assert initial_empty.max_date is None
    assert initial_empty.dataset_content_hash == dataset_content_hash(
        dataset=DatasetName.DAILY_BAR,
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        partitions=(),
    )
    assert removal_only.operation is DatasetOperation.CORRECTION
    assert removal_only.removed_partitions == (january,)
    assert removal_only.partitions == ()


def test_commit_rejects_ambiguous_removal_and_empty_dataset_states() -> None:
    january = _partition_ref(_partition(month=1, content_character="1"))
    parent = "9" * 64

    with pytest.raises(ValidationError, match="disjoint"):
        _commit(
            (january,),
            operation=DatasetOperation.CORRECTION,
            parent_dataset_version=parent,
            changed_partitions=(january.partition,),
            removed_partitions=(january.partition,),
        )
    with pytest.raises(ValidationError, match="absent"):
        _commit(
            (january,),
            operation=DatasetOperation.CORRECTION,
            parent_dataset_version=parent,
            changed_partitions=(),
            removed_partitions=(january.partition,),
        )
    with pytest.raises(ValidationError, match="APPEND must not remove"):
        _commit(
            (),
            operation=DatasetOperation.APPEND,
            parent_dataset_version=parent,
            changed_partitions=(),
            removed_partitions=(PartitionKey(year=2026, month=1),),
        )
    with pytest.raises(ValidationError, match="COMPACTION must not remove"):
        _commit(
            (),
            operation=DatasetOperation.COMPACTION,
            parent_dataset_version=parent,
            trigger_batches=(),
            changed_partitions=(),
            removed_partitions=(PartitionKey(year=2026, month=1),),
        )
    with pytest.raises(ValidationError, match="change or remove"):
        _commit(
            (),
            operation=DatasetOperation.CORRECTION,
            parent_dataset_version=parent,
            changed_partitions=(),
            removed_partitions=(),
        )
    empty = _commit(())
    with pytest.raises(ValidationError, match="zero rows and null date bounds"):
        _revalidate(empty, min_date=date(2026, 1, 1))
    with pytest.raises(ValidationError, match="total_row_count"):
        _revalidate(empty, total_row_count=1)
    with pytest.raises(ValidationError, match="date bounds"):
        _revalidate(_commit((january,)), min_date=None)


def test_commit_rejects_delta_maps_wrong_totals_hashes_bounds_and_red_quality() -> None:
    january = _partition_ref(_partition(month=1, content_character="1"))
    february = _partition_ref(_partition(month=2, content_character="2"))
    commit = _commit((january, february))

    with pytest.raises(ValidationError, match="ordered and unique"):
        _revalidate(commit, partitions=(february, january))
    with pytest.raises(ValidationError, match="present in the full partition map"):
        _revalidate(
            commit,
            changed_partitions=(PartitionKey(year=2026, month=3),),
        )
    with pytest.raises(ValidationError, match="total_row_count"):
        _revalidate(commit, total_row_count=5)
    with pytest.raises(ValidationError, match="dataset_content_hash"):
        _revalidate(commit, dataset_content_hash="0" * 64)
    with pytest.raises(ValidationError, match="date bounds"):
        _revalidate(commit, max_date=date(2026, 2, 4))
    with pytest.raises(ValidationError, match="RED quality"):
        _revalidate(commit, quality=_quality(4, status=QualityStatus.RED))
    wrong_paths = (
        (
            "dataset=daily_indicator/year=2026/month=01/"
            f"partition_version={january.partition_version}/partition-manifest.json"
        ),
        (
            "dataset=daily_bar/year=2025/month=01/"
            f"partition_version={january.partition_version}/partition-manifest.json"
        ),
        (
            "dataset=daily_bar/year=2026/month=02/"
            f"partition_version={january.partition_version}/partition-manifest.json"
        ),
        (
            "dataset=daily_bar/year=2026/month=01/"
            f"partition_version={'0' * 64}/partition-manifest.json"
        ),
    )
    for wrong_path in wrong_paths:
        wrong_path_ref = _revalidate(
            january,
            manifest=ManifestRef(
                path=wrong_path,
                sha256=january.partition_version,
            ),
        )
        with pytest.raises(ValidationError, match="path must match dataset"):
            _revalidate(
                commit,
                partitions=(wrong_path_ref, february),
                dataset_content_hash=dataset_content_hash(
                    dataset=DatasetName.DAILY_BAR,
                    canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
                    partitions=(wrong_path_ref, february),
                ),
            )


def test_logical_content_hash_survives_file_layout_only_compaction() -> None:
    original = _partition_ref(_partition(month=1, content_character="1"))
    compacted = PartitionRef(
        partition=original.partition,
        partition_version="8" * 64,
        partition_content_hash=original.partition_content_hash,
        manifest=ManifestRef(
            path=(
                "dataset=daily_bar/year=2026/month=01/"
                f"partition_version={'8' * 64}/partition-manifest.json"
            ),
            sha256="8" * 64,
        ),
        row_count=original.row_count,
        min_date=original.min_date,
        max_date=original.max_date,
    )
    initial = _commit((original,))
    compaction = _commit(
        (compacted,),
        operation=DatasetOperation.COMPACTION,
        parent_dataset_version=initial.dataset_version,
        trigger_batches=(),
    )

    assert dataset_content_hash(
        dataset=DatasetName.DAILY_BAR,
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        partitions=(original,),
    ) == dataset_content_hash(
        dataset=DatasetName.DAILY_BAR,
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        partitions=(compacted,),
    )
    assert initial.dataset_content_hash == compaction.dataset_content_hash
    assert initial.dataset_version != compaction.dataset_version


def test_dataset_content_hash_is_domain_separated_by_dataset_and_schema() -> None:
    partition = _partition_ref(_partition(month=1, content_character="1"))
    daily_bar_hash = dataset_content_hash(
        dataset=DatasetName.DAILY_BAR,
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        partitions=(partition,),
    )

    assert daily_bar_hash != dataset_content_hash(
        dataset=DatasetName.DAILY_INDICATOR,
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        partitions=(partition,),
    )
    empty_daily_bar_hash = dataset_content_hash(
        dataset=DatasetName.DAILY_BAR,
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        partitions=(),
    )
    assert len(empty_daily_bar_hash) == 64
    assert empty_daily_bar_hash != dataset_content_hash(
        dataset=DatasetName.DAILY_INDICATOR,
        canonical_schema_fingerprint=_SCHEMA_FINGERPRINT,
        partitions=(),
    )
    assert empty_daily_bar_hash != dataset_content_hash(
        dataset=DatasetName.DAILY_BAR,
        canonical_schema_fingerprint="c" * 64,
        partitions=(),
    )
    assert daily_bar_hash != dataset_content_hash(
        dataset=DatasetName.DAILY_BAR,
        canonical_schema_fingerprint="c" * 64,
        partitions=(partition,),
    )


def test_partition_ref_requires_exact_partition_manifest_hash() -> None:
    partition = _partition_ref(_partition(month=1, content_character="1"))
    with pytest.raises(ValidationError, match="must equal partition manifest"):
        _revalidate(partition, partition_version="0" * 64)
