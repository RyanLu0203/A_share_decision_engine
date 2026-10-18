"""Exact-byte loading for externally versioned fundamental metric dictionaries.

The caller must supply both an absolute path and the expected SHA-256.  This
keeps configuration discovery out of the loader, avoids current-working-
directory ambiguity, and makes the accepted bytes explicit replay evidence.
The bundled Tushare constants identify the repository baseline only; loading
the file does not establish provider access or historical/live data coverage.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from ashare_decision_engine.data.fundamental_metrics import (
    FundamentalMetricDictionary,
    canonical_fundamental_metric_dictionary_bytes,
)

TUSHARE_CORE_V1_METRIC_DICTIONARY_VERSION: Final[str] = "tushare-core.v1"
TUSHARE_CORE_V1_METRIC_DICTIONARY_FINGERPRINT: Final[str] = (
    "255bab98152f107216114f915425b4c779c42b37844d68eb48cd90251b114656"
)
TUSHARE_CORE_V1_METRIC_DICTIONARY_RESOURCE_SHA256: Final[str] = (
    "b3946c23ac4a731b0bbc85c5e25cfd6e81ecd7af2f21be3637f365dc2446da76"
)

_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class FundamentalMetricResourceIntegrityError(ValueError):
    """Raised when an externally pinned dictionary resource is not exact."""


class _DuplicateJsonKeyError(ValueError):
    pass


def load_fundamental_metric_dictionary_resource(
    path: Path,
    *,
    expected_sha256: str,
) -> FundamentalMetricDictionary:
    """Load one absolute, exact-hash-pinned canonical dictionary JSON file."""

    if not isinstance(path, Path):
        raise TypeError("path must be a Path")
    if not path.is_absolute():
        raise FundamentalMetricResourceIntegrityError(
            "fundamental metric dictionary path must be absolute"
        )
    if type(expected_sha256) is not str or _SHA256.fullmatch(expected_sha256) is None:
        raise FundamentalMetricResourceIntegrityError(
            "expected_sha256 must be an exact lowercase SHA-256"
        )
    payload = _read_regular_file_without_symlinks(path)

    actual_sha256 = hashlib.sha256(payload).hexdigest()
    if actual_sha256 != expected_sha256:
        raise FundamentalMetricResourceIntegrityError(
            "fundamental metric dictionary checksum does not match expected_sha256"
        )
    _reject_duplicate_json_keys(payload)
    try:
        dictionary = FundamentalMetricDictionary.model_validate_json(payload, strict=True)
    except (ValidationError, ValueError) as error:
        raise FundamentalMetricResourceIntegrityError(
            f"fundamental metric dictionary contract validation failed: {error}"
        ) from error
    if payload != canonical_fundamental_metric_dictionary_bytes(dictionary):
        raise FundamentalMetricResourceIntegrityError(
            "fundamental metric dictionary bytes are not canonical JSON"
        )
    return dictionary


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
            parse_constant=_raise_invalid_constant,
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        _DuplicateJsonKeyError,
        ValueError,
    ) as error:
        raise FundamentalMetricResourceIntegrityError(
            f"fundamental metric dictionary is not strict JSON: {error}"
        ) from error


def _raise_invalid_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def _read_regular_file_without_symlinks(path: Path) -> bytes:
    supplied = path.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        mode = supplied.lstat().st_mode
    except OSError as error:
        raise FundamentalMetricResourceIntegrityError(
            "fundamental metric dictionary could not be inspected"
        ) from error
    if not stat.S_ISREG(mode):
        raise FundamentalMetricResourceIntegrityError(
            "fundamental metric dictionary path is not a regular file"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(supplied, flags)
    except OSError as error:
        raise FundamentalMetricResourceIntegrityError(
            "fundamental metric dictionary could not be opened safely"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise FundamentalMetricResourceIntegrityError(
                "fundamental metric dictionary path is not a regular file"
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            return handle.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _require_existing_path_without_symlinks(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except OSError as error:
            raise FundamentalMetricResourceIntegrityError(
                "fundamental metric dictionary path does not exist"
            ) from error
        if stat.S_ISLNK(mode):
            raise FundamentalMetricResourceIntegrityError(
                "fundamental metric dictionary path must not contain a symbolic link"
            )


__all__ = [
    "TUSHARE_CORE_V1_METRIC_DICTIONARY_FINGERPRINT",
    "TUSHARE_CORE_V1_METRIC_DICTIONARY_RESOURCE_SHA256",
    "TUSHARE_CORE_V1_METRIC_DICTIONARY_VERSION",
    "FundamentalMetricResourceIntegrityError",
    "load_fundamental_metric_dictionary_resource",
]
