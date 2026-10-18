"""Exact replay binding for full-universe daily-market completeness.

Daily-bar completeness is not a property of bar rows alone.  It also depends
on one exact expected-universe snapshot and one exact, same-provider suspension
batch.  This module closes that evidence boundary without publishing bytes.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pyarrow as pa

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.market_data import DailyBarRecord, SuspensionRecord
from ashare_decision_engine.data.market_quality import validate_daily_market_completeness
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.bronze import LoadedBronzeResult
from ashare_decision_engine.storage.manifest import ManifestIntegrityError
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    SUSPENSION_SPEC,
    MarketStorageError,
    canonical_market_table_content_hash,
    market_table_to_records,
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
from ashare_decision_engine.storage.partitioned_io import (
    PartitionedManifestIntegrityError,
    load_referenced_manifest,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    ManifestRef,
)
from ashare_decision_engine.storage.quality_artifact import (
    LoadedQualityReport,
    QualityArtifactIntegrityError,
    QualityReportArtifact,
    quality_report_reference,
    quality_report_summary,
    verify_quality_evidence,
)
from ashare_decision_engine.storage.universe_artifact import (
    ExpectedUniverseArtifactIntegrityError,
    load_expected_universe_artifact,
)


class DailyMarketCompletenessIntegrityError(ManifestIntegrityError):
    """Raised when daily completeness cannot be reproduced exactly."""


@dataclass(frozen=True, slots=True)
class ReplayedDailyMarketCompleteness:
    """Inspectable proof of every input to one daily completeness result."""

    bar_batch_reference: ManifestRef
    bar_manifest: BatchManifest
    suspension_batch_reference: ManifestRef
    suspension_manifest: BatchManifest
    suspension_quality_report: LoadedQualityReport
    expected_universe: ExpectedUniverseSnapshot
    bar_bronze_results: tuple[LoadedBronzeResult, ...]
    bar_normalization: ReplayedMarketNormalization
    suspension_bronze_results: tuple[LoadedBronzeResult, ...]
    suspension_normalization: ReplayedMarketNormalization
    bar_records: tuple[DailyBarRecord, ...]
    suspension_records: tuple[SuspensionRecord, ...]
    recomputed_report: QualityReportArtifact


def verify_daily_market_completeness_binding(
    *,
    data_root: Path,
    bar_batch_reference: ManifestRef,
    bar_manifest: BatchManifest,
    bar_table: pa.Table,
    declared_report: QualityReportArtifact,
) -> ReplayedDailyMarketCompleteness:
    """Recompute and exactly bind a full-universe daily-bar quality report.

    The bar manifest may still be in a publisher's pre-publication phase.  Its
    suspension dependency, expected universe and all Bronze inputs must already
    exist immutably and are loaded by exact reference.  ``declared_report`` is
    the canonical artifact that the caller will publish (or has exact-loaded);
    its equality with the deterministic recomputation is structural, not merely
    a status or issue-code comparison.
    """

    _validate_inputs(
        data_root=data_root,
        bar_batch_reference=bar_batch_reference,
        bar_manifest=bar_manifest,
        bar_table=bar_table,
        declared_report=declared_report,
    )
    silver_root = (data_root / "silver").absolute()

    try:
        primary_run_id, primary_provider = _bar_primary_identity(
            bar_batch_reference,
            bar_manifest,
        )
        canonical_bars = strict_cast_market_table(bar_table, spec=DAILY_BAR_SPEC)
        _verify_bar_table(
            canonical_bars,
            manifest=bar_manifest,
            primary_run_id=primary_run_id,
            primary_provider=primary_provider,
        )
        bar_records = _daily_bar_records(canonical_bars)

        universe_reference = bar_manifest.scope.expected_universe_snapshot
        if universe_reference is None:
            raise DailyMarketCompletenessIntegrityError(
                "full-universe daily-bar batch is missing expected-universe evidence"
            )
        expected_universe = load_expected_universe_artifact(
            silver_root,
            universe_reference,
        )
        expected_universe.require_manifest_attestation()
        if not (
            bar_manifest.scope.start_date
            == bar_manifest.scope.end_date
            == expected_universe.trade_date
        ):
            raise DailyMarketCompletenessIntegrityError(
                "daily-bar scope must equal the attested universe trade_date"
            )
        if expected_universe.decision_time > bar_manifest.created_at:
            raise DailyMarketCompletenessIntegrityError(
                "expected-universe decision_time is later than the daily-bar batch"
            )
        if bar_manifest.quality.expected_rows != expected_universe.universe_count:
            raise DailyMarketCompletenessIntegrityError(
                "daily-bar quality expected_rows differs from the attested universe count"
            )

        verified_bar_bronze = verify_market_bronze_lineage(
            data_root,
            dataset=DatasetName.DAILY_BAR,
            owner_created_at=bar_manifest.created_at,
            source_runs=bar_manifest.source_runs,
        )
        bar_normalization = verify_market_batch_normalization(
            spec=DAILY_BAR_SPEC,
            batch_reference=bar_batch_reference,
            manifest=bar_manifest,
            bronze_results=verified_bar_bronze.results,
            expected_universe=expected_universe,
            supplied_table=canonical_bars,
        )

        evidence = bar_manifest.daily_completeness
        if evidence is None:
            raise DailyMarketCompletenessIntegrityError(
                "full-universe daily-bar batch is missing daily completeness evidence"
            )
        loaded_suspension = load_referenced_manifest(
            silver_root,
            evidence.suspension_batch,
            expected_type=BatchManifest,
        )
        if not isinstance(loaded_suspension.manifest, BatchManifest):
            raise DailyMarketCompletenessIntegrityError(
                "daily completeness reference did not load a BatchManifest"
            )
        suspension_manifest = loaded_suspension.manifest
        _verify_suspension_manifest(
            reference=evidence.suspension_batch,
            manifest=suspension_manifest,
            bar_manifest=bar_manifest,
        )
        suspension_quality = verify_quality_evidence(
            silver_root,
            suspension_manifest.quality,
        )
        if suspension_quality.report.status is QualityStatus.RED:
            raise DailyMarketCompletenessIntegrityError(
                "RED-quality suspension evidence cannot explain daily completeness"
            )

        verified_bronze = verify_market_bronze_lineage(
            data_root,
            dataset=DatasetName.SUSPENSION,
            owner_created_at=suspension_manifest.created_at,
            source_runs=suspension_manifest.source_runs,
        )
        suspension_normalization = verify_market_batch_normalization(
            spec=SUSPENSION_SPEC,
            batch_reference=evidence.suspension_batch,
            manifest=suspension_manifest,
            bronze_results=verified_bronze.results,
            expected_universe=expected_universe,
        )
        suspension_provider = suspension_normalization.primary_source.result.provider
        if suspension_provider != primary_provider:
            raise DailyMarketCompletenessIntegrityError(
                "daily-bar and suspension evidence must use the same primary provider"
            )
        suspension_records = _suspension_records(suspension_normalization.table)

        recomputed = QualityReportArtifact.from_quality_report(
            validate_daily_market_completeness(
                expected_universe=expected_universe,
                bars=bar_records,
                suspensions=suspension_records,
                primary_provider=primary_provider,
            )
        )
        _verify_declared_report(
            manifest=bar_manifest,
            declared=declared_report,
            recomputed=recomputed,
        )
    except DailyMarketCompletenessIntegrityError:
        raise
    except (
        ExpectedUniverseArtifactIntegrityError,
        MarketBronzeLineageError,
        MarketNormalizationIntegrityError,
        MarketStorageError,
        PartitionedManifestIntegrityError,
        QualityArtifactIntegrityError,
        TypeError,
        ValueError,
    ) as error:
        raise DailyMarketCompletenessIntegrityError(
            f"daily completeness replay failed: {error}"
        ) from error

    return ReplayedDailyMarketCompleteness(
        bar_batch_reference=bar_batch_reference,
        bar_manifest=bar_manifest,
        suspension_batch_reference=evidence.suspension_batch,
        suspension_manifest=suspension_manifest,
        suspension_quality_report=suspension_quality,
        expected_universe=expected_universe,
        bar_bronze_results=verified_bar_bronze.results,
        bar_normalization=bar_normalization,
        suspension_bronze_results=verified_bronze.results,
        suspension_normalization=suspension_normalization,
        bar_records=bar_records,
        suspension_records=suspension_records,
        recomputed_report=recomputed,
    )


def _validate_inputs(
    *,
    data_root: Path,
    bar_batch_reference: ManifestRef,
    bar_manifest: BatchManifest,
    bar_table: pa.Table,
    declared_report: QualityReportArtifact,
) -> None:
    if not isinstance(data_root, Path):
        raise TypeError("data_root must be a Path")
    if not isinstance(bar_batch_reference, ManifestRef):
        raise TypeError("bar_batch_reference must be a ManifestRef")
    if not isinstance(bar_manifest, BatchManifest):
        raise TypeError("bar_manifest must be a BatchManifest")
    if not isinstance(bar_table, pa.Table):
        raise TypeError("bar_table must be a pyarrow.Table")
    if not isinstance(declared_report, QualityReportArtifact):
        raise TypeError("declared_report must be a QualityReportArtifact")
    if bar_manifest.dataset is not DatasetName.DAILY_BAR:
        raise DailyMarketCompletenessIntegrityError(
            "daily completeness binding requires a daily_bar BatchManifest"
        )
    if not bar_manifest.scope.full_expected_universe:
        raise DailyMarketCompletenessIntegrityError(
            "daily completeness binding requires full_expected_universe scope"
        )
    if (
        bar_manifest.table != DAILY_BAR_SPEC.table
        or bar_manifest.schema_version != DAILY_BAR_SPEC.schema_version
        or bar_manifest.canonical_schema_fingerprint != DAILY_BAR_SPEC.schema_fingerprint
    ):
        raise DailyMarketCompletenessIntegrityError(
            "daily-bar manifest does not match the canonical daily-bar storage spec"
        )


def _bar_primary_identity(
    reference: ManifestRef,
    manifest: BatchManifest,
) -> tuple[str, str]:
    if reference.sha256 != manifest.batch_version:
        raise DailyMarketCompletenessIntegrityError(
            "daily-bar batch reference SHA-256 does not equal its manifest version"
        )
    parts = PurePosixPath(reference.path).parts
    if (
        len(parts) != 5
        or parts[:3] != ("_metadata", "dataset=daily_bar", "batches")
        or not parts[3].startswith("run_id=")
        or not parts[3].removeprefix("run_id=")
        or parts[4] != "manifest.json"
    ):
        raise DailyMarketCompletenessIntegrityError(
            "daily-bar batch reference is not its canonical primary-run path"
        )
    primary_run_id = parts[3].removeprefix("run_id=")
    matches = tuple(source for source in manifest.source_runs if source.run_id == primary_run_id)
    if len(matches) != 1:
        raise DailyMarketCompletenessIntegrityError(
            "daily-bar reference must bind exactly one source lineage"
        )
    return primary_run_id, matches[0].provider


def _verify_bar_table(
    table: pa.Table,
    *,
    manifest: BatchManifest,
    primary_run_id: str,
    primary_provider: str,
) -> None:
    if table.num_rows != manifest.quality.accepted_rows:
        raise DailyMarketCompletenessIntegrityError(
            "daily-bar table row count differs from accepted_rows"
        )
    if canonical_market_table_content_hash(table, spec=DAILY_BAR_SPEC) != (
        manifest.accepted_content_hash
    ):
        raise DailyMarketCompletenessIntegrityError(
            "daily-bar table content differs from accepted_content_hash"
        )
    for index, row in enumerate(table.select(("provider", "pit")).to_pylist()):
        pit = row["pit"]
        if (
            row["provider"] != primary_provider
            or not isinstance(pit, dict)
            or pit.get("ingestion_run_id") != primary_run_id
        ):
            raise DailyMarketCompletenessIntegrityError(
                f"daily-bar row {index} is not owned by the referenced primary run"
            )


def _verify_suspension_manifest(
    *,
    reference: ManifestRef,
    manifest: BatchManifest,
    bar_manifest: BatchManifest,
) -> None:
    if (
        manifest.dataset is not DatasetName.SUSPENSION
        or manifest.table != SUSPENSION_SPEC.table
        or manifest.schema_version != SUSPENSION_SPEC.schema_version
        or manifest.canonical_schema_fingerprint != SUSPENSION_SPEC.schema_fingerprint
    ):
        raise DailyMarketCompletenessIntegrityError(
            "daily completeness evidence is not a canonical suspension batch"
        )
    if manifest.batch_version != reference.sha256:
        raise DailyMarketCompletenessIntegrityError(
            "suspension batch version differs from its exact reference"
        )
    if manifest.quality.summary.status is QualityStatus.RED:
        raise DailyMarketCompletenessIntegrityError(
            "RED-quality suspension evidence cannot explain daily completeness"
        )
    if not manifest.scope.full_expected_universe or manifest.scope != bar_manifest.scope:
        raise DailyMarketCompletenessIntegrityError(
            "suspension and daily-bar batches must bind the exact same full scope"
        )
    if manifest.created_at > bar_manifest.created_at:
        raise DailyMarketCompletenessIntegrityError(
            "suspension batch created_at is later than the daily-bar batch"
        )


def _daily_bar_records(table: pa.Table) -> tuple[DailyBarRecord, ...]:
    records = market_table_to_records(table, spec=DAILY_BAR_SPEC)
    if any(not isinstance(record, DailyBarRecord) for record in records):
        raise DailyMarketCompletenessIntegrityError(
            "canonical daily-bar table reconstructed a non-bar record"
        )
    return tuple(record for record in records if isinstance(record, DailyBarRecord))


def _suspension_records(table: pa.Table) -> tuple[SuspensionRecord, ...]:
    records = market_table_to_records(table, spec=SUSPENSION_SPEC)
    if any(not isinstance(record, SuspensionRecord) for record in records):
        raise DailyMarketCompletenessIntegrityError(
            "canonical suspension table reconstructed a non-suspension record"
        )
    return tuple(record for record in records if isinstance(record, SuspensionRecord))


def _verify_declared_report(
    *,
    manifest: BatchManifest,
    declared: QualityReportArtifact,
    recomputed: QualityReportArtifact,
) -> None:
    if declared != recomputed:
        raise DailyMarketCompletenessIntegrityError(
            "declared daily-bar QualityReport differs from deterministic completeness replay"
        )
    if manifest.quality.report != quality_report_reference(declared):
        raise DailyMarketCompletenessIntegrityError(
            "daily-bar quality reference differs from the canonical declared report"
        )
    if manifest.quality.summary != quality_report_summary(declared):
        raise DailyMarketCompletenessIntegrityError(
            "daily-bar quality summary differs from the canonical declared report"
        )
    if manifest.quality.observed_rows != declared.row_count:
        raise DailyMarketCompletenessIntegrityError(
            "daily-bar quality observed_rows differs from the canonical declared report"
        )


__all__ = [
    "DailyMarketCompletenessIntegrityError",
    "ReplayedDailyMarketCompleteness",
    "verify_daily_market_completeness_binding",
]
