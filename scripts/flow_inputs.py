"""Bind offline V4 data to the same market and decision clocks as V2 and V3."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import macro_inputs
from flow_margin import load_margin
from flow_sector import load_sectors
from flow_sentiment import load_sentiment
from macro_rates import AS_OF
from macro_study import OUTPUT as V3
from timing_inputs import check_baseline
from timing_study import CAPITAL, END, START

from ashare_decision_engine.backtest.flow_context import Margin, Sector, Sentiment
from ashare_decision_engine.backtest.macro_recovery import VERSION
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]
_ACCOUNT_DAYS = 2413
_V2_CONTROLS = ("C", "V1", "R6")
_MODES = {**dict.fromkeys((*_V2_CONTROLS, "M0", "M3"), "primary"), "M7": "exploratory"}


def _prior(digest: str) -> tuple[Row, macro_inputs.Ledgers]:
    require_sha256(digest, field_name="V3")
    folder = V3 / digest
    _, raw = read_regular_file_without_symlinks(folder / "manifest.json")
    if sha256_bytes(raw) != digest:
        raise ValueError("V3 receipt mismatch")
    manifest = json.loads(raw)
    if (
        not isinstance(manifest, dict)
        or canonical_json_bytes(manifest) != raw
        or manifest.get("version") != VERSION
        or manifest.get("as_of") != AS_OF
        or manifest.get("formation") != START.isoformat()
        or manifest.get("capital") != CAPITAL
        or manifest.get("status") != "RESEARCH_ONLY_DEGRADED"
        or manifest.get("development_only") is not True
        or any(
            manifest.get(k) is not False
            for k in (
                "execution_authorized",
                "actionable",
                "policy_use_authorized",
                "point_in_time_certified",
            )
        )
    ):
        raise ValueError("unexpected V3 scope")
    _, data = read_regular_file_without_symlinks(folder / "daily.csv")
    if sha256_bytes(data) != manifest["files"]["daily.csv"]:
        raise ValueError("corrupt V3 ledger")
    ledgers: macro_inputs.Ledgers = {(k, n, c): [] for k in _MODES for n in (5, 8) for c in (1, 2)}
    for row in csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True):
        rule = row["rule"]
        if row["mode"] != _MODES.get(rule):
            continue
        ledger = ledgers[rule, int(row["slots"]), int(row["cost"])]
        signal = ledger[-1]["day"] if ledger else START.isoformat()
        if row["signal_day"] != signal or not signal < row["day"] <= END.isoformat():
            raise ValueError("unexpected V3 signal or execution clock")
        ledger.append(row)
    if any(
        len(rows) != _ACCOUNT_DAYS or rows[-1]["day"] != END.isoformat()
        for rows in ledgers.values()
    ):
        raise ValueError("missing V3 account days")
    return manifest, ledgers


@dataclass
class Evidence:
    base: macro_inputs.Evidence
    ledgers: macro_inputs.Ledgers
    sentiment: dict[date, Sentiment]
    sectors: dict[date, Sector]
    margin: dict[date, Margin]
    provenance: Row

    def verify(self, key: tuple[str, int, int], rows: list[Row]) -> None:
        if key[0] in _V2_CONTROLS:
            self.base.verify(key, rows)
        saved = self.ledgers[key]
        check_baseline(rows, saved)
        for row, ref in zip(rows, saved, strict=True):
            if (
                any(
                    row[k] != float(ref[k])
                    for k in (
                        "budget",
                        "from_budget",
                        "level",
                        "buy_cny",
                        "sell_cny",
                        "blocked_orders",
                    )
                )
                or row["signal_day"] != ref["signal_day"]
                or row["reason"] != ref["reason"]
            ):
                raise ValueError(f"changed V3 signal, target or execution on {row['day']}")


def evidence(database: Path, macro: str, margin: str) -> Evidence:
    def stamp() -> tuple[int, int, int]:
        st = database.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns

    before = stamp()
    require_sha256(margin, field_name="margin receipt")
    manifest, ledgers = _prior(macro)
    hashes = manifest["source_sha256"]
    base = macro_inputs.evidence(database, hashes["regime"], hashes["rates"])
    inherited = {key: manifest.get(key) for key in base.provenance}
    if canonical_json_bytes(inherited) != canonical_json_bytes(base.provenance):
        raise ValueError("historical V3 inputs differ")

    days = sorted(base.prior.levels)
    financing, receipt = load_margin(margin, days)
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET threads=4")
        sentiment, activity = load_sentiment(db, days)
        sectors, industry = load_sectors(db, days)
    if stamp() != before:
        raise ValueError("source changed during V4 run")
    breadth = base.prior.breadth
    if (
        sorted(sectors) != [d for d in days if d > START]
        or sorted(sentiment) != days
        or sentiment.keys() != breadth.keys()
        or any(
            (s.count, s.amount) != (breadth[d].count, breadth[d].amount)
            for d, s in sentiment.items()
        )
    ):
        raise ValueError("V4 coverage or turnover differs from V2")
    provenance = {
        **base.provenance,
        "source_sha256": {
            **hashes,
            "macro": macro,
            "macro_daily": manifest["files"]["daily.csv"],
            "margin": margin,
        },
        "sentiment": activity,
        "sectors": industry,
        "margin_receipt": receipt,
    }
    print(
        json.dumps({"macro": macro, "margin": margin, "sentiment": activity, "sectors": industry}),
        flush=True,
    )
    return Evidence(base, ledgers, sentiment, sectors, financing, provenance)
