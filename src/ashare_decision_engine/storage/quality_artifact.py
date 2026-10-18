"""Canonical, immutable quality-report artifacts and evidence verification.

This module closes the quality-report byte-verification boundary left explicit
by :mod:`ashare_decision_engine.storage.partitioned_io`.  It owns no dataset
publication policy: it only turns an existing ``QualityReport`` into one
strict, content-addressed JSON artifact and verifies ``QualityEvidence``
against those exact bytes.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Final, Literal, Never, Self, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
    QualityStatus,
)
from ashare_decision_engine.storage.manifest import (
    ManifestIntegrityError,
    ManifestQualitySummary,
    sha256_bytes,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef, QualityEvidence

QUALITY_REPORT_FORMAT_VERSION: Final[Literal["quality-report.v1"]] = "quality-report.v1"


class QualityArtifactIntegrityError(ManifestIntegrityError):
    """Raised when quality evidence cannot be trusted exactly."""


class QualityArtifactWriteConflictError(QualityArtifactIntegrityError):
    """Raised when an immutable report target contains different bytes."""


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )


class QualityIssueArtifact(_StrictFrozenModel):
    """Strict wire representation of one existing quality issue."""

    code: Annotated[str, Field(min_length=1)]
    severity: QualitySeverity
    message: Annotated[str, Field(min_length=1)]
    record_key: tuple[str, ...] = ()

    @property
    def sort_key(self) -> tuple[str, str, tuple[str, ...], str]:
        """Return the stable order used by the artifact contract."""

        return self.code, self.severity.value, self.record_key, self.message

    @classmethod
    def from_quality_issue(cls, issue: QualityIssue) -> Self:
        """Copy a normalized domain issue into the strict wire contract."""

        if not isinstance(issue, QualityIssue):
            raise TypeError("issue must be a QualityIssue")
        return cls(
            code=issue.code,
            severity=issue.severity,
            message=issue.message,
            record_key=issue.record_key,
        )

    def to_quality_issue(self) -> QualityIssue:
        """Rebuild the provider-independent domain issue."""

        return QualityIssue(
            code=self.code,
            severity=self.severity,
            message=self.message,
            record_key=self.record_key,
        )


class QualityReportArtifact(_StrictFrozenModel):
    """Versioned canonical JSON contract for one ``QualityReport``.

    ``status`` is intentionally absent from serialized state. It remains a
    pure derivation from issue severities, matching the domain report.
    """

    format_version: Literal["quality-report.v1"]
    dataset: DatasetName
    row_count: int = Field(ge=0)
    issues: tuple[QualityIssueArtifact, ...] = ()

    @field_validator("issues")
    @classmethod
    def require_ordered_unique_issues(
        cls,
        value: tuple[QualityIssueArtifact, ...],
    ) -> tuple[QualityIssueArtifact, ...]:
        keys = tuple(issue.sort_key for issue in value)
        if len(keys) != len(set(keys)):
            raise ValueError("quality issues must be unique")
        if keys != tuple(sorted(keys)):
            raise ValueError("quality issues must be in canonical order")
        return value

    @property
    def status(self) -> QualityStatus:
        """Derive aggregate status exclusively from issue severities."""

        if any(issue.severity is QualitySeverity.ERROR for issue in self.issues):
            return QualityStatus.RED
        if self.issues:
            return QualityStatus.AMBER
        return QualityStatus.GREEN

    @classmethod
    def from_quality_report(cls, report: QualityReport) -> Self:
        """Create a canonical artifact while refusing duplicate evidence."""

        if not isinstance(report, QualityReport):
            raise TypeError("report must be a QualityReport")
        issues = tuple(QualityIssueArtifact.from_quality_issue(item) for item in report.issues)
        keys = tuple(issue.sort_key for issue in issues)
        if len(keys) != len(set(keys)):
            raise QualityArtifactIntegrityError(
                "quality report contains duplicate issues and cannot be canonicalized"
            )
        return cls(
            format_version=QUALITY_REPORT_FORMAT_VERSION,
            dataset=report.dataset,
            row_count=report.row_count,
            issues=tuple(sorted(issues, key=lambda issue: issue.sort_key)),
        )

    def to_quality_report(self) -> QualityReport:
        """Return the existing domain report represented by this artifact."""

        return QualityReport(
            dataset=self.dataset,
            row_count=self.row_count,
            issues=tuple(issue.to_quality_issue() for issue in self.issues),
        )


@dataclass(frozen=True, slots=True)
class PublishedQualityReport:
    """A report publication result suitable for a partitioned publisher."""

    report: QualityReportArtifact
    ref: ManifestRef
    path: Path
    created: bool


@dataclass(frozen=True, slots=True)
class LoadedQualityReport:
    """A strictly loaded report bound to its exact reference and file."""

    report: QualityReportArtifact
    ref: ManifestRef
    path: Path


class _DuplicateJsonKeyError(ValueError):
    pass


def canonical_quality_report_bytes(report: QualityReportArtifact) -> bytes:
    """Serialize a report to its sole accepted UTF-8 byte representation."""

    if not isinstance(report, QualityReportArtifact):
        raise TypeError("report must be a QualityReportArtifact")
    return json.dumps(
        report.model_dump(mode="json", exclude_none=False),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def quality_report_summary(report: QualityReportArtifact) -> ManifestQualitySummary:
    """Derive the exact compact summary embedded in ``QualityEvidence``."""

    if not isinstance(report, QualityReportArtifact):
        raise TypeError("report must be a QualityReportArtifact")
    return ManifestQualitySummary(
        status=report.status,
        warning_count=sum(issue.severity is QualitySeverity.WARNING for issue in report.issues),
        error_count=sum(issue.severity is QualitySeverity.ERROR for issue in report.issues),
        issue_codes=tuple(sorted({issue.code for issue in report.issues})),
    )


def quality_report_reference(report: QualityReportArtifact) -> ManifestRef:
    """Build the sole valid content-addressed reference for a report."""

    payload = canonical_quality_report_bytes(report)
    digest = sha256_bytes(payload)
    return ManifestRef(
        path=PurePosixPath(
            "_metadata",
            f"dataset={report.dataset.value}",
            "quality",
            f"report_sha256={digest}",
            "report.json",
        ).as_posix(),
        sha256=digest,
    )


def write_quality_report(root: Path, report: QualityReport) -> PublishedQualityReport:
    """Publish one canonical report atomically and without replacement.

    The supplied root must already exist and contain no symbolic-link
    components. Managed subdirectories are created one component at a time;
    each new directory and the final hard-linked file are fsynced. Existing
    exact bytes are idempotent, while any different or unsafe target fails.
    """

    artifact = QualityReportArtifact.from_quality_report(report)
    payload = canonical_quality_report_bytes(artifact)
    reference = quality_report_reference(artifact)
    resolved_root = _resolve_existing_root(root)
    target = _resolve_reference_candidate(resolved_root, reference)
    _create_safe_parent_directories(resolved_root, target.parent)

    if target.is_symlink() or target.exists():
        _require_existing_target_matches(target, payload)
        return PublishedQualityReport(
            report=artifact,
            ref=reference,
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
        if created:
            # Publication has completed atomically. A later durability failure
            # must not turn into a destructive rollback.
            _fsync_directory_best_effort(target.parent)
        raise

    return PublishedQualityReport(
        report=artifact,
        ref=reference,
        path=target,
        created=created,
    )


def load_quality_report(root: Path, reference: ManifestRef) -> LoadedQualityReport:
    """Hash-check exact bytes before parsing the strict versioned contract."""

    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    reference_dataset = _quality_report_reference_dataset(reference)
    resolved_root = _resolve_existing_root(root)
    target = _resolve_reference_candidate(resolved_root, reference)
    path, payload = _read_regular_file_without_symlinks(target)

    # Integrity is checked before any JSON interpretation.
    exact_digest = sha256_bytes(payload)
    if exact_digest != reference.sha256:
        raise QualityArtifactIntegrityError(
            "quality report byte checksum does not match its exact reference"
        )

    raw_object = _strict_json_object(payload)
    if raw_object.get("format_version") != QUALITY_REPORT_FORMAT_VERSION:
        raise QualityArtifactIntegrityError("unknown quality report format_version")
    try:
        report = QualityReportArtifact.model_validate_json(payload, strict=True)
    except (ValidationError, ValueError) as error:
        raise QualityArtifactIntegrityError(
            f"quality report contract validation failed: {error}"
        ) from error
    if payload != canonical_quality_report_bytes(report):
        raise QualityArtifactIntegrityError("quality report bytes are not in canonical JSON form")
    if report.dataset is not reference_dataset:
        raise QualityArtifactIntegrityError(
            "quality report dataset does not match its exact reference"
        )
    if quality_report_reference(report) != reference:
        raise QualityArtifactIntegrityError(
            "quality report content does not reproduce its exact reference"
        )
    return LoadedQualityReport(report=report, ref=reference, path=path)


def verify_quality_evidence(root: Path, evidence: QualityEvidence) -> LoadedQualityReport:
    """Verify one ``QualityEvidence`` object against its exact report bytes.

    The report ref, derived status/count/code summary, and observed row count
    must all agree. The owning dataset is already bound to ``evidence.report``
    by the strict partitioned-manifest contract; the loader independently
    rechecks that the report payload names that same dataset. Any discrepancy
    raises instead of returning partial trust.
    """

    if not isinstance(evidence, QualityEvidence):
        raise TypeError("evidence must be a QualityEvidence")
    loaded = load_quality_report(root, evidence.report)
    if loaded.ref != evidence.report:
        raise QualityArtifactIntegrityError(
            "loaded quality report does not match the evidence report reference"
        )
    expected_summary = quality_report_summary(loaded.report)
    if evidence.summary != expected_summary:
        raise QualityArtifactIntegrityError(
            "quality evidence summary does not match the exact report contents"
        )
    if loaded.report.row_count != evidence.observed_rows:
        raise QualityArtifactIntegrityError(
            "quality report row_count does not match evidence observed_rows"
        )
    return loaded


def _quality_report_reference_dataset(reference: ManifestRef) -> DatasetName:
    _require_sha256(reference.sha256, name="quality report reference SHA-256")
    _validate_safe_relative_path(reference.path)
    parts = PurePosixPath(reference.path).parts
    if (
        len(parts) != 5
        or parts[0] != "_metadata"
        or not parts[1].startswith("dataset=")
        or parts[2] != "quality"
        or parts[3] != f"report_sha256={reference.sha256}"
        or parts[4] != "report.json"
    ):
        raise QualityArtifactIntegrityError(
            "quality report reference must exactly match "
            "_metadata/dataset=<dataset>/quality/"
            "report_sha256=<sha256>/report.json"
        )
    try:
        return DatasetName(parts[1].removeprefix("dataset="))
    except ValueError as error:
        raise QualityArtifactIntegrityError(
            "quality report reference contains an unknown dataset"
        ) from error


def _resolve_existing_root(root: Path) -> Path:
    if not isinstance(root, Path):
        raise TypeError("root must be a Path")
    supplied = root.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as error:
        raise QualityArtifactIntegrityError(
            f"quality artifact root is missing: {supplied}"
        ) from error
    if not resolved.is_dir():
        raise QualityArtifactIntegrityError(f"quality artifact root is not a directory: {supplied}")
    return resolved


def _resolve_reference_candidate(root: Path, reference: ManifestRef) -> Path:
    _quality_report_reference_dataset(reference)
    candidate = root.joinpath(*PurePosixPath(reference.path).parts)
    if not candidate.is_relative_to(root):
        raise QualityArtifactIntegrityError("quality report reference escapes its root")
    _reject_existing_symlink_components(candidate)
    return candidate


def _create_safe_parent_directories(root: Path, parent: Path) -> None:
    if not parent.is_relative_to(root):
        raise QualityArtifactIntegrityError("quality report parent escapes its root")
    current = root
    relative_parts = parent.relative_to(root).parts
    for component in relative_parts:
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
            raise QualityArtifactIntegrityError(
                f"quality report directory cannot be inspected safely: {candidate}"
            ) from error
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise QualityArtifactIntegrityError(
                f"quality report path component is not a real directory: {candidate}"
            )
        if created:
            _fsync_directory(current)
        current = candidate
    _require_existing_path_without_symlinks(parent)


def _read_regular_file_without_symlinks(path: Path) -> tuple[Path, bytes]:
    supplied = path.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        mode = supplied.lstat().st_mode
    except OSError as error:
        raise QualityArtifactIntegrityError(
            f"quality report cannot be inspected safely: {supplied}"
        ) from error
    if not stat.S_ISREG(mode):
        raise QualityArtifactIntegrityError(f"quality report is not a regular file: {supplied}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(supplied, flags)
    except OSError as error:
        raise QualityArtifactIntegrityError(
            f"quality report cannot be opened safely: {supplied}"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise QualityArtifactIntegrityError(f"quality report is not a regular file: {supplied}")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            payload = handle.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return supplied.resolve(strict=True), payload


def _require_existing_target_matches(target: Path, payload: bytes) -> None:
    try:
        _, existing = _read_regular_file_without_symlinks(target)
    except QualityArtifactIntegrityError as error:
        raise QualityArtifactWriteConflictError(
            "immutable quality report target is unsafe or not a regular file"
        ) from error
    if existing != payload:
        raise QualityArtifactWriteConflictError(
            "immutable quality report target already contains different bytes"
        )


def _strict_json_object(payload: bytes) -> dict[str, object]:
    """Parse JSON while rejecting duplicate keys and non-finite constants."""

    try:
        text = payload.decode("utf-8")
        value = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, _DuplicateJsonKeyError) as error:
        raise QualityArtifactIntegrityError(
            f"quality report is not strict JSON: {error}"
        ) from error
    if not isinstance(value, dict):
        raise QualityArtifactIntegrityError("quality report JSON root must be an object")
    return cast(dict[str, object], value)


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKeyError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> Never:
    raise _DuplicateJsonKeyError(f"non-finite JSON constant is forbidden: {value}")


def _require_existing_path_without_symlinks(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError as error:
            raise QualityArtifactIntegrityError(
                f"quality artifact path does not exist: {current}"
            ) from error
        except OSError as error:
            raise QualityArtifactIntegrityError(
                f"quality artifact path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise QualityArtifactIntegrityError(
                f"quality artifact path contains a symbolic link: {current}"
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
            raise QualityArtifactIntegrityError(
                f"quality artifact path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise QualityArtifactIntegrityError(
                f"quality report reference contains a symbolic link: {current}"
            )


def _validate_safe_relative_path(value: str) -> None:
    if not isinstance(value, str) or "\\" in value or "\x00" in value:
        raise QualityArtifactIntegrityError(
            "quality report reference must use safe POSIX relative syntax"
        )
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
        raise QualityArtifactIntegrityError(
            "quality report reference must be normalized and root-relative"
        )


def _require_sha256(value: str, *, name: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise QualityArtifactIntegrityError(f"{name} must be a lower-case SHA-256")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory_best_effort(path: Path) -> None:
    with suppress(OSError):
        _fsync_directory(path)


__all__ = [
    "QUALITY_REPORT_FORMAT_VERSION",
    "LoadedQualityReport",
    "PublishedQualityReport",
    "QualityArtifactIntegrityError",
    "QualityArtifactWriteConflictError",
    "QualityIssueArtifact",
    "QualityReportArtifact",
    "canonical_quality_report_bytes",
    "load_quality_report",
    "quality_report_reference",
    "quality_report_summary",
    "verify_quality_evidence",
    "write_quality_report",
]
