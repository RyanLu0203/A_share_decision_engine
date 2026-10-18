"""Canonical manifests and integrity checks for immutable Silver datasets."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus

MANIFEST_FORMAT_VERSION: Final[Literal["silver-manifest.v1"]] = "silver-manifest.v1"


class ManifestIntegrityError(ValueError):
    """Raised when a manifest or one of its pinned files cannot be trusted."""


class ManifestFile(BaseModel):
    """One immutable file pinned by a Silver manifest."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    path: Annotated[str, Field(min_length=1)]
    size_bytes: int = Field(gt=0)
    row_count: int = Field(gt=0)
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @field_validator("path")
    @classmethod
    def validate_relative_path(cls, value: str) -> str:
        return _validated_relative_path(value)


class ManifestQualitySummary(BaseModel):
    """Compact, deterministic quality evidence retained with the dataset."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    status: QualityStatus
    warning_count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    issue_codes: tuple[str, ...] = ()

    @field_validator("issue_codes")
    @classmethod
    def require_canonical_issue_codes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not code for code in value):
            raise ValueError("quality issue codes must not be blank")
        if value != tuple(sorted(set(value))):
            raise ValueError("quality issue codes must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_status_counts(self) -> Self:
        expected = (
            QualityStatus.RED
            if self.error_count
            else QualityStatus.AMBER
            if self.warning_count
            else QualityStatus.GREEN
        )
        if self.status is not expected:
            raise ValueError("quality status does not agree with warning/error counts")
        return self


class SilverManifest(BaseModel):
    """Canonical metadata needed to verify and replay one Silver version."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    format_version: Literal["silver-manifest.v1"] = MANIFEST_FORMAT_VERSION
    dataset: DatasetName
    table: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    schema_version: Annotated[str, Field(min_length=1)]
    normalizer_version: Annotated[str, Field(min_length=1)]
    canonical_schema_fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    dataset_version: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    created_at: datetime
    run_ids: Annotated[tuple[str, ...], Field(min_length=1)]
    providers: Annotated[tuple[str, ...], Field(min_length=1)]
    request_fingerprints: Annotated[tuple[str, ...], Field(min_length=1)]
    source_schema_fingerprints: Annotated[tuple[str, ...], Field(min_length=1)]
    primary_key: Annotated[tuple[str, ...], Field(min_length=1)]
    row_count: int = Field(gt=0)
    date_column: Annotated[str, Field(min_length=1)]
    min_date: date
    max_date: date
    files: Annotated[tuple[ManifestFile, ...], Field(min_length=1)]
    quality: ManifestQualitySummary
    code_commit: Annotated[str, Field(min_length=1)]
    config_hash: Annotated[str, Field(min_length=1)]

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("primary_key")
    @classmethod
    def validate_primary_key(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not column for column in value):
            raise ValueError("primary-key columns must not be blank")
        if len(set(value)) != len(value):
            raise ValueError("primary-key columns must be unique")
        return value

    @field_validator(
        "run_ids",
        "providers",
        "request_fingerprints",
        "source_schema_fingerprints",
    )
    @classmethod
    def validate_lineage_values(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("lineage values must not be blank")
        if value != tuple(sorted(set(value))):
            raise ValueError("lineage values must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_cross_fields(self) -> Self:
        if self.min_date > self.max_date:
            raise ValueError("min_date cannot be later than max_date")
        if self.quality.status is QualityStatus.RED:
            raise ValueError("published Silver manifests cannot have RED quality")
        if sum(file.row_count for file in self.files) != self.row_count:
            raise ValueError("manifest file row counts do not equal dataset row_count")
        paths = tuple(file.path for file in self.files)
        if len(paths) != len(set(paths)):
            raise ValueError("manifest file paths must be unique")
        return self


@dataclass(frozen=True, slots=True)
class LoadedManifest:
    """A verified manifest plus the digest of its exact on-disk bytes."""

    manifest: SilverManifest
    path: Path
    sha256: str


def canonical_manifest_bytes(manifest: SilverManifest) -> bytes:
    """Serialize a manifest to one canonical, hashable UTF-8 representation."""

    payload = manifest.model_dump(mode="json", exclude_none=False)
    return json.dumps(
        payload,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def sha256_bytes(payload: bytes) -> str:
    """Return a lower-case SHA-256 digest for exact bytes."""

    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    """Stream a file into SHA-256 without loading a data file into memory."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(path: Path, manifest: SilverManifest) -> str:
    """Create a canonical manifest exactly once and durably close its bytes."""

    payload = canonical_manifest_bytes(manifest)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    return sha256_bytes(payload)


def load_manifest(
    path: Path,
    *,
    expected_sha256: str | None = None,
    verify_files: bool = True,
) -> LoadedManifest:
    """Load canonical bytes and verify every locally pinned file.

    No provider or network abstraction is reachable from this reader. Replay is
    therefore constrained to the exact files named by the fixed manifest.
    """

    supplied_path = path.absolute()
    if supplied_path.is_symlink():
        raise ManifestIntegrityError(f"manifest must not be a symbolic link: {supplied_path}")
    manifest_path = supplied_path.resolve()
    if not manifest_path.is_file():
        raise ManifestIntegrityError(f"manifest does not exist: {manifest_path}")
    payload = manifest_path.read_bytes()
    exact_digest = sha256_bytes(payload)
    if expected_sha256 is not None and exact_digest != expected_sha256:
        raise ManifestIntegrityError("manifest byte checksum does not match expected SHA-256")

    try:
        manifest = SilverManifest.model_validate_json(payload)
    except (ValidationError, ValueError) as error:
        raise ManifestIntegrityError(f"manifest contract validation failed: {error}") from error
    if payload != canonical_manifest_bytes(manifest):
        raise ManifestIntegrityError("manifest bytes are not in canonical JSON form")

    if verify_files:
        _verify_manifest_files(manifest_path.parent, manifest)
    return LoadedManifest(manifest=manifest, path=manifest_path, sha256=exact_digest)


def _verify_manifest_files(root: Path, manifest: SilverManifest) -> None:
    resolved_root = root.resolve()
    for file in manifest.files:
        relative_path = _validated_relative_path(file.path)
        unresolved = resolved_root / relative_path
        cursor = resolved_root
        for component in PurePosixPath(relative_path).parts:
            cursor /= component
            if cursor.is_symlink():
                raise ManifestIntegrityError(
                    f"manifest file path contains a symbolic link: {file.path}"
                )
        candidate = unresolved.resolve()
        if not candidate.is_relative_to(resolved_root):
            raise ManifestIntegrityError(f"manifest file escapes version directory: {file.path}")
        if not candidate.is_file():
            raise ManifestIntegrityError(f"manifest file is missing or not regular: {file.path}")
        if candidate.stat().st_size != file.size_bytes:
            raise ManifestIntegrityError(f"manifest file size mismatch: {file.path}")
        if sha256_file(candidate) != file.sha256:
            raise ManifestIntegrityError(f"manifest file checksum mismatch: {file.path}")


def _validated_relative_path(value: str) -> str:
    if "\\" in value or "\x00" in value:
        raise ValueError("manifest paths must use safe POSIX relative syntax")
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
        raise ValueError("manifest file path must be a normalized relative path without '..'")
    return value


__all__ = [
    "MANIFEST_FORMAT_VERSION",
    "LoadedManifest",
    "ManifestFile",
    "ManifestIntegrityError",
    "ManifestQualitySummary",
    "SilverManifest",
    "canonical_manifest_bytes",
    "load_manifest",
    "sha256_bytes",
    "sha256_file",
    "write_manifest",
]
