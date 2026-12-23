"""Acquire and replay an explicitly dated observation window for single-stock research."""

from __future__ import annotations

import calendar
import json
import math
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.providers.diagnosis_panel import (
    BAR,
    ENDPOINTS,
    LATEST,
    STATUS,
    fetch,
)
from ashare_decision_engine.data.providers.public_universe import CALENDAR_ENDPOINTS
from ashare_decision_engine.data.quote_review import check_eod, is_monthly_stock
from ashare_decision_engine.data.research_review import validate_projection
from ashare_decision_engine.orchestration.quote_race import SOURCE_ERRORS, QuoteAttempt, race_quotes
from ashare_decision_engine.reporting.diagnosis_batch import already_projected, projection
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import resolve_existing_root

VERSION = "diagnosis-panel.v1"
OBS = "diagnosis-observations"
PANELS = "diagnosis-panels"
SHANGHAI = ZoneInfo("Asia/Shanghai")
WINDOW = 61
WORKERS = 3
BUDGET = 210
type Notice = Callable[[Row], None]


@dataclass(frozen=True)
class PanelWindow:
    """Fully checked sessions and evidence clocks, without retaining every price."""

    digest: str
    day: str
    days: list[str]
    clocks: list[Row]
    observed: str


@dataclass(frozen=True)
class Panel(PanelWindow):
    prices: dict[str, dict[str, list[Any]]]
    names: dict[str, list[str]]
    rates: dict[str, dict[str, str]]


def last_cutoff(now: datetime) -> date:
    if now.utcoffset() is None:
        raise ValueError("explicit observation clock required")
    local = now.astimezone(SHANGHAI)
    return local.date() - timedelta(days=int(local.time() < time(15, 30)))


def _months(until: date) -> Iterable[date]:
    month = until.replace(day=1)
    for _ in range(5):
        yield month
        month = (month - timedelta(days=1)).replace(day=1)


def _calendar(month: date, values: dict[str, str]) -> None:
    days = {
        month.replace(day=i + 1).isoformat()
        for i in range(calendar.monthrange(month.year, month.month)[1])
    }
    if set(values) != days or not set(values.values()) <= {"0", "1"}:
        raise ValueError("calendar scope mismatch")


def _sessions(entries: list[Row], until: date) -> list[str]:
    sessions: list[str] = []
    expected: set[tuple[str, str]] = set()
    for month in _months(until):
        key = month.isoformat()
        expected.update((p, key) for p in CALENDAR_ENDPOINTS)
        pair = [e for e in entries if e["day"] == key]
        if (
            {a["provider"] for a in pair} != set(CALENDAR_ENDPOINTS)
            or len(pair) != 2
            or any(a["error"] for a in pair)
        ):
            return []
        for a in pair:
            _calendar(month, a["values"])
        days = pair[0]["values"]
        if days != pair[1]["values"]:
            return []
        sessions.extend(d for d, flag in days.items() if d <= until.isoformat() and flag == "1")
        if len(sessions) >= WINDOW:
            if expected != {(r["provider"], r["day"]) for r in entries}:
                raise ValueError("unexpected calendar")
            return sorted(sessions)[-WINDOW:]
    return []


def _plan(days: list[str]) -> list[tuple[str, str]]:
    return [
        (LATEST, days[-1]),
        (STATUS, days[-1]),
        ("chinabond", days[-1]),
        ("us_treasury", days[-2]),
        ("chinabond", days[-6]),
        *((BAR, d) for d in reversed(days[:-1])),
    ]


def _record(attempt: QuoteAttempt, day: date) -> Row:
    return dict(
        provider=attempt.provider,
        endpoint=ENDPOINTS[attempt.provider],
        day=day.isoformat(),
        started=attempt.started_at.isoformat(),
        observed=attempt.observed_at.isoformat(),
        error=attempt.error,
        values=attempt.values,
        policy_use_authorized=False,
    )


def _collect(source: str, day: str, deadline: float) -> Row:
    duration = min(120 if source == STATUS else 18, deadline - monotonic())
    when = date.fromisoformat(day)
    if duration <= 0:
        now = datetime.now(UTC)
        return _record(QuoteAttempt(source, now, now, 0, {}, "TIMEOUT"), when)
    (attempt,) = race_quotes((source,), "", when, timeout_seconds=duration, fetch=fetch)
    return _record(attempt, when)


def _keys(item: Row) -> tuple[str, str]:
    return item["provider"], item["day"]


def _note(entry: Row, sha: str) -> Row:
    return {
        **{k: entry[k] for k in ("provider", "endpoint", "day", "started", "observed", "error")},
        "count": len(entry["values"]),
        "sha": sha,
    }


_RATES = {"chinabond", "us_treasury"}


def _from_window(row: Row, day: str) -> Row:
    return dict(
        provider=row["provider"],
        endpoint=row["endpoint"],
        day=day,
        started=row["started"],
        observed=row["observed"],
        error=None,
        values=row["values"][day],
        rateWindow=row["sha"],
        policy_use_authorized=False,
    )


def _recover_rate(reports: Path, failure: Row, before: datetime) -> Row | None:
    """Only use existing official values for the precise requested fixing date."""
    source, day = _keys(failure)
    if source not in _RATES or not failure["error"]:
        return None
    candidates = {}
    for path in (reports / PANELS).glob("*.json"):
        prior = read_report(reports, PANELS, path.stem)
        if prior["version"] != VERSION or _clock(prior["observed"]) > before:
            continue
        for note in prior["attempts"]:
            if _keys(note) != (source, day) or note["error"] or note.get("fallback"):
                continue
            row = read_report(reports, OBS, note["sha"])
            if note != _note(row, note["sha"]) or row["endpoint"] != ENDPOINTS[source]:
                raise ValueError("invalid rate observation")
            when = _clock(row["started"])
            if not when <= _clock(row["observed"]) <= before:
                raise ValueError("invalid cached rate time")
            validate_projection(source, row["values"], date.fromisoformat(day), when)
            candidates[note["sha"]] = (note, row["values"])
    from ashare_decision_engine.orchestration import diagnosis_rate_history as windows

    for p in sorted((reports / windows.GROUP).glob("*.json")):
        cached = windows.load(reports, p.stem)
        if (
            cached["provider"] != source
            or day not in cached["values"]
            or _clock(cached["observed"]) > before
        ):
            continue
        projected = _from_window(cached, day)
        digest = save_receipt(reports, OBS, projected).stem
        candidates[digest] = (_note(projected, digest), projected["values"])
    if not candidates:
        return None
    best, fields = max(candidates.values(), key=lambda item: _clock(item[0]["observed"]))
    if any(values != fields for _, values in candidates.values()):
        return None
    return {**best, "fallback": failure}


def _check_failure(
    reports: Path, note: Row, start: datetime, end: datetime, *, live_table: bool = False
) -> None:
    failure = note["fallback"]
    row = read_report(reports, OBS, failure["sha"])
    if (
        failure != _note(row, failure["sha"])
        or _keys(failure) != _keys(note)
        or failure["provider"] not in _RATES
        or row["endpoint"] != ENDPOINTS[row["provider"]]
        or row["error"] not in SOURCE_ERRORS
        or row["values"] != {}
        or note["error"] is not None
        or not start <= _clock(row["started"]) <= _clock(row["observed"]) <= end
        or not (
            _clock(note["observed"]) <= start
            or (
                live_table
                and _clock(row["observed"])
                <= _clock(note["started"])
                <= _clock(note["observed"])
                <= end
            )
        )
    ):
        raise ValueError("unverified rate fallback")


def capture(
    reports: Path,
    *,
    until: date | None = None,
    previous: str | None = None,
    emit: Notice = lambda r: None,
) -> str:
    """Resolve the last completed session on or before until. Reuse pinned bars or exact dated official rates on failure."""
    start = datetime.now(UTC)
    until = until or last_cutoff(start)
    check_eod(until, start)
    previous_bars: dict[str, Row] = {}
    if previous:
        prior = load_panel(reports, previous)
        previous_bars = {
            a["day"]: a for a in prior.clocks if a["provider"] == BAR and not a["error"]
        }
    reports.parent.mkdir(exist_ok=True, parents=True)
    root = resolve_existing_root(reports.parent)
    folder = reports.name
    entries: list[Row] = []
    notices: list[Row] = []
    days: list[str] = []
    emit(
        {"stage": "STARTED", "providers": ENDPOINTS, "through": until.isoformat(), "budget": BUDGET}
    )
    deadline = monotonic() + BUDGET

    def register(entry: Row) -> None:
        ref = save_receipt(root, f"{folder}/{OBS}", entry).stem
        notices.append(_note(entry, ref))
        valid = entry["error"] is None
        emit({"stage": "PREVIEW" if valid else "FAILED", "provisional": valid, **notices[-1]})

    for month in _months(until):
        for a in race_quotes(tuple(CALENDAR_ENDPOINTS), "", month, timeout_seconds=12, fetch=fetch):
            entry = _record(a, month)
            register(entry)
            entries.append(entry)
        days = _sessions(entries, until)
        if (
            days
            or any(e["error"] for e in entries)
            or entries[-1]["values"] != entries[-2]["values"]
        ):
            break
    if days:
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            jobs = []
            for source, day in _plan(days):
                if source == BAR and day in previous_bars:
                    notices.append(previous_bars[day])
                    emit({"stage": "CACHED", **notices[-1]})
                else:
                    jobs.append(pool.submit(_collect, source, day, deadline))
            for job in as_completed(jobs):
                register(job.result())
                failure = notices[-1]
                recovered = _recover_rate(reports, failure, start)
                if (
                    recovered is None
                    and failure["error"]
                    and _keys(failure) == ("chinabond", days[-1])
                    and deadline - monotonic() >= 12
                ):
                    from ashare_decision_engine.orchestration import (
                        diagnosis_rate_history as windows,
                    )

                    publication = windows.try_publication(reports, days[-1], emit)
                    if publication:
                        recovered = _recover_rate(reports, failure, _clock(publication["observed"]))
                        if recovered and _clock(recovered["observed"]) > start:
                            projected = read_report(reports, OBS, recovered["sha"])
                            if projected.get("rateWindow") != publication["sha"]:
                                recovered = None
                if recovered:
                    notices[-1] = recovered
                    emit({"stage": "RECOVERED", **recovered})
    manifest = dict(
        version=VERSION,
        through=until.isoformat(),
        started=start.isoformat(),
        observed=datetime.now(UTC).isoformat(),
        days=days,
        attempts=sorted(notices, key=_keys),
        policy_use_authorized=False,
    )
    sha = save_receipt(root, f"{folder}/{PANELS}", manifest).stem
    emit(
        {
            "stage": "FINAL",
            "panel": sha,
            "day": days[-1] if days else None,
            "errors": [_keys(i) for i in notices if i["error"]],
            "recovered": [_keys(i) for i in notices if "fallback" in i],
        }
    )
    return sha


def _clock(text: str) -> datetime:
    t = datetime.fromisoformat(text)
    if t.utcoffset() is None or t > datetime.now(UTC):
        raise ValueError("invalid market observation clock")
    return t


def _valid_name(value: object) -> bool:
    return isinstance(value, str) and value.isprintable() and 1 <= len(value) <= 32


def _decode(source: str, fields: Row) -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {}
    for sym, s in fields.items():
        if not is_monthly_stock(sym) or len(s) > 512:
            raise ValueError("invalid observation security")
        row = json.loads(s)
        if not isinstance(row, list) or len(row) != {LATEST: 6, BAR: 2, STATUS: 2}[source]:
            raise ValueError("invalid daily record")
        if source == STATUS:
            if not _valid_name(row[0]) or row[1] not in ("0", "1"):
                raise ValueError("invalid issuer status")
        else:
            if source == LATEST and not _valid_name(row[5]):
                raise ValueError("invalid issuer label")
            for i, v in enumerate(row[:5]):
                if v is None:
                    continue
                if not isinstance(v, str) or not math.isfinite(float(v)) or abs(float(v)) > 10**18:
                    raise ValueError("non-finite observation")
                if (i in (0, 4) and float(v) <= 0) or (i == 1 and not -100 < float(v) < 10000):
                    raise ValueError("daily record outside range")
        result[sym] = row
    return result


def _verified_fields(source: str, receipt: str, fields: Row) -> Row:
    # The entire receipt's hash and binding were checked before decoding. Adjacent panels
    # usually contain 60 of the very same sessions. Return a fresh table for every caller.
    return projection(("panel-fields", source, receipt), lambda: _decode(source, fields))


def load_panel(reports: Path, digest: str) -> Panel:
    panel = _panel(reports, digest, window_only=False)
    if not isinstance(panel, Panel):
        raise ValueError("expected full market panel")
    return panel


def panel_window(reports: Path, digest: str) -> PanelWindow:
    """Recheck sources and calendars even when only continuity metadata will be used."""
    return _panel(reports, digest, window_only=True)


def _panel(reports: Path, digest: str, *, window_only: bool) -> PanelWindow:
    data = read_report(reports, PANELS, digest)
    start, end = _clock(data["started"]), _clock(data["observed"])
    through = date.fromisoformat(data["through"])
    check_eod(through, start)
    if data["version"] != VERSION or start > end or not data["days"]:
        raise ValueError("two matching trading calendars required")
    calendars = []
    prices = {}
    priced: set[str] = set()
    names: dict[str, list[str]] = {}
    rates: dict[str, dict[str, str]] = {}
    seen: set[tuple[str, str]] = set()
    for note in data["attempts"]:
        record = read_report(reports, OBS, note["sha"])
        source, day = _keys(record)
        begin, observed = _clock(record["started"]), _clock(record["observed"])
        fields = record["values"]
        expected = _note(record, note["sha"])
        endpoint = ENDPOINTS[source]
        live_table = False
        if "rateWindow" in record:
            from ashare_decision_engine.orchestration import diagnosis_rate_history as windows

            window = windows.load(reports, record["rateWindow"])
            if (
                source not in _RATES
                or day not in window["values"]
                or record != _from_window(window, day)
                or "fallback" not in note
            ):
                raise ValueError("unbound official fixing")
            # The window is independently revalidated, including the URL pair and every tenor.
            endpoint = window["endpoint"]
            live_table = window.get("publication", {}).get("mode") == "DIRECT_PUBLIC_TABLES"
        if "fallback" in note:
            _check_failure(reports, note, start, end, live_table=live_table)
            expected["fallback"] = note["fallback"]
        if (
            note != expected
            or (source, day) in seen
            or record["endpoint"] != endpoint
            or not begin <= observed <= end
            or (begin < start and source != BAR and "fallback" not in note)
            or not isinstance(fields, dict)
            or not all(isinstance(v, str) for v in fields.values())
            or (not fields) != (record["error"] is not None)
            or (record["error"] is not None and record["error"] not in SOURCE_ERRORS)
        ):
            raise ValueError("invalid market observation binding")
        seen.add((source, day))
        if source in CALENDAR_ENDPOINTS:
            calendars.append(record)
            continue
        dt = date.fromisoformat(day)
        check_eod(dt, begin)
        if source in (BAR, LATEST, STATUS):
            if source != STATUS and fields:
                priced.add(day)
            # Always check the original digest and clock above. For a calendar-only reader
            # it is enough to know that these exact rows have already passed _decode.
            if window_only:
                if not already_projected(("panel-fields", source, note["sha"])):
                    _verified_fields(source, note["sha"], fields)
            elif source == STATUS:
                names = _verified_fields(source, note["sha"], fields)
            else:
                prices[day] = _verified_fields(source, note["sha"], fields)
        elif fields:
            validate_projection(source, fields, dt, begin)
            rates[source + day] = fields
    days = _sessions(calendars, through)
    if (
        not days
        or days != data["days"]
        or days[-1] not in priced
        or seen != set(_plan(days)) | {_keys(c) for c in calendars}
    ):
        raise ValueError("session, calendar, or observation mismatch")
    if window_only:
        return PanelWindow(digest, days[-1], days, data["attempts"], data["observed"])
    return Panel(digest, days[-1], days, data["attempts"], data["observed"], prices, names, rates)
