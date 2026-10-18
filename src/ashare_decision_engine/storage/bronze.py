"""Immutable, exact-byte storage for canonical provider results.

Bronze keeps provider-native rows local and replayable without treating them as
canonical analytical facts.  One run owns one immutable directory containing a
canonical ``ProviderResult`` payload and a manifest that binds its request,
source-schema identity, timestamps, row count, size and checksum.

This layer proves the provider-result bytes named by ``SourceRunLineage``.  It
does not by itself prove that a later canonical table was produced by a
particular normalizer invocation; that requires separate versioned invocation
and selection evidence.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ashare_decision_engine.data.contracts import (
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
)
from ashare_decision_engine.data.normalizers.common import schema_fingerprint
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef, SourceRunLineage

_PAYLOAD_FILE: Final[str] = "payload.json"
_MANIFEST_FILE: Final[str] = "manifest.json"
_AT_FDCWD: Final[int] = -100
_LINUX_RENAME_NOREPLACE: Final[int] = 1
_DARWIN_RENAME_EXCL: Final[int] = 0x00000004


class BronzeStorageError(ValueError):
    """Raised when a provider result cannot be safely stored or loaded."""


class BronzeIntegrityError(BronzeStorageError):
    """Raised when immutable Bronze bytes or metadata cannot be trusted."""


class BronzeConflictError(BronzeIntegrityError):
    """Raised when a run-id target already contains different or unsafe bytes."""


class _FrozenContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, validate_default=True)


class BronzePayloadRef(_FrozenContract):
    """Exact canonical provider-result payload bytes pinned by a manifest."""

    path: Literal["payload.json"] = "payload.json"
    size_bytes: int = Field(gt=0)
    row_count: int = Field(ge=0)
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class BronzeManifest(_FrozenContract):
    """Deterministic metadata for one immutable provider request result."""

    format_version: Literal["bronze-provider-result-manifest.v1"]
    provider: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    dataset: DatasetName
    run_id: Annotated[
        str,
        Field(
            min_length=1,
            max_length=128,
            pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
        ),
    ]
    request_fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    source_schema_version: Annotated[str, Field(min_length=1)]
    source_schema_fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    source_columns: Annotated[tuple[str, ...], Field(min_length=1)]
    source_header_evidence: SourceHeaderEvidence
    observed_at: datetime
    row_count: int = Field(ge=0)
    payload: BronzePayloadRef

    @field_validator("source_columns")
    @classmethod
    def validate_source_columns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item for item in value):
            raise ValueError("source_columns must not contain blank names")
        if len(value) != len(set(value)):
            raise ValueError("source_columns must be unique")
        return value

    @field_validator("observed_at")
    @classmethod
    def normalize_observed_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_counts_and_schema(self) -> Self:
        if self.payload.row_count != self.row_count:
            raise ValueError("payload row_count must equal manifest row_count")
        expected = schema_fingerprint(
            provider=self.provider,
            dataset=self.dataset,
            source_schema_version=self.source_schema_version,
            columns=self.source_columns,
        )
        if self.source_schema_fingerprint != expected:
            raise ValueError("source_schema_fingerprint does not match source identity")
        return self

    @property
    def manifest_sha256(self) -> str:
        return sha256_bytes(canonical_bronze_manifest_bytes(self))


@dataclass(frozen=True, slots=True)
class LoadedBronzeResult:
    """One exact-hash, byte-verified Bronze provider result."""

    version_directory: Path
    payload_path: Path
    manifest_path: Path
    manifest: BronzeManifest
    reference: ManifestRef
    result: ProviderResult
    source_lineage: SourceRunLineage


@dataclass(frozen=True, slots=True)
class PublishedBronzeResult:
    """A verified Bronze result selected by a publication attempt."""

    version_directory: Path
    payload_path: Path
    manifest_path: Path
    manifest: BronzeManifest
    reference: ManifestRef
    result: ProviderResult
    source_lineage: SourceRunLineage
    created: bool


def canonical_provider_result_bytes(result: ProviderResult) -> bytes:
    """Serialize one validated provider result to stable exact UTF-8 bytes."""

    if not isinstance(result, ProviderResult):
        raise TypeError("result must be a ProviderResult")
    return json.dumps(
        result.model_dump(mode="json", exclude_none=False),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def canonical_bronze_manifest_bytes(manifest: BronzeManifest) -> bytes:
    """Serialize one Bronze manifest to stable exact UTF-8 bytes."""

    if not isinstance(manifest, BronzeManifest):
        raise TypeError("manifest must be a BronzeManifest")
    return json.dumps(
        manifest.model_dump(mode="json", exclude_none=False),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def publish_bronze_result(
    *,
    layout: LakeLayout,
    result: ProviderResult,
) -> PublishedBronzeResult:
    """Stage, verify and atomically publish one immutable provider result."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(result, ProviderResult):
        raise TypeError("result must be a ProviderResult")
    source_schema_version = result.source_schema_version
    if source_schema_version is None:
        raise BronzeStorageError("source_schema_version is required for Bronze publication")

    payload = canonical_provider_result_bytes(result)
    payload_ref = BronzePayloadRef(
        size_bytes=len(payload),
        row_count=len(result.rows),
        sha256=sha256_bytes(payload),
    )
    source_fingerprint = schema_fingerprint(
        provider=result.provider,
        dataset=result.dataset,
        source_schema_version=source_schema_version,
        columns=result.source_columns,
    )
    manifest = BronzeManifest(
        format_version="bronze-provider-result-manifest.v1",
        provider=result.provider,
        dataset=result.dataset,
        run_id=result.request_id,
        request_fingerprint=result.request_fingerprint,
        source_schema_version=source_schema_version,
        source_schema_fingerprint=source_fingerprint,
        source_columns=result.source_columns,
        source_header_evidence=result.source_header_evidence,
        observed_at=result.observed_at,
        row_count=len(result.rows),
        payload=payload_ref,
    )
    reference = _manifest_reference(manifest)
    manifest_payload = canonical_bronze_manifest_bytes(manifest)
    if sha256_bytes(manifest_payload) != reference.sha256:
        raise AssertionError("Bronze manifest digest is not deterministic")

    layout.ensure()
    bronze_root = _require_existing_safe_directory(layout.bronze)
    staging_root = _require_existing_safe_directory(layout.staging)
    target_parent = _ensure_relative_directories(
        bronze_root,
        (
            f"provider={manifest.provider}",
            f"dataset={manifest.dataset.value}",
        ),
    )
    if staging_root.stat().st_dev != target_parent.stat().st_dev:
        raise BronzeStorageError("staging and Bronze targets must share one filesystem")

    staging_directory = Path(
        tempfile.mkdtemp(
            dir=staging_root,
            prefix=f"bronze-{manifest.provider}-{manifest.dataset.value}-",
        )
    )
    try:
        payload_path = staging_directory / _PAYLOAD_FILE
        _write_new_file(payload_path, payload)
        manifest_path = staging_directory / _MANIFEST_FILE
        _write_new_file(manifest_path, manifest_payload)
        _fsync_directory(staging_directory)
        _load_verified_directory(
            directory=staging_directory,
            manifest_path=manifest_path,
            reference=reference,
        )

        target_directory = target_parent / f"run_id={manifest.run_id}"
        if target_directory.is_symlink() or target_directory.exists():
            return _published_existing(
                data_root=layout.root,
                target_directory=target_directory,
                reference=reference,
            )
        try:
            _rename_directory_no_replace(staging_directory, target_directory)
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            return _published_existing(
                data_root=layout.root,
                target_directory=target_directory,
                reference=reference,
            )
        _fsync_directory(target_parent)
        loaded = load_bronze_result(layout.root, reference)
        return _as_published(loaded, created=True)
    except BronzeConflictError:
        raise
    except (BronzeIntegrityError, OSError, ValidationError, ValueError) as error:
        raise BronzeStorageError(str(error)) from error
    finally:
        if staging_directory.exists() or staging_directory.is_symlink():
            _remove_private_staging_directory(staging_directory)


def load_bronze_result(
    data_root: Path,
    reference: ManifestRef,
) -> LoadedBronzeResult:
    """Load and verify every byte and cross-field of one Bronze reference."""

    if not isinstance(data_root, Path):
        raise TypeError("data_root must be a Path")
    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    root = _require_existing_safe_directory(data_root)
    parts = PurePosixPath(reference.path).parts
    if not parts or parts[0] != "bronze":
        raise BronzeIntegrityError("Bronze manifest reference must start at the Bronze root")
    candidate = root.joinpath(*parts)
    _require_existing_path_without_symlinks(candidate)
    resolved = candidate.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise BronzeIntegrityError("Bronze manifest reference escapes data_root")
    return _load_verified_directory(
        directory=resolved.parent,
        manifest_path=resolved,
        reference=reference,
    )


def _load_verified_directory(
    *,
    directory: Path,
    manifest_path: Path,
    reference: ManifestRef,
) -> LoadedBronzeResult:
    safe_directory = _require_existing_safe_directory(directory)
    _require_exact_directory_contents(safe_directory)
    manifest_bytes = _read_regular_file(manifest_path)
    if sha256_bytes(manifest_bytes) != reference.sha256:
        raise BronzeIntegrityError("Bronze manifest checksum does not match its exact reference")
    try:
        manifest = BronzeManifest.model_validate_json(manifest_bytes, strict=True)
    except (ValidationError, ValueError) as error:
        raise BronzeIntegrityError(
            f"Bronze manifest contract validation failed: {error}"
        ) from error
    if manifest_bytes != canonical_bronze_manifest_bytes(manifest):
        raise BronzeIntegrityError("Bronze manifest bytes are not canonical JSON")
    if reference.path != _manifest_relative_path(manifest):
        raise BronzeIntegrityError("Bronze manifest reference path is not canonical")
    if manifest.manifest_sha256 != reference.sha256:
        raise BronzeIntegrityError("Bronze manifest model hash differs from its exact bytes")

    payload_path = safe_directory / manifest.payload.path
    payload_bytes = _read_regular_file(payload_path)
    if len(payload_bytes) != manifest.payload.size_bytes:
        raise BronzeIntegrityError("Bronze payload size does not match its manifest")
    if sha256_bytes(payload_bytes) != manifest.payload.sha256:
        raise BronzeIntegrityError("Bronze payload checksum does not match its manifest")
    try:
        result = ProviderResult.model_validate_json(payload_bytes, strict=True)
    except (ValidationError, ValueError) as error:
        raise BronzeIntegrityError(f"ProviderResult payload validation failed: {error}") from error
    if payload_bytes != canonical_provider_result_bytes(result):
        raise BronzeIntegrityError("ProviderResult payload bytes are not canonical JSON")
    _verify_result_identity(manifest, result)

    lineage = SourceRunLineage(
        run_id=manifest.run_id,
        provider=manifest.provider,
        request_fingerprint=manifest.request_fingerprint,
        source_schema_fingerprint=manifest.source_schema_fingerprint,
        source_manifest=reference,
    )
    return LoadedBronzeResult(
        version_directory=safe_directory,
        payload_path=payload_path.resolve(strict=True),
        manifest_path=manifest_path.resolve(strict=True),
        manifest=manifest,
        reference=reference,
        result=result,
        source_lineage=lineage,
    )


def _verify_result_identity(manifest: BronzeManifest, result: ProviderResult) -> None:
    actual = (
        result.provider,
        result.dataset,
        result.request_id,
        result.request_fingerprint,
        result.source_schema_version,
        result.source_columns,
        result.source_header_evidence,
        result.observed_at,
        len(result.rows),
    )
    expected = (
        manifest.provider,
        manifest.dataset,
        manifest.run_id,
        manifest.request_fingerprint,
        manifest.source_schema_version,
        manifest.source_columns,
        manifest.source_header_evidence,
        manifest.observed_at,
        manifest.row_count,
    )
    if actual != expected:
        raise BronzeIntegrityError("ProviderResult payload disagrees with its Bronze manifest")


def _manifest_reference(manifest: BronzeManifest) -> ManifestRef:
    return ManifestRef(
        path=_manifest_relative_path(manifest),
        sha256=manifest.manifest_sha256,
    )


def _manifest_relative_path(manifest: BronzeManifest) -> str:
    return PurePosixPath(
        "bronze",
        f"provider={manifest.provider}",
        f"dataset={manifest.dataset.value}",
        f"run_id={manifest.run_id}",
        _MANIFEST_FILE,
    ).as_posix()


def _published_existing(
    *,
    data_root: Path,
    target_directory: Path,
    reference: ManifestRef,
) -> PublishedBronzeResult:
    if target_directory.is_symlink() or not target_directory.is_dir():
        raise BronzeConflictError("immutable Bronze target is unsafe or not a directory")
    try:
        loaded = load_bronze_result(data_root, reference)
    except BronzeIntegrityError as error:
        raise BronzeConflictError(
            f"existing immutable Bronze result failed exact verification: {error}"
        ) from error
    if loaded.version_directory != target_directory.resolve(strict=True):
        raise BronzeConflictError("existing Bronze result resolves outside its run directory")
    return _as_published(loaded, created=False)


def _as_published(loaded: LoadedBronzeResult, *, created: bool) -> PublishedBronzeResult:
    return PublishedBronzeResult(
        version_directory=loaded.version_directory,
        payload_path=loaded.payload_path,
        manifest_path=loaded.manifest_path,
        manifest=loaded.manifest,
        reference=loaded.reference,
        result=loaded.result,
        source_lineage=loaded.source_lineage,
        created=created,
    )


def _write_new_file(path: Path, payload: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _require_exact_directory_contents(directory: Path) -> None:
    expected = {_PAYLOAD_FILE, _MANIFEST_FILE}
    actual: set[str] = set()
    for entry in os.scandir(directory):
        if entry.is_symlink():
            raise BronzeIntegrityError(f"Bronze directory contains a symbolic link: {entry.name}")
        if not entry.is_file(follow_symlinks=False):
            raise BronzeIntegrityError(
                f"Bronze directory contains a non-regular entry: {entry.name}"
            )
        actual.add(entry.name)
    if actual != expected:
        raise BronzeIntegrityError("Bronze directory entries do not exactly match its manifest")


def _read_regular_file(path: Path) -> bytes:
    _require_existing_path_without_symlinks(path)
    if not path.is_file():
        raise BronzeIntegrityError(f"Bronze path is not a regular file: {path}")
    return path.read_bytes()


def _ensure_relative_directories(root: Path, components: tuple[str, ...]) -> Path:
    safe_root = _require_existing_safe_directory(root)
    resolved_root = safe_root.resolve(strict=True)
    current = safe_root
    for component in components:
        if not component or component in {".", ".."} or "/" in component or "\\" in component:
            raise BronzeStorageError("managed Bronze directory component is unsafe")
        current /= component
        if current.is_symlink():
            raise BronzeStorageError(f"managed Bronze path contains a symbolic link: {current}")
        try:
            current.mkdir(exist_ok=True)
        except OSError as error:
            raise BronzeStorageError(
                f"managed Bronze directory cannot be created safely: {current}"
            ) from error
        if current.is_symlink() or not current.is_dir():
            raise BronzeStorageError(f"managed Bronze path is not a real directory: {current}")
        if not current.resolve(strict=True).is_relative_to(resolved_root):
            raise BronzeStorageError("managed Bronze directory escapes its root")
    return current


def _require_existing_safe_directory(path: Path) -> Path:
    absolute = path.absolute()
    _require_existing_path_without_symlinks(absolute)
    if not absolute.is_dir():
        raise BronzeIntegrityError(f"path is not a directory: {absolute}")
    return absolute.resolve(strict=True)


def _require_existing_path_without_symlinks(path: Path) -> None:
    absolute = path.absolute()
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current /= component
        if current.is_symlink():
            raise BronzeIntegrityError(f"path contains a symbolic link: {current}")
        if not current.exists():
            raise BronzeIntegrityError(f"path does not exist: {current}")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _rename_directory_no_replace(source: Path, target: Path) -> None:
    source_bytes = os.fsencode(source)
    target_bytes = os.fsencode(target)
    library = ctypes.CDLL(None, use_errno=True)

    if sys.platform == "darwin":
        rename_exclusive = getattr(library, "renamex_np", None)
        if rename_exclusive is None:
            raise BronzeStorageError(
                "atomic no-replace directory publication is unavailable on Darwin"
            )
        rename_exclusive.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        rename_exclusive.restype = ctypes.c_int
        result = rename_exclusive(source_bytes, target_bytes, _DARWIN_RENAME_EXCL)
    elif sys.platform.startswith("linux"):
        rename_no_replace = getattr(library, "renameat2", None)
        if rename_no_replace is None:
            raise BronzeStorageError(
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
        os.rename(source, target)
        return
    else:
        raise BronzeStorageError(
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
    "BronzeConflictError",
    "BronzeIntegrityError",
    "BronzeManifest",
    "BronzePayloadRef",
    "BronzeStorageError",
    "LoadedBronzeResult",
    "PublishedBronzeResult",
    "canonical_bronze_manifest_bytes",
    "canonical_provider_result_bytes",
    "load_bronze_result",
    "publish_bronze_result",
]
