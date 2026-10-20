"""Manifest-pinned, point-in-time-safe in-memory market analytics catalog.

The catalog is deliberately a read boundary, not a lake discovery mechanism.
Every dataset is named by an exact dataset-commit reference, replayed through
the highest-level market verifier, projected at one decision time, and only
then registered in an isolated in-memory DuckDB connection.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

import duckdb
import pyarrow as pa

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    MarketStorageError,
    strict_cast_market_table,
)
from ashare_decision_engine.storage.market_replay import (
    MarketDatasetReplayIntegrityError,
    VerifiedMarketDatasetReplay,
    verify_market_dataset_replay,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    DatasetCommitManifest,
    ManifestRef,
    PartitionManifest,
    ReconciledBatchManifest,
)
from ashare_decision_engine.storage.partitioned_market import LoadedMarketPartition

_SPECS: Final[tuple[MarketDatasetSpec, ...]] = (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
)
_SPEC_BY_DATASET: Final[dict[DatasetName, MarketDatasetSpec]] = {
    spec.dataset: spec for spec in _SPECS
}
_VIEW_NAMES: Final[dict[DatasetName, str]] = {
    DatasetName.ADJUSTMENT_FACTOR: "market_adjustment_factor",
    DatasetName.DAILY_BAR: "market_daily_bar",
    DatasetName.DAILY_INDICATOR: "market_daily_indicator",
    DatasetName.SUSPENSION: "market_suspension",
}
_SYMBOL = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_MAX_SYMBOL_FILTERS: Final[int] = 10_000
_MARKET_TIMEZONE: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")
_CATALOG_CONSTRUCTION_TOKEN: Final[object] = object()
_STATUS_RANK: Final[dict[QualityStatus, int]] = {
    QualityStatus.GREEN: 0,
    QualityStatus.AMBER: 1,
    QualityStatus.RED: 2,
}
_HEADS_SCHEMA: Final[pa.Schema] = pa.schema(
    [
        pa.field("dataset", pa.string(), nullable=False),
        pa.field("view_name", pa.string(), nullable=False),
        pa.field("head_reference_path", pa.string(), nullable=False),
        pa.field("head_reference_sha256", pa.string(), nullable=False),
        pa.field("dataset_version", pa.string(), nullable=False),
        pa.field("dataset_content_hash", pa.string(), nullable=False),
        pa.field("canonical_schema_fingerprint", pa.string(), nullable=False),
        pa.field("commit_created_at", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("decision_time", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("head_row_count", pa.int64(), nullable=False),
        pa.field("projected_row_count", pa.int64(), nullable=False),
        pa.field("commit_status", pa.string(), nullable=False),
        pa.field("partition_status", pa.string(), nullable=False),
        pa.field("batch_status", pa.string(), nullable=False),
        pa.field("reconciliation_status", pa.string()),
        pa.field("effective_status", pa.string(), nullable=False),
    ]
)


class AnalyticsCatalogError(ValueError):
    """Base error for the verified analytics catalog boundary."""


class AnalyticsCatalogIntegrityError(AnalyticsCatalogError):
    """Raised when a pinned head cannot produce an exact verified snapshot."""


class AnalyticsCatalogQueryError(AnalyticsCatalogError):
    """Raised when a typed bounded selection is invalid or cannot execute."""


class AnalyticsCatalogClosedError(AnalyticsCatalogQueryError):
    """Raised when a closed catalog is used for data access."""


@dataclass(frozen=True, slots=True)
class MarketHeadBinding:
    """One supported market dataset and its exact immutable head manifest."""

    dataset: DatasetName
    reference: ManifestRef

    def __post_init__(self) -> None:
        if not isinstance(self.dataset, DatasetName) or self.dataset not in _SPEC_BY_DATASET:
            raise ValueError("dataset must be one of the four registered P2 market datasets")
        if not isinstance(self.reference, ManifestRef):
            raise TypeError("reference must be a ManifestRef")


@dataclass(frozen=True, slots=True)
class MarketCatalogAttestation:
    """Immutable identity, PIT projection and worst-quality proof for one head."""

    dataset: DatasetName
    reference: ManifestRef
    dataset_version: str
    dataset_content_hash: str
    canonical_schema_fingerprint: str
    commit_created_at: datetime
    decision_time: datetime
    head_row_count: int
    projected_row_count: int
    commit_status: QualityStatus
    partition_status: QualityStatus
    batch_status: QualityStatus
    reconciliation_status: QualityStatus | None
    effective_status: QualityStatus

    def __post_init__(self) -> None:
        if not isinstance(self.dataset, DatasetName) or self.dataset not in _SPEC_BY_DATASET:
            raise ValueError("dataset must be one of the four registered P2 market datasets")
        if not isinstance(self.reference, ManifestRef):
            raise TypeError("reference must be a ManifestRef")
        if self.dataset_version != self.reference.sha256:
            raise ValueError("dataset_version must equal the exact head reference SHA-256")
        _require_sha256(self.dataset_content_hash, name="dataset_content_hash")
        _require_sha256(
            self.canonical_schema_fingerprint,
            name="canonical_schema_fingerprint",
        )
        commit_created_at = _aware_utc(self.commit_created_at, name="commit_created_at")
        decision_time = _aware_utc(self.decision_time, name="decision_time")
        object.__setattr__(self, "commit_created_at", commit_created_at)
        object.__setattr__(self, "decision_time", decision_time)
        if commit_created_at > decision_time:
            raise ValueError("commit_created_at cannot be later than decision_time")
        for name in ("head_row_count", "projected_row_count"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.projected_row_count > self.head_row_count:
            raise ValueError("projected_row_count cannot exceed head_row_count")
        component_statuses = (
            self.commit_status,
            self.partition_status,
            self.batch_status,
        )
        if any(not isinstance(status, QualityStatus) for status in component_statuses):
            raise TypeError("commit, partition and batch statuses must be QualityStatus values")
        if self.reconciliation_status is not None and not isinstance(
            self.reconciliation_status,
            QualityStatus,
        ):
            raise TypeError("reconciliation_status must be a QualityStatus or None")
        expected = _worst_status(
            *component_statuses,
            *((self.reconciliation_status,) if self.reconciliation_status is not None else ()),
        )
        if self.effective_status is not expected:
            raise ValueError("effective_status must equal the worst head-generation status")

    @property
    def worst_status(self) -> QualityStatus:
        """Compatibility name for the effective head-generation quality status."""

        return self.effective_status

    @property
    def effective_quality_status(self) -> QualityStatus:
        """Expose the effective status under the feature-input protocol name."""

        return self.effective_status

    @property
    def content_hash(self) -> str:
        """Short compatibility name for the pinned dataset content hash."""

        return self.dataset_content_hash

    @property
    def schema_fingerprint(self) -> str:
        """Short compatibility name for the canonical Arrow schema fingerprint."""

        return self.canonical_schema_fingerprint


class VerifiedMarketCatalog:
    """Verified PIT snapshots queried through disposable restricted DuckDB sessions."""

    __slots__ = (
        "_attestations",
        "_closed",
        "_decision_time",
        "_normalizers",
        "_tables",
    )

    def __init__(
        self,
        *,
        _construction_token: object,
        decision_time: datetime,
        attestations: tuple[MarketCatalogAttestation, ...],
        tables: dict[DatasetName, pa.Table],
        normalizers: dict[DatasetName, tuple[str, ...]],
    ) -> None:
        if _construction_token is not _CATALOG_CONSTRUCTION_TOKEN:
            raise TypeError("VerifiedMarketCatalog must be opened by its verified factory")
        self._decision_time = decision_time
        self._attestations = attestations
        self._tables = dict(tables)
        self._normalizers = dict(normalizers)
        self._closed = False

    @property
    def decision_time(self) -> datetime:
        return self._decision_time

    @property
    def attestations(self) -> tuple[MarketCatalogAttestation, ...]:
        return self._attestations

    def attestation(self, dataset: DatasetName) -> MarketCatalogAttestation:
        dataset = self._require_present_dataset(dataset)
        return next(item for item in self._attestations if item.dataset is dataset)

    def normalizer_versions(self, dataset: DatasetName) -> tuple[str, ...]:
        """Normalization epochs from all replay-verified generations, without row discovery."""
        self._require_open()
        dataset = self._require_present_dataset(dataset)
        return self._normalizers[dataset]

    def view_name(self, dataset: DatasetName) -> str:
        dataset = self._require_present_dataset(dataset)
        return _VIEW_NAMES[dataset]

    def table_arrow(self, dataset: DatasetName) -> pa.Table:
        self._require_open()
        dataset = self._require_present_dataset(dataset)
        return self._tables[dataset]

    def select_arrow(
        self,
        dataset: DatasetName,
        *,
        columns: tuple[str, ...] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        symbols: tuple[str, ...] = (),
    ) -> pa.Table:
        """Run one fixed-shape, bound projection over a verified dataset view.

        Version 1 intentionally accepts no caller-supplied SQL.  Dataset and
        column names are selected from identity-registered contracts; date and
        symbol predicates are validated values bound as parameters.
        """

        self._require_open()
        dataset = self._require_present_dataset(dataset)
        spec = _SPEC_BY_DATASET[dataset]
        selected_columns = _validate_selection_columns(columns, spec=spec)
        normalized_start, normalized_end = _validate_date_range(
            start_date,
            end_date,
            decision_time=self._decision_time,
        )
        normalized_symbols = _validate_symbol_filters(symbols)

        predicates: list[str] = []
        parameters: list[object] = []
        if normalized_start is not None:
            predicates.append(f"{spec.date_column} >= ?")
            parameters.append(normalized_start)
        if normalized_end is not None:
            predicates.append(f"{spec.date_column} <= ?")
            parameters.append(normalized_end)
        if normalized_symbols:
            predicates.append("symbol IN (" + ",".join("?" for _ in normalized_symbols) + ")")
            parameters.extend(normalized_symbols)
        sql = f"SELECT {','.join(selected_columns)} FROM {_VIEW_NAMES[dataset]}"
        if predicates:
            sql += " WHERE " + " AND ".join(predicates)
        sql += " ORDER BY " + ",".join(spec.sort_key)

        connection = _open_restricted_connection()
        try:
            for registered_dataset, table in self._tables.items():
                connection.register(_VIEW_NAMES[registered_dataset], table)
            connection.register("catalog_dataset_heads", _heads_table(self._attestations))
            result = connection.execute(sql, tuple(parameters)).to_arrow_table()
        except duckdb.Error as error:
            raise AnalyticsCatalogQueryError(f"read-only query failed: {error}") from error
        finally:
            connection.close()
        projected_schema = pa.schema(
            [spec.arrow_schema.field(column) for column in selected_columns],
            metadata=spec.arrow_schema.metadata,
        )
        try:
            projected = pa.Table.from_pylist(result.to_pylist(), schema=projected_schema)
        except (pa.ArrowException, OverflowError, TypeError, ValueError) as error:
            raise AnalyticsCatalogIntegrityError(
                "DuckDB selection did not preserve the registered Arrow contract"
            ) from error
        if selected_columns == tuple(spec.arrow_schema.names):
            return strict_cast_market_table(projected, spec=spec)
        return projected

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

    def _require_open(self) -> None:
        if self._closed:
            raise AnalyticsCatalogClosedError("verified market catalog is closed")

    def _require_present_dataset(self, dataset: DatasetName) -> DatasetName:
        if not isinstance(dataset, DatasetName) or dataset not in _SPEC_BY_DATASET:
            raise ValueError("dataset must be one of the four registered P2 market datasets")
        if dataset not in self._tables:
            raise KeyError(f"dataset {dataset.value!r} is not present in this catalog")
        return dataset


@contextmanager
def open_verified_market_catalog(
    data_root: Path,
    heads: tuple[MarketHeadBinding, ...],
    *,
    decision_time: datetime,
) -> Iterator[VerifiedMarketCatalog]:
    """Replay exact heads and expose their PIT-safe rows in an in-memory catalog."""

    if not isinstance(data_root, Path):
        raise TypeError("data_root must be a Path")
    cutoff = _aware_utc(decision_time, name="decision_time")
    canonical_heads = _validate_heads(heads)

    tables: dict[DatasetName, pa.Table] = {}
    normalizers: dict[DatasetName, tuple[str, ...]] = {}
    attestations: list[MarketCatalogAttestation] = []
    for binding in canonical_heads:
        spec = _SPEC_BY_DATASET[binding.dataset]
        try:
            replay = verify_market_dataset_replay(
                data_root,
                binding.reference,
                spec=spec,
            )
            table, attestation = _project_verified_head(
                replay,
                binding=binding,
                spec=spec,
                decision_time=cutoff,
            )
        except AnalyticsCatalogIntegrityError:
            raise
        except (MarketDatasetReplayIntegrityError, MarketStorageError) as error:
            raise AnalyticsCatalogIntegrityError(
                f"failed to verify {binding.dataset.value} head: {error}"
            ) from error
        normalizers[binding.dataset] = tuple(sorted({
            loaded.manifest.normalizer_version
            for generation in replay.history.generations
            for loaded in (generation.commit, *generation.partitions, *generation.batches)
        }))
        tables[binding.dataset] = table
        attestations.append(attestation)

    catalog = VerifiedMarketCatalog(
        _construction_token=_CATALOG_CONSTRUCTION_TOKEN,
        decision_time=cutoff,
        attestations=tuple(attestations),
        tables=tables,
        normalizers=normalizers,
    )
    try:
        yield catalog
    finally:
        catalog.close()


def _validate_heads(
    heads: tuple[MarketHeadBinding, ...],
) -> tuple[MarketHeadBinding, ...]:
    if type(heads) is not tuple or not heads:
        raise ValueError("heads must be a non-empty tuple")
    if any(type(head) is not MarketHeadBinding for head in heads):
        raise TypeError("heads must contain only MarketHeadBinding values")
    expected = tuple(sorted(heads, key=lambda head: head.dataset.value))
    if heads != expected:
        raise ValueError("heads must be in canonical dataset order")
    datasets = tuple(head.dataset for head in heads)
    references = tuple((head.reference.path, head.reference.sha256) for head in heads)
    if len(datasets) != len(set(datasets)):
        raise ValueError("heads must contain unique datasets")
    if len(references) != len(set(references)):
        raise ValueError("heads must contain unique manifest references")
    return heads


def _project_verified_head(
    replay: VerifiedMarketDatasetReplay,
    *,
    binding: MarketHeadBinding,
    spec: MarketDatasetSpec,
    decision_time: datetime,
) -> tuple[pa.Table, MarketCatalogAttestation]:
    if not replay.history.generations:
        raise AnalyticsCatalogIntegrityError("verified market history is empty")
    head_generation = replay.history.generations[0]
    commit = head_generation.commit.manifest
    if not isinstance(commit, DatasetCommitManifest):
        raise AnalyticsCatalogIntegrityError("verified head is not a dataset commit")
    if commit.dataset is not binding.dataset:
        raise AnalyticsCatalogIntegrityError("verified head dataset differs from its binding")
    if commit.dataset_version != binding.reference.sha256:
        raise AnalyticsCatalogIntegrityError("verified head hash differs from its binding")
    if commit.created_at > decision_time:
        raise AnalyticsCatalogIntegrityError("head commit was created after decision_time")

    loaded_by_reference: dict[tuple[str, str], LoadedMarketPartition] = {}
    for partition in replay.partitions:
        key = (partition.reference.manifest.path, partition.reference.manifest.sha256)
        if key in loaded_by_reference:
            raise AnalyticsCatalogIntegrityError("verified replay contains duplicate partitions")
        loaded_by_reference[key] = partition
    selected_tables: list[pa.Table] = []
    for reference in commit.partitions:
        key = (reference.manifest.path, reference.manifest.sha256)
        selected = loaded_by_reference.get(key)
        if selected is None:
            raise AnalyticsCatalogIntegrityError("head partition map is not fully materialized")
        if selected.reference != reference:
            raise AnalyticsCatalogIntegrityError("loaded partition differs from the head map")
        selected_tables.append(selected.table)
    raw = (
        pa.concat_tables(selected_tables)
        if selected_tables
        else pa.Table.from_pylist([], schema=spec.arrow_schema)
    )
    canonical = strict_cast_market_table(raw, spec=spec)
    if canonical.num_rows != commit.total_row_count:
        raise AnalyticsCatalogIntegrityError("head table row count differs from its commit")
    projected = _pit_project(canonical, spec=spec, decision_time=decision_time)

    partition_manifests: list[PartitionManifest] = []
    for loaded in head_generation.partitions:
        if not isinstance(loaded.manifest, PartitionManifest):
            raise AnalyticsCatalogIntegrityError(
                "head generation contains a non-partition manifest"
            )
        partition_manifests.append(loaded.manifest)
    expected_partition_versions = {
        (reference.partition, reference.partition_version) for reference in commit.partitions
    }
    actual_partition_versions = {
        (manifest.partition, manifest.partition_version) for manifest in partition_manifests
    }
    if (
        len(partition_manifests) != len(commit.partitions)
        or actual_partition_versions != expected_partition_versions
    ):
        raise AnalyticsCatalogIntegrityError(
            "head generation partition manifests differ from the current partition map"
        )
    partition_status = _worst_status(
        *(manifest.quality.summary.status for manifest in partition_manifests)
    )
    batch_manifests: list[BatchManifest] = []
    for loaded in head_generation.batches:
        if not isinstance(loaded.manifest, BatchManifest):
            raise AnalyticsCatalogIntegrityError("head generation contains a non-batch manifest")
        batch_manifests.append(loaded.manifest)
    batch_status = _worst_status(*(manifest.quality.summary.status for manifest in batch_manifests))
    reconciliation_statuses = tuple(
        manifest.reconciliation.status
        for manifest in batch_manifests
        if isinstance(manifest, ReconciledBatchManifest)
    )
    reconciliation_status = (
        None if not reconciliation_statuses else _worst_status(*reconciliation_statuses)
    )
    effective_status = _worst_status(
        commit.quality.summary.status,
        partition_status,
        batch_status,
        *((reconciliation_status,) if reconciliation_status is not None else ()),
    )
    if effective_status is QualityStatus.RED:
        raise AnalyticsCatalogIntegrityError("RED quality cannot enter a verified market catalog")
    return projected, MarketCatalogAttestation(
        dataset=binding.dataset,
        reference=binding.reference,
        dataset_version=commit.dataset_version,
        dataset_content_hash=commit.dataset_content_hash,
        canonical_schema_fingerprint=commit.canonical_schema_fingerprint,
        commit_created_at=commit.created_at,
        decision_time=decision_time,
        head_row_count=canonical.num_rows,
        projected_row_count=projected.num_rows,
        commit_status=commit.quality.summary.status,
        partition_status=partition_status,
        batch_status=batch_status,
        reconciliation_status=reconciliation_status,
        effective_status=effective_status,
    )


def _pit_project(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
    decision_time: datetime,
) -> pa.Table:
    rows: list[dict[str, object]] = []
    for row in table.to_pylist():
        pit = row.get("pit")
        if not isinstance(pit, dict):
            raise AnalyticsCatalogIntegrityError("canonical market row has invalid PIT metadata")
        available_at = pit.get("available_at")
        source_updated_at = pit.get("source_updated_at")
        required = (
            pit.get("event_time"),
            available_at,
            pit.get("observed_at"),
            pit.get("ingested_at"),
        )
        if available_at is None:
            continue
        if any(not isinstance(value, datetime) for value in required):
            raise AnalyticsCatalogIntegrityError("canonical PIT timestamps are invalid")
        if any(value > decision_time for value in required):  # type: ignore[operator]
            continue
        if source_updated_at is not None:
            if not isinstance(source_updated_at, datetime):
                raise AnalyticsCatalogIntegrityError("source_updated_at is not a timestamp")
            if source_updated_at > decision_time:
                continue
        rows.append(row)
    return strict_cast_market_table(
        pa.Table.from_pylist(rows, schema=spec.arrow_schema),
        spec=spec,
    )


def _heads_table(attestations: tuple[MarketCatalogAttestation, ...]) -> pa.Table:
    return pa.Table.from_pylist(
        [
            {
                "dataset": item.dataset.value,
                "view_name": _VIEW_NAMES[item.dataset],
                "head_reference_path": item.reference.path,
                "head_reference_sha256": item.reference.sha256,
                "dataset_version": item.dataset_version,
                "dataset_content_hash": item.dataset_content_hash,
                "canonical_schema_fingerprint": item.canonical_schema_fingerprint,
                "commit_created_at": item.commit_created_at,
                "decision_time": item.decision_time,
                "head_row_count": item.head_row_count,
                "projected_row_count": item.projected_row_count,
                "commit_status": item.commit_status.value,
                "partition_status": item.partition_status.value,
                "batch_status": item.batch_status.value,
                "reconciliation_status": (
                    None if item.reconciliation_status is None else item.reconciliation_status.value
                ),
                "effective_status": item.effective_status.value,
            }
            for item in attestations
        ],
        schema=_HEADS_SCHEMA,
    )


def _validate_selection_columns(
    columns: tuple[str, ...] | None,
    *,
    spec: MarketDatasetSpec,
) -> tuple[str, ...]:
    if columns is None:
        return tuple(spec.arrow_schema.names)
    if type(columns) is not tuple or not columns:
        raise AnalyticsCatalogQueryError("columns must be None or a non-empty tuple")
    if any(type(column) is not str for column in columns):
        raise AnalyticsCatalogQueryError("columns must contain only strings")
    if len(columns) != len(set(columns)):
        raise AnalyticsCatalogQueryError("columns must be unique")
    unknown = tuple(column for column in columns if column not in spec.arrow_schema.names)
    if unknown:
        raise AnalyticsCatalogQueryError(f"columns are not in the registered schema: {unknown}")
    return columns


def _validate_date_range(
    start_date: date | None,
    end_date: date | None,
    *,
    decision_time: datetime,
) -> tuple[date | None, date | None]:
    if start_date is not None and type(start_date) is not date:
        raise AnalyticsCatalogQueryError("start_date must be a date or None")
    if end_date is not None and type(end_date) is not date:
        raise AnalyticsCatalogQueryError("end_date must be a date or None")
    if start_date is not None and end_date is not None and start_date > end_date:
        raise AnalyticsCatalogQueryError("start_date cannot be later than end_date")
    decision_date = decision_time.astimezone(_MARKET_TIMEZONE).date()
    if start_date is not None and start_date > decision_date:
        raise AnalyticsCatalogQueryError("start_date cannot be later than decision_time's date")
    if end_date is not None and end_date > decision_date:
        raise AnalyticsCatalogQueryError("end_date cannot be later than decision_time's date")
    return start_date, end_date


def _validate_symbol_filters(symbols: tuple[str, ...]) -> tuple[str, ...]:
    if type(symbols) is not tuple:
        raise AnalyticsCatalogQueryError("symbols must be a tuple")
    if len(symbols) > _MAX_SYMBOL_FILTERS:
        raise AnalyticsCatalogQueryError("symbols exceeds the catalog selection bound")
    if any(type(symbol) is not str or _SYMBOL.fullmatch(symbol) is None for symbol in symbols):
        raise AnalyticsCatalogQueryError("symbols must use canonical dddddd.SH/SZ/BJ form")
    if symbols != tuple(sorted(set(symbols))):
        raise AnalyticsCatalogQueryError("symbols must be sorted and unique")
    return symbols


def _open_restricted_connection() -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(
        database=":memory:",
        config={
            "allow_community_extensions": False,
            "allow_unsigned_extensions": False,
            "autoinstall_known_extensions": False,
        },
    )
    try:
        # ICU may be needed to establish a deterministic timezone, so external
        # access/autoload are disabled after this trusted fixed SET and before
        # any verified Arrow registration or generated query is evaluated.
        connection.execute("SET TimeZone='UTC'")
        connection.execute("SET temp_directory=''")
        connection.execute("SET max_temp_directory_size='0B'")
        connection.execute("SET memory_limit='512MB'")
        connection.execute("SET threads=1")
        connection.execute("SET enable_logging=false")
        connection.execute("SET enable_http_logging=false")
        connection.execute("SET enable_profiling='no_output'")
        connection.execute("SET profiling_output=''")
        connection.execute("SET enable_external_access=false")
        connection.execute("SET autoload_known_extensions=false")
        connection.execute("SET lock_configuration=true")
    except BaseException:
        connection.close()
        raise
    return connection


def _worst_status(*statuses: QualityStatus) -> QualityStatus:
    if not statuses:
        return QualityStatus.GREEN
    if any(not isinstance(status, QualityStatus) for status in statuses):
        raise TypeError("statuses must contain only QualityStatus values")
    return max(statuses, key=_STATUS_RANK.__getitem__)


def _aware_utc(value: datetime, *, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def _require_sha256(value: str, *, name: str) -> None:
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"{name} must be a lower-case SHA-256")


__all__ = [
    "AnalyticsCatalogClosedError",
    "AnalyticsCatalogError",
    "AnalyticsCatalogIntegrityError",
    "AnalyticsCatalogQueryError",
    "MarketCatalogAttestation",
    "MarketHeadBinding",
    "VerifiedMarketCatalog",
    "open_verified_market_catalog",
]
