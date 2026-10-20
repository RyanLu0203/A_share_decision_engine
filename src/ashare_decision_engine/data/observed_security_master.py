"""Complete master-history shapes with an explicit source-observation bound.

Observation bounds add a query restriction; they never waive the existing full
legal-history validator or grant independent source/universe acceptance.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Final, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.security_master import (
    SecurityMasterRecord,
    validate_security_master_history,
)

OBSERVED_SECURITY_MASTER_SCHEMA: Final = "security_master.observed-history.v1"


class ObservedSecurityMasterRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["security_master.observed-history.v1"] = OBSERVED_SECURITY_MASTER_SCHEMA
    symbol: Annotated[str, Field(pattern=r"^[0-9]{6}\.(SH|SZ|BJ)$")]
    effective_from: date
    observed_through: date
    source_profile_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    record: SecurityMasterRecord
    pit: PITMetadata

    @model_validator(mode="after")
    def validate_observation(self) -> Self:
        if self.symbol != self.record.symbol or self.effective_from != self.record.effective_from:
            raise ValueError("observed master key differs from its canonical record")
        if self.observed_through < self.effective_from:
            raise ValueError("master interval begins after its observed scope")
        if (
            self.observed_through
            > self.pit.observed_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
        ):
            raise ValueError("master observation bound postdates actual observation")
        if self.pit.available_at is None or self.record.pit.available_at is None:
            raise ValueError("observed master requires explicit source and record availability")
        if self.record.pit.available_at > self.pit.available_at:
            raise ValueError("master wrapper backdates its canonical record availability")
        if self.record.pit.ingested_at > self.pit.ingested_at:
            raise ValueError("master wrapper predates its canonical record ingestion")
        return self


def validate_observed_master_history(records: tuple[ObservedSecurityMasterRecord, ...]) -> None:
    """Retain full listing/name/status coverage and one bound per security."""
    if type(records) is not tuple or any(
        type(row) is not ObservedSecurityMasterRecord for row in records
    ):
        raise ValueError("observed history requires typed immutable records")
    for row in records:
        ObservedSecurityMasterRecord.model_validate(row.model_dump(mode="python"))
    validate_security_master_history(tuple(row.record for row in records)).raise_for_errors()
    scopes: dict[str, tuple[date, str]] = {}
    for row in records:
        identity = row.observed_through, row.source_profile_sha256
        if row.symbol in scopes and scopes[row.symbol] != identity:
            raise ValueError("one security has inconsistent observed bounds or source profiles")
        scopes[row.symbol] = identity


def observed_master_records_at(
    records: tuple[ObservedSecurityMasterRecord, ...],
    *,
    decision_time: datetime,
) -> tuple[SecurityMasterRecord, ...]:
    """Expose canonical history only for an available, non-extrapolated query."""
    if decision_time.utcoffset() is None:
        raise ValueError("master query requires an aware decision time")
    validate_observed_master_history(records)
    for row in records:
        require_master_observation_scope(
            observed_through=row.observed_through,
            available_at=row.pit.available_at,
            decision_time=decision_time,
        )
        if not row.record.pit.is_available_by(decision_time):
            raise ValueError("observed security master was unavailable at decision time")
    return tuple(row.record for row in records)


def require_master_observation_scope(
    *,
    observed_through: date,
    available_at: datetime | None,
    decision_time: datetime,
) -> None:
    """Check date/availability only; never qualify listing or risk facts."""
    if type(observed_through) is not date or decision_time.utcoffset() is None:
        raise ValueError("master scope requires an exact date and aware decision time")
    if available_at is None or available_at.utcoffset() is None or available_at > decision_time:
        raise ValueError("observed security master was unavailable at decision time")
    if decision_time.astimezone(ZoneInfo("Asia/Shanghai")).date() > observed_through:
        raise ValueError("security master source observation is stale for the decision date")
