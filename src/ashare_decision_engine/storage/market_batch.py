"""Trusted publication boundary for immutable canonical market batches.

A batch manifest is the durable bridge between provider/Bronze lineage and a
later Silver dataset commit.  This module publishes that bridge only after the
canonical Arrow rows, exact Bronze provider results, exact quality-report
bytes, declared request scope, and (when applicable) the manifest-attested
expected universe agree.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Final

import pyarrow as pa
from pydantic import ValidationError

from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.market_reconciliation import DailyBarReconciliationReport
from ashare_decision_engine.data.quality import QualityReport, QualityStatus
from ashare_decision_engine.storage.bronze import LoadedBronzeResult
from ashare_decision_engine.storage.layout import LakeLayout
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
    derive_daily_bar_reconciliation,
    derive_primary_market_normalization,
    verify_market_batch_normalization,
)
from ashare_decision_engine.storage.market_quality_replay import (
    DailyMarketCompletenessIntegrityError,
    verify_daily_market_completeness_binding,
)
from ashare_decision_engine.storage.market_reconciliation import (
    MarketReconciliationArtifact,
    MarketReconciliationIntegrityError,
    PublishedMarketReconciliation,
    derive_market_reconciliation_artifact,
    market_reconciliation_reference,
    publish_market_reconciliation,
)
from ashare_decision_engine.storage.market_replay import (
    MarketDatasetReplayIntegrityError,
    VerifiedMarketReconciliationReplay,
    verify_market_batch_reconciliation,
)
from ashare_decision_engine.storage.partitioned_io import (
    LoadedPartitionedManifest,
    PartitionedManifestIntegrityError,
    PartitionedManifestWriteConflictError,
    load_partitioned_manifest,
    write_partitioned_manifest,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    BatchScope,
    DailyCompletenessEvidence,
    ManifestRef,
    MarketReconciliationEvidence,
    QualityEvidence,
    ReconciledBatchManifest,
    SourceRunLineage,
)
from ashare_decision_engine.storage.quality_artifact import (
    LoadedQualityReport,
    QualityArtifactIntegrityError,
    QualityReportArtifact,
    quality_report_reference,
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


class MarketBatchStorageError(ValueError):
    """Raised when a market batch cannot be safely published."""


class MarketBatchIntegrityError(MarketBatchStorageError):
    """Raised when batch evidence or immutable bytes cannot be trusted."""


class MarketBatchConflictError(MarketBatchIntegrityError):
    """Raised when a run-id target already contains different manifest bytes."""


@dataclass(frozen=True, slots=True)
class MarketBatchWriteContext:
    """Caller-supplied request scope, lineage, and reproducibility context."""

    normalizer_version: str
    created_at: datetime
    source_runs: tuple[SourceRunLineage, ...]
    primary_run_id: str
    parent_dataset_version: str | None
    scope: BatchScope
    daily_completeness: DailyCompletenessEvidence | None
    expected_rows: int | None
    code_commit: str
    config_hash: str
    reconciliation_secondary_run_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("normalizer_version", "primary_run_id", "code_commit", "config_hash"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must not be blank")
        if not isinstance(self.created_at, datetime):
            raise TypeError("created_at must be a datetime")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))
        if (
            not isinstance(self.source_runs, tuple)
            or not self.source_runs
            or any(not isinstance(item, SourceRunLineage) for item in self.source_runs)
        ):
            raise TypeError("source_runs must be a non-empty tuple of SourceRunLineage")
        if not isinstance(self.scope, BatchScope):
            raise TypeError("scope must be a BatchScope")
        if self.daily_completeness is not None and not isinstance(
            self.daily_completeness,
            DailyCompletenessEvidence,
        ):
            raise TypeError("daily_completeness must be a DailyCompletenessEvidence or None")
        if self.expected_rows is not None and (
            type(self.expected_rows) is not int or self.expected_rows < 0
        ):
            raise ValueError("expected_rows must be a non-negative integer or None")
        if self.parent_dataset_version is not None and (
            not isinstance(self.parent_dataset_version, str)
            or len(self.parent_dataset_version) != 64
            or any(character not in "0123456789abcdef" for character in self.parent_dataset_version)
        ):
            raise ValueError("parent_dataset_version must be a lower-case SHA-256 or None")
        if self.reconciliation_secondary_run_id is not None:
            if (
                not isinstance(self.reconciliation_secondary_run_id, str)
                or not self.reconciliation_secondary_run_id.strip()
            ):
                raise ValueError(
                    "reconciliation_secondary_run_id must be a nonblank string or None"
                )
            if self.reconciliation_secondary_run_id == self.primary_run_id:
                raise ValueError("reconciliation secondary run must differ from the primary run")


@dataclass(frozen=True, slots=True)
class PublishedMarketBatch:
    """An exact-readback-verified immutable market batch publication.

    ``created`` reports that the target was absent when this publication
    attempt inspected it.  It is operational telemetry, not a compare-and-swap
    result: two concurrent exact writers can both observe absence while still
    converging on the same immutable bytes.
    """

    manifest_path: Path
    manifest: BatchManifest
    reference: ManifestRef
    bronze_results: tuple[LoadedBronzeResult, ...]
    quality_report: LoadedQualityReport
    expected_universe: ExpectedUniverseSnapshot | None
    reconciliation: PublishedMarketReconciliation | None
    created: bool


def publish_market_batch(
    *,
    layout: LakeLayout,
    spec: MarketDatasetSpec,
    table: pa.Table,
    quality_report: QualityReport,
    context: MarketBatchWriteContext,
) -> PublishedMarketBatch:
    """Publish one canonical batch manifest after verifying all trusted inputs.

    The registered version-1 profiles attest successful normalization only.
    Tushare suspension may therefore publish a declared empty projection, while
    empty projections rejected by the other normalizers fail closed. A RED
    quality report remains durable only when its caller table exactly equals all
    successfully derived primary rows; normalizer failures need a future
    hash-bound failure artifact.
    """

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    _require_registered_spec(spec)
    if not isinstance(context, MarketBatchWriteContext):
        raise TypeError("context must be a MarketBatchWriteContext")
    _validate_context_for_spec(context, spec=spec)
    if not isinstance(quality_report, QualityReport):
        raise TypeError("quality_report must be a QualityReport")
    if quality_report.dataset is not spec.dataset:
        raise MarketBatchStorageError("quality report dataset must match the market spec")

    reconciliation_artifact: MarketReconciliationArtifact | None = None
    reconciliation_report: DailyBarReconciliationReport | None = None
    reconciliation_bronze_results: tuple[LoadedBronzeResult, ...] | None = None
    try:
        canonical = strict_cast_market_table(table, spec=spec)
        caller_content_hash = canonical_market_table_content_hash(canonical, spec=spec)
    except (MarketStorageError, TypeError) as error:
        raise MarketBatchStorageError(str(error)) from error
    _verify_row_accounting(canonical, quality_report=quality_report)
    _verify_scope_rows(canonical, spec=spec, scope=context.scope)
    _verify_source_lineage(canonical, source_runs=context.source_runs, context=context)

    # Bronze is the first external artifact boundary. Verify every exact byte
    # only after all caller-owned inputs have passed their local validation,
    # but before quality or batch publication can leave a side effect.
    try:
        verified_bronze = verify_market_bronze_lineage(
            layout.root,
            dataset=spec.dataset,
            owner_created_at=context.created_at,
            source_runs=context.source_runs,
        )
        _verify_canonical_pit_against_bronze(
            canonical,
            bronze_results=verified_bronze.results,
            context=context,
        )
        expected_universe = _verify_expected_universe(
            layout.silver,
            canonical,
            spec=spec,
            context=context,
        )
        normalization = derive_primary_market_normalization(
            spec=spec,
            normalizer_version=context.normalizer_version,
            primary_run_id=context.primary_run_id,
            source_runs=context.source_runs,
            bronze_results=verified_bronze.results,
            scope=context.scope,
            expected_universe=expected_universe,
        )
        if normalization.observed_rows != quality_report.row_count:
            raise MarketBatchIntegrityError(
                "quality report row_count differs from exact primary Bronze rows"
            )
        if normalization.table.num_rows != canonical.num_rows:
            raise MarketBatchIntegrityError(
                "caller table row count differs from deterministic normalization"
            )
        if normalization.accepted_content_hash != caller_content_hash:
            raise MarketBatchIntegrityError(
                "caller table content hash differs from deterministic normalization"
            )
        if not normalization.table.equals(canonical, check_metadata=True):
            raise MarketBatchIntegrityError(
                "caller table rows differ from deterministic normalization"
            )
        accepted_content_hash = normalization.accepted_content_hash
        secondary_run_id = context.reconciliation_secondary_run_id
        if secondary_run_id is not None:
            reconciliation_bronze_results = _order_bronze_results_by_source_runs(
                verified_bronze.results,
                source_runs=context.source_runs,
            )
            reconciliation = derive_daily_bar_reconciliation(
                primary_run_id=context.primary_run_id,
                secondary_run_id=secondary_run_id,
                source_runs=context.source_runs,
                bronze_results=reconciliation_bronze_results,
                scope=context.scope,
                expected_universe=expected_universe,
                created_at=context.created_at,
            )
            reconciliation_report = reconciliation.report
            if reconciliation_report.status is QualityStatus.RED:
                raise MarketBatchIntegrityError(
                    "RED daily-bar reconciliation cannot publish a batch or evidence artifact"
                )
            if (
                reconciliation_report.status is QualityStatus.AMBER
                and quality_report.status is QualityStatus.GREEN
            ):
                raise MarketBatchIntegrityError(
                    "AMBER reconciliation must remain visible in batch quality"
                )
            reconciliation_artifact = derive_market_reconciliation_artifact(
                created_at=context.created_at,
                primary_run_id=context.primary_run_id,
                secondary_run_id=secondary_run_id,
                source_runs=context.source_runs,
                bronze_results=reconciliation_bronze_results,
                scope=context.scope,
                expected_universe=expected_universe,
                supplied_report=reconciliation_report,
                parent_dataset_version=context.parent_dataset_version,
                code_commit=context.code_commit,
                config_hash=context.config_hash,
            )
    except MarketBatchStorageError:
        raise
    except (
        ExpectedUniverseArtifactIntegrityError,
        MarketBronzeLineageError,
        MarketNormalizationIntegrityError,
        MarketReconciliationIntegrityError,
    ) as error:
        raise MarketBatchIntegrityError(str(error)) from error

    # Canonicalize every would-be byte and replay full-universe completeness
    # before allowing the daily quality report or batch manifest to exist.
    try:
        declared_quality = QualityReportArtifact.from_quality_report(quality_report)
        quality = QualityEvidence(
            summary=quality_report_summary(declared_quality),
            report=quality_report_reference(declared_quality),
            expected_rows=context.expected_rows,
            observed_rows=quality_report.row_count,
            accepted_rows=canonical.num_rows,
            rejected_rows=quality_report.row_count - canonical.num_rows,
        )
        if reconciliation_artifact is None:
            manifest: BatchManifest = BatchManifest(
                format_version="partitioned-batch-manifest.v2",
                dataset=spec.dataset,
                table=spec.table,
                schema_version=spec.schema_version,
                normalizer_version=context.normalizer_version,
                canonical_schema_fingerprint=spec.schema_fingerprint,
                created_at=context.created_at,
                source_runs=context.source_runs,
                parent_dataset_version=context.parent_dataset_version,
                scope=context.scope,
                quality=quality,
                daily_completeness=context.daily_completeness,
                accepted_content_hash=accepted_content_hash,
                code_commit=context.code_commit,
                config_hash=context.config_hash,
            )
        else:
            reconciliation_reference = market_reconciliation_reference(reconciliation_artifact)
            evidence = MarketReconciliationEvidence(
                format_version="market-reconciliation-evidence.v1",
                profile_version=("daily-bar.tushare-primary.baostock-crosscheck.primary-only.v1"),
                policy_version=reconciliation_artifact.policy.format_version,
                primary_run_id=reconciliation_artifact.primary_source.run_id,
                secondary_run_id=reconciliation_artifact.secondary_source.run_id,
                artifact=reconciliation_reference,
                accepted_content_hash=reconciliation_artifact.accepted_content_hash,
                primary_content_sha256=reconciliation_artifact.primary_content_sha256,
                secondary_content_sha256=reconciliation_artifact.secondary_content_sha256,
                status=(
                    QualityStatus.GREEN
                    if reconciliation_artifact.report.status is QualityStatus.GREEN
                    else QualityStatus.AMBER
                ),
            )
            manifest = ReconciledBatchManifest(
                format_version="partitioned-batch-manifest.v3",
                dataset=spec.dataset,
                table=spec.table,
                schema_version=spec.schema_version,
                normalizer_version=context.normalizer_version,
                canonical_schema_fingerprint=spec.schema_fingerprint,
                created_at=context.created_at,
                source_runs=context.source_runs,
                parent_dataset_version=context.parent_dataset_version,
                scope=context.scope,
                quality=quality,
                daily_completeness=context.daily_completeness,
                accepted_content_hash=accepted_content_hash,
                code_commit=context.code_commit,
                config_hash=context.config_hash,
                reconciliation=evidence,
            )
        reference = _batch_reference(manifest, primary_run_id=context.primary_run_id)
        if spec is DAILY_BAR_SPEC and context.scope.full_expected_universe:
            verify_daily_market_completeness_binding(
                data_root=layout.root,
                bar_batch_reference=reference,
                bar_manifest=manifest,
                bar_table=canonical,
                declared_report=declared_quality,
            )
    except MarketBatchStorageError:
        raise
    except (
        DailyMarketCompletenessIntegrityError,
        ExpectedUniverseArtifactIntegrityError,
        QualityArtifactIntegrityError,
        ValidationError,
        ValueError,
    ) as error:
        raise MarketBatchIntegrityError(str(error)) from error

    # The manifest already binds the deterministic content-addressed quality
    # reference. Publish only after the complete graph has passed replay.
    layout.ensure()
    try:
        published_quality = write_quality_report(layout.silver, quality_report)
        if published_quality.report != declared_quality or published_quality.ref != quality.report:
            raise MarketBatchIntegrityError(
                "published quality artifact differs from its preverified exact bytes"
            )
        verified_quality = verify_quality_evidence(layout.silver, quality)
    except MarketBatchStorageError:
        raise
    except (QualityArtifactIntegrityError, ValidationError, ValueError) as error:
        raise MarketBatchIntegrityError(str(error)) from error

    published_reconciliation: PublishedMarketReconciliation | None = None
    if reconciliation_artifact is not None:
        if (
            reconciliation_report is None
            or reconciliation_bronze_results is None
            or context.reconciliation_secondary_run_id is None
        ):
            raise AssertionError("reconciliation preflight lost its exact invocation context")
        try:
            published_reconciliation = publish_market_reconciliation(
                layout=layout,
                created_at=context.created_at,
                primary_run_id=context.primary_run_id,
                secondary_run_id=context.reconciliation_secondary_run_id,
                source_runs=context.source_runs,
                scope=context.scope,
                supplied_report=reconciliation_report,
                parent_dataset_version=context.parent_dataset_version,
                code_commit=context.code_commit,
                config_hash=context.config_hash,
            )
        except MarketReconciliationIntegrityError as error:
            raise MarketBatchIntegrityError(str(error)) from error
        if (
            published_reconciliation.artifact != reconciliation_artifact
            or published_reconciliation.reference
            != market_reconciliation_reference(reconciliation_artifact)
            or published_reconciliation.bronze_results != reconciliation_bronze_results
            or published_reconciliation.expected_universe != expected_universe
        ):
            raise MarketBatchIntegrityError(
                "published reconciliation differs from its preverified exact replay"
            )

    silver_root = _require_existing_safe_directory(layout.silver)
    target = silver_root.joinpath(*PurePosixPath(reference.path).parts)
    _ensure_safe_parent_directories(silver_root, target.parent)
    _reject_existing_symlink_components(target)
    existed_before = target.exists()
    try:
        written_sha256 = write_partitioned_manifest(target, manifest)
    except PartitionedManifestWriteConflictError as error:
        raise MarketBatchConflictError(str(error)) from error
    except PartitionedManifestIntegrityError as error:
        raise MarketBatchIntegrityError(str(error)) from error
    if written_sha256 != reference.sha256:
        raise MarketBatchIntegrityError("written batch SHA-256 does not match its exact reference")

    try:
        loaded = load_partitioned_manifest(
            target,
            expected_sha256=reference.sha256,
            expected_type=BatchManifest,
        )
        loaded_manifest = _require_exact_loaded_manifest(
            loaded,
            expected=manifest,
            reference=reference,
            target=target,
        )
        reverified_quality = verify_quality_evidence(layout.silver, loaded_manifest.quality)
        reverified_bronze = verify_market_bronze_lineage(
            layout.root,
            dataset=spec.dataset,
            owner_created_at=loaded_manifest.created_at,
            source_runs=loaded_manifest.source_runs,
        )
        reverified_universe = _verify_expected_universe(
            layout.silver,
            canonical,
            spec=spec,
            context=context,
            manifest=loaded_manifest,
        )
        verify_market_batch_normalization(
            spec=spec,
            batch_reference=reference,
            manifest=loaded_manifest,
            bronze_results=reverified_bronze.results,
            expected_universe=reverified_universe,
            supplied_table=canonical,
        )
        reverified_reconciliation = verify_market_batch_reconciliation(
            layout.root,
            spec=spec,
            batch_reference=reference,
            manifest=loaded_manifest,
            bronze_results=reverified_bronze.results,
            expected_universe=reverified_universe,
            supplied_table=canonical,
        )
        _verify_published_reconciliation_readback(
            published_reconciliation,
            replayed=reverified_reconciliation,
        )
        if spec is DAILY_BAR_SPEC and loaded_manifest.scope.full_expected_universe:
            verify_daily_market_completeness_binding(
                data_root=layout.root,
                bar_batch_reference=reference,
                bar_manifest=loaded_manifest,
                bar_table=canonical,
                declared_report=reverified_quality.report,
            )
    except MarketBatchStorageError:
        raise
    except (
        DailyMarketCompletenessIntegrityError,
        ExpectedUniverseArtifactIntegrityError,
        MarketBronzeLineageError,
        MarketDatasetReplayIntegrityError,
        MarketNormalizationIntegrityError,
        MarketReconciliationIntegrityError,
        QualityArtifactIntegrityError,
        PartitionedManifestIntegrityError,
        ValueError,
    ) as error:
        raise MarketBatchIntegrityError(str(error)) from error

    if reverified_quality != verified_quality:
        raise MarketBatchIntegrityError("quality evidence changed across exact batch readback")
    if reverified_bronze.results != verified_bronze.results:
        raise MarketBatchIntegrityError("Bronze lineage changed across exact batch readback")
    if reverified_universe != expected_universe:
        raise MarketBatchIntegrityError("expected-universe replay changed across batch readback")
    return PublishedMarketBatch(
        manifest_path=loaded.path,
        manifest=loaded_manifest,
        reference=reference,
        bronze_results=reverified_bronze.results,
        quality_report=reverified_quality,
        expected_universe=reverified_universe,
        reconciliation=published_reconciliation,
        created=not existed_before,
    )


def _verify_published_reconciliation_readback(
    published: PublishedMarketReconciliation | None,
    *,
    replayed: VerifiedMarketReconciliationReplay | None,
) -> None:
    """Require v2 absence or exact v3 reconciliation replay after batch write."""

    if published is None and replayed is None:
        return
    if published is None or replayed is None:
        raise MarketBatchIntegrityError(
            "published reconciliation presence differs from batch readback"
        )
    attestation = replayed.attestation
    if (
        published.artifact != attestation.artifact
        or published.reference != attestation.reference
        or published.path != attestation.path
        or published.bronze_results != attestation.bronze_results
        or published.expected_universe != attestation.expected_universe
    ):
        raise MarketBatchIntegrityError(
            "reconciliation evidence changed across exact batch readback"
        )


def _order_bronze_results_by_source_runs(
    results: tuple[LoadedBronzeResult, ...],
    *,
    source_runs: tuple[SourceRunLineage, ...],
) -> tuple[LoadedBronzeResult, ...]:
    """Align exact Bronze replays with manifest lineage order, not path order."""

    if len(results) != len(source_runs):
        raise MarketBatchIntegrityError(
            "verified Bronze results do not exactly cover reconciliation source runs"
        )
    by_run_id = {result.source_lineage.run_id: result for result in results}
    if len(by_run_id) != len(results):
        raise MarketBatchIntegrityError(
            "verified Bronze reconciliation results contain duplicate run ids"
        )
    try:
        ordered = tuple(by_run_id[source.run_id] for source in source_runs)
    except KeyError as error:
        raise MarketBatchIntegrityError(
            "verified Bronze results omit a reconciliation source run"
        ) from error
    if any(
        result.source_lineage != source for result, source in zip(ordered, source_runs, strict=True)
    ):
        raise MarketBatchIntegrityError(
            "verified Bronze lineage differs from reconciliation source runs"
        )
    return ordered


def _require_registered_spec(spec: MarketDatasetSpec) -> None:
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if all(spec is not registered for registered in _REGISTERED_SPECS):
        raise MarketBatchStorageError("spec must be one of the identity-registered market specs")


def _validate_context_for_spec(
    context: MarketBatchWriteContext,
    *,
    spec: MarketDatasetSpec,
) -> None:
    """Reject malformed/cross-spliced lineage before artifact publication."""

    if re.fullmatch(r"[a-z][a-z0-9_.-]*", context.normalizer_version) is None:
        raise MarketBatchStorageError(
            "normalizer_version must be a stable lower-case version identifier"
        )
    sort_keys = tuple(item.sort_key for item in context.source_runs)
    if sort_keys != tuple(sorted(set(sort_keys))):
        raise MarketBatchStorageError("source_runs must be in canonical unique order")
    run_ids = tuple(item.run_id for item in context.source_runs)
    if len(run_ids) != len(set(run_ids)):
        raise MarketBatchStorageError("source_runs must have unique run_id values")
    paths = tuple(item.source_manifest.path for item in context.source_runs)
    if len(paths) != len(set(paths)):
        raise MarketBatchStorageError("source_runs must have unique source manifest paths")
    dataset_component = f"dataset={spec.dataset.value}"
    if any(
        dataset_component not in PurePosixPath(item.source_manifest.path).parts
        for item in context.source_runs
    ):
        raise MarketBatchStorageError("source manifest path must bind the batch dataset")
    secondary_run_id = context.reconciliation_secondary_run_id
    if secondary_run_id is None:
        return
    if spec is not DAILY_BAR_SPEC:
        raise MarketBatchStorageError("market reconciliation v1 is supported only for daily_bar")
    if context.normalizer_version != "tushare.daily.unadjusted.primary-all-in-scope.v1":
        raise MarketBatchStorageError(
            "reconciled daily bars must retain the immutable Tushare primary normalizer"
        )
    if len(context.source_runs) != 2:
        raise MarketBatchStorageError(
            "reconciled daily bars require exactly two declared source runs"
        )
    by_run_id = {item.run_id: item for item in context.source_runs}
    if set(by_run_id) != {context.primary_run_id, secondary_run_id}:
        raise MarketBatchStorageError(
            "reconciliation primary and secondary run ids must exactly cover source_runs"
        )
    if by_run_id[context.primary_run_id].provider != "tushare":
        raise MarketBatchStorageError("reconciliation primary run must be provided by tushare")
    if by_run_id[secondary_run_id].provider != "baostock":
        raise MarketBatchStorageError("reconciliation secondary run must be provided by baostock")


def _verify_row_accounting(table: pa.Table, *, quality_report: QualityReport) -> None:
    if quality_report.row_count < table.num_rows:
        raise MarketBatchStorageError(
            "quality report observed row_count cannot be less than accepted table rows"
        )


def _verify_scope_rows(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
    scope: BatchScope,
) -> None:
    rows = table.select((spec.date_column, "symbol")).to_pylist()
    for index, row in enumerate(rows):
        event_date = row[spec.date_column]
        symbol = row["symbol"]
        if not scope.start_date <= event_date <= scope.end_date:
            raise MarketBatchStorageError(
                f"row {index} event date lies outside the declared batch scope"
            )
        if not any(partition.contains(event_date) for partition in scope.affected_partitions):
            raise MarketBatchStorageError(
                f"row {index} event date is absent from affected_partitions"
            )
        if not scope.full_expected_universe and symbol not in scope.symbols:
            raise MarketBatchStorageError(
                f"row {index} symbol lies outside the bounded batch scope"
            )


def _verify_source_lineage(
    table: pa.Table,
    *,
    source_runs: tuple[SourceRunLineage, ...],
    context: MarketBatchWriteContext,
) -> None:
    primary_matches = tuple(
        source_run for source_run in source_runs if source_run.run_id == context.primary_run_id
    )
    if len(primary_matches) != 1:
        raise MarketBatchStorageError(
            "primary_run_id must uniquely identify one declared source lineage"
        )
    declared = {(item.provider, item.run_id) for item in source_runs}
    if len(declared) != len(source_runs):
        raise MarketBatchStorageError("source lineage provider/run pairs must be unique")
    for index, row in enumerate(table.select(("provider", "pit")).to_pylist()):
        pit = row["pit"]
        if not isinstance(pit, Mapping):
            raise MarketBatchStorageError(f"row {index} PIT lineage is not a struct mapping")
        pair = (row["provider"], pit.get("ingestion_run_id"))
        if pair not in declared:
            raise MarketBatchStorageError(
                f"row {index} provider/ingestion_run_id has no declared source lineage"
            )


def _verify_canonical_pit_against_bronze(
    table: pa.Table,
    *,
    bronze_results: tuple[LoadedBronzeResult, ...],
    context: MarketBatchWriteContext,
) -> None:
    """Bind every canonical row's acquisition clock to its exact Bronze run."""

    bronze_by_pair = {
        (result.source_lineage.provider, result.source_lineage.run_id): result
        for result in bronze_results
    }
    if len(bronze_by_pair) != len(context.source_runs):
        raise MarketBatchIntegrityError(
            "verified Bronze results do not uniquely cover declared source runs"
        )
    for index, row in enumerate(table.select(("provider", "pit")).to_pylist()):
        provider = row["provider"]
        if not isinstance(provider, str):
            raise MarketBatchIntegrityError(f"row {index} provider must be a string")
        pit = row["pit"]
        if not isinstance(pit, Mapping):
            raise MarketBatchIntegrityError(f"row {index} PIT lineage is not a struct mapping")
        ingestion_run_id = pit.get("ingestion_run_id")
        if not isinstance(ingestion_run_id, str):
            raise MarketBatchIntegrityError(f"row {index} PIT ingestion_run_id must be a string")
        pair = (provider, ingestion_run_id)
        bronze = bronze_by_pair.get(pair)
        if bronze is None:
            raise MarketBatchIntegrityError(
                f"row {index} provider/run has no verified Bronze result"
            )
        observed_at = pit.get("observed_at")
        ingested_at = pit.get("ingested_at")
        available_at = pit.get("available_at")
        if not isinstance(observed_at, datetime) or not isinstance(ingested_at, datetime):
            raise MarketBatchIntegrityError(
                f"row {index} PIT observed_at/ingested_at must be timestamps"
            )
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise MarketBatchIntegrityError(f"row {index} PIT observed_at must be timezone-aware")
        if ingested_at.tzinfo is None or ingested_at.utcoffset() is None:
            raise MarketBatchIntegrityError(f"row {index} PIT ingested_at must be timezone-aware")
        if observed_at.astimezone(UTC) != bronze.manifest.observed_at:
            raise MarketBatchIntegrityError(
                f"row {index} PIT observed_at differs from its exact Bronze observation"
            )
        normalized_ingested_at = ingested_at.astimezone(UTC)
        if normalized_ingested_at < observed_at.astimezone(UTC):
            raise MarketBatchIntegrityError(f"row {index} PIT ingested_at precedes observed_at")
        if normalized_ingested_at > context.created_at:
            raise MarketBatchIntegrityError(
                f"row {index} PIT ingested_at is later than batch created_at"
            )
        if available_at is not None:
            if not isinstance(available_at, datetime):
                raise MarketBatchIntegrityError(
                    f"row {index} PIT available_at must be a timestamp or null"
                )
            if available_at.tzinfo is None or available_at.utcoffset() is None:
                raise MarketBatchIntegrityError(
                    f"row {index} PIT available_at must be timezone-aware"
                )
            if available_at.astimezone(UTC) > observed_at.astimezone(UTC):
                raise MarketBatchIntegrityError(
                    f"row {index} PIT available_at is later than observed_at"
                )


def _verify_expected_universe(
    silver_root: Path,
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
    context: MarketBatchWriteContext,
    manifest: BatchManifest | None = None,
) -> ExpectedUniverseSnapshot | None:
    scope = context.scope if manifest is None else manifest.scope
    if not scope.full_expected_universe:
        if scope.expected_universe_snapshot is not None:
            raise MarketBatchIntegrityError(
                "bounded-symbol scope must not carry an expected-universe artifact"
            )
        return None
    reference = scope.expected_universe_snapshot
    if reference is None:
        raise MarketBatchIntegrityError(
            "full-universe scope must carry an expected-universe artifact"
        )
    snapshot = load_expected_universe_artifact(silver_root, reference)
    try:
        snapshot.require_manifest_attestation()
    except ValueError as error:
        raise MarketBatchIntegrityError(
            "expected-universe replay did not return a manifest-attested snapshot"
        ) from error
    if not (scope.start_date == scope.end_date == snapshot.trade_date):
        raise MarketBatchIntegrityError(
            "full-universe batch scope must be the snapshot trade_date only"
        )
    created_at = context.created_at if manifest is None else manifest.created_at
    if snapshot.decision_time > created_at:
        raise MarketBatchIntegrityError(
            "expected-universe decision_time cannot be later than batch created_at"
        )
    expected_symbols = set(snapshot.symbols)
    actual_symbols = set(table.column("symbol").to_pylist())
    unexpected = sorted(actual_symbols.difference(expected_symbols))
    if unexpected:
        raise MarketBatchIntegrityError(
            f"full-universe batch contains symbols outside the snapshot: {unexpected}"
        )
    return snapshot


def _batch_reference(manifest: BatchManifest, *, primary_run_id: str) -> ManifestRef:
    matching = tuple(item for item in manifest.source_runs if item.run_id == primary_run_id)
    if len(matching) != 1:
        raise MarketBatchStorageError(
            "primary_run_id must uniquely identify one declared source lineage"
        )
    return ManifestRef(
        path=PurePosixPath(
            "_metadata",
            f"dataset={manifest.dataset.value}",
            "batches",
            f"run_id={primary_run_id}",
            "manifest.json",
        ).as_posix(),
        sha256=manifest.batch_version,
    )


def _require_exact_loaded_manifest(
    loaded: LoadedPartitionedManifest,
    *,
    expected: BatchManifest,
    reference: ManifestRef,
    target: Path,
) -> BatchManifest:
    if not isinstance(loaded.manifest, BatchManifest):
        raise MarketBatchIntegrityError("batch readback returned the wrong manifest type")
    if loaded.manifest != expected or loaded.sha256 != reference.sha256:
        raise MarketBatchIntegrityError("batch readback differs from the published manifest")
    if loaded.manifest.batch_version != reference.sha256:
        raise MarketBatchIntegrityError("batch version does not reproduce its exact reference")
    if loaded.path != target.resolve(strict=True):
        raise MarketBatchIntegrityError("batch readback path differs from its canonical target")
    return loaded.manifest


def _require_existing_safe_directory(path: Path) -> Path:
    supplied = path.absolute()
    _require_existing_path_without_symlinks(supplied)
    resolved = supplied.resolve(strict=True)
    if not resolved.is_dir():
        raise MarketBatchIntegrityError(f"batch root is not a directory: {supplied}")
    return resolved


def _ensure_safe_parent_directories(root: Path, parent: Path) -> None:
    if not parent.is_relative_to(root):
        raise MarketBatchIntegrityError("batch manifest parent escapes the Silver root")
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
            raise MarketBatchIntegrityError(
                f"batch path component cannot be inspected safely: {candidate}"
            ) from error
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise MarketBatchIntegrityError(
                f"batch path component is not a real directory: {candidate}"
            )
        if created:
            _fsync_directory(current)
        current = candidate
    _require_existing_path_without_symlinks(parent)


def _reject_existing_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current = current / component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            return
        except OSError as error:
            raise MarketBatchIntegrityError(
                f"batch path component cannot be inspected safely: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise MarketBatchIntegrityError(f"batch path contains a symbolic link: {current}")


def _require_existing_path_without_symlinks(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current = current / component
        try:
            mode = current.lstat().st_mode
        except OSError as error:
            raise MarketBatchIntegrityError(
                f"batch path is missing or cannot be inspected safely: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise MarketBatchIntegrityError(f"batch path contains a symbolic link: {current}")


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "MarketBatchConflictError",
    "MarketBatchIntegrityError",
    "MarketBatchStorageError",
    "MarketBatchWriteContext",
    "PublishedMarketBatch",
    "publish_market_batch",
]
