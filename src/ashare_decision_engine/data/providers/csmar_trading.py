"""Observed CSMAR trading projections retaining their complete source closure.

The adapter selects real quotes and expands dated interruptions. Bronze keeps
both that projection and the original queries, dictionaries and exchange calendar;
normalization must independently reproduce the projection before accepting it.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.csmar_trading_sources import (
    DAILY_FIELDS,
    EVENT_FIELDS,
    _clock,
    _day,
    compare_trading_sources,
    query_rows,
)
from ashare_decision_engine.data.providers.csmar_status import replay
from ashare_decision_engine.data.providers.szse_coverage import parse_month

PROFILE = "csmar.observed-trading-projection.v1"
DAILY_SCHEMA = "csmar.TRDNEW_Dalyr.observed-unadjusted.v1"
SUSPENSION_SCHEMA = "csmar.TSR_Stkstat.observed-session-projection.v1"
SUSPENSION_FIELDS = ("Stkcd", "Trddt", "EventId", "State", "StartTime", "EndTime", "Reason")


def canonical_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


def project_sources(
    payload: dict[str, Any], *, dataset: DatasetName, symbol: str, start: date, end: date,
) -> tuple[dict[str, Any], ...]:
    """Replay a bounded, single-month closure; no current identity or PIT inference."""
    if (set(payload) != {"profile", "daily_probe", "event_probe", "legacy_snapshot",
                        "calendar_hex", "closure_observed_at", "source_audit_sha256"}
        or payload["profile"] != PROFILE
        or re.fullmatch(r"(?:00\d{4}|30\d{4})\.SZ", symbol) is None
        or (start.year, start.month) != (end.year, end.month) or not 0 <= (end-start).days <= 30
        or re.fullmatch(r"[0-9a-f]{64}", payload["source_audit_sha256"]) is None):
        raise ValueError("invalid observed CSMAR projection scope")
    observed = datetime.fromisoformat(payload["closure_observed_at"])
    if observed.utcoffset() != timedelta(0) or observed > datetime.now(UTC):
        raise ValueError("invalid CSMAR closure observation")
    for name in ("daily_probe", "event_probe"):
        probe = payload[name]
        began, completed = (datetime.fromisoformat(probe[key]) for key in
                            ("capture_started_at", "capture_completed_at"))
        if (began.utcoffset() != timedelta(0) or completed.utcoffset() != timedelta(0)
            or not began <= completed <= observed):
            raise ValueError("CSMAR source clocks exceed closure observation")
    sessions = parse_month(bytes.fromhex(payload["calendar_hex"]), start.strftime("%Y-%m"))
    daily = query_rows(payload["daily_probe"], table="TRDNEW_Dalyr", fields=DAILY_FIELDS,
                       symbol=symbol, start=start, end=end, maximum=31)
    event_probe = payload["event_probe"]
    history_end = date.fromisoformat(event_probe["request"]["endTime"])
    source_day = datetime.fromisoformat(event_probe["capture_completed_at"]).astimezone(ZoneInfo("Asia/Shanghai")).date()
    if history_end < end or history_end != source_day-timedelta(days=1):
        raise ValueError("CSMAR event query does not cover projection end")
    events = query_rows(event_probe, table="TSR_Stkstat", fields=EVENT_FIELDS, symbol=symbol,
                        start=date(1997, 3, 3), end=history_end, maximum=200)
    if any(not date(1997, 3, 3) <= _day(row["Annctime"]) <= history_end for row in events):
        raise ValueError("CSMAR event announcement outside captured history")
    states, _ = replay(payload["legacy_snapshot"], symbol, start, end)
    comparison = compare_trading_sources(states, daily, events, sessions, start, end)
    if not comparison["source_checks_passed"]:
        raise ValueError("CSMAR trading source comparison failed")
    if dataset is DatasetName.DAILY_BAR:
        return tuple(sorted((row for row in daily if row["Filling"] == "0"),
                            key=lambda row: row["Trddt"]))
    if dataset is not DatasetName.SUSPENSION:
        raise ValueError("unsupported CSMAR observed trading dataset")
    result: list[dict[str, Any]] = []
    for event in events:
        begin = datetime.combine(_day(event["Suspdate"]), _clock(event["Susptime"]))
        resume = datetime.combine(_day(event["Resmdate"]), _clock(event["Resmtime"]))
        event_id = hashlib.sha256(canonical_bytes(event)).hexdigest()
        for day, opened in sorted(sessions.items()):
            if not opened or not start <= day <= end:
                continue
            windows = []
            for opening, closing in ((time(9, 30), time(11, 30)), (time(13), time(15))):
                left, right = max(begin, datetime.combine(day, opening)), min(resume, datetime.combine(day, closing))
                if left < right:
                    windows.append((left, right))
            minutes = sum(int((right-left).total_seconds())//60 for left, right in windows)
            if minutes:
                full_day = minutes == 240
                result.append({"Stkcd": symbol[:6], "Trddt": day.isoformat(), "EventId": event_id,
                               "State": "full_day_suspension" if full_day else "intraday_suspension",
                               "StartTime": None if full_day else windows[0][0].strftime("%H:%M"),
                               "EndTime": None if full_day else windows[-1][1].strftime("%H:%M"),
                               "Reason": event["Reason"]})
            # A mid-session resume is already represented by its interruption window.
            if resume.date() == day and resume.time() == time(9, 30) and begin < resume:
                result.append({"Stkcd": symbol[:6], "Trddt": day.isoformat(), "EventId": event_id,
                               "State": "resumption", "StartTime": None, "EndTime": None,
                               "Reason": event["Reason"]})
    return tuple(sorted(result, key=lambda row: (row["Trddt"], row["State"], row["EventId"])))


def observed_result(
    payload: dict[str, Any], *, dataset: DatasetName, symbol: str, start: date, end: date,
) -> ProviderResult:
    rows = project_sources(payload, dataset=dataset, symbol=symbol, start=start, end=end)
    identity = hashlib.sha256(canonical_bytes({"dataset": dataset.value, "symbol": symbol,
                                               "start": str(start), "end": str(end), "source": payload})).hexdigest()
    request = DataRequest(dataset=dataset, request_id=f"csmar-{identity}", start_date=start,
                          end_date=end, symbols=(symbol,), options=payload)
    return ProviderResult(
        provider="csmar", dataset=dataset, request=request, request_id=f"csmar-{identity}",
        request_fingerprint=request_fingerprint(request),
        observed_at=datetime.fromisoformat(payload["closure_observed_at"]),
        source_columns=DAILY_FIELDS if dataset is DatasetName.DAILY_BAR else SUSPENSION_FIELDS,
        source_schema_version=DAILY_SCHEMA if dataset is DatasetName.DAILY_BAR else SUSPENSION_SCHEMA,
        source_header_evidence=SourceHeaderEvidence.OBSERVED if rows else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION,
        rows=rows, warnings=("BOUNDED_OBSERVED_RESEARCH_SCOPE", "HISTORICAL_PIT_NOT_ATTESTED",
                             "INDEPENDENT_EVENT_POPULATION_NOT_ATTESTED"),
    )
