"""Bounded provisional reads and deterministic replay of the quarterly evidence ledger."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from itertools import batched
from pathlib import Path
from time import monotonic

from ashare_decision_engine.data.providers import quarterly_statements as source
from ashare_decision_engine.data.quote_review import check_eod
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.features.quarterly import Book, periods, schedule, snapshot
from ashare_decision_engine.orchestration.quote_race import SOURCE_ERRORS, QuoteAttempt, race_quotes
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt

VERSION = "observed-quarters.v1"
GROUP = "diagnosis-quarters"
TABLES = "diagnosis-statements"
_LIMIT = 180
_WORKERS = 5


def _fetch(job: str, symbol: str, day: date) -> dict[str, str]:
    return source.fetch(*schedule(day)[job])


def _validate(note: Row) -> None:
    if note["version"] != VERSION or any(note.get(k) is not False for k in PERMISSIONS):
        raise ValueError("unexpected quarterly evidence version or authority")


def _meta(entry: Row, sha: str) -> Row:
    return {
        **{k: entry[k] for k in ("job", "endpoint", "table", "started", "observed", "error")},
        "sha": sha,
        "count": len(entry["values"]),
    }


def _read(reports: Path, sha: str, day: date) -> tuple[Row, Book]:
    manifest = read_report(reports, GROUP, sha)
    _validate(manifest)
    jobs = schedule(day)
    begin = datetime.fromisoformat(manifest["started"])
    end = datetime.fromisoformat(manifest["observed"])
    check_eod(day, begin)
    if (
        manifest["day"] != day.isoformat()
        or not begin <= end <= datetime.now(UTC)
        or [note["job"] for note in manifest["sources"]] != sorted(jobs)
    ):
        raise ValueError("quarterly scope, clock or coverage mismatch")
    book: Book = {}
    for note in manifest["sources"]:
        entry = read_report(reports, TABLES, note["sha"])
        _validate(entry)
        kind, period = jobs[note["job"]]
        start = datetime.fromisoformat(entry["started"])
        observed = datetime.fromisoformat(entry["observed"])
        error = entry["error"]
        values = entry["values"]
        if (
            note != _meta(entry, note["sha"])
            or entry["endpoint"] != source.ENDPOINT
            or entry["table"] != source.TABLES[kind]
            or not start <= observed <= end
            or (start < begin and not _reusable(note, day, begin))
            or (error is not None and (error not in SOURCE_ERRORS or values != {}))
        ):
            raise ValueError("invalid quarterly source or clock")
        check_eod(period, start)
        if error is None:
            book[kind, period.isoformat()] = source.parse(kind, period, values)
    return manifest, book


def _reusable(note: Row, day: date, begin: datetime) -> bool:
    """Only reuse older comparison statements, never the current filing season."""
    observed = datetime.fromisoformat(note["observed"])
    return (
        note["error"] is None
        and note["job"] in schedule(day)
        and schedule(day)[note["job"]][1] < min(periods(day))
        and begin - timedelta(days=7) <= observed <= begin
    )


def collect(
    reports: Path,
    day: date,
    *,
    previous: str | None = None,
    emit: Callable[[Row], None] = lambda _: None,
) -> str:
    start = datetime.now(UTC)
    check_eod(day, start)
    jobs = schedule(day)
    pending = list(jobs)
    notes: list[Row] = []
    if previous:
        old_day = date.fromisoformat(read_report(reports, GROUP, previous)["day"])
        if old_day > day:
            raise ValueError("later filing evidence")
        old, _ = _read(reports, previous, old_day)
        for note in old["sources"]:
            if _reusable(note, day, start):
                pending.remove(note["job"])
                notes.append(note)
                emit({"stage": "CACHED", **note})
    deadline = monotonic() + _LIMIT

    def register(a: QuoteAttempt) -> None:
        kind, period = jobs[a.provider]
        error, values = a.error, a.values
        sample: Row = {}
        if not error:
            try:
                parsed = source.parse(kind, period, values)
                symbol = min(parsed)
                sample = {"symbol": symbol, "preview": parsed[symbol]}
            except (TypeError, ValueError, OverflowError, KeyError, ArithmeticError):
                error, values = "INVALID_VALUES", {}
        data = dict(
            version=VERSION,
            job=a.provider,
            endpoint=source.ENDPOINT,
            table=source.TABLES[kind],
            started=a.started_at.isoformat(),
            observed=a.observed_at.isoformat(),
            error=error,
            values=values,
            **PERMISSIONS,
        )
        note = _meta(data, save_receipt(reports, TABLES, data).stem)
        notes.append(note)
        emit(
            {"stage": "FAILED" if error else "PREVIEW", "provisional": not error, **note, **sample}
        )

    for batch in batched(pending, _WORKERS):
        remaining = deadline - monotonic()
        if remaining <= 0:
            now = datetime.now(UTC)
            for job in batch:
                register(QuoteAttempt(job, now, now, 0, {}, "TIMEOUT"))
        else:
            for attempt in race_quotes(
                batch, "", day, timeout_seconds=min(65, remaining), fetch=_fetch
            ):
                register(attempt)
    data = dict(
        version=VERSION,
        day=day.isoformat(),
        started=start.isoformat(),
        observed=datetime.now(UTC).isoformat(),
        sources=sorted(notes, key=lambda n: n["job"]),
        **PERMISSIONS,
    )
    sha = save_receipt(reports, GROUP, data).stem
    emit({"stage": "FINAL", "quarterly": sha, "errors": [n["job"] for n in notes if n["error"]]})
    return sha


def load(reports: Path, sha: str, day: date, stocks: dict[str, Row]) -> Row:
    manifest, book = _read(reports, sha, day)
    return {**manifest, "sha": sha, **snapshot(day, book, stocks)}
