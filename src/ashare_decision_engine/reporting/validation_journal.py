"""Append-only research receipts. Session pointers are write-once even across two processes."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from ashare_decision_engine.backtest.validation_plan import PROTOCOL, VERSION, deadline
from ashare_decision_engine.data.quote_review import check_eod
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    strict_json_object,
)

GROUP = "validation-journal"
EVENTS = "validation-checkpoints"
RUNS = "validation-runs"
CLOSED = "validation-months"


def _folder(reports: Path, seed: str) -> Path:
    require_sha256(seed, field_name="public source")
    return reports / GROUP / seed


def previous_signal(items: list[Row]) -> Row | None:
    return next((r["data"] for r in reversed(items) if r["kind"] == "SIGNAL"), None)


def _check(items: list[Row], seed: str, row: Row, now: datetime) -> None:
    last = items[-1] if items else None
    payload = row["data"]
    at = datetime.fromisoformat(row["asOf"])
    day = date.fromisoformat(payload["day"])
    check_eod(day, at)
    if (
        payload["day"] != day.isoformat()
        or at > now
        or row["version"] != VERSION
        or row["seed"] != seed
        or row["asOf"] != payload["asOf"]
        or row["protocol"] != PROTOCOL
        or row["position"] != len(items) + 1
        or row["previous"] != (last["sha"] if last else None)
        or any(row.get(k) is not False for k in PERMISSIONS)
        or (last and at < datetime.fromisoformat(last["asOf"]))
    ):
        raise ValueError("changed validation history, scope or clock")
    if row["kind"] == "SIGNAL":
        when = payload["nextSession"] or (day + timedelta(days=1)).isoformat()
        if at >= deadline(when) or (
            last and (last["kind"] != "CLOSE" or last["data"]["day"] != payload["day"])
        ):
            raise ValueError("unsettled, duplicate or retrospective signal")
    elif row["kind"] == "CLOSE":
        if not last:
            raise ValueError("cannot settle before inception")
        first = last["data"]["day"]
        dates = payload["sessions"]
        if (
            dates != sorted(set(dates))
            or not dates
            or dates[0] <= first
            or dates[-1] != payload["day"]
            or sorted(payload["bars"]) != dates
            or payload["from"] != first
            or any(date.fromisoformat(d).isoformat() != d for d in dates)
        ):
            raise ValueError("overlapping or incomplete settlement")
        if last["kind"] == "SIGNAL":
            expected = last["data"]["nextSession"]
            if (expected and expected != dates[0]) or datetime.fromisoformat(
                last["asOf"]
            ) >= deadline(dates[0]):
                raise ValueError("wrong opening session")
        elif payload["news"]:
            raise ValueError("unissued news test")
    else:
        raise ValueError("unknown validation checkpoint")


def load(reports: Path, seed: str) -> list[Row]:
    folder = _folder(reports, seed)
    items: list[Row] = []
    now = datetime.now(UTC)
    for i, path in enumerate(sorted(folder.glob("*.json")), 1):
        if path.name != f"{i:08d}.json":
            raise ValueError("missing or duplicated validation index")
        _, raw = read_regular_file_without_symlinks(path)
        ref = strict_json_object(raw)
        if not isinstance(ref.get("sha"), str):
            raise ValueError("invalid validation reference")
        row = read_report(reports, EVENTS, str(ref["sha"]))
        if ref != {
            "sha": ref["sha"],
            "day": row["data"]["day"],
            "kind": row["kind"],
        } or raw != canonical_json_bytes(ref):
            raise ValueError("mismatched validation pointer")
        _check(items, seed, row, now)
        items.append({**row, "sha": ref["sha"]})
    return items


def append(reports: Path, seed: str, items: list[Row], kind: str, refs: Row, payload: Row) -> Row:
    folder = _folder(reports, seed)
    now = datetime.now(UTC)
    if kind == "SIGNAL":
        first = (
            payload["nextSession"]
            or (date.fromisoformat(payload["day"]) + timedelta(days=1)).isoformat()
        )
        if now >= deadline(first):
            raise ValueError("too late to register a new prospective signal")
    row = dict(
        version=VERSION,
        seed=seed,
        position=len(items) + 1,
        previous=items[-1]["sha"] if items else None,
        kind=kind,
        protocol=PROTOCOL,
        asOf=payload["asOf"],
        inputs=refs,
        data=payload,
        **PERMISSIONS,
    )
    _check(items, seed, row, now)
    if load(reports, seed) != items:
        raise ValueError("concurrent validation update")
    sha = save_receipt(reports, EVENTS, row).stem
    pointer = canonical_json_bytes(dict(sha=sha, day=payload["day"], kind=kind))
    publish_immutable_bytes(
        root=reports, target=folder / f"{len(items) + 1:08d}.json", payload=pointer
    )
    result = {**row, "sha": sha}
    items.append(result)
    return result
