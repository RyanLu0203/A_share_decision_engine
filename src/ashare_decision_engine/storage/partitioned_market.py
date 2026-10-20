"""Physical publication and replay of immutable monthly market partitions.

This module closes the Parquet verification boundary left intentionally open by
``partitioned_io``.  It writes exact-schema canonical market tables through one
versioned Parquet writer profile, publishes a complete month by atomic directory
rename, and replays it only through an exact-hash ``PartitionRef``.

``QualityEvidence`` is checked as part of the strict ``PartitionManifest``
contract, including ``accepted_rows == row_count`` and its hash-pinned report
reference.  Quality-report *bytes* are deliberately not loaded here; that is a
separate artifact verifier and must be composed by the dataset publisher before
claiming complete end-to-end replay.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import Final

import pyarrow as pa
import pyarrow.parquet as pq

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
from ashare_decision_engine.storage.partitioned_io import (
    LoadedPartitionedManifest,
    PartitionedManifestIntegrityError,
    load_partitioned_manifest,
    load_referenced_manifest,
    write_partitioned_manifest,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    ManifestRef,
    ParquetFileRef,
    PartitionKey,
    PartitionManifest,
    PartitionRef,
    QualityEvidence,
)

_PART_FILE: Final[str] = "part-00000.parquet"
_MANIFEST_FILE: Final[str] = "partition-manifest.json"
_PARQUET_FORMAT_VERSION: Final[str] = "2.6"
_PARQUET_COMPRESSION: Final[str] = "zstd"
_PARQUET_COMPRESSION_LEVEL: Final[int] = 9
_PARQUET_DATA_PAGE_VERSION: Final[str] = "2.0"
_PARQUET_ROW_GROUP_SIZE: Final[int] = 65_536
_PARQUET_WRITE_BATCH_SIZE: Final[int] = 65_536

_AT_FDCWD: Final[int] = -100
_LINUX_RENAME_NOREPLACE: Final[int] = 1
_DARWIN_RENAME_EXCL: Final[int] = 0x00000004

# This version identifies the complete physical profile above. Changing any
# codec, Parquet/page version, dictionary/statistics policy, row-group bound, or
# file-layout rule requires a new value even when the logical Arrow spec stays
# unchanged.
MARKET_PARTITION_WRITER_VERSION: Final[str] = "market-parquet.v1"

_REGISTERED_SPECS: Final[tuple[MarketDatasetSpec, ...]] = (
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    ADJUSTMENT_FACTOR_SPEC,
    SUSPENSION_SPEC,
)


class MarketPartitionStorageError(ValueError):
    """Raised when a market partition cannot be safely published or replayed."""


class MarketPartitionIntegrityError(MarketPartitionStorageError):
    """Raised when pinned partition bytes or logical contents cannot be trusted."""


class MarketPartitionConflictError(MarketPartitionIntegrityError):
    """Raised when an immutable target already exists but is not the same partition."""


@dataclass(frozen=True, slots=True)
class MarketPartitionWriteContext:
    """Manifest lineage and evidence supplied to one monthly publication."""

    normalizer_version: str
    parent_partition_version: str | None
    created_at: datetime
    applied_batches: tuple[ManifestRef, ...]
    quality: QualityEvidence
    code_commit: str
    config_hash: str

    def __post_init__(self) -> None:
        for name in ("normalizer_version", "code_commit", "config_hash"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must not be blank")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))
        if not self.applied_batches:
            raise ValueError("applied_batches must not be empty")


@dataclass(frozen=True, slots=True)
class PublishedMarketPartition:
    """The verified immutable partition selected by a publication attempt."""

    version_directory: Path
    parquet_paths: tuple[Path, ...]
    manifest_path: Path
    manifest: PartitionManifest
    reference: PartitionRef
    created: bool


@dataclass(frozen=True, slots=True)
class LoadedMarketPartition:
    """An exact-ref, byte-verified, strict Arrow monthly market partition."""

    table: pa.Table
    manifest_path: Path
    manifest: PartitionManifest
    reference: PartitionRef


def publish_market_partition(
    *,
    layout: LakeLayout,
    spec: MarketDatasetSpec,
    partition: PartitionKey,
    table: pa.Table,
    context: MarketPartitionWriteContext,
) -> PublishedMarketPartition:
    """Stage, fsync, verify, and atomically publish one non-empty market month.

    Only the four identity-registered market specs are accepted. Input crosses
    ``strict_cast_market_table`` before any filesystem mutation, so the stored
    rows have exact schema/metadata, canonical values, unique primary keys, and
    canonical global order. The immutable version directory is addressed by the
    exact canonical manifest hash. A pre-existing target is idempotent only when
    the complete manifest, Parquet bytes, and logical rows all verify.

    Quality evidence is structurally and numerically verified here, but the
    referenced quality-report bytes remain the responsibility of the quality
    artifact reader.
    """

    _require_registered_spec(spec)
    if not isinstance(partition, PartitionKey):
        raise TypeError("partition must be a PartitionKey")
    if not isinstance(context, MarketPartitionWriteContext):
        raise TypeError("context must be a MarketPartitionWriteContext")
    canonical = _canonical_nonempty_partition_table(table, spec=spec, partition=partition)
    if context.quality.accepted_rows != canonical.num_rows:
        raise MarketPartitionStorageError(
            "quality accepted_rows must equal canonical partition row_count"
        )

    min_date, max_date = _date_bounds(canonical, spec.date_column)
    content_hash = canonical_market_table_content_hash(canonical, spec=spec)

    layout.ensure()
    silver_root = _require_existing_safe_directory(layout.silver)
    staging_root = _require_existing_safe_directory(layout.staging)
    target_parent = _ensure_relative_directories(
        silver_root,
        (
            f"dataset={spec.dataset.value}",
            f"year={partition.year}",
            f"month={partition.month:02d}",
        ),
    )
    if staging_root.stat().st_dev != target_parent.stat().st_dev:
        raise MarketPartitionStorageError(
            "staging and Silver partition targets must share one filesystem"
        )

    staging_directory = Path(
        tempfile.mkdtemp(
            dir=staging_root,
            prefix=f"market-{spec.dataset.value}-{partition.year}{partition.month:02d}-",
        )
    )
    try:
        parquet_path = staging_directory / _PART_FILE
        _write_canonical_parquet(canonical, parquet_path)
        parquet_ref = ParquetFileRef(
            path=_PART_FILE,
            size_bytes=parquet_path.stat().st_size,
            row_count=canonical.num_rows,
            sha256=_sha256_file(parquet_path),
        )
        manifest = PartitionManifest(
            format_version="partition-manifest.v1",
            dataset=spec.dataset,
            table=spec.table,
            schema_version=spec.schema_version,
            normalizer_version=context.normalizer_version,
            writer_version=MARKET_PARTITION_WRITER_VERSION,
            canonical_schema_fingerprint=spec.schema_fingerprint,
            partition=partition,
            partition_content_hash=content_hash,
            parent_partition_version=context.parent_partition_version,
            created_at=context.created_at,
            primary_key=spec.primary_key,
            sort_key=spec.sort_key,
            event_date_column=spec.date_column,
            row_count=canonical.num_rows,
            min_date=min_date,
            max_date=max_date,
            files=(parquet_ref,),
            applied_batches=context.applied_batches,
            quality=context.quality,
            code_commit=context.code_commit,
            config_hash=context.config_hash,
        )
        version = manifest.partition_version
        reference = _partition_reference(manifest)
        manifest_path = staging_directory / _MANIFEST_FILE
        written_sha256 = write_partitioned_manifest(manifest_path, manifest)
        if written_sha256 != version:
            raise MarketPartitionIntegrityError(
                "written manifest hash does not equal computed partition_version"
            )
        _fsync_directory(staging_directory)
        _load_verified_directory(
            directory=staging_directory,
            manifest_path=manifest_path,
            reference=reference,
            spec=spec,
        )

        target_directory = target_parent / f"partition_version={version}"
        if target_directory.is_symlink() or target_directory.exists():
            return _load_existing_partition(
                silver_root=silver_root,
                target_directory=target_directory,
                reference=reference,
                spec=spec,
            )
        try:
            _rename_directory_no_replace(staging_directory, target_directory)
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            return _load_existing_partition(
                silver_root=silver_root,
                target_directory=target_directory,
                reference=reference,
                spec=spec,
            )
        _fsync_directory(target_parent)
        loaded = load_market_partition(silver_root, reference, spec=spec)
        return PublishedMarketPartition(
            version_directory=target_directory,
            parquet_paths=tuple(
                target_directory / file_ref.path for file_ref in loaded.manifest.files
            ),
            manifest_path=loaded.manifest_path,
            manifest=loaded.manifest,
            reference=reference,
            created=True,
        )
    except (MarketStorageError, PartitionedManifestIntegrityError) as error:
        raise MarketPartitionStorageError(str(error)) from error
    finally:
        if staging_directory.exists() or staging_directory.is_symlink():
            _remove_private_staging_directory(staging_directory)


def load_market_partition(
    silver_root: Path,
    reference: PartitionRef,
    *,
    spec: MarketDatasetSpec,
) -> LoadedMarketPartition:
    """Replay one monthly partition from a root-relative exact-hash reference.

    The JSON manifest, every Parquet file's size and SHA-256, the canonical
    path/identity/writer/schema/key contract, physical codec profile, per-file
    and total row counts, global order, primary-key uniqueness, month/date
    bounds, and layout-independent logical content hash are all recomputed.

    The quality report remains a hash-pinned but externally verified artifact;
    only its manifest contract and ``accepted_rows`` accounting are checked.
    """

    _require_registered_spec(spec)
    if not isinstance(reference, PartitionRef):
        raise TypeError("reference must be a PartitionRef")
    try:
        expected_path = _partition_manifest_relative_path(
            spec,
            reference.partition,
            reference.partition_version,
        )
        if reference.manifest.path != expected_path:
            raise MarketPartitionIntegrityError(
                "partition reference path is not canonical for its identity and version"
            )
        loaded = load_referenced_manifest(
            silver_root,
            reference.manifest,
            expected_type=PartitionManifest,
        )
        if not isinstance(loaded.manifest, PartitionManifest):
            raise MarketPartitionIntegrityError("reference did not load a partition manifest")
        return _load_verified_directory(
            directory=loaded.path.parent,
            manifest_path=loaded.path,
            reference=reference,
            spec=spec,
            loaded_manifest=loaded,
        )
    except MarketPartitionIntegrityError:
        raise
    except (MarketStorageError, PartitionedManifestIntegrityError, OSError) as error:
        raise MarketPartitionIntegrityError(str(error)) from error


def _load_verified_directory(
    *,
    directory: Path,
    manifest_path: Path,
    reference: PartitionRef,
    spec: MarketDatasetSpec,
    loaded_manifest: LoadedPartitionedManifest | None = None,
) -> LoadedMarketPartition:
    loaded = loaded_manifest or load_partitioned_manifest(
        manifest_path,
        expected_sha256=reference.manifest.sha256,
        expected_type=PartitionManifest,
    )
    if not isinstance(loaded.manifest, PartitionManifest):
        raise MarketPartitionIntegrityError("loaded manifest is not a PartitionManifest")
    manifest = loaded.manifest
    _verify_manifest_identity(loaded, manifest=manifest, reference=reference, spec=spec)
    _require_canonical_file_layout(manifest.files)
    _require_exact_directory_contents(directory, manifest.files)

    tables: list[pa.Table] = []
    for file_ref in manifest.files:
        table = _read_verified_parquet(directory, file_ref, spec=spec)
        if table.num_rows != file_ref.row_count:
            raise MarketPartitionIntegrityError(
                f"Parquet row count does not match file ref: {file_ref.path}"
            )
        _require_canonical_order(table, spec=spec, scope=f"Parquet file {file_ref.path}")
        tables.append(table)
    combined = tables[0] if len(tables) == 1 else pa.concat_tables(tables)
    if combined.num_rows != manifest.row_count:
        raise MarketPartitionIntegrityError(
            "combined Parquet row count does not match partition manifest"
        )
    _require_canonical_order(combined, spec=spec, scope="partition")
    dates = _partition_dates(combined, date_column=spec.date_column)
    if any(not manifest.partition.contains(value) for value in dates):
        raise MarketPartitionIntegrityError(
            "Parquet trade_date falls outside the declared monthly partition"
        )
    if (min(dates), max(dates)) != (manifest.min_date, manifest.max_date):
        raise MarketPartitionIntegrityError(
            "Parquet date bounds do not match the partition manifest"
        )
    logical_hash = canonical_market_table_content_hash(combined, spec=spec)
    if logical_hash != manifest.partition_content_hash:
        raise MarketPartitionIntegrityError(
            "Parquet logical content hash does not match the partition manifest"
        )
    if logical_hash != reference.partition_content_hash:
        raise MarketPartitionIntegrityError(
            "Parquet logical content hash does not match the partition reference"
        )
    return LoadedMarketPartition(
        table=combined,
        manifest_path=loaded.path,
        manifest=manifest,
        reference=reference,
    )


def _verify_manifest_identity(
    loaded: LoadedPartitionedManifest,
    *,
    manifest: PartitionManifest,
    reference: PartitionRef,
    spec: MarketDatasetSpec,
) -> None:
    if loaded.sha256 != reference.partition_version:
        raise MarketPartitionIntegrityError(
            "partition manifest exact hash does not match partition_version"
        )
    if manifest.partition_version != reference.partition_version:
        raise MarketPartitionIntegrityError(
            "computed partition manifest version does not match the reference"
        )
    expected_identity = (
        spec.dataset,
        spec.table,
        spec.schema_version,
        MARKET_PARTITION_WRITER_VERSION,
        spec.schema_fingerprint,
        spec.primary_key,
        spec.sort_key,
        spec.date_column,
    )
    actual_identity = (
        manifest.dataset,
        manifest.table,
        manifest.schema_version,
        manifest.writer_version,
        manifest.canonical_schema_fingerprint,
        manifest.primary_key,
        manifest.sort_key,
        manifest.event_date_column,
    )
    if actual_identity != expected_identity:
        raise MarketPartitionIntegrityError(
            "partition manifest identity/writer/schema/key contract does not match the spec"
        )
    ref_identity = (
        reference.partition,
        reference.partition_content_hash,
        reference.row_count,
        reference.min_date,
        reference.max_date,
    )
    manifest_identity = (
        manifest.partition,
        manifest.partition_content_hash,
        manifest.row_count,
        manifest.min_date,
        manifest.max_date,
    )
    if ref_identity != manifest_identity:
        raise MarketPartitionIntegrityError(
            "partition reference disagrees with manifest key/content/count/date bounds"
        )
    if manifest.quality.accepted_rows != manifest.row_count:
        raise MarketPartitionIntegrityError(
            "partition quality accepted_rows does not match manifest row_count"
        )


def _canonical_nonempty_partition_table(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
    partition: PartitionKey,
) -> pa.Table:
    if not isinstance(table, pa.Table):
        raise TypeError("table must be a pyarrow.Table")
    try:
        canonical = strict_cast_market_table(table, spec=spec)
    except MarketStorageError as error:
        raise MarketPartitionStorageError(str(error)) from error
    if canonical.num_rows == 0:
        raise MarketPartitionStorageError("empty market partitions cannot be published")
    dates = _partition_dates(canonical, date_column=spec.date_column)
    if any(not partition.contains(value) for value in dates):
        raise MarketPartitionStorageError(
            "every trade_date must belong to the declared monthly partition"
        )
    return canonical


def _write_canonical_parquet(table: pa.Table, path: Path) -> None:
    pq.write_table(
        table,
        path,
        version=_PARQUET_FORMAT_VERSION,
        compression=_PARQUET_COMPRESSION,
        compression_level=_PARQUET_COMPRESSION_LEVEL,
        use_dictionary=False,
        data_page_version=_PARQUET_DATA_PAGE_VERSION,
        write_statistics=True,
        row_group_size=_PARQUET_ROW_GROUP_SIZE,
        write_batch_size=_PARQUET_WRITE_BATCH_SIZE,
        store_schema=True,
        use_compliant_nested_type=True,
    )
    _fsync_file(path)


def _read_verified_parquet(
    directory: Path,
    file_ref: ParquetFileRef,
    *,
    spec: MarketDatasetSpec,
) -> pa.Table:
    candidate = _safe_partition_file(directory, file_ref.path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(candidate, flags)
    except OSError as error:
        raise MarketPartitionIntegrityError(
            f"Parquet file cannot be opened safely: {file_ref.path}"
        ) from error
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise MarketPartitionIntegrityError(
                f"Parquet reference is not a regular file: {file_ref.path}"
            )
        if file_stat.st_size != file_ref.size_bytes:
            raise MarketPartitionIntegrityError(
                f"Parquet size does not match file ref: {file_ref.path}"
            )
        digest = hashlib.sha256()
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
            if digest.hexdigest() != file_ref.sha256:
                raise MarketPartitionIntegrityError(
                    f"Parquet SHA-256 does not match file ref: {file_ref.path}"
                )
            handle.seek(0)
            parquet = pq.ParquetFile(handle)
            _verify_parquet_writer_profile(parquet, file_ref.path)
            table = parquet.read()
    except (pa.ArrowException, OSError, ValueError) as error:
        if isinstance(error, MarketPartitionIntegrityError):
            raise
        raise MarketPartitionIntegrityError(
            f"Parquet file cannot be decoded: {file_ref.path}"
        ) from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    try:
        canonical = strict_cast_market_table(table, spec=spec)
    except MarketStorageError as error:
        raise MarketPartitionIntegrityError(
            f"Parquet Arrow/canonical contract failed: {file_ref.path}: {error}"
        ) from error
    if not table.combine_chunks().equals(canonical.combine_chunks(), check_metadata=True):
        raise MarketPartitionIntegrityError(
            f"Parquet rows are not in canonical order/form: {file_ref.path}"
        )
    return table


def _verify_parquet_writer_profile(parquet: pq.ParquetFile, relative_path: str) -> None:
    metadata = parquet.metadata
    if metadata is None or metadata.format_version != _PARQUET_FORMAT_VERSION:
        raise MarketPartitionIntegrityError(
            f"Parquet format version is not {_PARQUET_FORMAT_VERSION}: {relative_path}"
        )
    if metadata.num_rows <= 0 or metadata.num_row_groups <= 0:
        raise MarketPartitionIntegrityError(f"Parquet file is empty: {relative_path}")
    for group_index in range(metadata.num_row_groups):
        group = metadata.row_group(group_index)
        if group.num_rows <= 0 or group.num_rows > _PARQUET_ROW_GROUP_SIZE:
            raise MarketPartitionIntegrityError(
                f"Parquet row-group layout violates the writer profile: {relative_path}"
            )
        for column_index in range(group.num_columns):
            column = group.column(column_index)
            if column.compression.upper() != _PARQUET_COMPRESSION.upper():
                raise MarketPartitionIntegrityError(
                    f"Parquet compression violates the writer profile: {relative_path}"
                )
            if column.encodings != ("RLE", "PLAIN") or column.statistics is None:
                raise MarketPartitionIntegrityError(
                    f"Parquet encoding/statistics violate the writer profile: {relative_path}"
                )


def _require_canonical_order(table: pa.Table, *, spec: MarketDatasetSpec, scope: str) -> None:
    try:
        canonical = strict_cast_market_table(table, spec=spec)
    except MarketStorageError as error:
        raise MarketPartitionIntegrityError(f"{scope} violates market contract: {error}") from error
    if not table.combine_chunks().equals(canonical.combine_chunks(), check_metadata=True):
        raise MarketPartitionIntegrityError(f"{scope} rows are not globally canonical and sorted")


def _partition_dates(table: pa.Table, *, date_column: str) -> tuple[date, ...]:
    values = table.column(date_column).combine_chunks().to_pylist()
    if not values or any(type(value) is not date for value in values):
        raise MarketPartitionIntegrityError(
            "partition date column must contain non-null canonical date values"
        )
    return tuple(values)


def _date_bounds(table: pa.Table, date_column: str) -> tuple[date, date]:
    values = _partition_dates(table, date_column=date_column)
    return min(values), max(values)


def _partition_reference(manifest: PartitionManifest) -> PartitionRef:
    version = manifest.partition_version
    return PartitionRef(
        partition=manifest.partition,
        partition_version=version,
        partition_content_hash=manifest.partition_content_hash,
        manifest=ManifestRef(
            path=_partition_manifest_relative_path(
                _registered_spec_for_dataset(manifest.dataset.value),
                manifest.partition,
                version,
            ),
            sha256=version,
        ),
        row_count=manifest.row_count,
        min_date=manifest.min_date,
        max_date=manifest.max_date,
    )


def _partition_manifest_relative_path(
    spec: MarketDatasetSpec,
    partition: PartitionKey,
    version: str,
) -> str:
    return PurePosixPath(
        f"dataset={spec.dataset.value}",
        f"year={partition.year}",
        f"month={partition.month:02d}",
        f"partition_version={version}",
        _MANIFEST_FILE,
    ).as_posix()


def _load_existing_partition(
    *,
    silver_root: Path,
    target_directory: Path,
    reference: PartitionRef,
    spec: MarketDatasetSpec,
) -> PublishedMarketPartition:
    if target_directory.is_symlink() or not target_directory.is_dir():
        raise MarketPartitionConflictError(
            "immutable market partition target is unsafe or not a directory"
        )
    try:
        loaded = load_market_partition(silver_root, reference, spec=spec)
    except MarketPartitionIntegrityError as error:
        raise MarketPartitionConflictError(
            f"existing immutable market partition failed verification: {error}"
        ) from error
    if loaded.manifest_path.parent != target_directory.resolve():
        raise MarketPartitionConflictError(
            "existing immutable partition resolved outside its version directory"
        )
    return PublishedMarketPartition(
        version_directory=target_directory,
        parquet_paths=tuple(target_directory / file_ref.path for file_ref in loaded.manifest.files),
        manifest_path=loaded.manifest_path,
        manifest=loaded.manifest,
        reference=reference,
        created=False,
    )


def _require_registered_spec(spec: MarketDatasetSpec) -> None:
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if all(spec is not registered for registered in _REGISTERED_SPECS):
        raise MarketPartitionStorageError(
            "market partition storage accepts only registered canonical market specs"
        )


def _registered_spec_for_dataset(dataset: str) -> MarketDatasetSpec:
    for spec in _REGISTERED_SPECS:
        if spec.dataset.value == dataset:
            return spec
    raise MarketPartitionStorageError(f"unregistered market dataset: {dataset}")


def _require_canonical_file_layout(files: tuple[ParquetFileRef, ...]) -> None:
    expected = tuple(f"part-{index:05d}.parquet" for index in range(len(files)))
    actual = tuple(file_ref.path for file_ref in files)
    if actual != expected:
        raise MarketPartitionIntegrityError(
            "partition Parquet file names must be contiguous canonical part numbers"
        )


def _require_exact_directory_contents(
    directory: Path,
    files: tuple[ParquetFileRef, ...],
) -> None:
    safe_directory = _require_existing_safe_directory(directory)
    expected = {_MANIFEST_FILE, *(file_ref.path for file_ref in files)}
    actual: set[str] = set()
    for entry in os.scandir(safe_directory):
        if entry.is_symlink():
            raise MarketPartitionIntegrityError(
                f"partition directory contains a symbolic link: {entry.name}"
            )
        if not entry.is_file(follow_symlinks=False):
            raise MarketPartitionIntegrityError(
                f"partition directory contains a non-regular entry: {entry.name}"
            )
        actual.add(entry.name)
    if actual != expected:
        raise MarketPartitionIntegrityError(
            "partition directory entries do not exactly match its manifest"
        )


def _safe_partition_file(directory: Path, relative_path: str) -> Path:
    parts = PurePosixPath(relative_path).parts
    if len(parts) != 1 or parts[0] != relative_path:
        raise MarketPartitionIntegrityError("Parquet path is not a canonical flat file name")
    safe_directory = _require_existing_safe_directory(directory)
    candidate = safe_directory / relative_path
    _require_existing_path_without_symlinks(candidate)
    if not candidate.resolve(strict=True).is_relative_to(safe_directory.resolve(strict=True)):
        raise MarketPartitionIntegrityError("Parquet path escapes the partition directory")
    return candidate


def _ensure_relative_directories(root: Path, components: tuple[str, ...]) -> Path:
    safe_root = _require_existing_safe_directory(root)
    resolved_root = safe_root.resolve(strict=True)
    current = safe_root
    for component in components:
        if not component or component in {".", ".."} or "/" in component or "\\" in component:
            raise MarketPartitionStorageError("managed directory component is unsafe")
        current /= component
        if current.is_symlink():
            raise MarketPartitionStorageError(
                f"managed Silver path must not contain a symbolic link: {current}"
            )
        try:
            current.mkdir(exist_ok=True)
        except OSError as error:
            raise MarketPartitionStorageError(
                f"managed Silver directory cannot be created safely: {current}"
            ) from error
        if current.is_symlink() or not current.is_dir():
            raise MarketPartitionStorageError(
                f"managed Silver path is not a regular directory: {current}"
            )
        if not current.resolve(strict=True).is_relative_to(resolved_root):
            raise MarketPartitionStorageError("managed Silver directory escapes its root")
    return current


def _require_existing_safe_directory(path: Path) -> Path:
    absolute = path.absolute()
    _require_existing_path_without_symlinks(absolute)
    if not absolute.is_dir():
        raise MarketPartitionIntegrityError(f"path is not a directory: {absolute}")
    return absolute.resolve(strict=True)


def _require_existing_path_without_symlinks(path: Path) -> None:
    absolute = path.absolute()
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current /= component
        if current.is_symlink():
            raise MarketPartitionIntegrityError(f"path contains a symbolic link: {current}")
        if not current.exists():
            raise MarketPartitionIntegrityError(f"path does not exist: {current}")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_file(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _rename_directory_no_replace(source: Path, target: Path) -> None:
    """Atomically rename ``source`` only when ``target`` does not exist.

    Plain POSIX ``rename(2)`` is not an exclusive create: it may replace an
    existing empty directory that appears after the caller's pre-check.  The
    immutable partition boundary therefore uses the platform's no-replace
    variant and fails closed when no such primitive is available.
    """

    source_bytes = os.fsencode(source)
    target_bytes = os.fsencode(target)
    library = ctypes.CDLL(None, use_errno=True)

    if sys.platform == "darwin":
        rename_exclusive = getattr(library, "renamex_np", None)
        if rename_exclusive is None:
            raise MarketPartitionStorageError(
                "atomic no-replace directory publication is unavailable on Darwin"
            )
        rename_exclusive.argtypes = (
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        rename_exclusive.restype = ctypes.c_int
        result = rename_exclusive(
            source_bytes,
            target_bytes,
            _DARWIN_RENAME_EXCL,
        )
    elif sys.platform.startswith("linux"):
        rename_no_replace = getattr(library, "renameat2", None)
        if rename_no_replace is None:
            raise MarketPartitionStorageError(
                "atomic no-replace directory publication is unavailable on Linux"
            )
        rename_no_replace.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        rename_no_replace.restype = ctypes.c_int
        result = rename_no_replace(
            _AT_FDCWD,
            source_bytes,
            _AT_FDCWD,
            target_bytes,
            _LINUX_RENAME_NOREPLACE,
        )
    elif os.name == "nt":
        # Windows os.rename already refuses an existing destination.
        os.rename(source, target)
        return
    else:
        raise MarketPartitionStorageError(
            f"atomic no-replace directory publication is unsupported on {sys.platform}"
        )

    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), target)


def _remove_private_staging_directory(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


__all__ = [
    "MARKET_PARTITION_WRITER_VERSION",
    "LoadedMarketPartition",
    "MarketPartitionConflictError",
    "MarketPartitionIntegrityError",
    "MarketPartitionStorageError",
    "MarketPartitionWriteContext",
    "PublishedMarketPartition",
    "load_market_partition",
    "publish_market_partition",
]
