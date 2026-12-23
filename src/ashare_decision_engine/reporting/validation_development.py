"""Permit only reconciled aggregate development results in the monthly report."""

from __future__ import annotations

import csv
import io
import json
from collections import defaultdict
from datetime import date
from math import isclose, isfinite
from pathlib import Path

from ashare_decision_engine.backtest.paired_sensitivity import holm
from ashare_decision_engine.backtest.validation_metrics import CAPITAL, EPS
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_evidence import Row, verified
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256

GROUP = "validation-development"
SHOW = {"summary", "monthly", "pairs", "windows", "bootstrap"}
TABLES = SHOW | {"signals", "targets", "daily", "orders"}
STRINGS = {
    "rule",
    "start",
    "through",
    "vs",
    "month",
    "peak_day",
    "trough_day",
    "recovery_day",
    "last_day",
    "warnings",
}


def _parse(item: Row) -> Row:
    values: Row = {}
    for k, v in item.items():
        if k in STRINGS or not v:
            values[k] = v or None
        elif k == "better_both":
            if v not in {"True", "False"}:
                raise ValueError("invalid comparison label")
            values[k] = v == "True"
        else:
            n = float(v)
            if not isfinite(n):
                raise ValueError("nonfinite trial statistic")
            values[k] = int(n) if n.is_integer() else n
    return values


def reconcile(data: Row) -> None:
    specs = {
        (base + s, n, k)
        for base in ("C", "R6")
        for s in ("", "_TECH", "_ENTER", "_EXIT", "_VOLUME", "_TREND", "_ZONES")
        for n in (5, 8)
        for k in (1, 2)
    }

    def key(r: Row) -> tuple[str, int, int]:
        return r["rule"], r["slots"], r["cost"]

    summaries = {key(r): r for r in data["summary"]}
    if summaries.keys() != specs or len(summaries) != len(data["summary"]):
        raise ValueError("invalid set of historical arms")
    paths: dict[tuple[str, int, int], list[Row]] = defaultdict(list)
    for item in data["monthly"]:
        paths[key(item)].append(item)
    if paths.keys() != specs:
        raise ValueError("missing historical paths")
    months = [f"{n // 12}-{n % 12 + 1:02d}" for n in range(2014 * 12 + 4, 2024 * 12 + 3)]
    calendar = [(r["start"], r["through"], r["days"]) for r in paths["C", 5, 1]]
    for spec, rows in paths.items():
        s = summaries[spec]
        prev, worst = CAPITAL, 0.0
        if (
            [r["month"] for r in rows] != months
            or [(r["start"], r["through"], r["days"]) for r in rows] != calendar
            or sum(r["days"] for r in rows) != s["days"]
            or s["days"] != data["sessions"]
            or s["last_day"] != data["end"]
            or rows[-1]["through"] != s["last_day"]
        ):
            raise ValueError("different monthly coverage")
        for row in rows:
            if (
                row["start"][:7] != row["month"]
                or row["through"][:7] != row["month"]
                or type(row["days"]) is not int
                or not 0
                < row["days"]
                <= (date.fromisoformat(row["through"]) - date.fromisoformat(row["start"])).days + 1
                or row["nav"] <= 0
                or not isclose(row["initial"], prev)
                or not isclose(prev * (1 + row["net"]), row["nav"])
                or not -1 <= row["inception_dd"] <= worst
                or not -1 <= row["drawdown"] <= 0
            ):
                raise ValueError("inconsistent monthly marks")
            prev, worst = row["nav"], row["inception_dd"]
        if (
            not isclose(prev, s["final_nav"])
            or not isclose(s["max_drawdown"], worst)
            or not isclose((prev / CAPITAL) ** (252 / s["days"]) - 1, s["annualized_return"])
        ):
            raise ValueError("different historical terminal value")
    expected = {(name, n, k) for name, n, k in specs if name != "C"}
    family = {key(r) for r in data["pairs"]}
    if family != expected or len(data["pairs"]) != len(expected):
        raise ValueError("invalid comparison family")
    corrections = holm([v["p"] if v["p"] is not None else 1.0 for v in data["pairs"]])
    for p, corrected in zip(data["pairs"], corrections, strict=True):
        name, n, k = key(p)
        base = "C" if name == "R6" else name.split("_")[0]
        a = summaries[name, n, k]
        b = summaries[base, n, k]
        if (
            p["vs"] != base
            or p["months"] != len(months)
            or p["better_both"] is not (p["annual_delta"] > EPS and p["dd_relief"] > EPS)
            or ((p["holm_p"] is None) != (p["p"] is None))
            or (p["p"] is not None and not isclose(p["holm_p"], corrected, abs_tol=1e-12))
            or not isclose(
                a["annualized_return"] - b["annualized_return"], p["annual_delta"], abs_tol=1e-12
            )
            or not isclose(a["max_drawdown"] - b["max_drawdown"], p["dd_relief"], abs_tol=1e-12)
        ):
            raise ValueError("unmatched historical contrast")
    for tab, field, levels in (("windows", "length", [36, 60]), ("bootstrap", "block", [3, 6, 12])):
        expect = {(group, x) for group in family for x in levels}
        if {(key(r), r[field]) for r in data[tab]} != expect or len(data[tab]) != len(expect):
            raise ValueError("incomplete historical sensitivity")
        for r in data[tab]:
            nobs = r.get("draws", r.get("count"))
            name = r["rule"]
            if r["vs"] != ("C" if name == "R6" else name.split("_")[0]):
                raise ValueError("mislabeled historical comparator")
            if nobs != (5000 if tab == "bootstrap" else len(months) - r[field] + 1) or not (
                0
                <= r["both"]
                <= min(r["higher"], r["shallower"])
                <= max(r["higher"], r["shallower"])
                <= nobs
            ):
                raise ValueError("invalid window counts")


def load(root: Path, digest: str, study: str | None) -> Row:
    require_sha256(digest, field_name="validation archive")
    folder = root / GROUP / digest
    manifest = json.loads(verified(folder / "manifest.json", digest))
    if (
        manifest["version"] != "validation-development.v1"
        or not study
        or manifest["study"] != study
        or manifest["asOf"] != "2024-03-29T15:00:00+08:00"
        or manifest["capital"] != CAPITAL
        or manifest["start"] != "2014-04-30"
        or manifest["end"] != "2024-03-29"
        or manifest["split"] != "2019-05-01"
        or manifest["sessions"] != 2413
        or manifest["sampling"]
        != dict(blockMonths=[3, 6, 12], draws=5000, seed=21012026, windows=[36, 60])
        or manifest["development_only"] is not True
        or manifest["point_in_time_certified"] is not False
        or manifest["news"] != "NO_DATED_NEWS_HISTORY"
        or any(manifest.get(k) is not False for k in PERMISSIONS)
        or set(manifest["files"]) != {k + ".csv" for k in TABLES}
    ):
        raise ValueError("different historical evidence or permissions")
    data = {
        k: manifest[k]
        for k in (
            "version",
            "study",
            "start",
            "end",
            "sessions",
            "sampling",
            "split",
            "referenceChecks",
        )
    }
    for name, sha in manifest["files"].items():
        raw = verified(folder / name, sha)
        if name[:-4] in SHOW:
            data[name[:-4]] = [
                _parse(r) for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
            ]
    reconcile(data)
    return {**data, "sha": digest, **PERMISSIONS}
