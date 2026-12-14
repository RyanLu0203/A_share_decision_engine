"""Bind C and its V1 overlay to the same clock, quotes and historical source."""

from __future__ import annotations

import csv
import io
import json
import warnings
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
from joint_market import Market, _calendar, load_market
from regime_market import load_participation
from timing_inputs import Ledgers, Plans, check_baseline, load_reference
from timing_study import END, REPORTS, START, _flags

from ashare_decision_engine.backtest.regime import Participation
from ashare_decision_engine.backtest.timing import VERSION
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]


@dataclass
class Inputs:
    plans: Plans
    c: Ledgers
    v1: Ledgers
    fixed: Ledgers
    market: Market
    levels: dict[date, float]
    breadth: dict[date, Participation]
    flags: dict[str, tuple[str, str]]
    provenance: Row

    def verify(self, rule: str, key: tuple[int, int], daily: list[Row]) -> None:
        if rule == "C":
            check_baseline(daily, self.c[key])
        elif rule in ("V1", "F75"):
            expected = (self.v1 if rule == "V1" else self.fixed)[key]
            check_baseline(daily, expected)
            if any(
                a["budget"] != float(b["budget"]) or a["signal_day"] != b["signal_day"]
                for a, b in zip(daily, expected, strict=True)
            ):
                raise ValueError("V1 signal or target differs from archive")


def _reference(folder: Path) -> tuple[Row, Ledgers, Ledgers]:
    require_sha256(folder.name, field_name="V1 report")
    _, raw = read_regular_file_without_symlinks(folder / "manifest.json")
    if sha256_bytes(raw) != folder.name:
        raise ValueError("V1 manifest mismatch")
    manifest = json.loads(raw)
    if (
        not isinstance(manifest, dict)
        or canonical_json_bytes(manifest) != raw
        or manifest.get("version") != VERSION
        or manifest.get("development_only") is not True
        or manifest.get("execution_authorized") is not False
        or manifest.get("as_of") != "2024-03-29T15:00:00+08:00"
    ):
        raise ValueError("unsupported V1 scope")
    _, data = read_regular_file_without_symlinks(folder / "daily.csv")
    if sha256_bytes(data) != manifest["files"]["daily.csv"]:
        raise ValueError("V1 daily ledger mismatch")
    lookup: dict[tuple[str, str], Ledgers] = {
        k: {(n, c): [] for n in (5, 8) for c in (1, 2)}
        for k in (("index_60", "T4"), ("constant_75", "T0"))
    }
    for row in csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True):
        ledger = lookup.get((row["mode"], row["rule"]))
        if ledger is not None:
            ledger[int(row["slots"]), int(row["cost"])].append(row)
    if any(len(rows) != 2413 for by_key in lookup.values() for rows in by_key.values()):
        raise ValueError("incomplete V1 comparison")
    return manifest, lookup["index_60", "T4"], lookup["constant_75", "T0"]


def load_inputs(folder: Path, database: Path) -> Inputs:
    def stamp() -> tuple[int, int, int]:
        st = database.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns

    before = stamp()
    origin, v1, fixed = _reference(folder)
    digests = origin["source_sha256"]
    joint = digests["joint_report"]
    require_sha256(joint, field_name="joint report")
    plans, c, manifest = load_reference(REPORTS / "joint-value-quality" / joint, database)
    if manifest["sha256"]["database/fin3083.duckdb"] != digests["database"] or any(
        manifest["files"][f] != digests[f] for f in ("targets.csv", "daily.csv")
    ):
        raise ValueError("C and V1 archives differ")
    codes = sorted({code for p in plans.values() for group in p.values() for code in group})
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET threads=4")
        with warnings.catch_warnings(record=True) as logs:
            warnings.simplefilter("always")
            market = load_market(db, codes, START, END)
        days, _, events, _, index = market
        all_days, _, levels = _calendar(db, date(2014, 4, 2), END)
        if [d for d in all_days if d >= START] != days or any(
            levels[d] != x for d, x in index.items()
        ):
            raise ValueError("different H00906 reference series")
        breadth, diagnostics = load_participation(db, all_days)
    if stamp() != before:
        raise ValueError("source changed during run")
    flags = _flags(sorted(str(w.message) for w in logs), events, days)
    provenance = {
        "source_sha256": {
            **digests,
            "timing": folder.name,
            "timing_daily": origin["files"]["daily.csv"],
        },
        "sources": manifest["sources"],
        "settings": manifest["settings"],
        "warnings": list(flags),
        "participation": diagnostics,
        "c_names": len(codes),
        "macro_liquidity": {
            "enabled": False,
            "reason": "No release-time and vintage evidence in development archive",
        },
    }
    print(
        json.dumps({"joint": joint, "sources": manifest["sources"], "participation": diagnostics}),
        flush=True,
    )
    return Inputs(plans, c, v1, fixed, market, levels, breadth, flags, provenance)
