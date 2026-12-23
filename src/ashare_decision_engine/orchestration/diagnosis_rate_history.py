"""Read-only supplements to missing sovereign yields. Never rewrite the historical panel."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from ashare_decision_engine.data.providers import chinabond_publication as chinabond
from ashare_decision_engine.data.providers import public_rates
from ashare_decision_engine.data.research_review import validate_projection
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import diagnosis_curve_archive as archive
from ashare_decision_engine.orchestration.diagnosis_market import _clock
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt

GROUP = "diagnosis-rate-windows"
VERSION = "observed-rate-window.v1"


def _read(provider: str, days: list[str]) -> Row:
    started = datetime.now(UTC).isoformat()
    error = None
    try:
        if provider == "chinabond":
            table = public_rates.chinabond_window(
                date.fromisoformat(days[0]), date.fromisoformat(days[-1])
            )
        else:
            table = {days[0]: public_rates.fetch_rates(provider, "", date.fromisoformat(days[0]))}
        values = {k: table[k] for k in days if k in table}
        for stamp, row in values.items():
            validate_projection(
                provider, row, date.fromisoformat(stamp), datetime.fromisoformat(started)
            )
    except Exception as exc:
        error = "INVALID" if isinstance(exc, (ValueError, TypeError, KeyError)) else "UNAVAILABLE"
        values = {}
    return dict(
        version=VERSION,
        provider=provider,
        endpoint=public_rates.ENDPOINTS[provider],
        started=started,
        observed=datetime.now(UTC).isoformat(),
        days=days,
        values=values,
        error=error,
        **PERMISSIONS,
    )


def publication(
    day: str, pages: list[Row], *, started: datetime, observed: datetime, mode: str
) -> Row:
    """A dated verification, never a claim of seeing the close at publication time."""
    if (
        mode not in ("DIRECT_PUBLIC_TABLES", "RECHECKED_PUBLIC_TABLES")
        or not chinabond.release(day) <= started <= observed <= datetime.now(UTC)
        or not isinstance(pages, list)
        or len(pages) != 2
    ):
        raise ValueError("invalid publication scope or clock")
    for url, page in zip(chinabond.TENORS, pages, strict=True):
        if not isinstance(page, dict) or page.get("endpoint") != url:
            raise ValueError("wrong publication endpoint")
    failed = [p for p in pages if "error" in p]
    values = {}
    error = None
    if failed:
        if mode != "DIRECT_PUBLIC_TABLES" or any(
            set(p) != {"endpoint", "error"} or p["error"] not in ("UNAVAILABLE", "INVALID")
            for p in failed
        ):
            raise ValueError("unexpected publication failure")
        error = "INVALID" if any(p["error"] == "INVALID" for p in failed) else "UNAVAILABLE"
    else:
        try:
            values[day] = chinabond.project(pages, day)
        except ValueError:
            if mode != "DIRECT_PUBLIC_TABLES":
                raise
            error = "INVALID"
    return dict(
        version=VERSION,
        provider="chinabond",
        endpoint=chinabond.CN,
        started=started.isoformat(),
        observed=observed.isoformat(),
        days=[day],
        publication=dict(mode=mode, tables=pages),
        values=values,
        error=error,
        **PERMISSIONS,
    )


def try_publication(reports: Path, day: str, emit: Callable[[Row], None]) -> Row | None:
    """The current table rolls daily. Do not request it for historical gaps."""
    started = datetime.now(UTC)
    if not chinabond.release(day) <= started < chinabond.release(day) + timedelta(days=1):
        return None
    pages = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {pool.submit(chinabond.fetch, url, day): url for url in chinabond.TENORS}
        for job in as_completed(jobs):
            url = jobs[job]
            try:
                page = job.result()
            except Exception as exc:
                page = dict(
                    endpoint=url, error="INVALID" if isinstance(exc, ValueError) else "UNAVAILABLE"
                )
            pages[url] = page
            emit(
                dict(
                    stage="CURVE_PREVIEW" if "error" not in page else "FAILED",
                    provider="chinabond",
                    day=day,
                    source=page,
                    provisional="error" not in page,
                )
            )
    record = publication(
        day,
        [pages[url] for url in chinabond.TENORS],
        started=started,
        observed=datetime.now(UTC),
        mode="DIRECT_PUBLIC_TABLES",
    )
    row = load(reports, save_receipt(reports, GROUP, record).stem)
    emit({"stage": "SUPPLEMENT", "source": row})
    return None if row["error"] else row


def load(reports: Path, sha: str) -> Row:
    record = read_report(reports, GROUP, sha)
    source = record["provider"]
    if "origin" in record and record != {
        "version": VERSION,
        **archive.observation(reports, record["origin"], source),
    }:
        raise ValueError("official fixing did not replay from public source")
    days = record["days"]
    beginning = _clock(record["started"])
    endpoint = public_rates.ENDPOINTS[source]
    if "publication" in record:
        proof = record["publication"]
        if len(days) != 1 or record != publication(
            days[0],
            proof["tables"],
            started=beginning,
            observed=_clock(record["observed"]),
            mode=proof["mode"],
        ):
            raise ValueError("publication does not replay")
        endpoint = chinabond.CN
    if (
        record["version"] != VERSION
        or record["endpoint"] != endpoint
        or not beginning <= _clock(record["observed"])
        or any(record.get(k) is not False for k in PERMISSIONS)
        or not days
        or days != sorted(set(days))
        or (source == "us_treasury" and len(days) != 1)
        or date.fromisoformat(days[-1]) > beginning.date()
        or not set(record["values"]) <= set(days)
        or record["error"] not in (None, "UNAVAILABLE", "INVALID")
        or (record["error"] and record["values"])
    ):
        raise ValueError("rate scope or clock mismatch")
    for day in days:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("noncanonical date")
    for day, row in record["values"].items():
        validate_projection(source, row, date.fromisoformat(day), beginning)
    return {**record, "sha": sha}


def _agree(notes: list[Row], wanted: set[str]) -> Row:
    candidates: Row = {}
    for item in sorted(notes, key=lambda n: n["observed"]):
        for stamp, values in item["values"].items():
            key = f"{item['provider']}@{stamp}"
            if key in wanted:
                candidates.setdefault(key, []).append(
                    dict(sha=item["sha"], observed=item["observed"], values=values)
                )
    result: Row = {}
    for key, rows in candidates.items():
        if all(r["values"] == rows[-1]["values"] for r in rows):
            result[key] = rows[-1]
        else:
            result[key] = {"conflict": [r["sha"] for r in rows]}
    return result


def _result(notes: list[Row], wanted: set[str]) -> Row:
    results = _agree(notes, wanted)
    return dict(
        receipts=sorted(n["sha"] for n in notes),
        observations=results,
        outstanding=sorted(k for k in wanted if k not in results or "conflict" in results[k]),
    )


def verify_checks(
    reports: Path, items: list[Row], before: str, checks: Row, finished: datetime
) -> None:
    wanted = _keys(items, before)
    digests = checks["receipts"]
    notes = [load(reports, sha) for sha in digests]
    if (
        len(set(digests)) != len(notes)
        or _result(notes, wanted) != checks
        or any(
            _clock(n["observed"]) > finished
            or not any(n["provider"] + "@" + d in wanted for d in n["days"])
            for n in notes
        )
    ):
        raise ValueError("invalid supplement index")


def _keys(items: list[Row], before: str) -> set[str]:
    return {
        k
        for r in items
        for k in r.get("failures", [])
        if k.split("@")[0] in public_rates.ENDPOINTS and k.split("@")[1] < before
    }


def supplement(
    reports: Path, items: list[Row], before: str, network: bool, emit: Callable[[Row], None]
) -> Row:
    wanted = _keys(items, before)
    notes = []
    for path in sorted((reports / GROUP).glob("*.json")):
        row = load(reports, path.stem)
        if any(row["provider"] + "@" + s in wanted for s in row["values"]):
            notes.append(row)
    if network:
        origins = {n["sha"] for n in notes}
        for earlier in archive.find(reports, wanted - _agree(notes, wanted).keys()):
            key = save_receipt(reports, GROUP, {"version": VERSION, **earlier}).stem
            if key not in origins:
                row = load(reports, key)
                emit({"stage": "RECOVERED_FIXING", "source": row})
                notes.append(row)
                origins.add(key)
    missing = sorted(wanted - _agree(notes, wanted).keys())
    jobs = [("us_treasury", [k.split("@")[1]]) for k in missing if k.startswith("us_treasury@")]
    cn = [k.split("@")[1] for k in missing if k.startswith("chinabond@")]
    if cn:
        jobs.insert(0, ("chinabond", cn))
    # A bounded batch on each opt-in run. US Treasury releases are separate observations.
    # Repeated runs reuse verified successes and resume the remaining gaps.
    if network and jobs:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for future in as_completed([pool.submit(_read, p, d) for p, d in jobs[:6]]):
                sha = save_receipt(reports, GROUP, future.result()).stem
                entry = load(reports, sha)
                notes.append(entry)
                emit({"stage": "SUPPLEMENT", "source": entry})
    return _result(notes, wanted)
