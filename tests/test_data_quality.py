from typing import Any

import pydantic
import pytest

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import (
    DataQualityError,
    QualityIssue,
    QualityReport,
    QualitySeverity,
    QualityStatus,
)


def issue(severity: QualitySeverity) -> QualityIssue:
    return QualityIssue(
        code="duplicate_primary_key",
        severity=severity,
        message="Primary key occurs more than once",
        record_key=("600000.SH", "2026-09-01"),
    )


def test_empty_report_is_green_and_has_no_errors() -> None:
    report = QualityReport(dataset=DatasetName.SECURITY_MASTER, row_count=0)

    assert report.issues == ()
    assert report.status is QualityStatus.GREEN
    assert report.has_errors is False
    report.raise_for_errors()


def test_warning_only_report_is_amber_and_does_not_raise() -> None:
    report = QualityReport(
        dataset=DatasetName.TRADING_CALENDAR,
        row_count=3,
        issues=(issue(QualitySeverity.WARNING),),
    )

    assert report.status is QualityStatus.AMBER
    assert report.has_errors is False
    report.raise_for_errors()


def test_any_error_makes_report_red() -> None:
    report = QualityReport(
        dataset=DatasetName.SECURITY_MASTER,
        row_count=2,
        issues=(
            issue(QualitySeverity.WARNING),
            issue(QualitySeverity.ERROR),
        ),
    )

    assert report.status is QualityStatus.RED
    assert report.has_errors is True


def test_raise_for_errors_retains_report_and_explains_failure() -> None:
    report = QualityReport(
        dataset=DatasetName.SECURITY_MASTER,
        row_count=2,
        issues=(issue(QualitySeverity.ERROR),),
    )

    with pytest.raises(DataQualityError) as raised:
        report.raise_for_errors()

    assert raised.value.report is report
    assert str(raised.value) == (
        "Data quality failed for security_master: 1 error(s) across 2 row(s): "
        "duplicate_primary_key [600000.SH, 2026-09-01]: Primary key occurs more than once"
    )


def test_report_status_cannot_be_supplied_as_independent_state() -> None:
    with pytest.raises(pydantic.ValidationError, match="Extra inputs are not permitted"):
        QualityReport(
            dataset=DatasetName.SECURITY_MASTER,
            row_count=1,
            status=QualityStatus.RED,  # type: ignore[call-arg]
        )


def test_negative_row_count_is_rejected() -> None:
    with pytest.raises(pydantic.ValidationError, match="greater than or equal to 0"):
        QualityReport(dataset=DatasetName.SECURITY_MASTER, row_count=-1)


def test_quality_models_are_frozen_and_reject_extra_fields() -> None:
    report = QualityReport(dataset=DatasetName.SECURITY_MASTER, row_count=1)

    with pytest.raises(pydantic.ValidationError, match="Instance is frozen"):
        report.row_count = 2

    with pytest.raises(pydantic.ValidationError, match="Extra inputs are not permitted"):
        QualityIssue(
            code="schema_change",
            severity=QualitySeverity.ERROR,
            message="Unexpected field",
            unsupported=True,  # type: ignore[call-arg]
        )


@pytest.mark.parametrize("field_name", ["code", "message"])
def test_issue_requires_nonempty_code_and_message(field_name: str) -> None:
    values: dict[str, Any] = {
        "code": "schema_change",
        "severity": QualitySeverity.ERROR,
        "message": "Unexpected field",
    }
    values[field_name] = ""

    with pytest.raises(pydantic.ValidationError, match="at least 1 character"):
        QualityIssue(**values)
