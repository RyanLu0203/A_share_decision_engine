"""Pinned, read-only report inputs for the portable diagnosis workbench."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]


def archive_chunks(row: Row, *, top: bool = True) -> Iterator[bytes]:
    """The same strict canonical JSON, with one independent value encoded at a time.

    Multi-year workbenches can contain millions of values. Avoid joining one huge Unicode
    object and an overlapping UTF-8 copy. All leaves still use the snapshot serializer.
    """
    if not all(type(k) is str for k in row):
        yield canonical_json_bytes(row)
        return
    yield b"{"
    for index, key in enumerate(sorted(row)):
        if index:
            yield b","
        yield canonical_json_bytes(key)
        yield b":"
        value = row[key]
        if top and key == "center" and isinstance(value, dict):
            yield from archive_chunks(value, top=False)
        else:
            yield canonical_json_bytes(value)
    yield b"}"


def archive_digest(row: Row) -> str:
    digest = hashlib.sha256()
    for segment in archive_chunks(row):
        digest.update(segment)
    return digest.hexdigest()


def verified(path: Path, digest: str) -> bytes:
    require_sha256(digest, field_name="report SHA-256")
    _, raw = read_regular_file_without_symlinks(path)
    if sha256_bytes(raw) != digest:
        raise ValueError(f"report checksum mismatch in {path.parent.name}")
    return raw


def read_report(reports: Path, group: str, digest: str) -> Row:
    require_sha256(digest, field_name=group)
    data = json.loads(verified(reports / group / f"{digest}.json", digest))
    if not isinstance(data, dict) or data.get("policy_use_authorized") is not False:
        raise ValueError(f"expected a research-only {group} report")
    return data


def market_report(reports: Path, digest: str) -> Row:
    market = read_report(reports, "public-research", digest)
    days = market["trading_days"]
    day = date.fromisoformat(market["trade_date"])
    clock = datetime.fromisoformat(market["decision_time"])
    if (
        market.get("kind") != "month"
        or not days
        or sorted(set(days)) != days
        or days[-1] != day.isoformat()
        or len(days) > 31
        or any(date.fromisoformat(d).strftime("%Y-%m") != market["month"] for d in days)
        or clock.tzinfo is None
        or not day <= clock.date() <= datetime.now(UTC).date()
        or not market["main_board"]
        or len(set(market["main_board"])) != len(market["main_board"])
    ):
        raise ValueError("invalid monthly observation scope")
    return market


def publish(reports: Path, group: str, payload: bytes, ext: str) -> Path:
    path = reports / group / f"{sha256_bytes(payload)}.{ext}"
    publish_immutable_bytes(root=reports, target=path, payload=payload)
    return path


def save_receipt(reports: Path, group: str, receipt: Row) -> Path:
    return publish(reports, group, canonical_json_bytes(receipt), "json")
