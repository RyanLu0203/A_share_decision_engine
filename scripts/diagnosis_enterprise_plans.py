"""Same-company EV/EBITDA comparisons frozen to the C development panel.

Never read forward labels or use a V/P target. Every matched selector shares the
original industry slots and the same eligible set *within that comparison*.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

from joint_panel import SECTOR
from timing_study import REPORTS

from ashare_decision_engine.storage._decision_snapshot_io import require_sha256
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]
type Schedule = dict[int, dict[date, list[str]]]
OTHERS = ("A", "B", "D", "E")
MATCH = ("MATCH", "EV", "HYBRID", "ISSUER_MATCH", "ISSUER_EV")
POLICY = dict(
    minIndustry=5,
    quality="PASS",
    evWeight=0.25,
    industrySlots="original",
    price="formation_close",
    issuerSupplement="paired_only",
)
CONFIGS = {k: ("R6", None, False) for k in OTHERS + MATCH} | {
    "HYBRID_FLOW": ("F6", None, False),
    "FULL_CONFIRM": ("F6", None, False),
    "FULL_HARD": ("F6", "combined", True),
}


def _percentiles(rows: list[Row], key: str) -> dict[str, float]:
    values = sorted(r[key] for r in rows)
    rank = {
        x: (i + 0.5 * values.count(x)) / len(values)
        for i, x in enumerate(values)
        if not i or values[i - 1] != x
    }
    return {r["code"]: rank[r[key]] for r in rows}


def match(group: list[Row], *, issuer: bool = False) -> dict[str, str]:
    field = "issuer" if issuer else "yield"
    keep = [r for r in group if r[field] is not None]
    if len(keep) < POLICY["minIndustry"]:
        return {}
    approved = [r for r in keep if r["screen"] == "PASS"]
    if not approved:
        return {}
    rank = _percentiles(keep, field)
    value = _percentiles(keep, "blend")
    weight = POLICY["evWeight"]
    combined = {c: value[c] * (1 - weight) + rank[c] * weight for c in rank}
    pool = (
        {"MATCH": value, "EV": rank} if issuer else {"MATCH": value, "EV": rank, "HYBRID": combined}
    )
    return {
        ("ISSUER_" if issuer else "") + name: min(
            approved, key=lambda r: (-scores[r["code"]], r["code"])
        )["code"]
        for name, scores in pool.items()
    }


def _observation(row: Row) -> Row:
    d = row["review"]
    if (
        not row["latest_structured_input_close"]
        or row["latest_structured_input_close"] > d
        or (row["issuer_first_usable"] and row["issuer_first_usable"] > d)
        or row["fy"] != row["fiscal"]
        or row["industry"] != row["sector"]
        or row["code"] != row["tape"]
        or row["industry"].startswith("J")
    ):
        raise ValueError("unknown or future observation, or issuer mismatch")
    grade = (row["source_grade_ev"], row["source_grade_ebitda"])
    if "issuer statement bridge" in grade and not row["issuer_first_usable"]:
        raise ValueError("undated annual bridge")
    yield_ = direct = None
    if row["best_ok"] == "True" and row["own"] is not None:
        ev = float(row["ev"])
        ebitda = float(row["ebitda"])
        if ev > 0 and ebitda > 0:
            expected = float(row["shares"]) * float(row["price"]) + float(row["net_claims"])
            if (
                not math.isfinite(expected)
                or not math.isclose(ev, expected, abs_tol=0.02, rel_tol=1e-13)
                or not math.isclose(ev / ebitda, float(row["own"]), rel_tol=1e-10)
            ):
                raise ValueError("unreconciled enterprise multiple")
            yield_ = ebitda / ev
            if (
                grade == ("issuer statement bridge",) * 2
                and row["issuer_ev"]
                and row["issuer_ebitda"]
            ):
                a, b = float(row["issuer_ev"]), float(row["issuer_ebitda"])
                if a > 0 and b > 0 and math.isfinite(a + b):
                    direct = b / a
    return {
        "code": row["code"],
        "blend": float(row["blend3"]),
        "screen": row["screen"],
        "yield": yield_,
        "issuer": direct,
    }


def selected(db: Any, database: Path, root: Path) -> tuple[dict[str, Schedule], Row]:
    sector = database.parent.parent / SECTOR
    diagnostics = root / "diagnostics.csv"
    manifest = json.loads((root / "manifest.json").read_bytes())
    with sector.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != manifest["sha256"][SECTOR]:
            raise ValueError("changed historical valuation data")
    for key in ("diagnostics.csv", "targets.csv"):
        if sha256_bytes((root / key).read_bytes()) != manifest["files"][key]:
            raise ValueError("changed industry sample")
    cur = db.execute(
        """
        SELECT v.review,v.code,v.industry,v.tape,v.fy,v.price,v.shares,v.ev,v.ebitda,
             v.net_claims,v.own,v.best_ok,v.source_grade_ev,v.source_grade_ebitda,
             v.issuer_ev,v.issuer_ebitda,v.issuer_first_usable,v.latest_structured_input_close,
             j.fy AS fiscal,j.industry AS sector,j.blend3,j.screen
        FROM read_csv_auto(?,all_varchar=true) j
        JOIN read_csv_auto(?,all_varchar=true) v ON v.code=j.code AND v.review=j.date
        ORDER BY v.review,v.code""",
        [str(diagnostics), str(sector)],
    )
    fields = [d[0] for d in cur.description]
    months: dict[date, dict[str, list[Row]]] = defaultdict(lambda: defaultdict(list))
    seen = set()
    positive = direct = 0
    for values in cur.fetchall():
        row = dict(zip(fields, values, strict=True))
        key = row["review"], row["code"]
        if key in seen:
            raise ValueError("duplicate industry member")
        seen.add(key)
        obs = _observation(row)
        months[date.fromisoformat(key[0])][row["industry"]].append(obs)
        positive += int(obs["yield"] is not None)
        direct += int(obs["issuer"] is not None)
    with diagnostics.open(encoding="utf-8-sig") as f:
        if len(months) != 119 or len(seen) != sum(1 for _ in csv.DictReader(f)):
            raise ValueError("incomplete monthly join")
    output = {name: {5: {}, 8: {}} for name in OTHERS + MATCH}
    with (root / "targets.csv").open(encoding="utf-8-sig") as f:
        for rec in csv.DictReader(f):
            if rec["mode"] == "primary" and rec["model"] in OTHERS:
                group = rec["codes"].split("|") if rec["codes"] else []
                output[rec["model"]][int(rec["slots"])][date.fromisoformat(rec["formation"])] = (
                    group
                )
    for day, groups in months.items():
        industries = sorted(groups, key=lambda k: (-len(groups[k]), k))[:8]
        chosen = [{**match(groups[k]), **match(groups[k], issuer=True)} for k in industries]
        for name in MATCH:
            for slots in (5, 8):
                output[name][slots][day] = [r[name] for r in chosen[:slots] if name in r]
    sizes = {
        k: {str(n): sum(map(len, p.values())) for n, p in v.items()} for k, v in output.items()
    }
    if (
        any(sizes["MATCH"] != sizes[k] for k in ("EV", "HYBRID"))
        or sizes["ISSUER_MATCH"] != sizes["ISSUER_EV"]
    ):
        raise ValueError("unmatched slot counts")
    return output, dict(
        policy=POLICY,
        eligible=positive,
        issuer=direct,
        observations=len(seen),
        slots=sizes,
        diagnostics=manifest["files"]["diagnostics.csv"],
        archive=manifest["sha256"][SECTOR],
    )


def prepare(db: Any, database: Path, digest: str) -> tuple[dict[str, Schedule], Row]:
    require_sha256(digest, field_name="joint")
    root = REPORTS / "joint-value-quality" / digest
    if sha256_bytes((root / "manifest.json").read_bytes()) != digest:
        raise ValueError("wrong joint evidence")
    return selected(db, database, root)
