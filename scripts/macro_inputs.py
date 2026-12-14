"""Bind existing C and R6 ledgers to dated local evidence and captured official rates."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from macro_rates import AS_OF, load_rates
from macro_valuation import load_valuation
from regime_inputs import Inputs, load_inputs
from regime_study import OUTPUT as V2
from timing_inputs import check_baseline
from timing_study import REPORTS

from ashare_decision_engine.backtest.macro_context import Curve, Valuation
from ashare_decision_engine.backtest.regime import VERSION
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]
type Ledgers = dict[tuple[str, int, int], list[dict[str, str]]]


def _prior(digest: str) -> tuple[Row, Ledgers]:
    require_sha256(digest, field_name="V2")
    folder = V2 / digest
    _, raw = read_regular_file_without_symlinks(folder / "manifest.json")
    if sha256_bytes(raw) != digest:
        raise ValueError("regime receipt mismatch")
    manifest = json.loads(raw)
    if (
        not isinstance(manifest, dict)
        or canonical_json_bytes(manifest) != raw
        or manifest.get("version") != VERSION
        or manifest.get("as_of") != AS_OF
        or manifest.get("execution_authorized") is not False
        or manifest.get("development_only") is not True
    ):
        raise ValueError("unexpected V2 scope")
    _, data = read_regular_file_without_symlinks(folder / "daily.csv")
    if sha256_bytes(data) != manifest["files"]["daily.csv"]:
        raise ValueError("corrupt V2 ledger")
    ledgers: Ledgers = {
        (k, n, c): [] for k in ("C", "V1", "R5", "R6") for n in (5, 8) for c in (1, 2)
    }
    for row in csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True):
        if row["mode"] == "primary" and row["rule"] in ("C", "V1", "R5", "R6"):
            ledgers[row["rule"], int(row["slots"]), int(row["cost"])].append(row)
    if any(len(x) != 2413 for x in ledgers.values()):
        raise ValueError("missing V2 account days")
    return manifest, ledgers


@dataclass
class Evidence:
    prior: Inputs
    ledgers: Ledgers
    curve: dict[date, Curve]
    shibor: dict[date, float]
    values: dict[date, Valuation]
    provenance: Row

    def verify(self, key: tuple[str, int, int], daily: list[Row]) -> None:
        k, n, cost = key
        self.prior.verify(k, (n, cost), daily)
        old = self.ledgers[key]
        check_baseline(daily, old)
        for row, ref in zip(daily, old, strict=True):
            if (
                row["budget"] != float(ref["budget"])
                or row["signal_day"] != ref["signal_day"]
                or row["level"] != float(ref["level"])
                or row["reason"] != ref["reason"]
            ):
                raise ValueError("changed V2 target, execution clock, benchmark or reason")


def evidence(database: Path, regime: str, rates: str) -> Evidence:
    def stamp() -> tuple[int, int, int]:
        st = database.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns

    before = stamp()
    manifest, ledgers = _prior(regime)
    hashes = manifest["source_sha256"]
    require_sha256(hashes["timing"], field_name="timing report")
    curve, shibor, capture = load_rates(rates)
    inputs = load_inputs(REPORTS / "timing" / hashes["timing"], database)
    if (
        inputs.provenance["source_sha256"] != hashes
        or inputs.provenance["participation"] != manifest["participation"]
    ):
        raise ValueError("historical V2 inputs differ")
    values, metadata = load_valuation(
        REPORTS / "joint-value-quality" / hashes["joint_report"], database
    )
    if (
        stamp() != before
        or values.keys() != inputs.plans[5].keys()
        or values.keys() != inputs.plans[8].keys()
    ):
        raise ValueError("different review clock or mutable archive")
    provenance = {k: v for k, v in inputs.provenance.items() if k != "macro_liquidity"}
    provenance.update(
        valuation=metadata,
        rate_receipt=capture,
        source_sha256={
            **hashes,
            "regime": regime,
            "regime_daily": manifest["files"]["daily.csv"],
            "rates": rates,
        },
    )
    print(
        json.dumps(
            {
                "rates": rates,
                "endpoints": capture["endpoints"],
                "valuation": metadata["sources"],
                "shibor_days": len(shibor),
                "curve_days": len(curve),
                "reviews": len(values),
            }
        ),
        flush=True,
    )
    return Evidence(inputs, ledgers, curve, shibor, values, provenance)
