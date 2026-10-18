"""Provider-independent data-quality result contracts."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from ashare_decision_engine.data.contracts import DatasetName


class QualitySeverity(StrEnum):
    """Severity of one deterministic quality finding."""

    WARNING = "warning"
    ERROR = "error"


class QualityStatus(StrEnum):
    """Aggregate dataset status derived exclusively from issue severities."""

    GREEN = "green"
    AMBER = "amber"
    RED = "red"


class QualityIssue(BaseModel):
    """One immutable, machine-addressable data-quality finding."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1)
    severity: QualitySeverity
    message: str = Field(min_length=1)
    record_key: tuple[str, ...] = ()


class QualityReport(BaseModel):
    """Immutable quality outcome for one canonical dataset."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset: DatasetName
    row_count: int = Field(ge=0)
    issues: tuple[QualityIssue, ...] = ()

    @property
    def status(self) -> QualityStatus:
        """Derive the aggregate status without accepting mutable stored state."""

        if self.has_errors:
            return QualityStatus.RED
        if self.issues:
            return QualityStatus.AMBER
        return QualityStatus.GREEN

    @property
    def has_errors(self) -> bool:
        """Return whether any issue is a hard quality failure."""

        return any(issue.severity is QualitySeverity.ERROR for issue in self.issues)

    def raise_for_errors(self) -> None:
        """Raise an inspectable exception when hard failures are present."""

        if self.has_errors:
            raise DataQualityError(self)


class DataQualityError(ValueError):
    """Hard data-quality failure retaining its complete immutable report."""

    def __init__(self, report: QualityReport) -> None:
        self.report = report
        failures = tuple(
            issue for issue in report.issues if issue.severity is QualitySeverity.ERROR
        )
        details = "; ".join(
            f"{issue.code}{_format_record_key(issue.record_key)}: {issue.message}"
            for issue in failures
        )
        super().__init__(
            f"Data quality failed for {report.dataset.value}: "
            f"{len(failures)} error(s) across {report.row_count} row(s): {details}"
        )


def _format_record_key(record_key: tuple[str, ...]) -> str:
    if not record_key:
        return ""
    return f" [{', '.join(record_key)}]"
