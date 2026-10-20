"""Pure immutable contracts for partitioned Silver batches and commits.

The models in this module perform no filesystem, network, clock, random, or
database access. They describe content that a later publisher may persist and
that a later replay reader may verify.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.manifest import (
    ManifestQualitySummary,
    sha256_bytes,
)

type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]*$")]
type RunId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
    ),
]
type ColumnName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]

_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class _FrozenContract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )


class DatasetOperation(StrEnum):
    """Why a complete dataset commit differs from its parent."""

    APPEND = "APPEND"
    UPSERT = "UPSERT"
    CORRECTION = "CORRECTION"
    COMPACTION = "COMPACTION"


class PartitionKey(_FrozenContract):
    """Canonical year/month partition key derived from an event date."""

    year: int = Field(ge=1900, le=9999)
    month: int = Field(ge=1, le=12)

    @property
    def sort_key(self) -> tuple[int, int]:
        return self.year, self.month

    def contains(self, value: date) -> bool:
        return (value.year, value.month) == self.sort_key


class ManifestRef(_FrozenContract):
    """Exact-byte reference to another immutable JSON manifest."""

    path: Annotated[str, Field(min_length=1)]
    sha256: Sha256

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        normalized = _safe_relative_posix_path(value)
        if not normalized.endswith(".json"):
            raise ValueError("manifest reference path must end with .json")
        return normalized


class SourceRunLineage(_FrozenContract):
    """One indivisible provider-run lineage tuple and its Bronze manifest."""

    run_id: RunId
    provider: Identifier
    request_fingerprint: Sha256
    source_schema_fingerprint: Sha256
    source_manifest: ManifestRef

    @model_validator(mode="after")
    def validate_source_path_binding(self) -> Self:
        parts = PurePosixPath(self.source_manifest.path).parts
        if not parts or parts[0] != "bronze":
            raise ValueError("source manifest must belong to the Bronze root")
        if f"provider={self.provider}" not in parts:
            raise ValueError("source manifest path must bind its provider")
        if f"run_id={self.run_id}" not in parts:
            raise ValueError("source manifest path must bind its run_id")
        return self

    @property
    def sort_key(self) -> tuple[str, str, str, str, str, str]:
        return (
            self.run_id,
            self.provider,
            self.request_fingerprint,
            self.source_schema_fingerprint,
            self.source_manifest.path,
            self.source_manifest.sha256,
        )


class ParquetFileRef(_FrozenContract):
    """One immutable Parquet artifact pinned by a partition manifest."""

    path: Annotated[str, Field(min_length=1)]
    size_bytes: int = Field(gt=0)
    row_count: int = Field(gt=0)
    sha256: Sha256

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        normalized = _safe_relative_posix_path(value)
        if not normalized.endswith(".parquet"):
            raise ValueError("partition data file path must end with .parquet")
        return normalized


class BatchScope(_FrozenContract):
    """Bounded request scope; no arbitrary provider-native options escape it."""

    start_date: date
    end_date: date
    affected_partitions: Annotated[tuple[PartitionKey, ...], Field(min_length=1)]
    expected_universe_snapshot: ManifestRef | None
    symbols: tuple[str, ...]
    full_expected_universe: bool

    @field_validator("affected_partitions")
    @classmethod
    def validate_partitions(
        cls,
        value: tuple[PartitionKey, ...],
    ) -> tuple[PartitionKey, ...]:
        _require_ordered_unique(
            "affected_partitions",
            value,
            key=lambda item: item.sort_key,
        )
        return value

    @field_validator("symbols")
    @classmethod
    def validate_symbols(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not symbol.strip() for symbol in value):
            raise ValueError("symbols must not contain blank values")
        if value != tuple(sorted(set(value))):
            raise ValueError("symbols must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_bounds_and_partitions(self) -> Self:
        if self.start_date > self.end_date:
            raise ValueError("scope start_date cannot be later than end_date")
        expected = _month_keys_between(self.start_date, self.end_date)
        if self.affected_partitions != expected:
            raise ValueError(
                "affected_partitions must be the complete ordered month range for scope"
            )
        if self.full_expected_universe and self.symbols:
            raise ValueError("full_expected_universe scope must not also enumerate symbols")
        if not self.full_expected_universe and not self.symbols:
            raise ValueError("bounded scope must enumerate at least one symbol")
        if self.full_expected_universe:
            if self.expected_universe_snapshot is None:
                raise ValueError(
                    "full_expected_universe scope requires an expected-universe snapshot"
                )
            expected_path = PurePosixPath(
                "_metadata",
                "expected-universe",
                "snapshots",
                f"snapshot_sha256={self.expected_universe_snapshot.sha256}",
                "snapshot.json",
            ).as_posix()
            if self.expected_universe_snapshot.path != expected_path:
                raise ValueError(
                    "expected-universe snapshot path must be canonical and content-addressed"
                )
        elif self.expected_universe_snapshot is not None:
            raise ValueError("bounded-symbol scope must not bind an expected-universe snapshot")
        return self


class QualityEvidence(_FrozenContract):
    """Hash-pinned quality result and deterministic row accounting."""

    summary: ManifestQualitySummary
    report: ManifestRef
    expected_rows: int | None = Field(default=None, ge=0)
    observed_rows: int = Field(ge=0)
    accepted_rows: int = Field(ge=0)
    rejected_rows: int = Field(ge=0)

    @field_validator("report")
    @classmethod
    def validate_report_path(cls, value: ManifestRef) -> ManifestRef:
        _quality_report_dataset(value)
        return value

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        if self.accepted_rows + self.rejected_rows != self.observed_rows:
            raise ValueError("accepted_rows + rejected_rows must equal observed_rows")
        return self


class DailyCompletenessEvidence(_FrozenContract):
    """Exact suspension input and immutable policy for daily completeness."""

    format_version: Literal["daily-completeness-evidence.v1"]
    policy_version: Literal["daily-market-completeness.v1"]
    suspension_batch: ManifestRef

    @field_validator("suspension_batch")
    @classmethod
    def validate_suspension_batch_path(cls, value: ManifestRef) -> ManifestRef:
        parts = PurePosixPath(value.path).parts
        run_id = (
            parts[3].removeprefix("run_id=")
            if len(parts) == 5 and parts[3].startswith("run_id=")
            else ""
        )
        if (
            len(parts) != 5
            or parts[:3] != ("_metadata", "dataset=suspension", "batches")
            or _RUN_ID_PATTERN.fullmatch(run_id) is None
            or parts[4] != "manifest.json"
        ):
            raise ValueError("suspension_batch must use the canonical suspension primary-run path")
        return value


class MarketReconciliationEvidence(_FrozenContract):
    """Exact independently replayable cross-provider comparison evidence."""

    format_version: Literal["market-reconciliation-evidence.v1"]
    profile_version: Literal["daily-bar.tushare-primary.baostock-crosscheck.primary-only.v1"]
    policy_version: Literal["daily-bar-reconciliation.tushare-baostock.v1"]
    primary_run_id: RunId
    secondary_run_id: RunId
    artifact: ManifestRef
    accepted_content_hash: Sha256
    primary_content_sha256: Sha256
    secondary_content_sha256: Sha256
    status: Literal[QualityStatus.GREEN, QualityStatus.AMBER]

    @model_validator(mode="after")
    def validate_artifact_path_binding(self) -> Self:
        if self.primary_run_id == self.secondary_run_id:
            raise ValueError("reconciliation primary and secondary run_id values must differ")
        expected_path = PurePosixPath(
            "_metadata",
            "dataset=daily_bar",
            "reconciliations",
            f"primary_run_id={self.primary_run_id}",
            f"secondary_run_id={self.secondary_run_id}",
            f"reconciliation_sha256={self.artifact.sha256}",
            "reconciliation.json",
        ).as_posix()
        if self.artifact.path != expected_path:
            raise ValueError(
                "reconciliation artifact path must bind both runs and its content hash"
            )
        return self


class BatchManifest(_FrozenContract):
    """One immutable normalization attempt, visible only through a later commit."""

    format_version: Literal[
        "partitioned-batch-manifest.v2",
        "partitioned-batch-manifest.v3",
    ]
    dataset: DatasetName
    table: ColumnName
    schema_version: Identifier
    normalizer_version: Identifier
    canonical_schema_fingerprint: Sha256
    created_at: datetime
    source_runs: Annotated[tuple[SourceRunLineage, ...], Field(min_length=1)]
    parent_dataset_version: Sha256 | None
    scope: BatchScope
    quality: QualityEvidence
    daily_completeness: DailyCompletenessEvidence | None = None
    accepted_content_hash: Sha256
    code_commit: Annotated[str, Field(min_length=1)]
    config_hash: Annotated[str, Field(min_length=1)]

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="created_at")

    @field_validator("source_runs")
    @classmethod
    def validate_source_runs(
        cls,
        value: tuple[SourceRunLineage, ...],
    ) -> tuple[SourceRunLineage, ...]:
        _require_ordered_unique(
            "source_runs",
            value,
            key=lambda item: item.sort_key,
        )
        run_ids = tuple(item.run_id for item in value)
        if len(run_ids) != len(set(run_ids)):
            raise ValueError("source_runs must have unique run_id values")
        paths = tuple(item.source_manifest.path for item in value)
        if len(paths) != len(set(paths)):
            raise ValueError("source_runs must have unique source manifest paths")
        return value

    @model_validator(mode="after")
    def validate_dataset_paths(self) -> Self:
        if type(self) is BatchManifest and self.format_version != "partitioned-batch-manifest.v2":
            raise ValueError("BatchManifest requires partitioned-batch-manifest.v2")
        dataset_component = f"dataset={self.dataset.value}"
        if any(
            dataset_component not in PurePosixPath(item.source_manifest.path).parts
            for item in self.source_runs
        ):
            raise ValueError("source manifest path must bind the batch dataset")
        _require_quality_report_dataset(self.dataset, self.quality.report)
        requires_daily_completeness = (
            self.dataset is DatasetName.DAILY_BAR and self.scope.full_expected_universe
        )
        if requires_daily_completeness and self.daily_completeness is None:
            raise ValueError("full-universe daily-bar batch requires daily completeness evidence")
        if not requires_daily_completeness and self.daily_completeness is not None:
            raise ValueError(
                "daily completeness evidence is forbidden outside full-universe daily bars"
            )
        return self

    @property
    def batch_version(self) -> str:
        return deterministic_manifest_hash(self)


class ReconciledBatchManifest(BatchManifest):
    """Daily-bar batch whose accepted primary rows have exact secondary evidence."""

    reconciliation: MarketReconciliationEvidence

    @model_validator(mode="after")
    def validate_reconciliation_binding(self) -> Self:
        evidence = self.reconciliation
        if self.format_version != "partitioned-batch-manifest.v3":
            raise ValueError("ReconciledBatchManifest requires partitioned-batch-manifest.v3")
        if self.dataset is not DatasetName.DAILY_BAR:
            raise ValueError("reconciled batch manifests are supported only for daily_bar")
        if self.normalizer_version != "tushare.daily.unadjusted.primary-all-in-scope.v1":
            raise ValueError(
                "reconciled batch must retain the immutable Tushare primary normalizer"
            )
        if self.accepted_content_hash != evidence.accepted_content_hash:
            raise ValueError(
                "reconciliation accepted_content_hash must equal the batch Arrow content hash"
            )
        if len(self.source_runs) != 2:
            raise ValueError("reconciled batch requires exactly two source runs")
        by_run_id = {item.run_id: item for item in self.source_runs}
        if set(by_run_id) != {evidence.primary_run_id, evidence.secondary_run_id}:
            raise ValueError("reconciliation run ids must exactly cover batch source_runs")
        if by_run_id[evidence.primary_run_id].provider != "tushare":
            raise ValueError("reconciliation primary run must be provided by tushare")
        if by_run_id[evidence.secondary_run_id].provider != "baostock":
            raise ValueError("reconciliation secondary run must be provided by baostock")
        if (
            evidence.status is QualityStatus.AMBER
            and self.quality.summary.status is QualityStatus.GREEN
        ):
            raise ValueError(
                "AMBER reconciliation evidence cannot be hidden by GREEN batch quality"
            )
        return self


class PartitionManifest(_FrozenContract):
    """Complete immutable materialization of one logical month partition."""

    format_version: Literal["partition-manifest.v1"]
    dataset: DatasetName
    table: ColumnName
    schema_version: Identifier
    normalizer_version: Identifier
    writer_version: Identifier
    canonical_schema_fingerprint: Sha256
    partition: PartitionKey
    partition_content_hash: Sha256
    parent_partition_version: Sha256 | None
    created_at: datetime
    primary_key: Annotated[tuple[ColumnName, ...], Field(min_length=1)]
    sort_key: Annotated[tuple[ColumnName, ...], Field(min_length=1)]
    event_date_column: ColumnName
    row_count: int = Field(gt=0)
    min_date: date
    max_date: date
    files: Annotated[tuple[ParquetFileRef, ...], Field(min_length=1)]
    applied_batches: Annotated[tuple[ManifestRef, ...], Field(min_length=1)]
    quality: QualityEvidence
    code_commit: Annotated[str, Field(min_length=1)]
    config_hash: Annotated[str, Field(min_length=1)]

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="created_at")

    @field_validator("primary_key", "sort_key")
    @classmethod
    def validate_column_sequence(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("key columns must be unique")
        return value

    @field_validator("files")
    @classmethod
    def validate_files(
        cls,
        value: tuple[ParquetFileRef, ...],
    ) -> tuple[ParquetFileRef, ...]:
        _require_ordered_unique("files", value, key=lambda item: item.path)
        return value

    @field_validator("applied_batches")
    @classmethod
    def validate_applied_batches(
        cls,
        value: tuple[ManifestRef, ...],
    ) -> tuple[ManifestRef, ...]:
        _require_ordered_unique(
            "applied_batches",
            value,
            key=lambda item: item.path,
        )
        return value

    @model_validator(mode="after")
    def validate_partition_contract(self) -> Self:
        if not set(self.primary_key).issubset(self.sort_key):
            raise ValueError("sort_key must contain every primary-key column")
        if self.event_date_column not in self.sort_key:
            raise ValueError("sort_key must contain event_date_column")
        if self.min_date > self.max_date:
            raise ValueError("partition min_date cannot be later than max_date")
        if not self.partition.contains(self.min_date) or not self.partition.contains(self.max_date):
            raise ValueError("partition date bounds must stay within its year/month")
        if sum(file.row_count for file in self.files) != self.row_count:
            raise ValueError("partition file row counts must equal row_count")
        if self.quality.accepted_rows != self.row_count:
            raise ValueError("partition quality accepted_rows must equal row_count")
        if self.quality.summary.status is QualityStatus.RED:
            raise ValueError("RED quality cannot produce a partition manifest")
        _require_quality_report_dataset(self.dataset, self.quality.report)
        expected_batch_prefix = f"_metadata/dataset={self.dataset.value}/batches/"
        if any(not batch.path.startswith(expected_batch_prefix) for batch in self.applied_batches):
            raise ValueError("applied batch paths must belong to the partition dataset")
        return self

    @property
    def partition_version(self) -> str:
        return deterministic_manifest_hash(self)


class PartitionRef(_FrozenContract):
    """One entry in a complete ordered dataset partition map."""

    partition: PartitionKey
    partition_version: Sha256
    partition_content_hash: Sha256
    manifest: ManifestRef
    row_count: int = Field(gt=0)
    min_date: date
    max_date: date

    @model_validator(mode="after")
    def validate_ref(self) -> Self:
        if self.partition_version != self.manifest.sha256:
            raise ValueError("partition_version must equal partition manifest SHA-256")
        if self.min_date > self.max_date:
            raise ValueError("partition ref min_date cannot be later than max_date")
        if not self.partition.contains(self.min_date) or not self.partition.contains(self.max_date):
            raise ValueError("partition ref dates must stay within its year/month")
        return self


class DatasetCommitManifest(_FrozenContract):
    """Complete immutable replay root for one partitioned dataset version."""

    format_version: Literal["dataset-commit-manifest.v1"]
    partition_map_kind: Literal["FULL"]
    dataset: DatasetName
    table: ColumnName
    schema_version: Identifier
    normalizer_version: Identifier
    canonical_schema_fingerprint: Sha256
    operation: DatasetOperation
    parent_commit: ManifestRef | None
    created_at: datetime
    trigger_batches: tuple[ManifestRef, ...]
    changed_partitions: tuple[PartitionKey, ...]
    removed_partitions: tuple[PartitionKey, ...]
    partitions: tuple[PartitionRef, ...]
    dataset_content_hash: Sha256
    total_row_count: int = Field(ge=0)
    min_date: date | None
    max_date: date | None
    quality: QualityEvidence
    code_commit: Annotated[str, Field(min_length=1)]
    config_hash: Annotated[str, Field(min_length=1)]

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        return _aware_utc(value, field_name="created_at")

    @field_validator("trigger_batches")
    @classmethod
    def validate_trigger_batches(
        cls,
        value: tuple[ManifestRef, ...],
    ) -> tuple[ManifestRef, ...]:
        _require_ordered_unique(
            "trigger_batches",
            value,
            key=lambda item: item.path,
        )
        return value

    @field_validator("changed_partitions", "removed_partitions")
    @classmethod
    def validate_changed_and_removed_partitions(
        cls,
        value: tuple[PartitionKey, ...],
    ) -> tuple[PartitionKey, ...]:
        _require_ordered_unique(
            "changed/removed partitions",
            value,
            key=lambda item: item.sort_key,
        )
        return value

    @field_validator("partitions")
    @classmethod
    def validate_partition_map(
        cls,
        value: tuple[PartitionRef, ...],
    ) -> tuple[PartitionRef, ...]:
        _require_ordered_unique(
            "partitions",
            value,
            key=lambda item: item.partition.sort_key,
        )
        return value

    @model_validator(mode="after")
    def validate_commit_contract(self) -> Self:
        partition_keys = {item.partition for item in self.partitions}
        changed = set(self.changed_partitions)
        removed = set(self.removed_partitions)
        if changed & removed:
            raise ValueError("changed_partitions and removed_partitions must be disjoint")
        if not changed.issubset(partition_keys):
            raise ValueError("changed_partitions must be present in the full partition map")
        if removed & partition_keys:
            raise ValueError("removed_partitions must be absent from the full partition map")
        if self.parent_commit is None:
            if self.operation is not DatasetOperation.APPEND:
                raise ValueError("only an initial APPEND commit may omit its parent")
            if removed:
                raise ValueError("initial APPEND must not remove partitions")
            if changed != partition_keys:
                raise ValueError("initial APPEND must mark every partition as changed")
        elif not changed and not removed:
            raise ValueError("a child commit must change or remove at least one partition")
        if self.parent_commit is not None:
            expected_parent_path = PurePosixPath(
                "_metadata",
                f"dataset={self.dataset.value}",
                "commits",
                f"dataset_version={self.parent_commit.sha256}",
                "manifest.json",
            ).as_posix()
            if self.parent_commit.path != expected_parent_path:
                raise ValueError("parent commit path must match dataset and parent dataset version")
        if self.operation is DatasetOperation.APPEND and removed:
            raise ValueError("APPEND must not remove partitions")
        if self.operation is DatasetOperation.UPSERT and removed:
            raise ValueError("UPSERT must not remove partitions")
        if self.operation is DatasetOperation.COMPACTION and removed:
            raise ValueError("COMPACTION must not remove logical partitions")
        if self.operation is DatasetOperation.COMPACTION:
            if self.trigger_batches:
                raise ValueError("COMPACTION must not claim provider batch triggers")
        elif not self.trigger_batches:
            raise ValueError("APPEND, UPSERT and CORRECTION require at least one trigger batch")

        expected_batch_prefix = f"_metadata/dataset={self.dataset.value}/batches/"
        if any(not batch.path.startswith(expected_batch_prefix) for batch in self.trigger_batches):
            raise ValueError("trigger batch paths must belong to the committed dataset")
        for item in self.partitions:
            expected_path = PurePosixPath(
                f"dataset={self.dataset.value}",
                f"year={item.partition.year}",
                f"month={item.partition.month:02d}",
                f"partition_version={item.partition_version}",
                "partition-manifest.json",
            ).as_posix()
            if item.manifest.path != expected_path:
                raise ValueError("partition manifest path must match dataset, key, and version")

        if sum(item.row_count for item in self.partitions) != self.total_row_count:
            raise ValueError("partition row counts must equal total_row_count")
        if self.partitions:
            expected_min = min(item.min_date for item in self.partitions)
            expected_max = max(item.max_date for item in self.partitions)
            if (self.min_date, self.max_date) != (expected_min, expected_max):
                raise ValueError("commit date bounds must match its full partition map")
        elif self.total_row_count != 0 or self.min_date is not None or self.max_date is not None:
            raise ValueError("an empty partition map requires zero rows and null date bounds")
        if self.dataset_content_hash != dataset_content_hash(
            dataset=self.dataset,
            canonical_schema_fingerprint=self.canonical_schema_fingerprint,
            partitions=self.partitions,
        ):
            raise ValueError("dataset_content_hash does not match the partition map")
        if self.quality.accepted_rows != self.total_row_count:
            raise ValueError("commit quality accepted_rows must equal total_row_count")
        if self.quality.summary.status is QualityStatus.RED:
            raise ValueError("RED quality cannot produce a dataset commit")
        _require_quality_report_dataset(self.dataset, self.quality.report)
        return self

    @property
    def dataset_version(self) -> str:
        return deterministic_manifest_hash(self)

    @property
    def parent_dataset_version(self) -> str | None:
        """Compatibility accessor for the hash pinned by ``parent_commit``."""

        return None if self.parent_commit is None else self.parent_commit.sha256


type PartitionedManifest = (
    BatchManifest | ReconciledBatchManifest | PartitionManifest | DatasetCommitManifest
)


def canonical_json_bytes(manifest: PartitionedManifest) -> bytes:
    """Serialize a partitioned manifest to stable exact UTF-8 bytes."""

    return json.dumps(
        manifest.model_dump(mode="json", exclude_none=False),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def deterministic_manifest_hash(manifest: PartitionedManifest) -> str:
    """Hash the canonical bytes without clock, random, network, or file access."""

    return sha256_bytes(canonical_json_bytes(manifest))


def dataset_content_hash(
    *,
    dataset: DatasetName,
    canonical_schema_fingerprint: str,
    partitions: tuple[PartitionRef, ...],
) -> str:
    """Hash logical monthly contents independently from their file layout."""

    if not isinstance(dataset, DatasetName):
        raise ValueError("dataset must be a DatasetName")
    if len(canonical_schema_fingerprint) != 64 or any(
        character not in "0123456789abcdef" for character in canonical_schema_fingerprint
    ):
        raise ValueError("canonical_schema_fingerprint must be lower-case SHA-256")
    _require_ordered_unique(
        "partitions",
        partitions,
        key=lambda item: item.partition.sort_key,
    )
    payload = {
        "canonical_schema_fingerprint": canonical_schema_fingerprint,
        "dataset": dataset.value,
        "partitions": tuple(
            {
                "month": item.partition.month,
                "partition_content_hash": item.partition_content_hash,
                "year": item.partition.year,
            }
            for item in partitions
        ),
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256_bytes(canonical)


def _safe_relative_posix_path(value: str) -> str:
    if "\\" in value or "\x00" in value:
        raise ValueError("paths must use safe POSIX relative syntax")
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
        raise ValueError("path must be normalized, relative, and contain no '..'")
    return value


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _quality_report_dataset(report: ManifestRef) -> DatasetName:
    parts = PurePosixPath(report.path).parts
    if (
        len(parts) != 5
        or parts[0] != "_metadata"
        or not parts[1].startswith("dataset=")
        or parts[2] != "quality"
        or parts[3] != f"report_sha256={report.sha256}"
        or parts[4] != "report.json"
    ):
        raise ValueError(
            "quality report path must be content-addressed under "
            "_metadata/dataset=<dataset>/quality/report_sha256=<sha256>/report.json"
        )
    try:
        return DatasetName(parts[1].removeprefix("dataset="))
    except ValueError as error:
        raise ValueError("quality report path contains an unknown dataset") from error


def _require_quality_report_dataset(dataset: DatasetName, report: ManifestRef) -> None:
    if _quality_report_dataset(report) != dataset:
        raise ValueError("quality report path must belong to the owning dataset")


def _require_ordered_unique[T](
    name: str,
    values: tuple[T, ...],
    *,
    key: Callable[[T], Any],
) -> None:
    keys = tuple(key(item) for item in values)
    if keys != tuple(sorted(set(keys))):
        raise ValueError(f"{name} must be ordered and unique")


def _month_keys_between(start_date: date, end_date: date) -> tuple[PartitionKey, ...]:
    values: list[PartitionKey] = []
    year = start_date.year
    month = start_date.month
    while (year, month) <= (end_date.year, end_date.month):
        values.append(PartitionKey(year=year, month=month))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return tuple(values)


__all__ = [
    "BatchManifest",
    "BatchScope",
    "DailyCompletenessEvidence",
    "DatasetCommitManifest",
    "DatasetOperation",
    "ManifestRef",
    "MarketReconciliationEvidence",
    "ParquetFileRef",
    "PartitionKey",
    "PartitionManifest",
    "PartitionRef",
    "QualityEvidence",
    "ReconciledBatchManifest",
    "SourceRunLineage",
    "canonical_json_bytes",
    "dataset_content_hash",
    "deterministic_manifest_hash",
]
