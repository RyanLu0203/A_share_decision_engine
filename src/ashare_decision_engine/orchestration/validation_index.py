"""Capture official index levels and two independent calendar attestations, including failures."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from ashare_decision_engine.data.providers import validation_index as provider
from ashare_decision_engine.data.quote_review import check_eod
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration.diagnosis_market import Panel, _calendar
from ashare_decision_engine.orchestration.quote_race import race_quotes
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt

GROUP = "validation-index"
VERSION = "csi800-tri-calendar.v1"
TIMEOUT = 36


def capture(root: Path, day: date, emit: Callable[[Row], None]) -> str:
    started = datetime.now(UTC)
    check_eod(day, started)
    notes = []
    for a in race_quotes(
        tuple(provider.ENDPOINTS), provider.CODE, day, timeout_seconds=TIMEOUT, fetch=provider.fetch
    ):
        item = dict(
            provider=a.provider,
            endpoint=provider.ENDPOINTS[a.provider],
            started=a.started_at.isoformat(),
            observed=a.observed_at.isoformat(),
            error=a.error,
            count=len(a.values),
            ms=a.elapsed_ms,
        )
        notes.append({**item, "values": a.values})
        emit(
            dict(
                stage="INDEX_PREVIEW",
                symbol=provider.CODE,
                source=item,
                provisional=True,
                value=a.values.get(day.isoformat()),
            )
        )
    record = dict(
        version=VERSION,
        symbol=provider.CODE,
        day=day.isoformat(),
        start=provider.months(day)[-1].isoformat(),
        started=started.isoformat(),
        observed=datetime.now(UTC).isoformat(),
        attempts=notes,
        **PERMISSIONS,
    )
    return save_receipt(root, GROUP, record).stem


def validate(row: Row, panel: Panel, as_of: datetime) -> Row:
    day = date.fromisoformat(panel.day)
    start = datetime.fromisoformat(row["started"])
    end = datetime.fromisoformat(row["observed"])
    check_eod(day, start)
    if (
        row["version"] != VERSION
        or row["symbol"] != provider.CODE
        or row["day"] != panel.day
        or row["start"] != provider.months(day)[-1].isoformat()
        or any(row.get(k) is not False for k in PERMISSIONS)
        or not start <= end <= as_of <= datetime.now(UTC)
        or sorted(r["provider"] for r in row["attempts"]) != sorted(provider.ENDPOINTS)
    ):
        raise ValueError("invalid index scope or clock")
    for r in row["attempts"]:
        if (
            r["endpoint"] != provider.ENDPOINTS[r["provider"]]
            or r["error"] is not None
            or r["count"] != len(r["values"])
            or not start
            <= datetime.fromisoformat(r["started"])
            <= datetime.fromisoformat(r["observed"])
            <= end
        ):
            raise ValueError("missing index or calendar evidence")
    inputs = {r["provider"]: r["values"] for r in row["attempts"]}
    calendar = inputs["szse_calendar"]
    if calendar != inputs["baostock_calendar"]:
        raise ValueError("conflicting trading calendars")
    remaining = set(calendar)
    for month in provider.months(day):
        scope = {d: v for d, v in calendar.items() if d.startswith(month.isoformat()[:7])}
        _calendar(month, scope)
        remaining.difference_update(scope)
    sessions = sorted(k for k, v in calendar.items() if v == "1" and k <= panel.day)
    levels = inputs[provider.SOURCE]
    if (
        remaining
        or not sessions
        or sessions[-1] != panel.day
        or sessions[-len(panel.days) :] != panel.days
        or sorted(levels) != sessions
        or any(not 0 < Decimal(v) < 10**8 for v in levels.values())
    ):
        raise ValueError("CSI 800 TRI and exchange sessions disagree")
    future = sorted(k for k, v in calendar.items() if v == "1" and k > panel.day)
    return dict(
        levels=levels,
        nextSession=future[0] if future else None,
        observed=row["observed"],
        sources=[{k: v for k, v in a.items() if k != "values"} for a in row["attempts"]],
    )


def load(root: Path, key: str, panel: Panel, as_of: datetime) -> Row:
    return validate(read_report(root, GROUP, key), panel, as_of)
