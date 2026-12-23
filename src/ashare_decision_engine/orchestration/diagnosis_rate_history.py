"""Read-only supplements to missing sovereign yields. Never rewrite the historical panel."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from pathlib import Path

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
    if (
        record["version"] != VERSION
        or record["endpoint"] != public_rates.ENDPOINTS[source]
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
