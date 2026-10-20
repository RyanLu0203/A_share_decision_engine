"""Observed daily-state checks; no event invention, historical PIT or P2 promotion."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from ashare_decision_engine.data.csmar_contract import MANUAL_SHA256, MANUAL_URL
from ashare_decision_engine.data.providers.csmar_status import DailyStateObservation


class StatusEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["csmar.daily-state-evidence.v1"] = "csmar.daily-state-evidence.v1"
    batch_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    coverage_evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    manual_sha256: str = MANUAL_SHA256
    capture_started_at: AwareDatetime
    capture_completed_at: AwareDatetime

    @field_validator("manual_sha256")
    @classmethod
    def pinned_manual(cls, value: str) -> str:
        if value != MANUAL_SHA256:
            raise ValueError("status manual version differs")
        return value

    @model_validator(mode="after")
    def actual_clocks(self) -> StatusEvidence:
        if (self.capture_started_at > self.capture_completed_at or self.capture_completed_at > datetime.now(UTC)
            or any(clock.utcoffset() != timedelta(0) for clock in (self.capture_started_at, self.capture_completed_at))):
            raise ValueError("invalid actual UTC status capture clocks")
        return self


class SessionStatusEvidence(BaseModel):
    """Explicit v2 scope; older evidence keeps its civil-day requirement."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["csmar.daily-state-evidence.v2"] = "csmar.daily-state-evidence.v2"
    batch_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    coverage_evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    probe_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    calendar_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    sample_kind: Literal["ONE_DAY_INTERVAL", "NOTICE_PAIR", "INTRADAY_COUNTEREXAMPLE"]
    event_row_hashes: tuple[str, ...] = Field(min_length=1, max_length=2)
    capture_started_at: AwareDatetime
    capture_completed_at: AwareDatetime

    @field_validator("event_row_hashes")
    @classmethod
    def exact_selection(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        import re
        if len(set(values)) != len(values) or any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in values):
            raise ValueError("invalid sample event selection")
        return values

    @model_validator(mode="after")
    def actual_clocks(self) -> SessionStatusEvidence:
        if (self.capture_started_at > self.capture_completed_at or self.capture_completed_at > datetime.now(UTC)
            or any(clock.utcoffset() != timedelta(0) for clock in (self.capture_started_at, self.capture_completed_at))):
            raise ValueError("invalid actual UTC sample clocks")
        return self


def evaluate_status(evidence: StatusEvidence | SessionStatusEvidence, rows: list[DailyStateObservation], types_verified: bool,
                    mapped: list[dict[str, Any]], sessions: dict[date, bool],
                    start: date, end: date) -> dict[str, Any]:
    scoped = {day: state for day, state in sessions.items() if start <= day <= end}
    if len(scoped) != (end-start).days+1 or not rows:
        raise ValueError("incomplete calendar or empty state observations")
    states = {row.day: row for row in rows}
    if len(states) != len(rows) or any(row.day not in scoped for row in rows):
        raise ValueError("invalid state grain")
    bars = {row["trade_date"]: row for row in mapped}
    if len(bars) != len(mapped) or any(row["symbol"] != rows[0].symbol or row["trade_date"] not in scoped for row in mapped):
        raise ValueError("invalid scoped bar grain")
    session_profile = isinstance(evidence, SessionStatusEvidence)
    expected = {day for day, is_open in scoped.items() if is_open} if session_profile else set(scoped)
    absent = expected-set(states)
    calendar_conflicts = {row.day for row in rows if (row.state != "2") != scoped[row.day]}
    measure_conflicts = {row.day for row in rows
        if (row.state == "0" and row.filling != "0")
        or (row.state == "1" and row.filling not in {"0", "1"})
        or (row.state == "2" and row.filling != "2")
        or (row.state != "0" and (row.volume_shares != 0 or row.amount_cny != 0))
        or ((row.volume_shares == 0) != (row.amount_cny == 0))}
    normal = {row.day for row in rows if row.state == "0"}
    suspended = {row.day for row in rows if row.state == "1"}
    missing_bars = normal-set(bars)
    bar_conflicts = {day for day, bar in bars.items() if day not in states
        or states[day].state != "0" or states[day].volume_shares != bar["volume_shares"]
        or states[day].amount_cny != bar["amount_cny"]}
    checks = [
        {"check": "SOURCE_SQL_MANUAL_AND_CALENDAR_REPLAY", "status": "PASS"},
        {"check": "UNIQUE_SCOPED_ROWS_AND_COUNT", "status": "PASS"},
        {"check": "REQUESTED_OPEN_SESSION_STATE_COVERAGE" if session_profile else "REQUESTED_CIVIL_DAY_STATE_COVERAGE", "status": "FAIL" if absent else "PASS"},
        {"check": "INDEPENDENT_CALENDAR_STATE_MATCH", "status": "FAIL" if calendar_conflicts else "PASS"},
        {"check": "STATE_FILLING_AND_MEASURE_CONSISTENCY", "status": "FAIL" if measure_conflicts else "PASS"},
        {"check": "NORMAL_DAY_BAR_AND_UNADJUSTED_MEASURE_MATCH", "status": "FAIL" if missing_bars or bar_conflicts else "PASS"},
        {"check": "LIVE_DICTIONARY_TYPES", "status": "PASS" if types_verified else "UNATTESTED"},
        {"check": "REAL_SUSPENSION_AND_RESUMPTION_SAMPLE", "status": "OBSERVED_ONLY" if suspended else "NOT_CHECKED"},
        {"check": "FULL_DAY_VS_INTRADAY_AND_NEGATIVE_STATE_SEMANTICS", "status": "NOT_CHECKED"},
        {"check": "HISTORICAL_UNIVERSE_PIT_AND_P2_ACCEPTANCE", "status": "NOT_CHECKED"},
    ]
    def dates(days: Iterable[date]) -> list[str]:
        return sorted(day.isoformat() for day in days)
    report = {"contract_version": "csmar.daily-state-audit.v2" if session_profile else "csmar.daily-state-audit.v1", "status": "BLOCKED",
            "batch_id": evidence.batch_id, "symbol": rows[0].symbol,
            "scope": {"start": start.isoformat(), "end": end.isoformat(), "exchange": "SZSE"},
            "checked_at": datetime.now(UTC).isoformat(),
            "observed_at": evidence.capture_completed_at.isoformat(),
            "capture_started_at": evidence.capture_started_at.isoformat(),
            "coverage_evidence_sha256": evidence.coverage_evidence_sha256,
            "snapshot_sha256": evidence.snapshot_sha256,
            "manual": {"url": MANUAL_URL, "sha256": MANUAL_SHA256, "physical_page": 43},
            "row_count": len(rows), "normal_dates": dates(normal),
            "declared_suspended_dates": dates(suspended),
            "closed_dates": dates(row.day for row in rows if row.state == "2"),
            "missing_state_dates": dates(absent), "calendar_conflict_dates": dates(calendar_conflicts),
            "measure_conflict_dates": dates(measure_conflicts), "missing_normal_bar_dates": dates(missing_bars),
            "bar_conflict_dates": dates(bar_conflicts), "checks": checks,
            "scoped_checks_passed": not any(check["status"] == "FAIL" for check in checks),
            "policy_use_authorized": False, "actionable": False,
            "limitations": ["SINGLE_SYMBOL_SINGLE_MONTH_ONLY", "DECODED_API_SNAPSHOT_NOT_WIRE_BYTES",
                "SEQUENTIAL_REQUESTS_NOT_TRANSACTIONAL_SNAPSHOT", "NO_BACKDATED_AVAILABILITY",
                "NORMAL_STATE_NOT_PROOF_OF_NO_INTRADAY_SUSPENSION", "NO_SYNTHESIZED_RESUMPTION_EVENT",
                "NO_FILLED_OR_ADJUSTED_PRICE_IMPORT", "NOT_A_P2_COMMIT"]}
    if session_profile:
        report["unobserved_closed_dates"] = dates(day for day, is_open in scoped.items() if not is_open and day not in states)
        report["closed_day_state_coverage_attested"] = False
        compared = {day for day in bars if day in states and states[day].state == "0"}
        report["volume_mismatch_dates"] = dates(day for day in compared if states[day].volume_shares != bars[day]["volume_shares"])
        report["amount_mismatch_dates"] = dates(day for day in compared if states[day].amount_cny != bars[day]["amount_cny"])
        report["max_absolute_amount_difference_cny"] = str(max(
            (abs(states[day].amount_cny-bars[day]["amount_cny"]) for day in compared), default=0))
    return report
