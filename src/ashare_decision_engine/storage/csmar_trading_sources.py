"""Immutable candidate-source audits; no SQL mutation, P2 promotion or backdating."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.csmar_status import SessionStatusEvidence
from ashare_decision_engine.data.csmar_trading_sources import (
    DAILY_FIELDS,
    EVENT_FIELDS,
    compare_trading_sources,
    query_rows,
)
from ashare_decision_engine.data.providers.csmar_status import replay
from ashare_decision_engine.data.providers.szse_coverage import parse_month
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.csmar_contract import _folder, _write, load_batch
from ashare_decision_engine.storage.csmar_coverage import batch_scope
from ashare_decision_engine.storage.csmar_status import _hashed
from ashare_decision_engine.storage.csmar_suspension_samples import audit_batch


def _probe(root: Path, digest: str) -> tuple[dict[str, Any], datetime]:
    raw = _hashed(root, "candidate-probe", digest)
    value = json.loads(raw)
    if (not isinstance(value, dict) or canonical_json_bytes(value) != raw or set(value) != {
        "format", "request", "count", "response", "capture_started_at", "capture_completed_at",
    }):
        raise ValueError("candidate probe envelope differs")
    started, completed = (datetime.fromisoformat(value[key])
                          for key in ("capture_started_at", "capture_completed_at"))
    if (started.utcoffset() != timedelta(0) or completed.utcoffset() != timedelta(0)
        or started > completed or completed > datetime.now(UTC)):
        raise ValueError("candidate capture clocks invalid")
    return value, completed


def audit_trading_sources(
    connection: Any, root: Path, session_evidence_sha: str, daily_probe_sha: str, event_probe_sha: str,
) -> dict[str, Any]:
    evidence = SessionStatusEvidence.model_validate_json(
        _hashed(root, "session-status-evidence", session_evidence_sha, 262_144),
    )
    original = audit_batch(connection, root, evidence.batch_id, session_evidence_sha)
    batch, _ = load_batch(connection, evidence.batch_id)
    symbol, start, end = batch_scope(batch)
    legacy_probe = json.loads(_hashed(root, "suspension-probe", evidence.probe_sha256))
    states, _ = replay(legacy_probe["snapshot"], symbol, start, end)
    sessions = parse_month(_hashed(root, "szse-source", evidence.calendar_sha256, 1_048_576), start.strftime("%Y-%m"))
    daily_probe, daily_clock = _probe(root, daily_probe_sha)
    event_probe, event_clock = _probe(root, event_probe_sha)
    if end >= daily_clock.astimezone(ZoneInfo("Asia/Shanghai")).date():
        raise ValueError("upgraded probe is not completed past-session data")
    daily = query_rows(daily_probe, table="TRDNEW_Dalyr", fields=DAILY_FIELDS,
                       symbol=symbol, start=start, end=end, maximum=31)
    history_end = event_clock.astimezone(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)
    events = query_rows(event_probe, table="TSR_Stkstat", fields=EVENT_FIELDS,
                        symbol=symbol, start=date(1997, 3, 3), end=history_end, maximum=200)
    if any(not date(1997, 3, 3) <= date.fromisoformat(row["Annctime"]) <= history_end for row in events):
        raise ValueError("event announcement outside vendor-history query")
    result = compare_trading_sources(states, daily, events, sessions, start, end)
    report = {
        "contract_version": "csmar.upgraded-trading-source-audit.v1",
        "status": "SCOPED_SOURCE_VALIDATED" if result["source_checks_passed"] else "BLOCKED",
        "scope": {"symbol": symbol, "start": start.isoformat(), "end": end.isoformat()},
        "checked_at": datetime.now(UTC).isoformat(),
        "available_at": max(evidence.capture_completed_at, daily_clock, event_clock,
                            datetime.fromisoformat(batch["observed_at"])).isoformat(),
        "session_evidence_sha256": session_evidence_sha,
        "original_session_audit_sha256": original["audit_sha256"],
        "upgraded_daily_probe_sha256": daily_probe_sha, "dated_event_probe_sha256": event_probe_sha,
        "event_history_start": "1997-03-03", "event_history_end": history_end.isoformat(),
        "original_legacy_batch_id": evidence.batch_id, "original_legacy_source_sha256": batch["source_sha256"],
        "comparison": result, "source_family": "TRDNEW_Dalyr_AND_TSR_Stkstat",
        "original_legacy_amount_mismatch_reinterpreted": False,
        "end_to_end_acceptance": "BLOCKED",
        "remaining_gates": ["HISTORICAL_UNIVERSE_AND_MEMBERSHIP", "FULL_MARKET_COVERAGE",
                            "INDEPENDENT_EVENT_POPULATION_COVERAGE",
                            "PIT_SOURCE_ACCEPTANCE_AND_P2_COMMIT", "CORPORATE_ACTION_ACCOUNTING",
                            "P3_CLOSURE_AND_PAPER_RUN_EVIDENCE"],
        "historical_pit_authorized": False, "policy_use_authorized": False,
        "actionable": False, "execution_authorized": False,
    }
    raw = canonical_json_bytes(report)
    digest = hashlib.sha256(raw).hexdigest()
    _write(_folder(root), f"upgraded-source-audit-{digest}.json", raw)
    return {**report, "audit_sha256": digest}
