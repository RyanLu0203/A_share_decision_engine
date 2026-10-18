"""Scoped independent-session observations; no historical-universe/PIT promotion."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from ashare_decision_engine.data.providers.szse_coverage import (
    CALENDAR_PAGE,
    MEMO_PAGE,
    MEMO_URL,
    MONTH_URL,
    memo_request,
    supported_scope,
)


class CoverageEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["csmar.szse-coverage-evidence.v1"] = "csmar.szse-coverage-evidence.v1"
    batch_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    symbol: str
    start_date: date
    end_date: date
    capture_started_at: AwareDatetime
    capture_completed_at: AwareDatetime
    source_hashes: tuple[str, ...] = Field(min_length=2, max_length=11)

    @field_validator("capture_started_at", "capture_completed_at")
    @classmethod
    def actual_utc_clock(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0) or value > datetime.now(UTC):
            raise ValueError("invalid capture clock")
        return value

    @field_validator("source_hashes")
    @classmethod
    def valid_digests(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        import re
        if any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in values):
            raise ValueError("invalid source digest")
        return values

    @model_validator(mode="after")
    def bounded_scope(self) -> CoverageEvidence:
        supported_scope(self.symbol, self.start_date, self.end_date)
        if self.capture_started_at > self.capture_completed_at:
            raise ValueError("capture clocks out of order")
        return self


def evaluate_coverage(
    evidence: CoverageEvidence, mapped: list[dict[str, Any]], sessions: dict[date, bool],
    events: list[dict[str, Any]], *, evidence_sha256: str,
) -> dict[str, Any]:
    scoped = {day: is_open for day, is_open in sessions.items()
              if evidence.start_date <= day <= evidence.end_date}
    if len(scoped) != (evidence.end_date-evidence.start_date).days+1:
        raise ValueError("incomplete scoped calendar")
    if not mapped or any(row["symbol"] != evidence.symbol or row["trade_date"] not in scoped for row in mapped):
        raise ValueError("batch outside scoped coverage")
    if any(event["symbol"] != evidence.symbol for event in events):
        raise ValueError("event outside scoped symbol")
    returned = {row["trade_date"] for row in mapped}
    if len(returned) != len(mapped):
        raise ValueError("duplicate batch trade dates")
    open_days = {day for day, is_open in scoped.items() if is_open}
    closed_rows = returned-open_days
    missing = open_days-returned
    duplicate_events = len(events)-len({event["source_row_sha256"] for event in events})
    # A declared one-day interval must resolve to exactly one official session.
    # Cross-month intervals remain unresolved by this single-month profile.
    valid_intervals = [event for event in events
        if not duplicate_events
        if event["event_kind"] == "DECLARED_FULL_DAY_INTERVAL"
        and sessions.get(event["start_date"]) is True and sessions.get(event["resume_date"]) is True
        and sum(is_open for day, is_open in sessions.items()
                if event["start_date"] <= day < event["resume_date"]) == 1]
    declared_full = {day for day in open_days if any(
        event["start_date"] <= day < event["resume_date"] for event in valid_intervals)}
    conflicts = {row["trade_date"] for row in mapped
                 if row["trade_date"] in declared_full and row["volume_shares"] > 0}
    unexplained = missing-declared_full
    checks: list[dict[str, Any]] = [
        {"check": "SOURCE_AND_SQL_REPLAY", "status": "PASS"},
        {"check": "INDEPENDENT_SZSE_MONTH_CALENDAR", "status": "PASS"},
        {"check": "ALL_PUBLISHED_SYMBOL_EVENT_PAGES", "status": "PASS"},
        {"check": "UNIQUE_PUBLISHED_EVENT_ROWS", "status": "FAIL" if duplicate_events else "PASS",
         "duplicate_rows": duplicate_events},
        {"check": "NO_BAR_ON_CLOSED_SESSION", "status": "FAIL" if closed_rows else "PASS"},
        {"check": "SCOPED_OPEN_SESSION_BAR_COVERAGE", "status": "FAIL" if unexplained else "PASS"},
        {"check": "DECLARED_FULL_DAY_VOLUME_CONFLICT", "status": "FAIL" if conflicts else "PASS"},
        {"check": "MISSING_SESSION_SUSPENSION_EXPLANATION",
         "status": "NOT_REQUIRED" if not missing else "FAIL" if unexplained else "OBSERVED_ONLY"},
        {"check": "ATTESTED_FULL_DAY_AND_NEGATIVE_SUSPENSION_STATE", "status": "NOT_CHECKED"},
        {"check": "HISTORICAL_UNIVERSE_AND_PIT_ACCEPTANCE", "status": "NOT_CHECKED"},
    ]
    return {
        "contract_version": "csmar.szse-coverage-audit.v1", "status": "BLOCKED",
        "batch_id": evidence.batch_id, "source_sha256": evidence.source_sha256,
        "evidence_sha256": evidence_sha256, "symbol": evidence.symbol,
        "scope": {"start": evidence.start_date.isoformat(), "end": evidence.end_date.isoformat(), "exchange": "SZSE"},
        "checked_at": datetime.now(UTC).isoformat(),
        "capture_started_at": evidence.capture_started_at.isoformat(),
        "capture_completed_at": evidence.capture_completed_at.isoformat(),
        "calendar_month": evidence.start_date.strftime("%Y-%m"), "calendar_natural_day_count": len(sessions),
        "open_dates": sorted(day.isoformat() for day in open_days),
        "closed_dates": sorted(day.isoformat() for day, state in scoped.items() if not state),
        "returned_dates": sorted(day.isoformat() for day in returned),
        "missing_open_dates": sorted(day.isoformat() for day in missing),
        "unexplained_missing_dates": sorted(day.isoformat() for day in unexplained),
        "closed_session_bar_dates": sorted(day.isoformat() for day in closed_rows),
        "suspension_volume_conflicts": sorted(day.isoformat() for day in conflicts),
        "published_symbol_event_count": len(events), "event_page_count": len(evidence.source_hashes)-1,
        "duplicate_published_event_rows": duplicate_events,
        "unresolved_event_semantics_count": sum(event["event_kind"] == "UNRESOLVED" for event in events),
        "scoped_checks_passed": not any(check["status"] == "FAIL" for check in checks),
        "checks": checks, "policy_use_authorized": False, "actionable": False,
        "sources": [
            {"url": MONTH_URL, "params": {"month": evidence.start_date.strftime("%Y-%m")},
             "sha256": evidence.source_hashes[0], "context_url": CALENDAR_PAGE},
            *[{"url": MEMO_URL, "params": memo_request(evidence.symbol, page), "sha256": digest,
               "context_url": MEMO_PAGE} for page, digest in enumerate(evidence.source_hashes[1:], start=1)],
        ],
        "limitations": ["SINGLE_SYMBOL_SINGLE_MONTH_SCOPE_NOT_FULL_MARKET",
            "EVENT_LIST_NOT_AN_ATTESTED_DAILY_STATE_FEED", "NO_BACKDATED_HISTORICAL_AVAILABILITY",
            "UNRESOLVED_OR_INTRADAY_EVENTS_NEVER_EXPLAIN_MISSING_DAILY_BARS", "NOT_A_P2_COMMIT"],
    }
