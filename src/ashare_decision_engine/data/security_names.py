"""Dated name evidence, separate from legal listing and risk-status history."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class SecurityNameIntervalObservation(BaseModel):
    """One half-open name interval; an open end is only the source's current state."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    name: Annotated[str, Field(min_length=1, max_length=128)]
    effective_from: date
    effective_to: date | None

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        if self.name != self.name.strip():
            raise ValueError("observed name must preserve exact nonblank text")
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("name interval must have a positive half-open range")
        return self


class SecurityNameHistoryObservation(BaseModel):
    """A replayed name chain conditional on a separately qualified listing anchor.

    This partial reference input never grants security-master membership or risk
    classification. The source observation clock is not a historical publication
    time, and its last name cannot be queried beyond ``observed_through``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["security-name-history-observation.v1"] = (
        "security-name-history-observation.v1"
    )
    scope: Literal["dated_name_evidence_only"] = "dated_name_evidence_only"
    security_master_eligible: Literal[False] = False
    risk_warning_history_inferred: Literal[False] = False
    symbol: Annotated[str, Field(pattern=r"^[0-9]{6}\.(?:SZ|SH|BJ)$")]
    provider: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    normalizer_version: Annotated[str, Field(min_length=1)]
    source_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    listing_anchor_date: date
    observed_through: date
    available_at: datetime
    intervals: Annotated[tuple[SecurityNameIntervalObservation, ...], Field(min_length=1)]

    @field_validator("available_at")
    @classmethod
    def require_clock(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("name-source availability must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_chain(self) -> Self:
        if self.listing_anchor_date > self.observed_through:
            raise ValueError("listing anchor postdates observed name scope")
        if self.observed_through > self.available_at.astimezone(ZoneInfo("Asia/Shanghai")).date():
            raise ValueError("observed name scope postdates source availability")
        cursor: date | None = self.listing_anchor_date
        for interval in self.intervals:
            if interval.effective_from != cursor or interval.effective_from > self.observed_through:
                raise ValueError("observed name chain is discontinuous or outside its scope")
            cursor = interval.effective_to
        if cursor is not None:
            raise ValueError("observed name chain must end at the source's current name")
        return self

    def name_at(self, *, session_date: date, decision_time: datetime) -> str:
        """Resolve name evidence only within the observed range and actual availability."""
        if type(session_date) is not date or decision_time.utcoffset() is None:
            raise ValueError("name lookup requires an exact date and aware decision time")
        if decision_time < self.available_at:
            raise ValueError("name history was unavailable at decision time")
        if session_date > decision_time.astimezone(ZoneInfo("Asia/Shanghai")).date():
            raise ValueError("name lookup date postdates the decision date")
        if not self.listing_anchor_date <= session_date <= self.observed_through:
            raise ValueError("name lookup exceeds the observed history")
        for interval in self.intervals:
            if interval.effective_from <= session_date and (
                interval.effective_to is None or session_date < interval.effective_to
            ):
                return interval.name
        raise ValueError("name lookup has no observed interval")  # defensive
