"""Transactional registration of provider runs and immutable Silver versions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path, PurePosixPath
from typing import cast
from zoneinfo import ZoneInfo

import pyarrow as pa

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.storage.bronze import LoadedBronzeResult
from ashare_decision_engine.storage.catalog import transaction
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestIntegrityError, load_manifest
from ashare_decision_engine.storage.market import MarketDatasetSpec
from ashare_decision_engine.storage.market_commit import PublishedMarketDatasetCommit
from ashare_decision_engine.storage.market_normalization_failure import (
    MarketNormalizationFailureIntegrityError,
    PublishedMarketNormalizationFailure,
    ReplayedMarketNormalizationFailure,
    verify_market_normalization_failure_replay,
)
from ashare_decision_engine.storage.market_reconciliation import (
    ReplayedMarketReconciliation,
)
from ashare_decision_engine.storage.market_replay import (
    VerifiedDailyMarketCompletenessReplay,
    VerifiedMarketDatasetReplay,
    verify_market_dataset_replay,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    DatasetCommitManifest,
    ManifestRef,
    ReconciledBatchManifest,
    SourceRunLineage,
)
from ashare_decision_engine.storage.silver import (
    ANNOUNCEMENT_METADATA_HISTORY_SPEC,
    CORPORATE_ACTION_HISTORY_SPEC,
    FUNDAMENTAL_FACT_PIT_SPEC,
    INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
    PublishedSilverDataset,
    SilverStorageError,
    load_reference_dataset,
)
from ashare_decision_engine.storage.state_connection import (
    INTEGRITY_ERRORS,
    RegistryRow,
    StateConnection,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_PROVIDER_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
DomainRowLineage = frozenset[tuple[str, str, datetime]]


class DatasetRegistryError(ValueError):
    """A run or dataset transition violates the operational registry contract."""


class DatasetRegistryConflictError(DatasetRegistryError):
    """Stored immutable state conflicts with the requested transition."""


@dataclass(frozen=True, slots=True)
class ProviderRunStart:
    """Non-secret source-run identity with an explicit acquisition clock.

    A source-preserving adapter may register an already captured run later,
    using its immutable observation evidence rather than inventing a new fetch.
    """

    run_id: str
    provider: str
    dataset: DatasetName
    request_hash: str
    started_at: datetime
    code_commit: str
    config_hash: str
    expected_rows: int | None = None

    def __post_init__(self) -> None:
        for name in (
            "run_id",
            "provider",
            "request_hash",
            "code_commit",
            "config_hash",
        ):
            _require_nonblank(name, getattr(self, name))
        if _PROVIDER_NAME.fullmatch(self.provider) is None:
            raise ValueError("provider must be a canonical lower-case identifier")
        if not isinstance(self.dataset, DatasetName):
            raise ValueError("dataset must be a DatasetName")
        if self.expected_rows is not None:
            _require_nonnegative_int("expected_rows", self.expected_rows)
        object.__setattr__(
            self,
            "started_at",
            _require_aware_utc(self.started_at, field_name="started_at"),
        )


@dataclass(frozen=True, slots=True)
class DatasetRegistrationResult:
    dataset_version: str
    created_version: bool
    run_already_complete: bool


@dataclass(frozen=True, slots=True)
class MarketNormalizationFailureRegistrationResult:
    """Result of atomically registering one replayed normalization failure."""

    run_id: str
    failure_sha256: str
    created_registration: bool
    run_already_failed: bool


@dataclass(frozen=True, slots=True)
class _VerifiedMarketTriggerReconciliation:
    """One v3 trigger and its independently replayed reconciliation proof."""

    batch_reference: ManifestRef
    batch: ReconciledBatchManifest
    replay: ReplayedMarketReconciliation


def start_provider_run(
    connection: StateConnection,
    run: ProviderRunStart,
) -> bool:
    """Insert a RUNNING request, or verify an identical prior start call."""

    with transaction(connection, immediate=True):
        existing = _provider_run_or_none(connection, run.run_id)
        if existing is not None:
            _require_same_run_start(existing, run)
            return False
        connection.execute(
            """
            INSERT INTO provider_runs(
                run_id, provider, dataset, request_hash, started_at, status,
                expected_rows, warning_count, code_commit, config_hash
            )
            VALUES (?, ?, ?, ?, ?, 'RUNNING', ?, 0, ?, ?)
            """,
            (
                run.run_id,
                run.provider,
                run.dataset.value,
                run.request_hash,
                _utc_text(run.started_at),
                run.expected_rows,
                run.code_commit,
                run.config_hash,
            ),
        )
    return True


def complete_provider_run(
    connection: StateConnection,
    *,
    run_id: str,
    ended_at: datetime,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    source_schema_fingerprint: str,
    warning_count: int = 0,
) -> bool:
    """Complete a non-publishing run, such as a fallback comparison request."""

    counts = _validated_counts(
        received_rows=received_rows,
        accepted_rows=accepted_rows,
        rejected_rows=rejected_rows,
        warning_count=warning_count,
    )
    _require_nonblank("source_schema_fingerprint", source_schema_fingerprint)
    normalized_end = _require_aware_utc(ended_at, field_name="ended_at")
    with transaction(connection, immediate=True):
        row = _provider_run(connection, run_id)
        _require_end_not_before_start(row, normalized_end)
        if str(row["status"]) == "SUCCESS":
            _require_same_success(
                row,
                ended_at=normalized_end,
                received_rows=counts[0],
                accepted_rows=counts[1],
                rejected_rows=counts[2],
                source_schema_fingerprint=source_schema_fingerprint,
                warning_count=counts[3],
            )
            return False
        _require_running(row)
        connection.execute(
            """
            UPDATE provider_runs
            SET ended_at = ?, status = 'SUCCESS', received_rows = ?, accepted_rows = ?,
                rejected_rows = ?, schema_fingerprint = ?, warning_count = ?,
                error_category = NULL
            WHERE run_id = ?
            """,
            (
                _utc_text(normalized_end),
                counts[0],
                counts[1],
                counts[2],
                source_schema_fingerprint,
                counts[3],
                run_id,
            ),
        )
    return True


def fail_provider_run(
    connection: StateConnection,
    *,
    run_id: str,
    ended_at: datetime,
    error_category: str,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    warning_count: int = 0,
) -> bool:
    """Record a terminal provider failure without advancing any watermark."""

    _require_nonblank("error_category", error_category)
    counts = _validated_counts(
        received_rows=received_rows,
        accepted_rows=accepted_rows,
        rejected_rows=rejected_rows,
        warning_count=warning_count,
    )
    normalized_end = _require_aware_utc(ended_at, field_name="ended_at")
    with transaction(connection, immediate=True):
        row = _provider_run(connection, run_id)
        _require_end_not_before_start(row, normalized_end)
        if str(row["status"]) == "FAILED":
            _require_same_failure(
                row,
                ended_at=normalized_end,
                received_rows=counts[0],
                accepted_rows=counts[1],
                rejected_rows=counts[2],
                warning_count=counts[3],
                error_category=error_category,
            )
            return False
        _require_running(row)
        connection.execute(
            """
            UPDATE provider_runs
            SET ended_at = ?, status = 'FAILED', received_rows = ?, accepted_rows = ?,
                rejected_rows = ?, schema_fingerprint = NULL, warning_count = ?,
                error_category = ?
            WHERE run_id = ?
            """,
            (
                _utc_text(normalized_end),
                counts[0],
                counts[1],
                counts[2],
                counts[3],
                error_category,
                run_id,
            ),
        )
    return True


def register_market_normalization_failure(
    connection: StateConnection,
    published: PublishedMarketNormalizationFailure,
    *,
    layout: LakeLayout,
    spec: MarketDatasetSpec,
    ended_at: datetime,
) -> MarketNormalizationFailureRegistrationResult:
    """Atomically fail one primary run and register its exact replayed evidence.

    Exact filesystem replay and caller-object comparison deliberately happen
    before SQLite acquires its write transaction.  The only database mutation
    is then one ``RUNNING`` -> ``FAILED`` transition paired with one immutable
    ``normalization_failures`` row in the same immediate transaction.
    """

    if not isinstance(published, PublishedMarketNormalizationFailure):
        raise TypeError("published must be a PublishedMarketNormalizationFailure")
    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    normalized_end = _require_aware_utc(ended_at, field_name="ended_at")

    replay, relative_manifest_path = _verify_published_market_normalization_failure(
        published,
        layout=layout,
        spec=spec,
    )
    artifact = replay.loaded.artifact
    primary_lineage, bronze_by_run_id = _normalization_failure_lineage(replay)
    primary_bronze = bronze_by_run_id[artifact.primary_run_id]
    if artifact.created_at > normalized_end:
        raise DatasetRegistryError(
            "normalization failure ended_at cannot precede artifact created_at"
        )

    terminal_counts = _validated_counts(
        received_rows=artifact.observed_rows,
        accepted_rows=0,
        rejected_rows=artifact.observed_rows,
        warning_count=0,
    )
    failure_values = (
        relative_manifest_path,
        replay.loaded.reference.sha256,
        artifact.normalizer_version,
        artifact.failure.kind,
    )

    with transaction(connection, immediate=True):
        primary_run = _provider_run(connection, artifact.primary_run_id)
        _validate_normalization_failure_run_lineage(
            connection,
            replay=replay,
            bronze_by_run_id=bronze_by_run_id,
            primary_run=primary_run,
            primary_lineage=primary_lineage,
            primary_bronze=primary_bronze,
            ended_at=normalized_end,
        )

        existing_failure = _normalization_failure_or_none(
            connection,
            artifact.primary_run_id,
        )
        status = str(primary_run["status"])
        if status == "FAILED":
            _require_same_failure(
                primary_run,
                ended_at=normalized_end,
                received_rows=terminal_counts[0],
                accepted_rows=terminal_counts[1],
                rejected_rows=terminal_counts[2],
                warning_count=terminal_counts[3],
                error_category="normalization_failed",
            )
            if existing_failure is None:
                raise DatasetRegistryConflictError(
                    "FAILED normalization run has no registered failure artifact"
                )
            _require_same_normalization_failure(existing_failure, failure_values)
            _require_failure_artifact_exclusively_claimed(
                connection,
                run_id=artifact.primary_run_id,
                manifest_path=relative_manifest_path,
                manifest_hash=replay.loaded.reference.sha256,
            )
            return MarketNormalizationFailureRegistrationResult(
                run_id=artifact.primary_run_id,
                failure_sha256=replay.loaded.reference.sha256,
                created_registration=False,
                run_already_failed=True,
            )

        if status != "RUNNING":
            raise DatasetRegistryConflictError(
                f"normalization failure primary run is already terminal: {status}"
            )
        _require_clean_running_failure_run(primary_run)
        if existing_failure is not None:
            raise DatasetRegistryConflictError(
                "RUNNING normalization run already has an orphaned failure registration"
            )
        _require_failure_artifact_unclaimed(
            connection,
            run_id=artifact.primary_run_id,
            manifest_path=relative_manifest_path,
            manifest_hash=replay.loaded.reference.sha256,
        )

        cursor = connection.execute(
            """
            UPDATE provider_runs
            SET ended_at = ?, status = 'FAILED', received_rows = ?, accepted_rows = ?,
                rejected_rows = ?, schema_fingerprint = NULL, warning_count = 0,
                error_category = 'normalization_failed'
            WHERE run_id = ? AND status = 'RUNNING'
            """,
            (
                _utc_text(normalized_end),
                terminal_counts[0],
                terminal_counts[1],
                terminal_counts[2],
                artifact.primary_run_id,
            ),
        )
        if cursor.rowcount != 1:
            raise DatasetRegistryConflictError(
                "normalization failure primary run transition was not exclusive"
            )
        try:
            connection.execute(
                """
                INSERT INTO normalization_failures(
                    run_id, manifest_path, manifest_hash, normalizer_version, failure_kind
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (artifact.primary_run_id, *failure_values),
            )
        except INTEGRITY_ERRORS as error:
            raise DatasetRegistryConflictError(
                "normalization failure artifact is already registered incompatibly"
            ) from error

    return MarketNormalizationFailureRegistrationResult(
        run_id=artifact.primary_run_id,
        failure_sha256=replay.loaded.reference.sha256,
        created_registration=True,
        run_already_failed=False,
    )


def register_published_dataset(
    connection: StateConnection,
    published: PublishedSilverDataset,
    *,
    data_root: Path,
    primary_run_id: str,
    ended_at: datetime,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    primary_source_schema_fingerprint: str,
    last_successful_event_date: date,
) -> DatasetRegistrationResult:
    """Atomically complete a primary run, register a version, and advance watermark."""

    return _register_reference_dataset(
        connection, published, data_root=data_root, primary_run_id=primary_run_id,
        ended_at=ended_at, received_rows=received_rows, accepted_rows=accepted_rows,
        rejected_rows=rejected_rows,
        primary_source_schema_fingerprint=primary_source_schema_fingerprint,
        last_successful_event_date=last_successful_event_date,
    )


def _register_reference_dataset(
    connection: StateConnection,
    published: PublishedSilverDataset,
    *,
    data_root: Path,
    primary_run_id: str,
    ended_at: datetime,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    primary_source_schema_fingerprint: str,
    last_successful_event_date: date,
    projected_native_rows: int | None = None,
) -> DatasetRegistrationResult:
    """Shared transaction, after a source-specific adapter's exact replay.

    The public one-to-one entrypoint never supplies projected_native_rows.
    Only a source-bound projection registration may distinguish accepted
    native rows from the canonical manifest's independently verified row count.
    All lineage, count conservation and watermark checks remain common.
    """

    if type(last_successful_event_date) is not date:
        raise ValueError("last_successful_event_date must be a date")
    counts = _validated_counts(
        received_rows=received_rows,
        accepted_rows=accepted_rows,
        rejected_rows=rejected_rows,
        warning_count=published.manifest.quality.warning_count,
    )
    _require_nonblank(
        "primary_source_schema_fingerprint",
        primary_source_schema_fingerprint,
    )
    normalized_end = _require_aware_utc(ended_at, field_name="ended_at")
    manifest = published.manifest
    if projected_native_rows is None:
        if accepted_rows != manifest.row_count:
            raise DatasetRegistryError("accepted_rows must equal the published manifest row_count")
    elif type(projected_native_rows) is not int or projected_native_rows <= 0 or accepted_rows != projected_native_rows:
        raise DatasetRegistryError("accepted_rows must equal replayed native projection rows")
    if not (manifest.min_date <= last_successful_event_date <= manifest.max_date):
        raise DatasetRegistryError(
            "last_successful_event_date must fall within the published date bounds"
        )
    relative_manifest_path, domain_row_lineage = _verify_published_manifest(
        published,
        data_root=data_root,
    )
    preflight_run = _provider_run(connection, primary_run_id)
    _require_published_run_expected_rows_match(
        preflight_run,
        received_rows=counts[0],
    )
    with transaction(connection, immediate=True):
        run = _provider_run(connection, primary_run_id)
        _require_published_run_expected_rows_match(
            run,
            received_rows=counts[0],
        )
        if str(run["dataset"]) != manifest.dataset.value:
            raise DatasetRegistryConflictError(
                "provider run dataset does not match published dataset"
            )
        if domain_row_lineage is not None:
            _validate_registered_domain_primary_run(
                run,
                published,
                primary_run_id=primary_run_id,
                primary_source_schema_fingerprint=(
                    primary_source_schema_fingerprint
                ),
                domain_row_lineage=domain_row_lineage,
            )
        status = str(run["status"])
        if status == "SUCCESS":
            if normalized_end < manifest.created_at:
                raise DatasetRegistryError(
                    "ended_at cannot be earlier than the published dataset created_at"
                )
            _require_same_success(
                run,
                ended_at=normalized_end,
                received_rows=counts[0],
                accepted_rows=counts[1],
                rejected_rows=counts[2],
                source_schema_fingerprint=primary_source_schema_fingerprint,
                warning_count=counts[3],
            )
            _require_registered_version(
                connection,
                published,
                relative_manifest_path=relative_manifest_path,
            )
            _require_same_watermark(
                connection,
                dataset=manifest.dataset,
                dataset_version=manifest.dataset_version,
                run_id=primary_run_id,
                event_date=last_successful_event_date,
                updated_at=normalized_end,
            )
            return DatasetRegistrationResult(
                dataset_version=manifest.dataset_version,
                created_version=False,
                run_already_complete=True,
            )
        _require_running(run)
        _require_end_not_before_start(run, normalized_end)
        if normalized_end < manifest.created_at:
            raise DatasetRegistryError(
                "ended_at cannot be earlier than the published dataset created_at"
            )
        existing_version = _dataset_version(connection, manifest.dataset_version)
        if existing_version is None:
            _validate_creation_lineage(
                connection,
                run,
                published,
                primary_run_id=primary_run_id,
                primary_source_schema_fingerprint=primary_source_schema_fingerprint,
                domain_row_lineage=domain_row_lineage,
            )

        created_version = _insert_or_verify_dataset_version(
            connection,
            published,
            relative_manifest_path=relative_manifest_path,
            existing=existing_version,
        )
        connection.execute(
            """
            UPDATE provider_runs
            SET ended_at = ?, status = 'SUCCESS', received_rows = ?, accepted_rows = ?,
                rejected_rows = ?, schema_fingerprint = ?, warning_count = ?,
                error_category = NULL
            WHERE run_id = ?
            """,
            (
                _utc_text(normalized_end),
                counts[0],
                counts[1],
                counts[2],
                primary_source_schema_fingerprint,
                counts[3],
                primary_run_id,
            ),
        )
        _advance_watermark(
            connection,
            dataset=manifest.dataset,
            dataset_version=manifest.dataset_version,
            run_id=primary_run_id,
            event_date=last_successful_event_date,
            updated_at=normalized_end,
        )

    return DatasetRegistrationResult(
        dataset_version=manifest.dataset_version,
        created_version=created_version,
        run_already_complete=False,
    )


def register_market_dataset_commit(
    connection: StateConnection,
    published: PublishedMarketDatasetCommit,
    *,
    data_root: Path,
    spec: MarketDatasetSpec,
    primary_run_id: str,
    ended_at: datetime,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    primary_source_schema_fingerprint: str,
    last_successful_event_date: date,
) -> DatasetRegistrationResult:
    """Register a forward-only market head; event-watermark regressions fail."""
    return _register_market_dataset_commit(
        connection, published, data_root=data_root, spec=spec,
        primary_run_id=primary_run_id, ended_at=ended_at, received_rows=received_rows,
        accepted_rows=accepted_rows, rejected_rows=rejected_rows,
        primary_source_schema_fingerprint=primary_source_schema_fingerprint,
        last_successful_event_date=last_successful_event_date, historical_backfill=False,
    )


MARKET_BACKFILL_POLICY_VERSION = "historical-backfill.preserve-high-water.v1"


def register_market_backfill_commit(
    connection: StateConnection,
    published: PublishedMarketDatasetCommit,
    *,
    data_root: Path,
    spec: MarketDatasetSpec,
    primary_run_id: str,
    ended_at: datetime,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    primary_source_schema_fingerprint: str,
    last_successful_event_date: date,
) -> DatasetRegistrationResult:
    """Admit older observations while preserving an existing event high-water mark.

    The historical trigger must end strictly before the registered parent event
    date. The verified cumulative root must retain that same maximum date. All
    exact-source replay, run-lineage, count and transactional parent CAS checks
    are shared with forward registration. This cannot bootstrap a dataset.
    """
    return _register_market_dataset_commit(
        connection, published, data_root=data_root, spec=spec,
        primary_run_id=primary_run_id, ended_at=ended_at, received_rows=received_rows,
        accepted_rows=accepted_rows, rejected_rows=rejected_rows,
        primary_source_schema_fingerprint=primary_source_schema_fingerprint,
        last_successful_event_date=last_successful_event_date, historical_backfill=True,
    )


def _register_market_dataset_commit(
    connection: StateConnection,
    published: PublishedMarketDatasetCommit,
    *,
    data_root: Path,
    spec: MarketDatasetSpec,
    primary_run_id: str,
    ended_at: datetime,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    primary_source_schema_fingerprint: str,
    last_successful_event_date: date,
    historical_backfill: bool,
) -> DatasetRegistrationResult:
    if not isinstance(published, PublishedMarketDatasetCommit):
        raise TypeError("published must be a PublishedMarketDatasetCommit")
    if not isinstance(data_root, Path):
        raise TypeError("data_root must be a Path")
    if type(last_successful_event_date) is not date:
        raise ValueError("last_successful_event_date must be a date")
    _require_nonblank("primary_run_id", primary_run_id)
    _require_nonblank(
        "primary_source_schema_fingerprint",
        primary_source_schema_fingerprint,
    )
    normalized_end = _require_aware_utc(ended_at, field_name="ended_at")

    replay, relative_manifest_path = _verify_published_market_commit(
        published,
        data_root=data_root,
        spec=spec,
    )
    manifest = published.manifest
    trigger_batches = _market_trigger_batches(replay, manifest=manifest)
    reconciliations = _market_trigger_reconciliations(
        replay,
        manifest=manifest,
        trigger_batches=trigger_batches,
    )
    daily_completeness = _market_trigger_daily_completeness(
        replay,
        manifest=manifest,
        trigger_batches=trigger_batches,
    )
    _require_market_primary_normalization_binding(
        replay,
        manifest=manifest,
        primary_run_id=primary_run_id,
    )
    primary_batch, primary_lineage = _market_primary_trigger_lineage(
        trigger_batches,
        primary_run_id=primary_run_id,
    )
    batch_quality = primary_batch.quality
    counts = _validated_counts(
        received_rows=received_rows,
        accepted_rows=accepted_rows,
        rejected_rows=rejected_rows,
        warning_count=batch_quality.summary.warning_count,
    )
    if counts[:3] != (
        batch_quality.observed_rows,
        batch_quality.accepted_rows,
        batch_quality.rejected_rows,
    ):
        raise DatasetRegistryError(
            "provider row counts must equal the primary trigger batch quality evidence"
        )
    if primary_source_schema_fingerprint != primary_lineage.source_schema_fingerprint:
        raise DatasetRegistryConflictError(
            "primary source schema fingerprint differs from trigger lineage"
        )
    if not (
        primary_batch.scope.start_date <= last_successful_event_date <= primary_batch.scope.end_date
    ):
        raise DatasetRegistryError(
            "last_successful_event_date must fall within the primary trigger batch scope"
        )

    event_watermark = last_successful_event_date
    if historical_backfill:
        if manifest.parent_dataset_version is None or counts[1] == 0 or manifest.max_date is None:
            raise DatasetRegistryError("historical backfill requires a nonempty existing dataset")
        event_watermark = manifest.max_date
        if primary_batch.scope.end_date >= event_watermark:
            raise DatasetRegistryError("historical backfill scope must end before the retained watermark")

    with transaction(connection, immediate=True):
        primary_run = _provider_run(connection, primary_run_id)
        _validate_market_run_lineage(
            connection,
            trigger_batches=trigger_batches,
            bronze_results=replay.bronze_results,
            primary_run_id=primary_run_id,
            primary_run=primary_run,
            primary_batch=primary_batch,
            primary_lineage=primary_lineage,
            primary_ended_at=normalized_end,
            primary_source_schema_fingerprint=primary_source_schema_fingerprint,
            daily_completeness=daily_completeness,
            reconciliations=reconciliations,
        )
        if normalized_end < manifest.created_at:
            raise DatasetRegistryError(
                "ended_at cannot be earlier than the published market commit created_at"
            )

        status = str(primary_run["status"])
        if status == "SUCCESS":
            _require_same_success(
                primary_run,
                ended_at=normalized_end,
                received_rows=counts[0],
                accepted_rows=counts[1],
                rejected_rows=counts[2],
                source_schema_fingerprint=primary_source_schema_fingerprint,
                warning_count=counts[3],
            )
            _require_market_dataset_version(
                connection,
                manifest=manifest,
                reference=published.ref,
                relative_manifest_path=relative_manifest_path,
            )
            _require_exact_market_watermark(
                connection,
                dataset=manifest.dataset,
                dataset_version=manifest.dataset_version,
                run_id=primary_run_id,
                event_date=event_watermark,
                updated_at=normalized_end,
            )
            return DatasetRegistrationResult(
                dataset_version=manifest.dataset_version,
                created_version=False,
                run_already_complete=True,
            )

        _require_running(primary_run)
        _require_end_not_before_start(primary_run, normalized_end)
        current_watermark = _validate_market_parent_cas(
            connection,
            replay=replay,
            manifest=manifest,
        )
        if current_watermark is not None:
            stored_date = _parse_date_text(str(current_watermark["last_successful_event_date"]))
            stored_updated_at = _parse_utc_text(str(current_watermark["updated_at"]))
            if historical_backfill and event_watermark != stored_date:
                raise DatasetRegistryConflictError("historical backfill must preserve the event watermark")
            if event_watermark < stored_date:
                raise DatasetRegistryConflictError("watermark event date cannot move backward")
            if normalized_end < stored_updated_at:
                raise DatasetRegistryConflictError("watermark update time cannot move backward")

        existing_version = _dataset_version(connection, manifest.dataset_version)
        created_version = _insert_or_verify_market_dataset_version(
            connection,
            manifest=manifest,
            reference=published.ref,
            relative_manifest_path=relative_manifest_path,
            existing=existing_version,
        )
        connection.execute(
            """
            UPDATE provider_runs
            SET ended_at = ?, status = 'SUCCESS', received_rows = ?, accepted_rows = ?,
                rejected_rows = ?, schema_fingerprint = ?, warning_count = ?,
                error_category = NULL
            WHERE run_id = ?
            """,
            (
                _utc_text(normalized_end),
                counts[0],
                counts[1],
                counts[2],
                primary_source_schema_fingerprint,
                counts[3],
                primary_run_id,
            ),
        )
        _advance_market_watermark_cas(
            connection,
            manifest=manifest,
            run_id=primary_run_id,
            event_date=event_watermark,
            updated_at=normalized_end,
        )

    return DatasetRegistrationResult(
        dataset_version=manifest.dataset_version,
        created_version=created_version,
        run_already_complete=False,
    )


def _insert_or_verify_dataset_version(
    connection: StateConnection,
    published: PublishedSilverDataset,
    *,
    relative_manifest_path: str,
    existing: RegistryRow | None = None,
) -> bool:
    manifest = published.manifest
    if existing is None:
        existing = _dataset_version(connection, manifest.dataset_version)
    values = _dataset_version_values(
        published,
        relative_manifest_path=relative_manifest_path,
    )
    if existing is None:
        connection.execute(
            """
            INSERT INTO dataset_versions(
                dataset_version, dataset, manifest_path, manifest_hash, created_at,
                row_count, min_event_time, max_event_time, quality_status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (manifest.dataset_version, *values),
        )
        return True

    _verify_dataset_version_row(existing, values)
    return False


def _require_registered_version(
    connection: StateConnection,
    published: PublishedSilverDataset,
    *,
    relative_manifest_path: str,
) -> None:
    existing = _dataset_version(connection, published.manifest.dataset_version)
    if existing is None:
        raise DatasetRegistryConflictError(
            "successful run references an unregistered dataset version"
        )
    _verify_dataset_version_row(
        existing,
        _dataset_version_values(
            published,
            relative_manifest_path=relative_manifest_path,
        ),
    )


def _dataset_version_values(
    published: PublishedSilverDataset,
    *,
    relative_manifest_path: str,
) -> tuple[object, ...]:
    manifest = published.manifest
    return (
        manifest.dataset.value,
        relative_manifest_path,
        published.manifest_sha256,
        _utc_text(manifest.created_at),
        manifest.row_count,
        _event_date_text(manifest.min_date),
        _event_date_text(manifest.max_date),
        manifest.quality.status.value.upper(),
    )


def _verify_dataset_version_row(
    existing: RegistryRow,
    expected: tuple[object, ...],
) -> None:
    stored = tuple(
        existing[name]
        for name in (
            "dataset",
            "manifest_path",
            "manifest_hash",
            "created_at",
            "row_count",
            "min_event_time",
            "max_event_time",
            "quality_status",
        )
    )
    if stored != expected:
        raise DatasetRegistryConflictError(
            "existing dataset version disagrees with immutable manifest metadata"
        )


def _validate_creation_lineage(
    connection: StateConnection,
    run: RegistryRow,
    published: PublishedSilverDataset,
    *,
    primary_run_id: str,
    primary_source_schema_fingerprint: str,
    domain_row_lineage: DomainRowLineage | None,
) -> None:
    manifest = published.manifest
    if primary_run_id not in manifest.run_ids:
        raise DatasetRegistryConflictError("new manifest does not include its primary run")
    lineage_rows = {primary_run_id: run}
    for lineage_run_id in manifest.run_ids:
        if lineage_run_id == primary_run_id:
            continue
        supporting_run = _provider_run(connection, lineage_run_id)
        if str(supporting_run["status"]) != "SUCCESS":
            raise DatasetRegistryConflictError(
                "supporting manifest runs must be SUCCESS before publication"
            )
        lineage_rows[lineage_run_id] = supporting_run

    if domain_row_lineage is not None:
        for lineage_run_id, registered_run in lineage_rows.items():
            if lineage_run_id == primary_run_id:
                continue
            supporting_ended_at = registered_run["ended_at"]
            if supporting_ended_at is None:
                raise DatasetRegistryConflictError(
                    "supporting registered-domain run has no completion time"
                )
            supporting_started = _parse_utc_text(str(registered_run["started_at"]))
            normalized_supporting_end = _parse_utc_text(str(supporting_ended_at))
            if (
                supporting_started > normalized_supporting_end
                or normalized_supporting_end > manifest.created_at
            ):
                raise DatasetRegistryConflictError(
                    "supporting registered-domain run time contradicts artifact creation"
                )

    if any(
        str(lineage_run["dataset"]) != manifest.dataset.value
        for lineage_run in lineage_rows.values()
    ):
        raise DatasetRegistryConflictError(
            "manifest lineage contains a run for a different dataset"
        )
    providers = tuple(sorted({str(item["provider"]) for item in lineage_rows.values()}))
    requests = tuple(sorted({str(item["request_hash"]) for item in lineage_rows.values()}))
    schemas = tuple(
        sorted(
            {
                primary_source_schema_fingerprint,
                *(
                    str(item["schema_fingerprint"])
                    for lineage_id, item in lineage_rows.items()
                    if lineage_id != primary_run_id
                ),
            }
        )
    )
    if providers != manifest.providers:
        raise DatasetRegistryConflictError("manifest providers disagree with run lineage")
    if requests != manifest.request_fingerprints:
        raise DatasetRegistryConflictError("manifest requests disagree with run lineage")
    if schemas != manifest.source_schema_fingerprints:
        raise DatasetRegistryConflictError("manifest schemas disagree with run lineage")
    if domain_row_lineage is not None:
        for row_run_id, row_provider, ingested_at in domain_row_lineage:
            row_lineage_run = lineage_rows.get(row_run_id)
            if (
                row_lineage_run is None
                or str(row_lineage_run["provider"]) != row_provider
            ):
                raise DatasetRegistryConflictError(
                    "registered row run/provider pair disagrees with provider-run lineage"
                )
            if _parse_utc_text(str(row_lineage_run["started_at"])) > ingested_at:
                raise DatasetRegistryConflictError(
                    "registered row ingestion predates its provider run"
                )
            if row_run_id != primary_run_id:
                normalized_supporting_end = _parse_utc_text(
                    str(row_lineage_run["ended_at"])
                )
                if ingested_at > normalized_supporting_end:
                    raise DatasetRegistryConflictError(
                        "supporting registered-domain run time contradicts row lineage"
                    )
    if any(str(item["code_commit"]) != manifest.code_commit for item in lineage_rows.values()):
        raise DatasetRegistryConflictError("manifest code commit differs from run lineage")
    if any(str(item["config_hash"]) != manifest.config_hash for item in lineage_rows.values()):
        raise DatasetRegistryConflictError("manifest config hash differs from run lineage")


def _validate_registered_domain_primary_run(
    run: RegistryRow,
    published: PublishedSilverDataset,
    *,
    primary_run_id: str,
    primary_source_schema_fingerprint: str,
    domain_row_lineage: DomainRowLineage,
) -> None:
    """Bind every registered-domain admission to its exact trigger evidence."""

    manifest = published.manifest
    provider = str(run["provider"])
    primary_ingestion_times = tuple(
        ingested_at
        for row_run_id, row_provider, ingested_at in domain_row_lineage
        if row_run_id == primary_run_id and row_provider == provider
    )
    if (
        primary_run_id not in manifest.run_ids
        or not primary_ingestion_times
        or str(run["request_hash"]) not in manifest.request_fingerprints
        or primary_source_schema_fingerprint
        not in manifest.source_schema_fingerprints
        or str(run["code_commit"]) != manifest.code_commit
        or str(run["config_hash"]) != manifest.config_hash
    ):
        raise DatasetRegistryConflictError(
            "registered-domain primary run disagrees with immutable artifact lineage"
        )
    started_at = _parse_utc_text(str(run["started_at"]))
    if any(started_at > ingested_at for ingested_at in primary_ingestion_times):
        raise DatasetRegistryConflictError(
            "registered-domain row ingestion predates its primary provider run"
        )


def _verify_published_market_commit(
    published: PublishedMarketDatasetCommit,
    *,
    data_root: Path,
    spec: MarketDatasetSpec,
) -> tuple[VerifiedMarketDatasetReplay, str]:
    relative_manifest_path = _safe_manifest_path(published.path, data_root=data_root)
    expected_manifest_path = PurePosixPath("silver", published.ref.path).as_posix()
    if relative_manifest_path != expected_manifest_path:
        raise DatasetRegistryError(
            "market commit path does not match its canonical data-root location"
        )

    canonical_data_root = data_root.absolute().resolve(strict=True)
    try:
        replay = verify_market_dataset_replay(
            canonical_data_root,
            published.ref,
            spec=spec,
        )
    except (ManifestIntegrityError, OSError) as error:
        raise DatasetRegistryError(
            f"published market dataset failed complete replay: {error}"
        ) from error
    if not replay.history.generations:
        raise DatasetRegistryError("published market replay has no dataset head")
    loaded_head = replay.history.generations[0].commit
    try:
        supplied_path = published.path.resolve(strict=True)
    except OSError as error:
        raise DatasetRegistryError("published market commit path is missing") from error
    if (
        loaded_head.path != supplied_path
        or loaded_head.sha256 != published.ref.sha256
        or loaded_head.manifest != published.manifest
        or published.manifest.dataset_version != published.ref.sha256
    ):
        raise DatasetRegistryConflictError(
            "PublishedMarketDatasetCommit does not equal the exact replayed head"
        )

    quality_relative_path = _safe_manifest_path(
        published.quality_report_path,
        data_root=data_root,
    )
    expected_quality_path = PurePosixPath(
        "silver",
        published.manifest.quality.report.path,
    ).as_posix()
    matching_quality = tuple(
        report
        for report in replay.quality_reports
        if report.ref == published.manifest.quality.report
    )
    if (
        quality_relative_path != expected_quality_path
        or len(matching_quality) != 1
        or published.quality_report_path.resolve(strict=True) != matching_quality[0].path
    ):
        raise DatasetRegistryConflictError(
            "published commit quality-report path differs from exact replay"
        )
    if published.bronze_results != replay.bronze_results:
        raise DatasetRegistryConflictError("published Bronze lineage differs from exact replay")
    return replay, relative_manifest_path


def _verify_published_market_normalization_failure(
    published: PublishedMarketNormalizationFailure,
    *,
    layout: LakeLayout,
    spec: MarketDatasetSpec,
) -> tuple[ReplayedMarketNormalizationFailure, str]:
    relative_manifest_path = _safe_manifest_path(
        published.path,
        data_root=layout.root,
    )
    expected_manifest_path = PurePosixPath(
        "silver",
        published.reference.path,
    ).as_posix()
    if relative_manifest_path != expected_manifest_path:
        raise DatasetRegistryError(
            "normalization failure path does not match its canonical data-root location"
        )
    try:
        replay = verify_market_normalization_failure_replay(
            layout=layout,
            reference=published.reference,
            spec=spec,
        )
    except (MarketNormalizationFailureIntegrityError, OSError) as error:
        raise DatasetRegistryError(
            f"published normalization failure failed exact replay: {error}"
        ) from error
    try:
        supplied_path = published.path.resolve(strict=True)
    except OSError as error:
        raise DatasetRegistryError("published normalization failure path is missing") from error
    if (
        published.artifact != replay.loaded.artifact
        or published.reference != replay.loaded.reference
        or supplied_path != replay.loaded.path
        or published.replayed != replay
    ):
        raise DatasetRegistryConflictError(
            "PublishedMarketNormalizationFailure differs from its exact replay"
        )
    return replay, relative_manifest_path


def _normalization_failure_lineage(
    replay: ReplayedMarketNormalizationFailure,
) -> tuple[SourceRunLineage, dict[str, LoadedBronzeResult]]:
    artifact = replay.loaded.artifact
    bronze_by_reference = {
        (item.reference.path, item.reference.sha256): item for item in replay.bronze_results
    }
    if len(bronze_by_reference) != len(replay.bronze_results):
        raise DatasetRegistryError(
            "normalization failure replay returned duplicate exact Bronze results"
        )
    by_run_id: dict[str, LoadedBronzeResult] = {}
    primary_lineage: SourceRunLineage | None = None
    for lineage in artifact.source_runs:
        bronze = bronze_by_reference.get(
            (lineage.source_manifest.path, lineage.source_manifest.sha256)
        )
        if bronze is None or bronze.source_lineage != lineage:
            raise DatasetRegistryConflictError(
                "normalization failure lineage has no exact verified Bronze result"
            )
        if lineage.run_id in by_run_id:
            raise DatasetRegistryError("normalization failure lineage repeats a provider run")
        by_run_id[lineage.run_id] = bronze
        if lineage.run_id == artifact.primary_run_id:
            primary_lineage = lineage
    if len(by_run_id) != len(replay.bronze_results):
        raise DatasetRegistryConflictError(
            "normalization failure replay contains undeclared Bronze results"
        )
    if primary_lineage is None:
        raise DatasetRegistryConflictError(
            "normalization failure primary run is absent from exact lineage"
        )
    primary_bronze = by_run_id[artifact.primary_run_id]
    if primary_bronze.manifest.row_count != artifact.observed_rows:
        raise DatasetRegistryConflictError(
            "normalization failure row count differs from exact primary Bronze"
        )
    return primary_lineage, by_run_id


def _validate_normalization_failure_run_lineage(
    connection: StateConnection,
    *,
    replay: ReplayedMarketNormalizationFailure,
    bronze_by_run_id: dict[str, LoadedBronzeResult],
    primary_run: RegistryRow,
    primary_lineage: SourceRunLineage,
    primary_bronze: LoadedBronzeResult,
    ended_at: datetime,
) -> None:
    artifact = replay.loaded.artifact
    _require_failure_run_start_matches(
        primary_run,
        lineage=primary_lineage,
        dataset=artifact.dataset,
        code_commit=artifact.code_commit,
        config_hash=artifact.config_hash,
    )
    primary_started_at = _parse_utc_text(str(primary_run["started_at"]))
    if primary_started_at > primary_bronze.manifest.observed_at:
        raise DatasetRegistryConflictError(
            "primary run started_at cannot follow its exact Bronze observation"
        )
    if primary_bronze.manifest.observed_at > artifact.created_at:
        raise DatasetRegistryConflictError(
            "primary exact Bronze observation cannot follow failure artifact creation"
        )
    if artifact.created_at > ended_at:
        raise DatasetRegistryError(
            "normalization failure artifact creation cannot follow run completion"
        )

    for lineage in artifact.source_runs:
        bronze = bronze_by_run_id[lineage.run_id]
        if lineage.run_id == artifact.primary_run_id:
            if lineage != primary_lineage or bronze != primary_bronze:
                raise DatasetRegistryConflictError(
                    "normalization failure primary lineage is ambiguous"
                )
            continue
        run = _provider_run(connection, lineage.run_id)
        _require_failure_run_start_matches(
            run,
            lineage=lineage,
            dataset=artifact.dataset,
            code_commit=artifact.code_commit,
            config_hash=artifact.config_hash,
        )
        if (
            str(run["status"]) != "SUCCESS"
            or run["ended_at"] is None
            or run["error_category"] is not None
            or str(run["schema_fingerprint"]) != lineage.source_schema_fingerprint
        ):
            raise DatasetRegistryConflictError(
                "supporting normalization-failure runs must be exact successful runs"
            )
        supporting_counts = _validated_counts(
            received_rows=run["received_rows"],
            accepted_rows=run["accepted_rows"],
            rejected_rows=run["rejected_rows"],
            warning_count=run["warning_count"],
        )
        if supporting_counts[0] != bronze.manifest.row_count:
            raise DatasetRegistryConflictError(
                "supporting run received_rows differs from exact Bronze row_count"
            )
        started_at = _parse_utc_text(str(run["started_at"]))
        supporting_ended_at = _parse_utc_text(str(run["ended_at"]))
        if started_at > bronze.manifest.observed_at:
            raise DatasetRegistryConflictError(
                "supporting run started_at cannot follow its exact Bronze observation"
            )
        if bronze.manifest.observed_at > supporting_ended_at:
            raise DatasetRegistryConflictError(
                "supporting exact Bronze observation cannot follow run completion"
            )
        if supporting_ended_at > artifact.created_at:
            raise DatasetRegistryConflictError(
                "supporting run completion cannot follow failure artifact creation"
            )


def _require_failure_run_start_matches(
    run: RegistryRow,
    *,
    lineage: SourceRunLineage,
    dataset: DatasetName,
    code_commit: str,
    config_hash: str,
) -> None:
    stored = tuple(
        run[name]
        for name in (
            "provider",
            "dataset",
            "request_hash",
            "code_commit",
            "config_hash",
        )
    )
    expected = (
        lineage.provider,
        dataset.value,
        lineage.request_fingerprint,
        code_commit,
        config_hash,
    )
    if stored != expected:
        raise DatasetRegistryConflictError(
            "provider run metadata differs from normalization failure lineage"
        )


def _require_clean_running_failure_run(run: RegistryRow) -> None:
    stored = tuple(
        run[name]
        for name in (
            "ended_at",
            "received_rows",
            "accepted_rows",
            "rejected_rows",
            "schema_fingerprint",
            "warning_count",
            "error_category",
        )
    )
    if stored != (None, None, None, None, None, 0, None):
        raise DatasetRegistryConflictError(
            "RUNNING normalization failure run contains forged terminal metadata"
        )


def _normalization_failure_or_none(
    connection: StateConnection,
    run_id: str,
) -> RegistryRow | None:
    row = connection.execute(
        "SELECT * FROM normalization_failures WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    return None if row is None else cast(RegistryRow, row)


def _require_same_normalization_failure(
    row: RegistryRow,
    expected: tuple[object, ...],
) -> None:
    stored = tuple(
        row[name]
        for name in (
            "manifest_path",
            "manifest_hash",
            "normalizer_version",
            "failure_kind",
        )
    )
    if stored != expected:
        raise DatasetRegistryConflictError(
            "FAILED run is registered to different normalization failure evidence"
        )


def _require_failure_artifact_unclaimed(
    connection: StateConnection,
    *,
    run_id: str,
    manifest_path: str,
    manifest_hash: str,
) -> None:
    row = connection.execute(
        """
        SELECT run_id FROM normalization_failures
        WHERE manifest_path = ? OR manifest_hash = ?
        LIMIT 1
        """,
        (manifest_path, manifest_hash),
    ).fetchone()
    if row is not None:
        raise DatasetRegistryConflictError(
            "normalization failure artifact path or hash is already claimed by "
            f"provider run {row['run_id']!s}, not {run_id}"
        )


def _require_failure_artifact_exclusively_claimed(
    connection: StateConnection,
    *,
    run_id: str,
    manifest_path: str,
    manifest_hash: str,
) -> None:
    rows = connection.execute(
        """
        SELECT run_id, manifest_path, manifest_hash
        FROM normalization_failures
        WHERE manifest_path = ? OR manifest_hash = ?
        ORDER BY run_id
        """,
        (manifest_path, manifest_hash),
    ).fetchall()
    expected = (run_id, manifest_path, manifest_hash)
    if len(rows) != 1 or tuple(rows[0]) != expected:
        raise DatasetRegistryConflictError(
            "normalization failure artifact path/hash has a conflicting registry claim"
        )


def _market_trigger_batches(
    replay: VerifiedMarketDatasetReplay,
    *,
    manifest: DatasetCommitManifest,
) -> tuple[BatchManifest, ...]:
    generation = replay.history.generations[0]
    canonical_head_path = PurePosixPath(
        "_metadata",
        f"dataset={manifest.dataset.value}",
        "commits",
        f"dataset_version={manifest.dataset_version}",
        "manifest.json",
    )
    # The replay reader has already required this exact canonical head layout.
    silver_root = generation.commit.path
    for _ in canonical_head_path.parts:
        silver_root = silver_root.parent
    loaded_by_reference: dict[tuple[str, str], BatchManifest] = {}
    for loaded in generation.batches:
        if not isinstance(loaded.manifest, BatchManifest):
            raise DatasetRegistryError("market replay returned a non-batch trigger dependency")
        try:
            relative_path = loaded.path.relative_to(silver_root).as_posix()
        except ValueError as error:
            raise DatasetRegistryError("replayed trigger batch escapes the Silver root") from error
        loaded_by_reference[(relative_path, loaded.sha256)] = loaded.manifest

    attested_by_reference = {
        (item.reference.path, item.reference.sha256): item
        for item in replay.normalization_attestations
    }
    if len(attested_by_reference) != len(replay.normalization_attestations):
        raise DatasetRegistryError(
            "market replay returned duplicate deterministic normalization attestations"
        )

    triggers: list[BatchManifest] = []
    for reference in manifest.trigger_batches:
        key = (reference.path, reference.sha256)
        batch = loaded_by_reference.get(key)
        if batch is None:
            raise DatasetRegistryError("dataset head trigger batch is absent from complete replay")
        attestation = attested_by_reference.get(key)
        if attestation is None or attestation.reference != reference:
            raise DatasetRegistryError(
                "dataset head trigger batch lacks its exact normalization attestation"
            )
        if attestation.attestation.accepted_content_hash != batch.accepted_content_hash:
            raise DatasetRegistryConflictError(
                "trigger batch normalization attestation differs from its accepted hash"
            )
        triggers.append(batch)
    return tuple(triggers)


def _market_trigger_reconciliations(
    replay: VerifiedMarketDatasetReplay,
    *,
    manifest: DatasetCommitManifest,
    trigger_batches: tuple[BatchManifest, ...],
) -> tuple[_VerifiedMarketTriggerReconciliation, ...]:
    """Replay and bind every v3 head trigger before SQLite begins."""

    if len(manifest.trigger_batches) != len(trigger_batches):
        raise DatasetRegistryError(
            "dataset head trigger references and replayed batches differ in length"
        )
    by_reference = {
        (item.reference.path, item.reference.sha256): item
        for item in replay.reconciliation_attestations
    }
    if len(by_reference) != len(replay.reconciliation_attestations):
        raise DatasetRegistryError(
            "market replay returned duplicate reconciliation attestations"
        )
    normalization_by_reference = {
        (item.reference.path, item.reference.sha256): item
        for item in replay.normalization_attestations
    }
    if len(normalization_by_reference) != len(replay.normalization_attestations):
        raise DatasetRegistryError(
            "market replay returned duplicate normalization attestations"
        )
    selected: list[_VerifiedMarketTriggerReconciliation] = []
    seen_artifacts: set[tuple[str, str]] = set()
    for batch_reference, batch in zip(
        manifest.trigger_batches,
        trigger_batches,
        strict=True,
    ):
        key = (batch_reference.path, batch_reference.sha256)
        wrapper = by_reference.get(key)
        if not isinstance(batch, ReconciledBatchManifest):
            if wrapper is not None:
                raise DatasetRegistryConflictError(
                    "v2 trigger unexpectedly carries a reconciliation attestation"
                )
            continue
        if wrapper is None or wrapper.reference != batch_reference:
            raise DatasetRegistryError(
                "v3 trigger lacks its exact high-level reconciliation attestation"
            )
        normalization = normalization_by_reference.get(key)
        if (
            normalization is None
            or normalization.reference != batch_reference
            or normalization.attestation.primary_run_id
            != batch.reconciliation.primary_run_id
        ):
            raise DatasetRegistryConflictError(
                "v3 reconciliation primary differs from deterministic normalization owner"
            )
        replayed = wrapper.attestation
        artifact_key = (replayed.reference.path, replayed.reference.sha256)
        if artifact_key in seen_artifacts:
            raise DatasetRegistryConflictError(
                "one reconciliation artifact is claimed by multiple trigger batches"
            )
        seen_artifacts.add(artifact_key)
        _require_market_reconciliation_binding(
            batch_reference=batch_reference,
            batch=batch,
            replayed=replayed,
        )
        selected.append(
            _VerifiedMarketTriggerReconciliation(
                batch_reference=batch_reference,
                batch=batch,
                replay=replayed,
            )
        )
    return tuple(selected)


def _require_market_reconciliation_binding(
    *,
    batch_reference: ManifestRef,
    batch: ReconciledBatchManifest,
    replayed: ReplayedMarketReconciliation,
) -> None:
    """Require one replayed artifact to attest this exact v3 trigger."""

    evidence = batch.reconciliation
    artifact = replayed.artifact
    derived = replayed.derived
    expected_sources = tuple(
        sorted(
            (artifact.primary_source, artifact.secondary_source),
            key=lambda source: source.sort_key,
        )
    )
    if replayed.reference != evidence.artifact:
        raise DatasetRegistryConflictError(
            "replayed reconciliation reference differs from v3 trigger evidence"
        )
    if expected_sources != batch.source_runs:
        raise DatasetRegistryConflictError(
            "reconciliation artifact source lineages differ from the v3 trigger"
        )
    if tuple(result.source_lineage for result in replayed.bronze_results) != batch.source_runs:
        raise DatasetRegistryConflictError(
            "reconciliation replay Bronze lineages differ from the v3 trigger"
        )
    if (
        artifact.primary_source.run_id != evidence.primary_run_id
        or artifact.secondary_source.run_id != evidence.secondary_run_id
        or artifact.primary_source.provider != "tushare"
        or artifact.secondary_source.provider != "baostock"
    ):
        raise DatasetRegistryConflictError(
            "reconciliation source roles differ from v3 trigger evidence"
        )
    artifact_identity = (
        artifact.dataset,
        artifact.table,
        artifact.schema_version,
        artifact.primary_normalizer_version,
        artifact.canonical_schema_fingerprint,
    )
    batch_identity = (
        batch.dataset,
        batch.table,
        batch.schema_version,
        batch.normalizer_version,
        batch.canonical_schema_fingerprint,
    )
    if artifact_identity != batch_identity:
        raise DatasetRegistryConflictError(
            "reconciliation artifact dataset/schema identity differs from the v3 trigger"
        )
    artifact_context = (
        artifact.created_at,
        artifact.parent_dataset_version,
        artifact.scope,
        artifact.code_commit,
        artifact.config_hash,
    )
    batch_context = (
        batch.created_at,
        batch.parent_dataset_version,
        batch.scope,
        batch.code_commit,
        batch.config_hash,
    )
    if artifact_context != batch_context:
        raise DatasetRegistryConflictError(
            "reconciliation artifact publication context differs from the v3 trigger"
        )
    declared_evidence = (
        artifact.profile_version,
        artifact.policy.format_version,
        artifact.accepted_content_hash,
        artifact.primary_content_sha256,
        artifact.secondary_content_sha256,
        artifact.report.status,
    )
    trigger_evidence = (
        evidence.profile_version,
        evidence.policy_version,
        evidence.accepted_content_hash,
        evidence.primary_content_sha256,
        evidence.secondary_content_sha256,
        evidence.status,
    )
    if declared_evidence != trigger_evidence:
        raise DatasetRegistryConflictError(
            "reconciliation artifact hashes/status/profile differ from v3 trigger evidence"
        )
    if artifact.accepted_content_hash != batch.accepted_content_hash:
        raise DatasetRegistryConflictError(
            "reconciliation accepted Arrow hash differs from the v3 trigger"
        )
    if batch.scope.full_expected_universe != (replayed.expected_universe is not None):
        raise DatasetRegistryConflictError(
            "reconciliation expected-universe context differs from the v3 trigger"
        )

    primary_bronze = replayed.primary_bronze
    secondary_bronze = replayed.secondary_bronze
    if (
        primary_bronze.source_lineage != artifact.primary_source
        or secondary_bronze.source_lineage != artifact.secondary_source
        or derived.primary.primary_run_id != evidence.primary_run_id
        or derived.primary.primary_source != primary_bronze
        or derived.secondary_source != secondary_bronze
    ):
        raise DatasetRegistryConflictError(
            "reconciliation derived source roles differ from artifact lineage"
        )
    if (
        primary_bronze.manifest.row_count != len(primary_bronze.result.rows)
        or secondary_bronze.manifest.row_count != len(secondary_bronze.result.rows)
        or derived.primary.observed_rows != primary_bronze.manifest.row_count
        or derived.primary.table.num_rows != len(derived.result.accepted_records)
        or len(derived.secondary_records) != secondary_bronze.manifest.row_count
    ):
        raise DatasetRegistryConflictError(
            "reconciliation replay source row counts are inconsistent"
        )
    if (
        derived.primary.accepted_content_hash != artifact.accepted_content_hash
        or derived.secondary_normalizer_version != artifact.secondary_normalizer_version
        or derived.report != artifact.report
        or derived.result.report != artifact.report
        or derived.result.accepted_records != tuple(
            sorted(
                derived.result.accepted_records,
                key=lambda record: (record.trade_date, record.symbol),
            )
        )
    ):
        raise DatasetRegistryConflictError(
            "reconciliation derived primary rows/report differ from the artifact"
        )
    if batch_reference.sha256 != batch.batch_version:
        raise DatasetRegistryConflictError(
            "reconciled trigger reference differs from its exact batch version"
        )


def _market_trigger_daily_completeness(
    replay: VerifiedMarketDatasetReplay,
    *,
    manifest: DatasetCommitManifest,
    trigger_batches: tuple[BatchManifest, ...],
) -> tuple[VerifiedDailyMarketCompletenessReplay, ...]:
    """Select exact head-trigger completeness proofs before SQLite begins."""

    by_reference = {
        (item.reference.path, item.reference.sha256): item
        for item in replay.daily_completeness_attestations
    }
    if len(by_reference) != len(replay.daily_completeness_attestations):
        raise DatasetRegistryError(
            "market replay returned duplicate daily completeness attestations"
        )
    selected: list[VerifiedDailyMarketCompletenessReplay] = []
    head_batches = {
        (reference.path, reference.sha256): batch
        for reference, batch in zip(
            manifest.trigger_batches,
            trigger_batches,
            strict=True,
        )
    }
    for reference in manifest.trigger_batches:
        key = (reference.path, reference.sha256)
        batch = head_batches.get(key)
        if batch is None:
            raise DatasetRegistryError(
                "dataset head trigger batch lacks its exact normalization manifest"
            )
        proof = by_reference.get(key)
        if batch.daily_completeness is None:
            if proof is not None:
                raise DatasetRegistryConflictError(
                    "non-daily trigger unexpectedly carries a completeness attestation"
                )
            continue
        if (
            proof is None
            or proof.reference != reference
            or proof.attestation.bar_batch_reference != reference
            or proof.attestation.bar_manifest != batch
        ):
            raise DatasetRegistryError(
                "full-universe daily head trigger lacks its exact completeness attestation"
            )
        selected.append(proof)
    return tuple(selected)


def _market_primary_trigger_lineage(
    trigger_batches: tuple[BatchManifest, ...],
    *,
    primary_run_id: str,
) -> tuple[BatchManifest, SourceRunLineage]:
    matches = tuple(
        (batch, lineage)
        for batch in trigger_batches
        for lineage in batch.source_runs
        if lineage.run_id == primary_run_id
    )
    matching_batches = {batch.batch_version for batch, _ in matches}
    if len(matches) != 1 or len(matching_batches) != 1:
        raise DatasetRegistryConflictError(
            "primary_run_id must occur in exactly one trigger BatchManifest lineage"
        )
    return matches[0]


def _require_market_primary_normalization_binding(
    replay: VerifiedMarketDatasetReplay,
    *,
    manifest: DatasetCommitManifest,
    primary_run_id: str,
) -> None:
    """Bind the caller's primary run to one exact head-trigger replay proof."""

    head_trigger_keys = {
        (reference.path, reference.sha256) for reference in manifest.trigger_batches
    }
    matches = tuple(
        attestation
        for attestation in replay.normalization_attestations
        if (attestation.reference.path, attestation.reference.sha256) in head_trigger_keys
        and attestation.attestation.primary_run_id == primary_run_id
    )
    expected_path = PurePosixPath(
        "_metadata",
        f"dataset={manifest.dataset.value}",
        "batches",
        f"run_id={primary_run_id}",
        "manifest.json",
    ).as_posix()
    if len(matches) != 1 or matches[0].reference.path != expected_path:
        raise DatasetRegistryConflictError(
            "primary_run_id must match exactly one trigger's deterministic "
            "normalization primary and canonical batch reference"
        )


def _validate_market_run_lineage(
    connection: StateConnection,
    *,
    trigger_batches: tuple[BatchManifest, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
    primary_run_id: str,
    primary_run: RegistryRow,
    primary_batch: BatchManifest,
    primary_lineage: SourceRunLineage,
    primary_ended_at: datetime,
    primary_source_schema_fingerprint: str,
    daily_completeness: tuple[VerifiedDailyMarketCompletenessReplay, ...],
    reconciliations: tuple[_VerifiedMarketTriggerReconciliation, ...],
) -> None:
    bronze_by_reference = {
        (bronze.reference.path, bronze.reference.sha256): bronze for bronze in bronze_results
    }
    reconciliation_by_batch = {
        item.batch.batch_version: item for item in reconciliations
    }
    if len(reconciliation_by_batch) != len(reconciliations):
        raise DatasetRegistryConflictError(
            "v3 trigger batches have conflicting reconciliation attestations"
        )
    for batch in trigger_batches:
        reconciliation = reconciliation_by_batch.get(batch.batch_version)
        if isinstance(batch, ReconciledBatchManifest) != (reconciliation is not None):
            raise DatasetRegistryConflictError(
                "v3 trigger batch lacks its exact reconciliation attestation"
            )
        for lineage in batch.source_runs:
            bronze = bronze_by_reference.get(
                (lineage.source_manifest.path, lineage.source_manifest.sha256)
            )
            if bronze is None or bronze.source_lineage != lineage:
                raise DatasetRegistryConflictError(
                    "trigger-batch lineage has no exact verified Bronze result"
                )
            run = (
                primary_run
                if lineage.run_id == primary_run_id
                else _provider_run(connection, lineage.run_id)
            )
            expected_start = (
                lineage.provider,
                batch.dataset.value,
                lineage.request_fingerprint,
                batch.quality.expected_rows,
                batch.code_commit,
                batch.config_hash,
            )
            stored_start = tuple(
                run[name]
                for name in (
                    "provider",
                    "dataset",
                    "request_hash",
                    "expected_rows",
                    "code_commit",
                    "config_hash",
                )
            )
            if stored_start != expected_start:
                raise DatasetRegistryConflictError(
                    "provider run metadata differs from trigger-batch source lineage"
                )
            started_at = _parse_utc_text(str(run["started_at"]))
            if started_at > batch.created_at:
                raise DatasetRegistryConflictError(
                    "provider run started_at cannot be later than its trigger batch created_at"
                )
            if started_at > bronze.manifest.observed_at:
                raise DatasetRegistryConflictError(
                    "provider run started_at cannot be later than exact Bronze observed_at"
                )
            if lineage.run_id == primary_run_id:
                if batch is not primary_batch or lineage != primary_lineage:
                    raise DatasetRegistryConflictError(
                        "primary provider run is ambiguously bound to trigger batches"
                    )
                if primary_source_schema_fingerprint != lineage.source_schema_fingerprint:
                    raise DatasetRegistryConflictError(
                        "primary source schema fingerprint differs from trigger lineage"
                    )
                if bronze.manifest.observed_at > primary_ended_at:
                    raise DatasetRegistryConflictError(
                        "exact Bronze observed_at cannot be later than primary provider "
                        "run ended_at"
                    )
                continue
            if str(run["status"]) != "SUCCESS":
                raise DatasetRegistryConflictError(
                    "supporting trigger-batch runs must already be SUCCESS"
                )
            if (
                str(run["schema_fingerprint"]) != lineage.source_schema_fingerprint
                or run["ended_at"] is None
                or run["error_category"] is not None
            ):
                raise DatasetRegistryConflictError(
                    "supporting provider run terminal metadata differs from trigger lineage"
                )
            supporting_ended_at = _parse_utc_text(str(run["ended_at"]))
            if bronze.manifest.observed_at > supporting_ended_at:
                raise DatasetRegistryConflictError(
                    "exact Bronze observed_at cannot be later than supporting provider run ended_at"
                )
            if supporting_ended_at > batch.created_at:
                raise DatasetRegistryConflictError(
                    "supporting provider run ended_at cannot be later than its "
                    "trigger batch created_at"
                )
            if (
                reconciliation is not None
                and lineage.run_id == reconciliation.batch.reconciliation.secondary_run_id
            ):
                secondary_bronze = reconciliation.replay.secondary_bronze
                if bronze != secondary_bronze:
                    raise DatasetRegistryConflictError(
                        "reconciliation secondary run differs from its exact Bronze replay"
                    )
                if run["received_rows"] != secondary_bronze.manifest.row_count:
                    raise DatasetRegistryConflictError(
                        "reconciliation secondary received_rows differs from exact "
                        "Bronze row_count"
                    )
    _validate_daily_completeness_runs(
        connection,
        daily_completeness=daily_completeness,
    )


def _validate_daily_completeness_runs(
    connection: StateConnection,
    *,
    daily_completeness: tuple[VerifiedDailyMarketCompletenessReplay, ...],
) -> None:
    """Bind every suspension completeness input to a successful registry run."""

    for replayed in daily_completeness:
        proof = replayed.attestation
        suspension = proof.suspension_manifest
        primary_run_id = proof.suspension_normalization.primary_run_id
        primary_run_bound = False
        bronze_by_reference = {
            (item.reference.path, item.reference.sha256): item
            for item in proof.suspension_bronze_results
        }
        for lineage in suspension.source_runs:
            bronze = bronze_by_reference.get(
                (lineage.source_manifest.path, lineage.source_manifest.sha256)
            )
            if bronze is None or bronze.source_lineage != lineage:
                raise DatasetRegistryConflictError(
                    "suspension completeness lineage lacks exact verified Bronze"
                )
            if bronze.manifest.row_count != len(bronze.result.rows):
                raise DatasetRegistryConflictError(
                    "suspension exact Bronze manifest/result row counts differ"
                )
            run = _provider_run(connection, lineage.run_id)
            expected_start = (
                lineage.provider,
                DatasetName.SUSPENSION.value,
                lineage.request_fingerprint,
                suspension.quality.expected_rows,
                suspension.code_commit,
                suspension.config_hash,
            )
            stored_start = tuple(
                run[name]
                for name in (
                    "provider",
                    "dataset",
                    "request_hash",
                    "expected_rows",
                    "code_commit",
                    "config_hash",
                )
            )
            if stored_start != expected_start:
                raise DatasetRegistryConflictError(
                    "suspension provider run metadata differs from completeness lineage"
                )
            if (
                str(run["status"]) != "SUCCESS"
                or str(run["schema_fingerprint"]) != lineage.source_schema_fingerprint
                or run["ended_at"] is None
                or run["error_category"] is not None
            ):
                raise DatasetRegistryConflictError(
                    "suspension completeness runs must be exact successful runs"
                )
            if lineage.run_id == primary_run_id:
                primary_run_bound = True
                stored_counts = tuple(
                    run[name]
                    for name in (
                        "received_rows",
                        "accepted_rows",
                        "rejected_rows",
                        "warning_count",
                    )
                )
                expected_counts = (
                    suspension.quality.observed_rows,
                    suspension.quality.accepted_rows,
                    suspension.quality.rejected_rows,
                    suspension.quality.summary.warning_count,
                )
                if stored_counts != expected_counts:
                    raise DatasetRegistryConflictError(
                        "suspension normalization primary run counts differ from "
                        "completeness quality evidence"
                    )
            if run["received_rows"] != bronze.manifest.row_count:
                raise DatasetRegistryConflictError(
                    "suspension provider run received_rows differs from exact Bronze row_count"
                )
            started_at = _parse_utc_text(str(run["started_at"]))
            ended_at = _parse_utc_text(str(run["ended_at"]))
            if started_at > bronze.manifest.observed_at:
                raise DatasetRegistryConflictError(
                    "suspension run started_at cannot follow its Bronze observation"
                )
            if bronze.manifest.observed_at > ended_at:
                raise DatasetRegistryConflictError(
                    "suspension Bronze observation cannot follow run completion"
                )
            if ended_at > suspension.created_at:
                raise DatasetRegistryConflictError(
                    "suspension run completion cannot follow its batch creation"
                )
        if not primary_run_bound:
            raise DatasetRegistryConflictError(
                "suspension normalization primary is absent from completeness lineage"
            )


def _validate_market_parent_cas(
    connection: StateConnection,
    *,
    replay: VerifiedMarketDatasetReplay,
    manifest: DatasetCommitManifest,
) -> RegistryRow | None:
    watermark = _watermark(connection, manifest.dataset)
    parent_reference = manifest.parent_commit
    if parent_reference is None:
        if watermark is not None:
            raise DatasetRegistryConflictError(
                "initial market commit requires an absent dataset watermark"
            )
        return None
    if watermark is None:
        raise DatasetRegistryConflictError(
            "child market commit requires its registered parent watermark"
        )
    if str(watermark["last_dataset_version"]) != parent_reference.sha256:
        raise DatasetRegistryConflictError(
            "market dataset watermark CAS parent does not match commit parent"
        )
    if len(replay.history.generations) < 2:
        raise DatasetRegistryError("child market replay is missing its direct parent")
    parent_manifest = replay.history.generations[1].commit.manifest
    if (
        not isinstance(parent_manifest, DatasetCommitManifest)
        or parent_manifest.dataset_version != parent_reference.sha256
    ):
        raise DatasetRegistryError("replayed direct parent does not match commit parent")
    parent_row = _dataset_version(connection, parent_reference.sha256)
    if parent_row is None:
        raise DatasetRegistryConflictError("market commit parent is absent from dataset_versions")
    _verify_dataset_version_row(
        parent_row,
        _market_dataset_version_values(
            parent_manifest,
            reference=parent_reference,
            relative_manifest_path=PurePosixPath("silver", parent_reference.path).as_posix(),
        ),
    )
    return watermark


def _insert_or_verify_market_dataset_version(
    connection: StateConnection,
    *,
    manifest: DatasetCommitManifest,
    reference: ManifestRef,
    relative_manifest_path: str,
    existing: RegistryRow | None,
) -> bool:
    expected = _market_dataset_version_values(
        manifest,
        reference=reference,
        relative_manifest_path=relative_manifest_path,
    )
    if existing is None:
        connection.execute(
            """
            INSERT INTO dataset_versions(
                dataset_version, dataset, manifest_path, manifest_hash, created_at,
                row_count, min_event_time, max_event_time, quality_status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (manifest.dataset_version, *expected),
        )
        return True
    _verify_dataset_version_row(existing, expected)
    return False


def _require_market_dataset_version(
    connection: StateConnection,
    *,
    manifest: DatasetCommitManifest,
    reference: ManifestRef,
    relative_manifest_path: str,
) -> None:
    existing = _dataset_version(connection, manifest.dataset_version)
    if existing is None:
        raise DatasetRegistryConflictError(
            "successful market run references an unregistered dataset version"
        )
    _verify_dataset_version_row(
        existing,
        _market_dataset_version_values(
            manifest,
            reference=reference,
            relative_manifest_path=relative_manifest_path,
        ),
    )


def _market_dataset_version_values(
    manifest: DatasetCommitManifest,
    *,
    reference: ManifestRef,
    relative_manifest_path: str,
) -> tuple[object, ...]:
    return (
        manifest.dataset.value,
        relative_manifest_path,
        reference.sha256,
        _utc_text(manifest.created_at),
        manifest.total_row_count,
        None if manifest.min_date is None else _event_date_text(manifest.min_date),
        None if manifest.max_date is None else _event_date_text(manifest.max_date),
        manifest.quality.summary.status.value.upper(),
    )


def _require_exact_market_watermark(
    connection: StateConnection,
    *,
    dataset: DatasetName,
    dataset_version: str,
    run_id: str,
    event_date: date,
    updated_at: datetime,
) -> None:
    existing = _watermark(connection, dataset)
    if existing is None:
        raise DatasetRegistryConflictError("successful market run has no dataset watermark")
    stored = (
        str(existing["last_successful_event_date"]),
        str(existing["last_dataset_version"]),
        str(existing["last_run_id"]),
        str(existing["updated_at"]),
    )
    expected = (
        event_date.isoformat(),
        dataset_version,
        run_id,
        _utc_text(updated_at),
    )
    if stored != expected:
        raise DatasetRegistryConflictError(
            "dataset watermark disagrees with the completed market registration"
        )


def _advance_market_watermark_cas(
    connection: StateConnection,
    *,
    manifest: DatasetCommitManifest,
    run_id: str,
    event_date: date,
    updated_at: datetime,
) -> None:
    values = (
        event_date.isoformat(),
        manifest.dataset_version,
        run_id,
        _utc_text(updated_at),
    )
    if manifest.parent_commit is None:
        try:
            connection.execute(
                """
                INSERT INTO watermarks(
                    dataset, last_successful_event_date, last_dataset_version,
                    last_run_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (manifest.dataset.value, *values),
            )
        except INTEGRITY_ERRORS as error:
            raise DatasetRegistryConflictError(
                "initial market dataset watermark CAS failed"
            ) from error
        return

    cursor = connection.execute(
        """
        UPDATE watermarks
        SET last_successful_event_date = ?, last_dataset_version = ?,
            last_run_id = ?, updated_at = ?
        WHERE dataset = ? AND last_dataset_version = ?
        """,
        (
            *values,
            manifest.dataset.value,
            manifest.parent_commit.sha256,
        ),
    )
    if cursor.rowcount != 1:
        raise DatasetRegistryConflictError("market dataset watermark compare-and-swap failed")


def _verify_published_manifest(
    published: PublishedSilverDataset,
    *,
    data_root: Path,
) -> tuple[str, DomainRowLineage | None]:
    manifest = published.manifest
    relative_path = _safe_manifest_path(
        published.manifest_path,
        data_root=data_root,
    )
    expected_path = PurePosixPath(
        "silver",
        f"dataset={manifest.dataset.value}",
        f"version={manifest.dataset_version}",
        "manifest.json",
    ).as_posix()
    if relative_path != expected_path:
        raise DatasetRegistryError(
            "manifest path does not match its canonical dataset/version location"
        )
    if published.version_directory.absolute() != published.manifest_path.absolute().parent:
        raise DatasetRegistryError("published version directory does not contain manifest")
    if published.parquet_path.absolute().parent != published.version_directory.absolute():
        raise DatasetRegistryError("published Parquet path is outside its version directory")
    if published.parquet_path.name not in {file.path for file in manifest.files}:
        raise DatasetRegistryError("published Parquet path is not pinned by its manifest")
    try:
        loaded = load_manifest(
            published.manifest_path,
            expected_sha256=published.manifest_sha256,
            verify_files=True,
        )
    except ManifestIntegrityError as error:
        raise DatasetRegistryError(f"published manifest failed verification: {error}") from error
    if loaded.manifest != manifest:
        raise DatasetRegistryConflictError(
            "published manifest object differs from canonical on-disk bytes"
        )
    domain_spec = None
    if manifest.dataset is DatasetName.INDUSTRY_MEMBERSHIP:
        domain_spec = INDUSTRY_MEMBERSHIP_HISTORY_SPEC
    elif manifest.dataset is DatasetName.FUNDAMENTAL_PIT:
        domain_spec = FUNDAMENTAL_FACT_PIT_SPEC
    elif manifest.dataset is DatasetName.CORPORATE_ACTION:
        from ashare_decision_engine.storage.qualified_cash_actions import (
            QUALIFIED_CASH_ACTION_HISTORY_SPEC,
        )

        domain_spec = (QUALIFIED_CASH_ACTION_HISTORY_SPEC
                       if manifest.schema_version == QUALIFIED_CASH_ACTION_HISTORY_SPEC.schema_version
                       else CORPORATE_ACTION_HISTORY_SPEC)
    elif manifest.dataset is DatasetName.ANNOUNCEMENT:
        domain_spec = ANNOUNCEMENT_METADATA_HISTORY_SPEC

    domain_row_lineage: DomainRowLineage | None = None
    if domain_spec is not None:
        try:
            table = load_reference_dataset(
                published.manifest_path,
                domain_spec,
                expected_manifest_sha256=published.manifest_sha256,
            )
        except (
            ManifestIntegrityError,
            SilverStorageError,
            pa.ArrowException,
            OSError,
        ):
            raise DatasetRegistryError(
                "published registered-domain artifact failed canonical domain replay"
            ) from None
        domain_row_lineage = _domain_row_lineage(table)
    return relative_path, domain_row_lineage


def _domain_row_lineage(table: pa.Table) -> DomainRowLineage:
    lineage: set[tuple[str, str, datetime]] = set()
    for row in table.to_pylist():
        for pit in _nested_pit_mappings(row):
            _add_domain_pit_lineage(lineage, pit)
    return frozenset(lineage)


def _nested_pit_mappings(value: object) -> tuple[dict[str, object], ...]:
    """Return every root or nested evidence PIT mapping in an Arrow row."""

    found: list[dict[str, object]] = []
    if isinstance(value, dict):
        for key, nested in value.items():
            if key == "pit":
                if not isinstance(nested, dict):
                    raise DatasetRegistryError(
                        "registered-domain row has no canonical PIT lineage"
                    )
                found.append(cast(dict[str, object], nested))
            else:
                found.extend(_nested_pit_mappings(nested))
    elif isinstance(value, list):
        for nested in value:
            found.extend(_nested_pit_mappings(nested))
    return tuple(found)


def _add_domain_pit_lineage(
    lineage: set[tuple[str, str, datetime]],
    pit: dict[str, object],
) -> None:
    run_id = pit.get("ingestion_run_id")
    provider = pit.get("provider")
    ingested_at = pit.get("ingested_at")
    if (
        not isinstance(run_id, str)
        or not isinstance(provider, str)
        or not isinstance(ingested_at, datetime)
        or ingested_at.tzinfo is None
        or ingested_at.utcoffset() is None
    ):
        raise DatasetRegistryError(
            "registered-domain row has invalid PIT lineage"
        )
    lineage.add((run_id, provider, ingested_at.astimezone(UTC)))


def _safe_manifest_path(path: Path, *, data_root: Path) -> str:
    supplied_root = data_root.absolute()
    if supplied_root.is_symlink() or not supplied_root.is_dir():
        raise DatasetRegistryError("data_root must be an existing non-symlink directory")
    resolved_root = supplied_root.resolve()
    supplied = path.absolute()
    try:
        relative = supplied.relative_to(resolved_root)
    except ValueError as error:
        raise DatasetRegistryError("manifest path must be below data_root") from error
    if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        raise DatasetRegistryError("manifest path is not a safe relative POSIX path")
    cursor = resolved_root
    for component in relative.parts:
        cursor /= component
        if cursor.is_symlink():
            raise DatasetRegistryError("manifest path must not traverse symbolic links")
    resolved = supplied.resolve()
    if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
        raise DatasetRegistryError("manifest path is missing or escapes data_root")
    relative_path = PurePosixPath(*relative.parts).as_posix()
    return relative_path


def _require_same_run_start(row: RegistryRow, run: ProviderRunStart) -> None:
    stored = tuple(
        row[name]
        for name in (
            "provider",
            "dataset",
            "request_hash",
            "started_at",
            "expected_rows",
            "code_commit",
            "config_hash",
        )
    )
    expected = (
        run.provider,
        run.dataset.value,
        run.request_hash,
        _utc_text(run.started_at),
        run.expected_rows,
        run.code_commit,
        run.config_hash,
    )
    if stored != expected:
        raise DatasetRegistryConflictError(
            "run_id is already bound to different provider-request metadata"
        )


def _require_published_run_expected_rows_match(
    row: RegistryRow,
    *,
    received_rows: int,
) -> None:
    """Bind a declared count at immutable dataset registration, when supplied.

    Non-publishing completions retain ``expected_rows`` as request metadata and
    record the provider's independently observed terminal count.  This gate is
    a publication-lineage consistency check, not evidence of source coverage.
    """

    expected_rows = row["expected_rows"]
    if expected_rows is not None and expected_rows != received_rows:
        raise DatasetRegistryConflictError(
            "provider run expected_rows must exactly equal received_rows"
        )


def _require_same_success(
    row: RegistryRow,
    *,
    ended_at: datetime,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    source_schema_fingerprint: str,
    warning_count: int,
) -> None:
    stored = tuple(
        row[name]
        for name in (
            "ended_at",
            "received_rows",
            "accepted_rows",
            "rejected_rows",
            "schema_fingerprint",
            "warning_count",
            "error_category",
        )
    )
    expected = (
        _utc_text(ended_at),
        received_rows,
        accepted_rows,
        rejected_rows,
        source_schema_fingerprint,
        warning_count,
        None,
    )
    if stored != expected:
        raise DatasetRegistryConflictError(
            "SUCCESS run replay disagrees with its terminal metadata"
        )


def _require_same_failure(
    row: RegistryRow,
    *,
    ended_at: datetime,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    warning_count: int,
    error_category: str,
) -> None:
    stored = tuple(
        row[name]
        for name in (
            "ended_at",
            "received_rows",
            "accepted_rows",
            "rejected_rows",
            "schema_fingerprint",
            "warning_count",
            "error_category",
        )
    )
    expected = (
        _utc_text(ended_at),
        received_rows,
        accepted_rows,
        rejected_rows,
        None,
        warning_count,
        error_category,
    )
    if stored != expected:
        raise DatasetRegistryConflictError("FAILED run replay disagrees with its terminal metadata")


def _advance_watermark(
    connection: StateConnection,
    *,
    dataset: DatasetName,
    dataset_version: str,
    run_id: str,
    event_date: date,
    updated_at: datetime,
) -> None:
    existing = _watermark(connection, dataset)
    if existing is not None:
        stored_date = _parse_date_text(str(existing["last_successful_event_date"]))
        stored_updated_at = _parse_utc_text(str(existing["updated_at"]))
        if event_date < stored_date:
            raise DatasetRegistryConflictError("watermark event date cannot move backward")
        if updated_at < stored_updated_at:
            raise DatasetRegistryConflictError("watermark update time cannot move backward")
    connection.execute(
        """
        INSERT INTO watermarks(
            dataset, last_successful_event_date, last_dataset_version,
            last_run_id, updated_at
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(dataset) DO UPDATE SET
            last_successful_event_date = excluded.last_successful_event_date,
            last_dataset_version = excluded.last_dataset_version,
            last_run_id = excluded.last_run_id,
            updated_at = excluded.updated_at
        """,
        (
            dataset.value,
            event_date.isoformat(),
            dataset_version,
            run_id,
            _utc_text(updated_at),
        ),
    )


def _require_same_watermark(
    connection: StateConnection,
    *,
    dataset: DatasetName,
    dataset_version: str,
    run_id: str,
    event_date: date,
    updated_at: datetime,
) -> None:
    existing = _watermark(connection, dataset)
    if existing is None:
        raise DatasetRegistryConflictError("successful run has no dataset watermark")
    stored_date = _parse_date_text(str(existing["last_successful_event_date"]))
    stored_updated_at = _parse_utc_text(str(existing["updated_at"]))
    if stored_date < event_date or stored_updated_at < updated_at:
        raise DatasetRegistryConflictError("dataset watermark is behind a successful run")
    if str(existing["last_run_id"]) == run_id and (
        stored_date != event_date
        or stored_updated_at != updated_at
        or str(existing["last_dataset_version"]) != dataset_version
    ):
        raise DatasetRegistryConflictError(
            "dataset watermark disagrees with the completed registration"
        )
    if (
        str(existing["last_run_id"]) != run_id
        and stored_date == event_date
        and stored_updated_at == updated_at
    ):
        raise DatasetRegistryConflictError(
            "dataset watermark disagrees with the completed registration"
        )


def _provider_run_or_none(
    connection: StateConnection,
    run_id: str,
) -> RegistryRow | None:
    _require_nonblank("run_id", run_id)
    row = connection.execute(
        "SELECT * FROM provider_runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    return None if row is None else cast(RegistryRow, row)


def _provider_run(connection: StateConnection, run_id: str) -> RegistryRow:
    row = _provider_run_or_none(connection, run_id)
    if row is None:
        raise DatasetRegistryError(f"provider run does not exist: {run_id}")
    return row


def _dataset_version(
    connection: StateConnection,
    dataset_version: str,
) -> RegistryRow | None:
    _require_nonblank("dataset_version", dataset_version)
    row = connection.execute(
        "SELECT * FROM dataset_versions WHERE dataset_version = ?",
        (dataset_version,),
    ).fetchone()
    return None if row is None else cast(RegistryRow, row)


def _watermark(
    connection: StateConnection,
    dataset: DatasetName,
) -> RegistryRow | None:
    row = connection.execute(
        "SELECT * FROM watermarks WHERE dataset = ?",
        (dataset.value,),
    ).fetchone()
    return None if row is None else cast(RegistryRow, row)


def _require_running(row: RegistryRow) -> None:
    if str(row["status"]) != "RUNNING":
        raise DatasetRegistryConflictError(f"provider run is already terminal: {row['status']}")


def _require_end_not_before_start(row: RegistryRow, ended_at: datetime) -> None:
    started_at = _parse_utc_text(str(row["started_at"]))
    if ended_at < started_at:
        raise DatasetRegistryError("ended_at cannot be earlier than started_at")


def _validated_counts(
    *,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    warning_count: int,
) -> tuple[int, int, int, int]:
    values = (received_rows, accepted_rows, rejected_rows, warning_count)
    for name, value in zip(
        ("received_rows", "accepted_rows", "rejected_rows", "warning_count"),
        values,
        strict=True,
    ):
        _require_nonnegative_int(name, value)
    if accepted_rows + rejected_rows != received_rows:
        raise DatasetRegistryError("accepted_rows + rejected_rows must equal received_rows")
    return values


def _require_nonnegative_int(name: str, value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")


def _require_nonblank(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must not be blank")


def _require_aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _utc_text(value: datetime) -> str:
    return (
        value.astimezone(UTC)
        .isoformat(timespec="microseconds")
        .replace(
            "+00:00",
            "Z",
        )
    )


def _parse_utc_text(value: str) -> datetime:
    if not value.endswith("Z"):
        raise DatasetRegistryError("stored run timestamp is not canonical UTC")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as error:
        raise DatasetRegistryError("stored run timestamp is invalid") from error
    return parsed.astimezone(UTC)


def _parse_date_text(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise DatasetRegistryError("stored watermark date is invalid") from error
    if value != parsed.isoformat():
        raise DatasetRegistryError("stored watermark date is not canonical")
    return parsed


def _event_date_text(value: date) -> str:
    local_midnight = datetime.combine(value, time(), tzinfo=_SHANGHAI)
    return _utc_text(local_midnight.astimezone(UTC))


__all__ = [
    "DatasetRegistrationResult",
    "DatasetRegistryConflictError",
    "DatasetRegistryError",
    "MarketNormalizationFailureRegistrationResult",
    "ProviderRunStart",
    "complete_provider_run",
    "fail_provider_run",
    "register_market_dataset_commit",
    "register_market_normalization_failure",
    "register_published_dataset",
    "start_provider_run",
]
