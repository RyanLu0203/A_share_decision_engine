"""Immutable local artifact storage for Forecast V1 research outputs.

The store is deliberately smaller than a model-serving registry.  It writes
only canonical JSON envelopes below one explicit local root, never follows
symbolic links, never maintains a mutable ``latest`` pointer, and never loads
executable serialization formats such as pickle or joblib.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from enum import StrEnum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Final, Literal, Never, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

FORECAST_ARTIFACT_FORMAT_VERSION: Final[Literal["forecast-research-artifact.v1"]] = (
    "forecast-research-artifact.v1"
)
_ARTIFACT_ID_DOMAIN: Final[bytes] = b"forecast-research-artifact-id.v1\0"
_SHA256_PATTERN: Final[str] = r"^[0-9a-f]{64}$"
_ARTIFACT_FILENAME: Final[str] = "artifact.json"


class ForecastArtifactError(ValueError):
    """Base error for an invalid artifact request or local store."""


class ForecastArtifactIntegrityError(ForecastArtifactError):
    """Raised when an existing artifact cannot be trusted byte-for-byte."""


class ForecastArtifactWriteConflictError(ForecastArtifactIntegrityError):
    """Raised when an immutable target already contains different bytes."""


class ForecastArtifactKind(StrEnum):
    """Closed Forecast V1 artifact namespaces."""

    EXPERIMENTS = "experiments"
    MODELS = "models"
    CALIBRATION = "calibration"
    REPORTS = "reports"


class ForecastArtifactReference(BaseModel):
    """Exact location and byte identity of one immutable research artifact."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        revalidate_instances="always",
    )

    kind: ForecastArtifactKind
    artifact_id: Annotated[str, Field(pattern=_SHA256_PATTERN)]
    relative_path: Annotated[str, Field(min_length=1, max_length=512)]
    file_sha256: Annotated[str, Field(pattern=_SHA256_PATTERN)]
    byte_size: Annotated[StrictInt, Field(gt=0)]

    @field_validator("relative_path")
    @classmethod
    def validate_relative_path(cls, value: str) -> str:
        _validate_safe_relative_path(value)
        return value

    @model_validator(mode="after")
    def validate_canonical_location(self) -> Self:
        if self.relative_path != _relative_path(self.kind, self.artifact_id):
            raise ValueError(
                "forecast artifact reference does not use its canonical content path"
            )
        return self


class _DuplicateJsonKeyError(ValueError):
    pass


def forecast_artifact_reference(
    *,
    kind: ForecastArtifactKind,
    payload: Mapping[str, object],
) -> ForecastArtifactReference:
    """Build the only valid reference for one canonical JSON payload."""

    normalized_kind = _require_kind(kind)
    normalized_payload = _canonical_payload(payload)
    artifact_id = _artifact_id(normalized_kind, normalized_payload)
    envelope = _envelope(
        kind=normalized_kind,
        artifact_id=artifact_id,
        payload=normalized_payload,
    )
    encoded = _canonical_json_bytes(envelope)
    return ForecastArtifactReference(
        kind=normalized_kind,
        artifact_id=artifact_id,
        relative_path=_relative_path(normalized_kind, artifact_id),
        file_sha256=_sha256(encoded),
        byte_size=len(encoded),
    )


def canonical_forecast_artifact_bytes(
    *,
    kind: ForecastArtifactKind,
    payload: Mapping[str, object],
) -> bytes:
    """Serialize an artifact to its sole accepted UTF-8 representation."""

    normalized_kind = _require_kind(kind)
    normalized_payload = _canonical_payload(payload)
    artifact_id = _artifact_id(normalized_kind, normalized_payload)
    return _canonical_json_bytes(
        _envelope(
            kind=normalized_kind,
            artifact_id=artifact_id,
            payload=normalized_payload,
        )
    )


def publish_forecast_artifact(
    root: Path,
    *,
    kind: ForecastArtifactKind,
    payload: Mapping[str, object],
) -> ForecastArtifactReference:
    """Atomically publish one canonical artifact without replacing any file.

    A temporary regular file is fully written and fsynced before an atomic
    no-clobber hard link makes it visible.  Concurrent identical publishers
    therefore converge on the same reference; an unsafe or different existing
    target is a permanent conflict and is never overwritten.
    """

    reference = forecast_artifact_reference(kind=kind, payload=payload)
    encoded = canonical_forecast_artifact_bytes(kind=kind, payload=payload)
    if len(encoded) != reference.byte_size or _sha256(encoded) != reference.file_sha256:
        raise ForecastArtifactIntegrityError(
            "forecast artifact reference differs from its canonical bytes"
        )

    root_path, root_descriptor = _open_store_root(root, create=True)
    kind_descriptor = -1
    artifact_descriptor = -1
    try:
        kind_descriptor = _open_directory_at(
            root_descriptor,
            reference.kind.value,
            create=True,
            field_name="forecast artifact kind directory",
        )
        artifact_descriptor = _open_directory_at(
            kind_descriptor,
            reference.artifact_id,
            create=True,
            field_name="forecast artifact content directory",
        )
        _publish_regular_file_at(
            artifact_descriptor,
            _ARTIFACT_FILENAME,
            encoded,
            root_path=root_path,
            root_descriptor=root_descriptor,
            kind_name=reference.kind.value,
            kind_descriptor=kind_descriptor,
            artifact_id=reference.artifact_id,
        )
    finally:
        if artifact_descriptor >= 0:
            os.close(artifact_descriptor)
        if kind_descriptor >= 0:
            os.close(kind_descriptor)
        os.close(root_descriptor)
    return reference


def load_forecast_artifact(
    root: Path,
    reference: ForecastArtifactReference,
) -> dict[str, Any]:
    """Verify the exact path, size, bytes and envelope before returning payload."""

    canonical_reference = _defensively_validate_reference(reference)
    root_path, root_descriptor = _open_store_root(root, create=False)
    kind_descriptor = -1
    artifact_descriptor = -1
    try:
        kind_descriptor = _open_directory_at(
            root_descriptor,
            canonical_reference.kind.value,
            create=False,
            field_name="forecast artifact kind directory",
        )
        artifact_descriptor = _open_directory_at(
            kind_descriptor,
            canonical_reference.artifact_id,
            create=False,
            field_name="forecast artifact content directory",
        )
        encoded, inspected = _read_regular_file_at(
            artifact_descriptor,
            _ARTIFACT_FILENAME,
            expected_size=canonical_reference.byte_size,
        )
        if _sha256(encoded) != canonical_reference.file_sha256:
            raise ForecastArtifactIntegrityError(
                "forecast artifact byte checksum does not match its exact reference"
            )

        raw = _strict_json_object(encoded)
        if set(raw) != {"format_version", "kind", "artifact_id", "payload"}:
            raise ForecastArtifactIntegrityError(
                "forecast artifact envelope fields are not the closed v1 profile"
            )
        if raw["format_version"] != FORECAST_ARTIFACT_FORMAT_VERSION:
            raise ForecastArtifactIntegrityError(
                "forecast artifact has an unknown format_version"
            )
        if raw["kind"] != canonical_reference.kind.value:
            raise ForecastArtifactIntegrityError(
                "forecast artifact kind differs from its exact reference"
            )
        if raw["artifact_id"] != canonical_reference.artifact_id:
            raise ForecastArtifactIntegrityError(
                "forecast artifact ID differs from its exact reference"
            )
        raw_payload = raw["payload"]
        if not isinstance(raw_payload, dict):
            raise ForecastArtifactIntegrityError(
                "forecast artifact payload must be a JSON object"
            )
        parsed_payload = cast(dict[str, Any], raw_payload)
        expected_id = _artifact_id(canonical_reference.kind, parsed_payload)
        if expected_id != canonical_reference.artifact_id:
            raise ForecastArtifactIntegrityError(
                "forecast artifact ID does not match its canonical payload"
            )
        expected_bytes = _canonical_json_bytes(
            _envelope(
                kind=canonical_reference.kind,
                artifact_id=expected_id,
                payload=parsed_payload,
            )
        )
        if encoded != expected_bytes:
            raise ForecastArtifactIntegrityError(
                "forecast artifact bytes are not canonical JSON"
            )
        _verify_canonical_binding(
            root_path=root_path,
            root_descriptor=root_descriptor,
            kind_name=canonical_reference.kind.value,
            kind_descriptor=kind_descriptor,
            artifact_id=canonical_reference.artifact_id,
            artifact_descriptor=artifact_descriptor,
            expected_file=inspected,
        )
        return parsed_payload
    finally:
        if artifact_descriptor >= 0:
            os.close(artifact_descriptor)
        if kind_descriptor >= 0:
            os.close(kind_descriptor)
        os.close(root_descriptor)


def _require_kind(value: object) -> ForecastArtifactKind:
    if type(value) is not ForecastArtifactKind:
        raise TypeError("kind must be a ForecastArtifactKind")
    return value


def _canonical_payload(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError("forecast artifact payload must be a mapping")
    normalized = _canonical_json_value(value, path="payload")
    if not isinstance(normalized, dict):  # pragma: no cover - Mapping guarantees this
        raise TypeError("forecast artifact payload must be a JSON object")
    return cast(dict[str, Any], normalized)


def _canonical_json_value(value: object, *, path: str) -> Any:
    if value is None or type(value) in {str, bool, int}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} must not contain NaN or Infinity")
        return value
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError(f"{path} mapping keys must be exact strings")
            normalized[key] = _canonical_json_value(item, path=f"{path}.{key}")
        return normalized
    if isinstance(value, Sequence) and not isinstance(
        value,
        (str, bytes, bytearray),
    ):
        return [
            _canonical_json_value(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    raise TypeError(
        f"{path} contains unsupported JSON value {type(value).__name__}"
    )


def _artifact_id(kind: ForecastArtifactKind, payload: Mapping[str, object]) -> str:
    semantic = {
        "format_version": FORECAST_ARTIFACT_FORMAT_VERSION,
        "kind": kind.value,
        "payload": payload,
    }
    return _sha256(_ARTIFACT_ID_DOMAIN + _canonical_json_bytes(semantic))


def _envelope(
    *,
    kind: ForecastArtifactKind,
    artifact_id: str,
    payload: Mapping[str, object],
) -> dict[str, object]:
    return {
        "format_version": FORECAST_ARTIFACT_FORMAT_VERSION,
        "kind": kind.value,
        "artifact_id": artifact_id,
        "payload": payload,
    }


def _relative_path(kind: ForecastArtifactKind, artifact_id: str) -> str:
    return PurePosixPath(kind.value, artifact_id, _ARTIFACT_FILENAME).as_posix()


def _canonical_json_bytes(value: object) -> bytes:
    try:
        return json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as error:
        raise ForecastArtifactError(
            f"forecast artifact cannot be encoded as canonical JSON: {error}"
        ) from error


def _strict_json_object(encoded: bytes) -> dict[str, object]:
    try:
        value = json.loads(
            encoded.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_nonfinite_json_number,
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        _DuplicateJsonKeyError,
    ) as error:
        raise ForecastArtifactIntegrityError(
            f"forecast artifact is not strict JSON: {error}"
        ) from error
    if not isinstance(value, dict):
        raise ForecastArtifactIntegrityError(
            "forecast artifact envelope must be a JSON object"
        )
    return cast(dict[str, object], value)


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKeyError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_nonfinite_json_number(value: str) -> Never:
    raise _DuplicateJsonKeyError(f"non-finite JSON number is forbidden: {value}")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _defensively_validate_reference(
    reference: ForecastArtifactReference,
) -> ForecastArtifactReference:
    if type(reference) is not ForecastArtifactReference:
        raise TypeError("reference must be a ForecastArtifactReference")
    try:
        canonical = ForecastArtifactReference.model_validate(
            reference.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as error:
        raise ForecastArtifactIntegrityError(
            "forecast artifact reference failed defensive validation"
        ) from error
    if canonical != reference:
        raise ForecastArtifactIntegrityError(
            "forecast artifact reference is not canonical"
        )
    return canonical


def _validate_safe_relative_path(value: object) -> None:
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or "\\" in value
        or "\x00" in value
    ):
        raise ValueError(
            "forecast artifact path must use canonical safe POSIX syntax"
        )
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    parts = value.split("/")
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or posix.as_posix() != value
        or any(part in {"", ".", ".."} for part in parts)
        or any(part.casefold() == "latest" for part in parts)
    ):
        raise ValueError(
            "forecast artifact path must use canonical safe POSIX syntax"
        )


def _open_store_root(root: Path, *, create: bool) -> tuple[Path, int]:
    supplied = _require_path(root)
    try:
        absolute = Path(os.path.abspath(os.fspath(supplied)))
    except (OSError, TypeError, ValueError) as error:
        raise ForecastArtifactError("forecast artifact root is not a valid path") from error
    _reject_dangerous_store_root(absolute)
    descriptor = _open_absolute_directory(
        absolute,
        create=create,
        field_name="forecast artifact root",
    )
    try:
        _reject_dangerous_store_descriptor(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    return absolute, descriptor


def _open_absolute_directory(
    path: Path,
    *,
    create: bool,
    field_name: str,
) -> int:
    if not path.is_absolute():  # pragma: no cover - callers canonicalize first
        raise ForecastArtifactIntegrityError(f"{field_name} must be absolute")
    flags = _directory_open_flags()
    try:
        current = os.open(path.anchor, flags)
    except OSError as error:  # pragma: no cover - a usable host always has its root
        raise ForecastArtifactIntegrityError(
            f"{field_name} filesystem root cannot be opened safely"
        ) from error
    try:
        for component in path.parts[1:]:
            child = _open_directory_at(
                current,
                component,
                create=create,
                field_name=field_name,
            )
            os.close(current)
            current = child
    except BaseException:
        os.close(current)
        raise
    return current


def _open_directory_at(
    parent_descriptor: int,
    name: str,
    *,
    create: bool,
    field_name: str,
) -> int:
    _require_single_path_component(name)
    flags = _directory_open_flags()
    try:
        return os.open(name, flags, dir_fd=parent_descriptor)
    except FileNotFoundError as missing:
        if not create:
            raise ForecastArtifactIntegrityError(
                f"forecast artifact path does not exist: {name}"
            ) from missing
    except OSError as error:
        _raise_directory_open_error(
            parent_descriptor,
            name,
            field_name=field_name,
            error=error,
        )

    try:
        os.mkdir(name, mode=0o700, dir_fd=parent_descriptor)
        os.fsync(parent_descriptor)
    except FileExistsError:
        # Another publisher may have won the mkdir race.  The O_NOFOLLOW open
        # below decides whether the winner created the exact safe object.
        pass
    except OSError as error:
        raise ForecastArtifactError(
            f"{field_name} cannot be created safely: {name}"
        ) from error
    try:
        return os.open(name, flags, dir_fd=parent_descriptor)
    except OSError as error:
        _raise_directory_open_error(
            parent_descriptor,
            name,
            field_name=field_name,
            error=error,
        )


def _raise_directory_open_error(
    parent_descriptor: int,
    name: str,
    *,
    field_name: str,
    error: OSError,
) -> Never:
    try:
        inspected = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        raise ForecastArtifactIntegrityError(
            f"forecast artifact path does not exist: {name}"
        ) from error
    except OSError:
        raise ForecastArtifactIntegrityError(
            f"{field_name} cannot be inspected safely: {name}"
        ) from error
    if stat.S_ISLNK(inspected.st_mode):
        raise ForecastArtifactIntegrityError(
            f"forecast artifact path contains a symbolic link: {name}"
        ) from error
    if not stat.S_ISDIR(inspected.st_mode):
        raise ForecastArtifactIntegrityError(
            f"{field_name} is not a real directory: {name}"
        ) from error
    raise ForecastArtifactIntegrityError(
        f"{field_name} cannot be opened safely: {name}"
    ) from error


def _require_path(value: object) -> Path:
    if not isinstance(value, Path):
        raise TypeError("forecast artifact root must be a Path")
    return value


def _reject_dangerous_store_root(root: Path) -> None:
    normalized = Path(os.path.abspath(os.fspath(root)))
    filesystem_root = Path(normalized.anchor)
    home = Path(os.path.abspath(os.fspath(Path.home())))
    if normalized == filesystem_root:
        raise ForecastArtifactError(
            "forecast artifact root must not be the filesystem root"
        )
    if normalized == home or normalized in home.parents:
        raise ForecastArtifactError(
            "forecast artifact root must not be the home directory or its parent"
        )


def _reject_dangerous_store_descriptor(descriptor: int) -> None:
    identity = _inode_identity(os.fstat(descriptor))
    home = Path.home().resolve()
    unsafe = {Path(home.anchor), home, *home.parents}
    for path in unsafe:
        try:
            candidate = path.stat()
        except OSError:  # pragma: no cover - standard home ancestors exist
            continue
        if _inode_identity(candidate) == identity:
            raise ForecastArtifactError(
                "forecast artifact root must not be the home directory or its parent"
            )


def _publish_regular_file_at(
    directory_descriptor: int,
    filename: str,
    encoded: bytes,
    *,
    root_path: Path,
    root_descriptor: int,
    kind_name: str,
    kind_descriptor: int,
    artifact_id: str,
) -> None:
    temporary_name, temporary_descriptor = _create_temporary_regular_file_at(
        directory_descriptor,
        filename,
    )
    linked = False
    final_stat: os.stat_result | None = None
    try:
        descriptor_to_write = temporary_descriptor
        temporary_descriptor = -1
        _write_and_fsync(descriptor_to_write, encoded)
        try:
            os.link(
                temporary_name,
                filename,
                src_dir_fd=directory_descriptor,
                dst_dir_fd=directory_descriptor,
                follow_symlinks=False,
            )
            linked = True
            final_stat = _require_same_regular_inode_at(
                directory_descriptor,
                temporary_name,
                filename,
            )
        except FileExistsError:
            final_stat = _require_existing_target_matches_at(
                directory_descriptor,
                filename,
                encoded,
            )
        os.fsync(directory_descriptor)
        with suppress(FileNotFoundError):
            os.unlink(temporary_name, dir_fd=directory_descriptor)
        os.fsync(directory_descriptor)
        assert final_stat is not None
        _verify_canonical_binding(
            root_path=root_path,
            root_descriptor=root_descriptor,
            kind_name=kind_name,
            kind_descriptor=kind_descriptor,
            artifact_id=artifact_id,
            artifact_descriptor=directory_descriptor,
            expected_file=final_stat,
        )
    except BaseException:
        if linked and final_stat is not None:
            _unlink_if_same_inode(directory_descriptor, filename, final_stat)
            _fsync_descriptor_best_effort(directory_descriptor)
        raise
    finally:
        if temporary_descriptor >= 0:
            os.close(temporary_descriptor)
        with suppress(OSError):
            os.unlink(temporary_name, dir_fd=directory_descriptor)


def _create_temporary_regular_file_at(
    directory_descriptor: int,
    filename: str,
) -> tuple[str, int]:
    _require_single_path_component(filename)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    for _ in range(128):
        name = f".{filename}.{secrets.token_hex(16)}.tmp"
        try:
            return name, os.open(
                name,
                flags,
                0o600,
                dir_fd=directory_descriptor,
            )
        except FileExistsError:
            continue
        except OSError as error:
            raise ForecastArtifactError(
                "forecast artifact temporary file cannot be created safely"
            ) from error
    raise ForecastArtifactError("forecast artifact temporary filename space is exhausted")


def _write_and_fsync(descriptor: int, encoded: bytes) -> None:
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _require_same_regular_inode_at(
    directory_descriptor: int,
    left_name: str,
    right_name: str,
) -> os.stat_result:
    try:
        left = os.stat(
            left_name,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
        right = os.stat(
            right_name,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
    except OSError as error:
        raise ForecastArtifactIntegrityError(
            "forecast artifact hard-link publication cannot be inspected safely"
        ) from error
    if not stat.S_ISREG(left.st_mode) or not stat.S_ISREG(right.st_mode):
        raise ForecastArtifactIntegrityError(
            "forecast artifact hard-link publication is not a regular file"
        )
    if _inode_identity(left) != _inode_identity(right):
        raise ForecastArtifactIntegrityError(
            "forecast artifact hard-link publication changed identity"
        )
    return right


def _require_existing_target_matches_at(
    directory_descriptor: int,
    filename: str,
    expected: bytes,
) -> os.stat_result:
    try:
        entry = os.stat(
            filename,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
    except OSError as error:
        raise ForecastArtifactWriteConflictError(
            "immutable forecast artifact target cannot be inspected safely"
        ) from error
    if stat.S_ISLNK(entry.st_mode):
        raise ForecastArtifactIntegrityError(
            f"forecast artifact path contains a symbolic link: {filename}"
        )
    if not stat.S_ISREG(entry.st_mode):
        raise ForecastArtifactWriteConflictError(
            "immutable forecast artifact target is unsafe or not a regular file"
        )
    if entry.st_size != len(expected):
        raise ForecastArtifactWriteConflictError(
            "immutable forecast artifact target already contains different bytes"
        )
    try:
        actual, inspected = _read_regular_file_at(
            directory_descriptor,
            filename,
            expected_size=len(expected),
        )
    except ForecastArtifactIntegrityError as error:
        raise ForecastArtifactWriteConflictError(
            "immutable forecast artifact target is unsafe or not a regular file"
        ) from error
    if actual != expected:
        raise ForecastArtifactWriteConflictError(
            "immutable forecast artifact target already contains different bytes"
        )
    return inspected


def _read_regular_file_at(
    directory_descriptor: int,
    filename: str,
    *,
    expected_size: int,
) -> tuple[bytes, os.stat_result]:
    _require_single_path_component(filename)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(filename, flags, dir_fd=directory_descriptor)
    except OSError as error:
        _raise_regular_file_open_error(
            directory_descriptor,
            filename,
            error=error,
        )
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ForecastArtifactIntegrityError(
                f"forecast artifact is not a regular file: {filename}"
            )
        if before.st_size != expected_size:
            raise ForecastArtifactIntegrityError(
                "forecast artifact byte size does not match its exact reference"
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            encoded = handle.read(expected_size + 1)
            after = os.fstat(handle.fileno())
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if _stable_file_identity(before) != _stable_file_identity(after):
        raise ForecastArtifactIntegrityError(
            "forecast artifact changed while it was being read"
        )
    if len(encoded) != expected_size:
        raise ForecastArtifactIntegrityError(
            "forecast artifact byte size does not match its exact reference"
        )
    return encoded, before


def _raise_regular_file_open_error(
    directory_descriptor: int,
    filename: str,
    *,
    error: OSError,
) -> Never:
    try:
        inspected = os.stat(
            filename,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
    except FileNotFoundError:
        raise ForecastArtifactIntegrityError(
            f"forecast artifact path does not exist: {filename}"
        ) from error
    except OSError:
        raise ForecastArtifactIntegrityError(
            f"forecast artifact cannot be inspected safely: {filename}"
        ) from error
    if stat.S_ISLNK(inspected.st_mode):
        raise ForecastArtifactIntegrityError(
            f"forecast artifact path contains a symbolic link: {filename}"
        ) from error
    if not stat.S_ISREG(inspected.st_mode):
        raise ForecastArtifactIntegrityError(
            f"forecast artifact is not a regular file: {filename}"
        ) from error
    raise ForecastArtifactIntegrityError(
        f"forecast artifact cannot be opened safely: {filename}"
    ) from error


def _verify_canonical_binding(
    *,
    root_path: Path,
    root_descriptor: int,
    kind_name: str,
    kind_descriptor: int,
    artifact_id: str,
    artifact_descriptor: int,
    expected_file: os.stat_result,
) -> None:
    reopened_root = _open_absolute_directory(
        root_path,
        create=False,
        field_name="forecast artifact root",
    )
    reopened_kind = -1
    reopened_artifact = -1
    file_descriptor = -1
    try:
        _require_same_directory(root_descriptor, reopened_root)
        reopened_kind = _open_directory_at(
            reopened_root,
            kind_name,
            create=False,
            field_name="forecast artifact kind directory",
        )
        _require_same_directory(kind_descriptor, reopened_kind)
        reopened_artifact = _open_directory_at(
            reopened_kind,
            artifact_id,
            create=False,
            field_name="forecast artifact content directory",
        )
        _require_same_directory(artifact_descriptor, reopened_artifact)
        try:
            file_descriptor = os.open(
                _ARTIFACT_FILENAME,
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
                dir_fd=reopened_artifact,
            )
        except OSError as error:
            _raise_regular_file_open_error(
                reopened_artifact,
                _ARTIFACT_FILENAME,
                error=error,
            )
        current_file = os.fstat(file_descriptor)
        if (
            not stat.S_ISREG(current_file.st_mode)
            or _stable_file_identity(current_file)
            != _stable_file_identity(expected_file)
        ):
            raise ForecastArtifactIntegrityError(
                "forecast artifact canonical file binding changed during operation"
            )
    except ForecastArtifactIntegrityError:
        raise
    except OSError as error:
        raise ForecastArtifactIntegrityError(
            "forecast artifact canonical path changed during operation"
        ) from error
    finally:
        if file_descriptor >= 0:
            os.close(file_descriptor)
        if reopened_artifact >= 0:
            os.close(reopened_artifact)
        if reopened_kind >= 0:
            os.close(reopened_kind)
        os.close(reopened_root)


def _require_same_directory(left_descriptor: int, right_descriptor: int) -> None:
    left = os.fstat(left_descriptor)
    right = os.fstat(right_descriptor)
    if (
        not stat.S_ISDIR(left.st_mode)
        or not stat.S_ISDIR(right.st_mode)
        or _inode_identity(left) != _inode_identity(right)
    ):
        raise ForecastArtifactIntegrityError(
            "forecast artifact directory binding changed during operation"
        )


def _unlink_if_same_inode(
    directory_descriptor: int,
    filename: str,
    expected: os.stat_result,
) -> None:
    try:
        current = os.stat(
            filename,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
        if _inode_identity(current) == _inode_identity(expected):
            os.unlink(filename, dir_fd=directory_descriptor)
    except OSError:
        return


def _require_single_path_component(value: str) -> None:
    if (
        type(value) is not str
        or not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
    ):
        raise ForecastArtifactIntegrityError(
            "forecast artifact descriptor path must be one safe component"
        )


def _directory_open_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )


def _inode_identity(value: os.stat_result) -> tuple[int, int]:
    return value.st_dev, value.st_ino


def _stable_file_identity(value: os.stat_result) -> tuple[int, int, int, int]:
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns


def _fsync_descriptor_best_effort(descriptor: int) -> None:
    with suppress(OSError):
        os.fsync(descriptor)


__all__ = [
    "FORECAST_ARTIFACT_FORMAT_VERSION",
    "ForecastArtifactError",
    "ForecastArtifactIntegrityError",
    "ForecastArtifactKind",
    "ForecastArtifactReference",
    "ForecastArtifactWriteConflictError",
    "canonical_forecast_artifact_bytes",
    "forecast_artifact_reference",
    "load_forecast_artifact",
    "publish_forecast_artifact",
]
