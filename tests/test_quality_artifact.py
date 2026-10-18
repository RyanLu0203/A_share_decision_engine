from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
    QualityStatus,
)
from ashare_decision_engine.storage.manifest import ManifestQualitySummary
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef, QualityEvidence
from ashare_decision_engine.storage.quality_artifact import (
    QUALITY_REPORT_FORMAT_VERSION,
    QualityArtifactIntegrityError,
    QualityArtifactWriteConflictError,
    QualityIssueArtifact,
    QualityReportArtifact,
    canonical_quality_report_bytes,
    load_quality_report,
    quality_report_reference,
    quality_report_summary,
    verify_quality_evidence,
    write_quality_report,
)


def _issue(
    code: str = "missing_bar",
    *,
    severity: QualitySeverity = QualitySeverity.WARNING,
    message: str = "Missing expected bar",
    record_key: tuple[str, ...] = ("600000.SH", "2026-09-01"),
) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=severity,
        message=message,
        record_key=record_key,
    )


def _report(
    *,
    dataset: DatasetName = DatasetName.DAILY_BAR,
    row_count: int = 2,
    issues: tuple[QualityIssue, ...] | None = None,
) -> QualityReport:
    return QualityReport(
        dataset=dataset,
        row_count=row_count,
        issues=(_issue(),) if issues is None else issues,
    )


def _quality_evidence(
    report: QualityReportArtifact,
    reference: ManifestRef,
    *,
    summary: ManifestQualitySummary | None = None,
    observed_rows: int | None = None,
) -> QualityEvidence:
    observed = report.row_count if observed_rows is None else observed_rows
    return QualityEvidence(
        summary=quality_report_summary(report) if summary is None else summary,
        report=reference,
        expected_rows=observed,
        observed_rows=observed,
        accepted_rows=observed,
        rejected_rows=0,
    )


def _write_raw_report(
    root: Path,
    payload: bytes,
    *,
    dataset: DatasetName = DatasetName.DAILY_BAR,
    reference_sha256: str | None = None,
) -> ManifestRef:
    digest = hashlib.sha256(payload).hexdigest()
    reference_digest = digest if reference_sha256 is None else reference_sha256
    reference = ManifestRef(
        path=PurePosixPath(
            "_metadata",
            f"dataset={dataset.value}",
            "quality",
            f"report_sha256={reference_digest}",
            "report.json",
        ).as_posix(),
        sha256=reference_digest,
    )
    target = root.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return reference


def test_golden_canonical_bytes_hash_path_and_derived_status() -> None:
    artifact = QualityReportArtifact.from_quality_report(_report())
    expected = (
        b'{"dataset":"daily_bar","format_version":"quality-report.v1","issues":['
        b'{"code":"missing_bar","message":"Missing expected bar","record_key":['
        b'"600000.SH","2026-09-01"],"severity":"warning"}],"row_count":2}'
    )

    assert canonical_quality_report_bytes(artifact) == expected
    assert hashlib.sha256(expected).hexdigest() == (
        "9fe4fc5750f8e549786a6ecc2aa17c57a2c9b6294f1646722849f57af215428b"
    )
    assert artifact.status is QualityStatus.AMBER
    assert b'"status"' not in expected
    assert quality_report_reference(artifact) == ManifestRef(
        path=(
            "_metadata/dataset=daily_bar/quality/"
            "report_sha256=9fe4fc5750f8e549786a6ecc2aa17c57a2c9b6294f1646722849f57af215428b/"
            "report.json"
        ),
        sha256="9fe4fc5750f8e549786a6ecc2aa17c57a2c9b6294f1646722849f57af215428b",
    )


def test_factory_canonicalizes_issue_order_and_roundtrips_domain_report() -> None:
    later = _issue(code="z_issue", message="Z", record_key=("2",))
    earlier = _issue(code="a_issue", message="A", record_key=("1",))
    source = _report(issues=(later, earlier))

    artifact = QualityReportArtifact.from_quality_report(source)

    assert tuple(issue.code for issue in artifact.issues) == ("a_issue", "z_issue")
    assert artifact.to_quality_report() == _report(issues=(earlier, later))


def test_factory_refuses_duplicate_issues_instead_of_hiding_bad_counts() -> None:
    duplicate = _issue()

    with pytest.raises(QualityArtifactIntegrityError, match="duplicate issues"):
        QualityReportArtifact.from_quality_report(_report(issues=(duplicate, duplicate)))


def test_artifact_contract_requires_ordered_unique_issues() -> None:
    first = QualityIssueArtifact.from_quality_issue(_issue(code="a", record_key=("1",)))
    second = QualityIssueArtifact.from_quality_issue(_issue(code="z", record_key=("2",)))

    with pytest.raises(ValidationError, match="canonical order"):
        QualityReportArtifact(
            format_version=QUALITY_REPORT_FORMAT_VERSION,
            dataset=DatasetName.DAILY_BAR,
            row_count=2,
            issues=(second, first),
        )
    with pytest.raises(ValidationError, match="unique"):
        QualityReportArtifact(
            format_version=QUALITY_REPORT_FORMAT_VERSION,
            dataset=DatasetName.DAILY_BAR,
            row_count=2,
            issues=(first, first),
        )


def test_artifact_contract_is_strict_frozen_and_forbids_unknown_fields() -> None:
    values: dict[str, Any] = {
        "format_version": QUALITY_REPORT_FORMAT_VERSION,
        "dataset": DatasetName.DAILY_BAR,
        "row_count": 2,
        "issues": (),
    }

    with pytest.raises(ValidationError, match="valid integer"):
        QualityReportArtifact(**(values | {"row_count": "2"}))
    with pytest.raises(ValidationError, match="Input should be an instance of DatasetName"):
        QualityReportArtifact(**(values | {"dataset": "daily_bar"}))
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        QualityReportArtifact(**(values | {"status": "green"}))

    artifact = QualityReportArtifact(**values)
    with pytest.raises(ValidationError, match="Instance is frozen"):
        artifact.row_count = 3


def test_writer_loader_roundtrip_is_idempotent_and_returns_publisher_fields(
    tmp_path: Path,
) -> None:
    root = tmp_path / "lake"
    root.mkdir()

    first = write_quality_report(root, _report())
    second = write_quality_report(root, _report())
    loaded = load_quality_report(root, first.ref)

    assert first.created is True
    assert second.created is False
    assert second.report == first.report
    assert second.ref == first.ref
    assert second.path == first.path
    assert first.path.read_bytes() == canonical_quality_report_bytes(first.report)
    assert loaded.report == first.report
    assert loaded.ref == first.ref
    assert loaded.path == first.path.resolve(strict=True)


def test_writer_never_overwrites_existing_content(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    first = write_quality_report(root, _report())
    original_bytes = first.path.read_bytes()

    second = write_quality_report(root, _report(row_count=3))

    assert second.path != first.path
    assert first.path.read_bytes() == original_bytes
    first.path.write_bytes(b"corrupt")
    with pytest.raises(QualityArtifactWriteConflictError, match="different bytes"):
        write_quality_report(root, _report())
    assert first.path.read_bytes() == b"corrupt"


def test_writer_fsyncs_file_and_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    calls: list[int] = []
    real_fsync = os.fsync

    def recording_fsync(descriptor: int) -> None:
        calls.append(descriptor)
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", recording_fsync)

    write_quality_report(root, _report())

    assert len(calls) >= 2


def test_loader_checks_hash_before_attempting_json_parse(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    reference = _write_raw_report(
        root,
        b"not-json",
        reference_sha256="0" * 64,
    )

    with pytest.raises(QualityArtifactIntegrityError, match="checksum"):
        load_quality_report(root, reference)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            b'{"dataset":"daily_bar","dataset":"daily_bar",'
            b'"format_version":"quality-report.v1","issues":[],"row_count":0}',
            "duplicate JSON key",
        ),
        (
            b'{"dataset":"daily_bar","format_version":"quality-report.v1",'
            b'"issues":[],"row_count":NaN}',
            "non-finite JSON constant",
        ),
        (
            b'{"dataset":"daily_bar","format_version":"quality-report.v1",'
            b'"issues":[],"row_count":"0"}',
            "contract validation failed",
        ),
        (
            b'{"dataset":"daily_bar","format_version":"quality-report.v1",'
            b'"issues":[],"row_count":0,"unknown":1}',
            "contract validation failed",
        ),
        (
            b'{"dataset":"daily_bar","format_version":"quality-report.v2",'
            b'"issues":[],"row_count":0}',
            "unknown quality report format_version",
        ),
        (
            b' {"dataset":"daily_bar","format_version":"quality-report.v1",'
            b'"issues":[],"row_count":0}',
            "not in canonical JSON form",
        ),
        (b"[]", "JSON root must be an object"),
    ],
)
def test_loader_rejects_non_strict_or_noncanonical_json(
    tmp_path: Path,
    payload: bytes,
    message: str,
) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    reference = _write_raw_report(root, payload)

    with pytest.raises(QualityArtifactIntegrityError, match=message):
        load_quality_report(root, reference)


def test_loader_rejects_dataset_path_mismatch_and_tampering(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    artifact = QualityReportArtifact.from_quality_report(_report())
    payload = canonical_quality_report_bytes(artifact)
    wrong_dataset_ref = _write_raw_report(
        root,
        payload,
        dataset=DatasetName.SUSPENSION,
    )

    with pytest.raises(QualityArtifactIntegrityError, match="dataset does not match"):
        load_quality_report(root, wrong_dataset_ref)

    published = write_quality_report(root, _report(row_count=4))
    published.path.write_bytes(canonical_quality_report_bytes(artifact))
    with pytest.raises(QualityArtifactIntegrityError, match="checksum"):
        load_quality_report(root, published.ref)


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "/tmp/report.json",
        "../report.json",
        "_metadata/dataset=daily_bar/quality/../report.json",
        r"C:\report.json",
    ],
)
def test_loader_rejects_unsafe_reference_paths(tmp_path: Path, unsafe_path: str) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    reference = ManifestRef.model_construct(path=unsafe_path, sha256="a" * 64)

    with pytest.raises(QualityArtifactIntegrityError, match=r"relative|exactly match"):
        load_quality_report(root, reference)


def test_missing_or_non_directory_root_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    root_file = tmp_path / "root-file"
    root_file.write_text("not a directory")
    report = _report()

    with pytest.raises(QualityArtifactIntegrityError, match="does not exist"):
        write_quality_report(missing, report)
    with pytest.raises(QualityArtifactIntegrityError, match="not a directory"):
        write_quality_report(root_file, report)


def test_writer_rejects_symlink_components_without_writing_outside_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "lake"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "_metadata").symlink_to(outside, target_is_directory=True)

    with pytest.raises(QualityArtifactIntegrityError, match="symbolic link"):
        write_quality_report(root, _report())

    assert tuple(outside.iterdir()) == ()


def test_writer_rejects_symlink_root_and_unsafe_existing_target(tmp_path: Path) -> None:
    real_root = tmp_path / "real"
    linked_root = tmp_path / "linked"
    real_root.mkdir()
    linked_root.symlink_to(real_root, target_is_directory=True)

    with pytest.raises(QualityArtifactIntegrityError, match="symbolic link"):
        write_quality_report(linked_root, _report())

    published = write_quality_report(real_root, _report())
    outside_file = tmp_path / "outside.json"
    outside_file.write_text("outside")
    published.path.unlink()
    published.path.symlink_to(outside_file)
    with pytest.raises(QualityArtifactIntegrityError, match="symbolic link"):
        write_quality_report(real_root, _report())
    assert outside_file.read_text() == "outside"


def test_writer_rejects_nonregular_existing_target(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    artifact = QualityReportArtifact.from_quality_report(_report())
    reference = quality_report_reference(artifact)
    target = root.joinpath(*PurePosixPath(reference.path).parts)
    target.mkdir(parents=True)

    with pytest.raises(QualityArtifactWriteConflictError, match="not a regular file"):
        write_quality_report(root, _report())


def test_loader_rejects_missing_symlink_and_nonregular_report(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    artifact = QualityReportArtifact.from_quality_report(_report())
    reference = quality_report_reference(artifact)

    with pytest.raises(QualityArtifactIntegrityError, match="does not exist"):
        load_quality_report(root, reference)

    target = root.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True)
    target.mkdir()
    with pytest.raises(QualityArtifactIntegrityError, match="not a regular file"):
        load_quality_report(root, reference)
    target.rmdir()

    outside = tmp_path / "outside.json"
    outside.write_bytes(canonical_quality_report_bytes(artifact))
    target.symlink_to(outside)
    with pytest.raises(QualityArtifactIntegrityError, match="symbolic link"):
        load_quality_report(root, reference)


def test_verify_quality_evidence_accepts_exact_report_summary_and_count(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    issues = (
        _issue(code="missing_bar", record_key=("600000.SH",)),
        _issue(code="missing_bar", record_key=("600001.SH",)),
        _issue(
            code="duplicate_key",
            severity=QualitySeverity.ERROR,
            message="Duplicate key",
            record_key=("600002.SH",),
        ),
    )
    published = write_quality_report(root, _report(row_count=3, issues=issues))
    evidence = _quality_evidence(published.report, published.ref)

    loaded = verify_quality_evidence(root, evidence)

    assert loaded.report == published.report
    assert evidence.summary == ManifestQualitySummary(
        status=QualityStatus.RED,
        warning_count=2,
        error_count=1,
        issue_codes=("duplicate_key", "missing_bar"),
    )


@pytest.mark.parametrize(
    "wrong_summary",
    [
        ManifestQualitySummary(
            status=QualityStatus.GREEN,
            warning_count=0,
            error_count=0,
            issue_codes=(),
        ),
        ManifestQualitySummary(
            status=QualityStatus.RED,
            warning_count=0,
            error_count=1,
            issue_codes=("missing_bar",),
        ),
        ManifestQualitySummary(
            status=QualityStatus.AMBER,
            warning_count=2,
            error_count=0,
            issue_codes=("missing_bar",),
        ),
        ManifestQualitySummary(
            status=QualityStatus.AMBER,
            warning_count=1,
            error_count=0,
            issue_codes=("wrong_code",),
        ),
    ],
)
def test_verify_quality_evidence_rejects_any_summary_disagreement(
    tmp_path: Path,
    wrong_summary: ManifestQualitySummary,
) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    published = write_quality_report(root, _report())
    evidence = _quality_evidence(
        published.report,
        published.ref,
        summary=wrong_summary,
    )

    with pytest.raises(QualityArtifactIntegrityError, match="summary"):
        verify_quality_evidence(root, evidence)


def test_verify_quality_evidence_rejects_observed_row_disagreement(tmp_path: Path) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    published = write_quality_report(root, _report(row_count=2))
    evidence = _quality_evidence(
        published.report,
        published.ref,
        observed_rows=3,
    )

    with pytest.raises(QualityArtifactIntegrityError, match="observed_rows"):
        verify_quality_evidence(root, evidence)


def test_verify_quality_evidence_rejects_non_exact_ref_and_tampered_bytes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "lake"
    root.mkdir()
    published = write_quality_report(root, _report())
    wrong_ref = ManifestRef(
        path=(f"_metadata/dataset=daily_bar/quality/report_sha256={'0' * 64}/report.json"),
        sha256="0" * 64,
    )
    wrong_target = root.joinpath(*PurePosixPath(wrong_ref.path).parts)
    wrong_target.parent.mkdir(parents=True)
    wrong_target.write_bytes(canonical_quality_report_bytes(published.report))
    wrong_evidence = _quality_evidence(published.report, wrong_ref)

    with pytest.raises(QualityArtifactIntegrityError, match="checksum"):
        verify_quality_evidence(root, wrong_evidence)

    exact_evidence = _quality_evidence(published.report, published.ref)
    published.path.write_bytes(b"tampered")
    with pytest.raises(QualityArtifactIntegrityError, match="checksum"):
        verify_quality_evidence(root, exact_evidence)
