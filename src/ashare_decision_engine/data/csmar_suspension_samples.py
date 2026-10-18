"""Source-selected positive sample comparisons, never canonical interval creation."""

from __future__ import annotations

from collections import Counter
from datetime import date
from typing import Any

from ashare_decision_engine.data.csmar_status import SessionStatusEvidence
from ashare_decision_engine.data.providers.csmar_status import DailyStateObservation
from ashare_decision_engine.data.providers.szse_coverage import MemoSampleEvent


def compare_sample(evidence: SessionStatusEvidence, rows: list[DailyStateObservation],
                   sessions: dict[date, bool], events: list[MemoSampleEvent]) -> dict[str, Any]:
    counts = Counter(event.source_row_sha256 for event in events)
    if any(counts[digest] != 1 for digest in evidence.event_row_hashes):
        raise ValueError("selected memo event absent or duplicated")
    selected = [event for event in events if event.source_row_sha256 in evidence.event_row_hashes]
    states = {row.day: row for row in rows}
    if not rows or len(states) != len(rows):
        raise ValueError("invalid sample states")
    ordered = sorted(selected, key=lambda event: event.start or event.resume or date.min)
    if evidence.sample_kind == "NOTICE_PAIR":
        if len(ordered) != 2 or (ordered[0].kind, ordered[1].kind) != ("OPENING_SUSPENSION_NOTICE", "OPENING_RESUMPTION_NOTICE"):
            raise ValueError("sample must select an explicit start and resumption notice")
        begin, resume = ordered[0].start, ordered[1].resume
    elif evidence.sample_kind == "ONE_DAY_INTERVAL":
        if len(ordered) != 1 or ordered[0].kind != "ONE_DAY_INTERVAL":
            raise ValueError("sample lacks declared one-day interval")
        begin, resume = ordered[0].start, ordered[0].resume
    else:
        if len(ordered) != 1 or ordered[0].kind != "DECLARED_ONE_HOUR_INTRADAY":
            raise ValueError("sample lacks explicit one-hour intraday memo")
        begin, resume = ordered[0].start, ordered[0].resume
    if begin is None or resume is None or sessions.get(begin) is not True or sessions.get(resume) is not True:
        raise ValueError("sample boundary missing from official open sessions")
    if begin.strftime("%Y-%m") != resume.strftime("%Y-%m") or resume not in states:
        raise ValueError("sample requires same-month calendar and observed resumption boundary")
    if evidence.sample_kind == "INTRADAY_COUNTEREXAMPLE":
        if begin != resume:
            raise ValueError("intraday memo crosses civil dates")
        observed = states[begin]
        match = observed.state == "0" and observed.volume_shares > 0 and observed.amount_cny > 0
        interval_days: set[date] = set()
    else:
        if begin >= resume:
            raise ValueError("invalid half-open sample interval")
        all_days = {day for day, is_open in sessions.items() if is_open and begin <= day < resume}
        if evidence.sample_kind == "ONE_DAY_INTERVAL" and len(all_days) != 1:
            raise ValueError("one-day memo spans more than one official session")
        interval_days = {day for day in all_days if min(states) <= day <= max(states)}
        if not interval_days:
            raise ValueError("sample window does not intersect suspension interval")
        match = all(day in states and states[day].state == "1" and states[day].volume_shares == 0
                    and states[day].amount_cny == 0 for day in interval_days)
        normal = states[resume]
        match = match and normal.state == "0" and normal.volume_shares > 0 and normal.amount_cny > 0
    return {"sample_kind": evidence.sample_kind, "selected_event_row_hashes": list(evidence.event_row_hashes),
            "source_start_date": begin.isoformat(), "source_resume_date": resume.isoformat(),
            "observed_suspension_session_dates": sorted(day.isoformat() for day in interval_days),
            "selected_sample_match": match,
            "normal_state_with_declared_intraday_stop": match if evidence.sample_kind == "INTRADAY_COUNTEREXAMPLE" else None,
            "event_catalog_duplicate_rows": sum(count-1 for count in counts.values()),
            "interpretation": "OBSERVED_COUNTEREXAMPLE" if evidence.sample_kind == "INTRADAY_COUNTEREXAMPLE" else "OBSERVED_INTERVAL_CORROBORATION",
            "canonical_suspension_events_created": False, "historical_availability_attested": False}
