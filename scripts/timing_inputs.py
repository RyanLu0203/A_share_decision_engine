"""Verify the frozen joint-model experiment and isolate its primary C ledgers."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from collections.abc import Iterator
from datetime import date
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    open_regular_file_without_symlinks,
    read_regular_file_without_symlinks,
    require_sha256,
    strict_json_object,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

type Plans = dict[int, dict[date, list[str]]]
type Ledgers = dict[tuple[int, int], list[dict[str, str]]]
_SLOTS = (5, 8)
_AMOUNTS = ("nav", "cash", "claims", "traded", "fees", "slip")
_CODE = re.compile(r"(?:60|00)[0-9]{4}")
_SCOPE = {
    "policy": "main-board-value-quality.v1",
    "formation_start": "2014-04-30",
    "first_trade": "2014-05-05",
    "as_of": "2024-03-29T15:00:00+08:00",
    "execution": "risk_exit_v2",
    "clock": "review close (Asia/Shanghai) to next session open",
    "capital": 100000.0,
    "benchmark_symbol": "H00906",
    "status": "RESEARCH_ONLY_DEGRADED",
    "development_only": True,
    "point_in_time_certified": False,
    "policy_use_authorized": False,
    "execution_authorized": False,
}


def _selected(
    folder: Path, name: str, files: dict[str, str], columns: set[str]
) -> Iterator[dict[str, str]]:
    _, raw = read_regular_file_without_symlinks(folder / name)
    if sha256_bytes(raw) != files.get(name):
        raise ValueError(f"damaged joint reference {name}")
    table = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    fields = table.fieldnames or []
    if len(fields) != len(set(fields)) or not columns.union({"mode", "model", "slots"}) <= set(
        fields
    ):
        raise ValueError(f"invalid joint columns in {name}")
    for row in table:
        if row["mode"] == "primary" and row["model"] == "C":
            if None in row or None in row.values() or row["slots"] not in ("5", "8"):
                raise ValueError(f"invalid primary C row in {name}")
            yield row


def _holdings(item: Any) -> dict[str, Any]:
    if isinstance(item, str):
        item = strict_json_object(item.encode())
    if not isinstance(item, dict) or any(
        not isinstance(code, str) or not _CODE.fullmatch(code) or type(qty) is not int or qty <= 0
        for code, qty in item.items()
    ):
        raise ValueError("invalid C holdings")
    return item


def _ledgers(folder: Path, files: dict[str, str], plans: Plans) -> Ledgers:
    saved: Ledgers = {(k, cost): [] for k in _SLOTS for cost in (1, 2)}
    columns = {"day", "cost", "holdings", "names", "stale", *_AMOUNTS}
    for row in _selected(folder, "daily.csv", files, columns):
        if row["cost"] not in ("1", "2"):
            raise ValueError("invalid C cost scenario")
        k = int(row["slots"])
        holdings = _holdings(row["holdings"])
        if (
            not 0 <= int(row["stale"]) <= len(holdings) <= k
            or row["names"] != str(len(holdings))
            or any(not math.isfinite(float(row[f])) or float(row[f]) < 0 for f in _AMOUNTS)
            or float(row["nav"]) <= 0
            or float(row["cash"]) + float(row["claims"]) > float(row["nav"]) + 1e-7
        ):
            raise ValueError("invalid C daily mark")
        saved[k, int(row["cost"])].append(row)
    days = [date.fromisoformat(r["day"]) for r in saved[5, 1]]
    if (
        len(days) != 2413
        or days != sorted(set(days))
        or days[0].isoformat() != _SCOPE["first_trade"]
        or days[-1] != date(2024, 3, 29)
        or any(d.weekday() >= 5 for d in days)
    ):
        raise ValueError("invalid C session calendar")
    for ledger in saved.values():
        if len(ledger) != len(days) or any(
            r["day"] != d.isoformat() for d, r in zip(days, ledger, strict=True)
        ):
            raise ValueError("unaligned C session calendar")
    reviews = [date(2014, 4, 30), *(a for a, b in pairwise(days) if a.month != b.month)]
    if (
        len(reviews) != 119
        or reviews[-1] != date(2024, 2, 29)
        or any(list(plan) != reviews for plan in plans.values())
    ):
        raise ValueError("C targets must match each previous month-end close")
    return saved


def load_reference(folder: Path, database: Path) -> tuple[Plans, Ledgers, dict[str, Any]]:
    """Consume only C targets and the T0 comparison ledgers. Never fetch data."""
    require_sha256(folder.name, field_name="joint report")
    _, raw = read_regular_file_without_symlinks(folder / "manifest.json")
    if sha256_bytes(raw) != folder.name:
        raise ValueError("joint manifest digest mismatch")
    # This historical manifest uses floating-point metrics. Require canonical serialization.
    manifest = json.loads(raw)
    if (
        not isinstance(manifest, dict)
        or canonical_json_bytes(manifest) != raw
        or any(
            manifest.get(k) != value or type(manifest[k]) is not type(value)
            for k, value in _SCOPE.items()
        )
        or not isinstance(manifest.get("files"), dict)
        or not isinstance(manifest.get("sha256"), dict)
    ):
        raise ValueError("unsupported joint research scope")
    files = manifest["files"]
    plans: Plans = {k: {} for k in _SLOTS}
    for row in _selected(folder, "targets.csv", files, {"formation", "names", "codes"}):
        k = int(row["slots"])
        day = date.fromisoformat(row["formation"])
        codes = row["codes"].split("|") if row["codes"] else []
        if (
            day in plans[k]
            or day.isoformat() != row["formation"]
            or row["names"] != str(len(codes))
            or not len(set(codes)) == len(codes) <= k
            or not all(_CODE.fullmatch(code) for code in codes)
        ):
            raise ValueError("invalid C monthly targets")
        plans[k][day] = codes
    ledgers = _ledgers(folder, files, plans)
    expected = manifest["sha256"].get("database/fin3083.duckdb")
    require_sha256(expected, field_name="research database")
    with open_regular_file_without_symlinks(database) as source:
        if hashlib.file_digest(cast(io.BufferedReader, source), "sha256").hexdigest() != expected:
            raise ValueError("research database digest mismatch")
    return plans, ledgers, manifest


def check_baseline(rows: list[dict[str, Any]], saved: list[dict[str, str]]) -> None:
    """Verify T0 session by session before comparing any new rule."""
    if not rows or len(rows) != len(saved):
        raise ValueError("baseline length mismatch")
    for actual, prior in zip(rows, saved, strict=True):
        day = prior["day"]
        if actual["day"] != day or any(str(actual[k]) != prior[k] for k in ("names", "stale")):
            raise ValueError(f"baseline date or position count mismatch on {day}")
        if _holdings(actual["holdings"]) != _holdings(prior["holdings"]):
            raise ValueError(f"baseline holdings mismatch on {day}")
        for field in _AMOUNTS:
            value = float(actual[field])
            if not math.isfinite(value) or not math.isclose(
                value, float(prior[field]), rel_tol=0, abs_tol=1e-7
            ):
                raise ValueError(f"baseline {field} mismatch on {day}")
