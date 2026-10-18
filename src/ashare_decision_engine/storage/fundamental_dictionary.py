"""Exact-byte publication and replay for fundamental metric dictionaries.

The dictionary is configuration with analytical consequences, so a mutable
filename is not a sufficient trust boundary.  This module stores only the
canonical JSON bytes of a validated dictionary under a content-addressed path
and requires an external ``ManifestRef`` to load them again.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from pydantic import ValidationError

from ashare_decision_engine.data.fundamental_metrics import (
    FundamentalMetricDictionary,
)
from ashare_decision_engine.data.fundamental_metrics import (
    canonical_fundamental_metric_dictionary_bytes as _canonical_dictionary_bytes,
)
from ashare_decision_engine.storage.manifest import ManifestIntegrityError, sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

_DICTIONARY_FILE: Final[str] = "dictionary.json"


class FundamentalMetricDictionaryIntegrityError(ManifestIntegrityError):
    """Raised when dictionary bytes, identity, or filesystem path are unsafe."""


class FundamentalMetricDictionaryWriteConflictError(FundamentalMetricDictionaryIntegrityError):
    """Raised when an immutable dictionary target contains different bytes."""


@dataclass(frozen=True, slots=True)
class PublishedFundamentalMetricDictionary:
    """One exact immutable dictionary publication."""

    dictionary: FundamentalMetricDictionary
    reference: ManifestRef
    path: Path
    created: bool


@dataclass(frozen=True, slots=True)
class LoadedFundamentalMetricDictionary:
    """A dictionary reconstructed from its externally pinned exact bytes."""

    dictionary: FundamentalMetricDictionary
    reference: ManifestRef
    path: Path


class _DuplicateJsonKeyError(ValueError):
    pass


def canonical_fundamental_metric_dictionary_bytes(
    dictionary: FundamentalMetricDictionary,
) -> bytes:
    """Serialize one validated dictionary to its sole accepted representation."""

    if not isinstance(dictionary, FundamentalMetricDictionary):
        raise TypeError("dictionary must be a FundamentalMetricDictionary")
    return _canonical_dictionary_bytes(dictionary)


def fundamental_metric_dictionary_reference(
    dictionary: FundamentalMetricDictionary,
) -> ManifestRef:
    """Return the canonical content-addressed reference for ``dictionary``."""

    payload = canonical_fundamental_metric_dictionary_bytes(dictionary)
    digest = sha256_bytes(payload)
    return ManifestRef(
        path=PurePosixPath(
            "_metadata",
            "fundamental-metric-dictionaries",
            f"provider={dictionary.provider}",
            f"dictionary_version={dictionary.dictionary_version}",
            f"dictionary_sha256={digest}",
            _DICTIONARY_FILE,
        ).as_posix(),
        sha256=digest,
    )


def publish_fundamental_metric_dictionary(
    root: Path,
    dictionary: FundamentalMetricDictionary,
) -> PublishedFundamentalMetricDictionary:
    """Atomically publish canonical dictionary bytes without overwriting."""

    if not isinstance(root, Path):
        raise TypeError("root must be a Path")
    if not isinstance(dictionary, FundamentalMetricDictionary):
        raise TypeError("dictionary must be a FundamentalMetricDictionary")
    resolved_root = _resolve_existing_root(root)
    payload = canonical_fundamental_metric_dictionary_bytes(dictionary)
    reference = fundamental_metric_dictionary_reference(dictionary)
    target = _resolve_candidate(resolved_root, reference)
    _create_safe_parent_directories(resolved_root, target.parent)

    if target.is_symlink() or target.exists():
        _require_existing_target_matches(target, payload)
        return PublishedFundamentalMetricDictionary(
            dictionary=dictionary,
            reference=reference,
            path=target,
            created=False,
        )

    descriptor, temporary_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    created = False
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, target, follow_symlinks=False)
            created = True
        except FileExistsError:
            _require_existing_target_matches(target, payload)
        finally:
            temporary.unlink(missing_ok=True)
        _fsync_directory(target.parent)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise

    return PublishedFundamentalMetricDictionary(
        dictionary=dictionary,
        reference=reference,
        path=target,
        created=created,
    )


def load_fundamental_metric_dictionary(
    root: Path,
    reference: ManifestRef,
) -> LoadedFundamentalMetricDictionary:
    """Load a dictionary only from an exact hash-pinned canonical reference."""

    if not isinstance(root, Path):
        raise TypeError("root must be a Path")
    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    resolved_root = _resolve_existing_root(root)
    target = _resolve_candidate(resolved_root, reference)
    payload = _read_regular_file(target)
    if sha256_bytes(payload) != reference.sha256:
        raise FundamentalMetricDictionaryIntegrityError(
            "fundamental metric dictionary checksum does not match its exact reference"
        )
    _reject_duplicate_json_keys(payload)
    try:
        dictionary = FundamentalMetricDictionary.model_validate_json(payload, strict=True)
    except (ValidationError, ValueError) as error:
        raise FundamentalMetricDictionaryIntegrityError(
            f"fundamental metric dictionary contract validation failed: {error}"
        ) from error
    canonical = canonical_fundamental_metric_dictionary_bytes(dictionary)
    if payload != canonical:
        raise FundamentalMetricDictionaryIntegrityError(
            "fundamental metric dictionary bytes are not canonical JSON"
        )
    expected_reference = fundamental_metric_dictionary_reference(dictionary)
    if reference != expected_reference:
        raise FundamentalMetricDictionaryIntegrityError(
            "fundamental metric dictionary path does not bind its identity and bytes"
        )
    return LoadedFundamentalMetricDictionary(
        dictionary=dictionary,
        reference=reference,
        path=target,
    )


def _reject_duplicate_json_keys(payload: bytes) -> None:
    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise _DuplicateJsonKeyError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    try:
        json.loads(
            payload,
            object_pairs_hook=reject_duplicates,
            parse_constant=lambda value: _raise_invalid_constant(value),
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        _DuplicateJsonKeyError,
        ValueError,
    ) as error:
        raise FundamentalMetricDictionaryIntegrityError(
            f"fundamental metric dictionary is not strict JSON: {error}"
        ) from error


def _raise_invalid_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def _resolve_existing_root(root: Path) -> Path:
    absolute = root.absolute()
    _require_path_without_symlinks(absolute, must_exist=True)
    if not absolute.is_dir():
        raise FundamentalMetricDictionaryIntegrityError("dictionary root is not a directory")
    return absolute.resolve(strict=True)


def _resolve_candidate(root: Path, reference: ManifestRef) -> Path:
    parts = PurePosixPath(reference.path).parts
    if len(parts) != 6 or parts[:2] != (
        "_metadata",
        "fundamental-metric-dictionaries",
    ):
        raise FundamentalMetricDictionaryIntegrityError(
            "fundamental metric dictionary reference path is not canonical"
        )
    if not parts[2].startswith("provider=") or not parts[3].startswith("dictionary_version="):
        raise FundamentalMetricDictionaryIntegrityError(
            "fundamental metric dictionary reference path has no bound identity"
        )
    if parts[4] != f"dictionary_sha256={reference.sha256}" or parts[5] != _DICTIONARY_FILE:
        raise FundamentalMetricDictionaryIntegrityError(
            "fundamental metric dictionary reference path does not bind its checksum"
        )
    candidate = root.joinpath(*parts)
    resolved_parent = candidate.parent.resolve(strict=False)
    if not resolved_parent.is_relative_to(root):
        raise FundamentalMetricDictionaryIntegrityError(
            "fundamental metric dictionary reference escapes its root"
        )
    return candidate


def _create_safe_parent_directories(root: Path, parent: Path) -> None:
    current = root
    relative = parent.relative_to(root)
    for component in relative.parts:
        current /= component
        if current.is_symlink():
            raise FundamentalMetricDictionaryIntegrityError(
                "dictionary publication path contains a symbolic link"
            )
        current.mkdir(exist_ok=True)
        if not current.is_dir():
            raise FundamentalMetricDictionaryIntegrityError(
                "dictionary publication path is not a directory"
            )
        if not current.resolve(strict=True).is_relative_to(root):
            raise FundamentalMetricDictionaryIntegrityError(
                "dictionary publication path escapes its root"
            )


def _require_existing_target_matches(target: Path, expected: bytes) -> None:
    try:
        actual = _read_regular_file(target)
    except FundamentalMetricDictionaryIntegrityError as error:
        raise FundamentalMetricDictionaryWriteConflictError(str(error)) from error
    if actual != expected:
        raise FundamentalMetricDictionaryWriteConflictError(
            "existing immutable metric dictionary differs from canonical bytes"
        )


def _read_regular_file(path: Path) -> bytes:
    _require_path_without_symlinks(path, must_exist=True)
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        raise FundamentalMetricDictionaryIntegrityError(
            f"metric dictionary path cannot be read: {path}"
        ) from error
    if not stat.S_ISREG(mode):
        raise FundamentalMetricDictionaryIntegrityError(
            "metric dictionary path is not a regular file"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise FundamentalMetricDictionaryIntegrityError(
            f"metric dictionary path cannot be opened safely: {path}"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise FundamentalMetricDictionaryIntegrityError(
                "metric dictionary path is not a regular file"
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            return handle.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _require_path_without_symlinks(path: Path, *, must_exist: bool) -> None:
    absolute = path.absolute()
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current /= component
        if current.is_symlink():
            raise FundamentalMetricDictionaryIntegrityError(
                f"metric dictionary path contains a symbolic link: {current}"
            )
        if not current.exists():
            if must_exist:
                raise FundamentalMetricDictionaryIntegrityError(
                    f"metric dictionary path does not exist: {current}"
                )
            return


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "FundamentalMetricDictionaryIntegrityError",
    "FundamentalMetricDictionaryWriteConflictError",
    "LoadedFundamentalMetricDictionary",
    "PublishedFundamentalMetricDictionary",
    "canonical_fundamental_metric_dictionary_bytes",
    "fundamental_metric_dictionary_reference",
    "load_fundamental_metric_dictionary",
    "publish_fundamental_metric_dictionary",
]
