"""Annual enterprise valuation observations. A provider has four projections, one provenance."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.providers import enterprise_statements as src
from ashare_decision_engine.data.quote_review import check_eod
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration.quote_race import SOURCE_ERRORS, race_quotes
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt

GROUP = "diagnosis-enterprise"
TABLES = "enterprise-statements"
VERSION = "observed-enterprise.v1"
ZONE = ZoneInfo("Asia/Shanghai")
TTL = 31


def _note(row: Row, sha: str) -> Row:
    return dict(
        sha=sha,
        rows=len(row["values"]),
        **{k: row[k] for k in ("job", "table", "endpoint", "started", "observed", "error")},
    )


def book(reports: Path, digest: str, period: date) -> tuple[Row, Row]:
    manifest = read_report(reports, GROUP, digest)
    notes = manifest["sources"]
    started = datetime.fromisoformat(manifest["started"])
    observed = datetime.fromisoformat(manifest["observed"])
    check_eod(period, started)
    if (
        manifest["version"] != VERSION
        or manifest["period"] != period.isoformat()
        or [n["job"] for n in notes] != sorted(src.TABLES)
        or any(manifest.get(k) is not False for k in PERMISSIONS)
        or not started <= observed <= datetime.now(UTC)
    ):
        raise ValueError("invalid enterprise receipt")
    result: Row = {}
    for note in notes:
        row = read_report(reports, TABLES, note["sha"])
        key = row["job"]
        t = datetime.fromisoformat(row["started"])
        end = datetime.fromisoformat(row["observed"])
        if (
            _note(row, note["sha"]) != note
            or row["endpoint"] != src.ENDPOINT
            or row["table"] != src.TABLES[key]
            or row["version"] != VERSION
            or row["period"] != period.isoformat()
            or not t <= end <= observed
            or (started - t).days > TTL
            or any(row.get(k) is not False for k in PERMISSIONS)
            or (row["error"] is not None and (row["error"] not in SOURCE_ERRORS or row["values"]))
        ):
            raise ValueError("inconsistent annual table")
        check_eod(period, t)
        result[key] = {} if row["error"] else src.decode(key, period, row["values"])
    return manifest, result


def collect(
    reports: Path,
    period: date,
    *,
    previous: str | None = None,
    emit: Callable[[Row], None] = lambda x: None,
) -> str:
    """Restatements are re-checked monthly. Failed fields neither become zero nor stop other tables."""
    start = datetime.now(UTC)
    check_eod(period, start)
    if (period.month, period.day) != (12, 31):
        raise ValueError("annual period required")
    notes: list[Row] = []
    if previous:
        prior, _ = book(reports, previous, period)
        for row in prior["sources"]:
            age = start - datetime.fromisoformat(row["started"])
            if not row["error"] and 0 <= age.days < TTL:
                notes.append(row)
                emit({"stage": "CACHED", **row})
        if len(notes) == len(src.TABLES):
            return previous
    jobs = tuple(sorted(set(src.TABLES) - {n["job"] for n in notes}))
    for a in race_quotes(jobs, "", period, timeout_seconds=175, fetch=src.fetch):
        job = a.provider
        error = a.error
        values = a.values
        if not error:
            try:
                src.decode(job, period, values)
            except (KeyError, TypeError, ValueError, ArithmeticError):
                error, values = "INVALID_VALUES", {}
        row = dict(
            version=VERSION,
            job=job,
            table=src.TABLES[job],
            endpoint=src.ENDPOINT,
            period=period.isoformat(),
            started=a.started_at.isoformat(),
            observed=a.observed_at.isoformat(),
            error=error,
            values=values,
            **PERMISSIONS,
        )
        note = _note(row, save_receipt(reports, TABLES, row).stem)
        notes.append(note)
        emit(dict(stage="FAILED" if error else "PREVIEW", provisional=not error, **note))
    payload = dict(
        version=VERSION,
        period=period.isoformat(),
        started=start.isoformat(),
        observed=datetime.now(UTC).isoformat(),
        sources=sorted(notes, key=lambda n: n["job"]),
        **PERMISSIONS,
    )
    sha = save_receipt(reports, GROUP, payload).stem
    book(reports, sha, period)
    emit(dict(stage="FINAL", enterprise=sha, errors=[n["job"] for n in notes if n["error"]]))
    return sha


def load(reports: Path, data: Row, digest: str) -> Row:
    from ashare_decision_engine.features.diagnosis_enterprise import panel

    if data["sample"]:
        raise ValueError("cannot value a sample with public data")
    period = date.fromisoformat(data["period"])
    day = date.fromisoformat(data["center"]["market"]["day"])
    manifest, rows = book(reports, digest, period)
    values = panel(data["stocks"], data["center"]["rows"], rows, period, day)
    return {**manifest, "sha": digest, **values}


def latest(reports: Path, period: date) -> str | None:
    choices = []
    for path in (reports / GROUP).glob("*.json"):
        item = read_report(reports, GROUP, path.stem)
        if item["period"] == period.isoformat():
            choices.append((datetime.fromisoformat(item["observed"]), path.stem))
    if not choices:
        return None
    return max(choices)[1]


def current(reports: Path, data: Row, network: bool, emit: Callable[[Row], None]) -> Row | None:
    """Reuse fresh same-period records, exposing unavailable tables and their actual clocks."""
    period = date.fromisoformat(data["period"])
    prior = latest(reports, period)
    if not network and not prior:
        return None
    digest = collect(reports, period, previous=prior, emit=emit) if network else prior
    if not digest:
        return None
    return load(reports, data, digest)
