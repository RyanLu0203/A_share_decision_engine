"""Private strict codec and symlink-safe I/O for decision snapshots.

This module deliberately knows nothing about replay capabilities.  It validates
content-addressed paths, parses strict canonical JSON, and publishes immutable
bytes with a no-clobber hard-link transition and directory durability barriers.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO, Final, Never, cast
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.decision_snapshot import (
    DecisionInputSnapshot,
    canonical_decision_input_snapshot_bytes,
)
from ashare_decision_engine.storage._decision_snapshot_errors import (
    DecisionSnapshotIntegrityError,
    DecisionSnapshotWriteConflictError,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

_SHANGHAI: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")
_SNAPSHOT_DIRECTORY: Final[str] = "snapshots"


class _DuplicateJsonKeyError(ValueError):
    pass


def decision_input_snapshot_reference(snapshot: DecisionInputSnapshot) -> ManifestRef:
    """Return the canonical data-root-relative path and exact manifest digest."""

    payload = canonical_decision_input_snapshot_bytes(snapshot)
    local = snapshot.decision_time.astimezone(_SHANGHAI)
    time_partition = local.strftime("%H%M%S%f")
    path = PurePosixPath(
        _SNAPSHOT_DIRECTORY,
        f"decision_date={local.date().isoformat()}",
        f"decision_time={time_partition}",
        f"snapshot_id={snapshot.snapshot_id}",
        "manifest.json",
    ).as_posix()
    return ManifestRef(path=path, sha256=sha256_bytes(payload))


def resolve_silver_reference(layout: LakeLayout, reference: ManifestRef) -> Path:
    """Resolve one exact Silver manifest without following symbolic links."""

    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    root = resolve_existing_root(layout.silver)
    validate_safe_relative_path(reference.path)
    candidate = root.joinpath(*PurePosixPath(reference.path).parts)
    if not candidate.is_relative_to(root):
        raise DecisionSnapshotIntegrityError("Silver reference escapes the Silver root")
    _require_existing_path_without_symlinks(candidate)
    if not candidate.is_file():
        raise DecisionSnapshotIntegrityError("Silver reference is not a regular file")
    return candidate


def resolve_existing_root(root: Path) -> Path:
    """Resolve an existing real directory while rejecting symlink components."""

    if not isinstance(root, Path):
        raise TypeError("storage root must be a Path")
    supplied = root.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as error:
        raise DecisionSnapshotIntegrityError(
            f"storage root is missing: {supplied}"
        ) from error
    if not resolved.is_dir():
        raise DecisionSnapshotIntegrityError(
            f"storage root is not a directory: {supplied}"
        )
    return resolved


def resolve_snapshot_candidate(root: Path, reference: ManifestRef) -> Path:
    """Resolve a canonical content-addressed snapshot target below ``root``."""

    require_sha256(reference.sha256, field_name="snapshot manifest SHA-256")
    validate_safe_relative_path(reference.path)
    parts = PurePosixPath(reference.path).parts
    if (
        len(parts) != 5
        or parts[0] != _SNAPSHOT_DIRECTORY
        or not parts[1].startswith("decision_date=")
        or not parts[2].startswith("decision_time=")
        or not parts[3].startswith("snapshot_id=")
        or parts[4] != "manifest.json"
    ):
        raise DecisionSnapshotIntegrityError(
            "snapshot reference does not use the canonical snapshot layout"
        )
    candidate = root.joinpath(*parts)
    if not candidate.is_relative_to(root):
        raise DecisionSnapshotIntegrityError("snapshot reference escapes the data root")
    _reject_existing_symlink_components(candidate)
    return candidate


def read_regular_file_without_symlinks(path: Path) -> tuple[Path, bytes]:
    """Read one regular file through a no-follow descriptor."""

    with open_regular_file_without_symlinks(path) as handle:
        payload = handle.read()
    return path.absolute().resolve(strict=True), payload


@contextmanager
def open_regular_file_without_symlinks(path: Path) -> Iterator[BinaryIO]:
    """Stream a regular file using the same path and descriptor checks as snapshot reads."""

    supplied = path.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        mode = supplied.lstat().st_mode
    except OSError as error:
        raise DecisionSnapshotIntegrityError(
            f"snapshot file cannot be inspected safely: {supplied}"
        ) from error
    if not stat.S_ISREG(mode):
        raise DecisionSnapshotIntegrityError(
            f"snapshot reference is not a regular file: {supplied}"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(supplied, flags)
    except OSError as error:
        raise DecisionSnapshotIntegrityError(
            f"snapshot file cannot be opened safely: {supplied}"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise DecisionSnapshotIntegrityError(
                f"snapshot reference is not a regular file: {supplied}"
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            yield handle
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def publish_immutable_bytes(*, root: Path, target: Path, payload: bytes) -> bool:
    """Publish bytes once and return whether this call created the target."""

    _create_safe_parent_directories(root, target.parent)
    if target.is_symlink() or target.exists():
        _require_existing_target_matches(target, payload)
        return False

    descriptor, temporary_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    linked = False
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, target, follow_symlinks=False)
            linked = True
        except FileExistsError:
            _require_existing_target_matches(target, payload)
        finally:
            temporary.unlink(missing_ok=True)
        _fsync_directory(target.parent)
    except BaseException:
        temporary.unlink(missing_ok=True)
        if linked:
            _fsync_directory_best_effort(target.parent)
        raise
    return linked


def strict_json_object(payload: bytes) -> dict[str, object]:
    """Decode a canonical JSON object while rejecting duplicate keys/numbers."""

    try:
        value = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_number,
            parse_float=_reject_json_number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, _DuplicateJsonKeyError) as error:
        raise DecisionSnapshotIntegrityError(
            f"snapshot artifact is not strict JSON: {error}"
        ) from error
    if not isinstance(value, dict):
        raise DecisionSnapshotIntegrityError("snapshot JSON root must be an object")
    return cast(dict[str, object], value)


def canonical_json_bytes(value: object) -> bytes:
    """Serialize a value with the snapshot's strict canonical JSON profile."""

    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def validate_safe_relative_path(value: str) -> None:
    """Reject absolute, ambiguous, latest, Windows, and traversal paths."""

    if not isinstance(value, str) or value != value.strip() or "\\" in value or "\x00" in value:
        raise DecisionSnapshotIntegrityError(
            "artifact reference must use canonical safe POSIX syntax"
        )
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    parts = value.split("/")
    if (
        not value
        or posix.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or any(part in {"", ".", ".."} for part in parts)
        or posix.as_posix() != value
        or any(
            part.casefold() == "latest" or part.casefold().startswith("latest=")
            for part in parts
        )
    ):
        raise DecisionSnapshotIntegrityError(
            "artifact reference must use canonical safe POSIX syntax"
        )


def require_sha256(value: str, *, field_name: str) -> None:
    """Require an exact lower-case SHA-256 digest."""

    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise DecisionSnapshotIntegrityError(
            f"{field_name} must be a lower-case SHA-256"
        )


def aware_utc(value: datetime, *, field_name: str) -> datetime:
    """Normalize an aware timestamp to UTC."""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def utc_text(value: datetime) -> str:
    """Render an aware timestamp as canonical UTC text."""

    return aware_utc(value, field_name="timestamp").isoformat().replace("+00:00", "Z")


def _create_safe_parent_directories(root: Path, parent: Path) -> None:
    if not parent.is_relative_to(root):
        raise DecisionSnapshotIntegrityError("snapshot parent escapes the data root")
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
            raise DecisionSnapshotIntegrityError(
                f"snapshot directory cannot be inspected safely: {candidate}"
            ) from error
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise DecisionSnapshotIntegrityError(
                f"snapshot path component is not a real directory: {candidate}"
            )
        if created:
            _fsync_directory(current)
        current = candidate


def _require_existing_target_matches(target: Path, payload: bytes) -> None:
    try:
        _, existing = read_regular_file_without_symlinks(target)
    except DecisionSnapshotIntegrityError as error:
        raise DecisionSnapshotWriteConflictError(
            "immutable snapshot target is unsafe or not a regular file"
        ) from error
    if existing != payload:
        raise DecisionSnapshotWriteConflictError(
            "immutable snapshot target already contains different bytes"
        )


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKeyError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_number(value: str) -> Never:
    raise _DuplicateJsonKeyError(f"non-canonical JSON number is forbidden: {value}")


def _require_existing_path_without_symlinks(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError as error:
            raise DecisionSnapshotIntegrityError(
                f"storage path does not exist: {current}"
            ) from error
        except OSError as error:
            raise DecisionSnapshotIntegrityError(
                f"storage path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise DecisionSnapshotIntegrityError(
                f"storage path contains a symbolic link: {current}"
            )


def _reject_existing_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            break
        except OSError as error:
            raise DecisionSnapshotIntegrityError(
                f"snapshot path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise DecisionSnapshotIntegrityError(
                f"snapshot path contains a symbolic link: {current}"
            )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory_best_effort(path: Path) -> None:
    with suppress(OSError):
        _fsync_directory(path)


__all__: list[str] = []
