"""Rebuild the two C-list baselines and matched timing variants on the development tape only."""

from __future__ import annotations

import argparse
import csv
import io
import json
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
import validation_windows as windows
from diagnosis_study import payout_check, summarize_pair
from diagnosis_timing import signals
from joint_market import load_market
from regime_inputs import load_inputs
from regime_study import _annotate
from timing_study import END, REPORTS, ROOT, START

from ashare_decision_engine.backtest import paired_sensitivity as sensitivity
from ashare_decision_engine.backtest.regime import ANCHOR, observations, path
from ashare_decision_engine.backtest.regime_selection import SPLIT
from ashare_decision_engine.backtest.timing_account import run_timed
from ashare_decision_engine.backtest.timing_metrics import evaluate
from ashare_decision_engine.backtest.validation_metrics import CAPITAL, EPS, contrast, monthly
from ashare_decision_engine.features.diagnosis_zones import CONFIG
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting import diagnosis_trials
from ashare_decision_engine.reporting.diagnosis_evidence import verified
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    require_sha256,
    resolve_existing_root,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]
AS_OF = "2024-03-29T15:00:00+08:00"
GROUP = "validation-development"
# The first two are the paired primary questions for each baseline. The rest are attribution.
SCREENS = {
    "": (None, False, False),
    "_TECH": ("combined", True, True),
    "_ENTER": ("combined", True, False),
    "_EXIT": ("combined", False, True),
    "_TREND": ("trend", True, True),
    "_VOLUME": ("volume", True, True),
    "_ZONES": ("zones", True, True),
}
KEYS = ("rule", "slots", "cost")
CHECKS = {
    "C": "C",
    "R6": "R6",
    **{"R6_" + s: s for s in ("TECH", "EXIT", "TREND", "VOLUME", "ZONES")},
}


def _reference(digest: str) -> tuple[Row, Row]:
    diagnosis_trials.load(REPORTS, digest)
    root = REPORTS / diagnosis_trials.GROUP / digest
    manifest = json.loads(verified(root / "manifest.json", digest))
    if (manifest["start"], manifest["end"], manifest["capital"], manifest["split"]) != (
        START.isoformat(),
        END.isoformat(),
        CAPITAL,
        SPLIT,
    ) or manifest["technical"] != json.loads(canonical_json_bytes(CONFIG)):
        raise ValueError("unmatched V2 development conditions")
    archive: Row = {}
    for name in ("daily", "orders", "targets"):
        raw = verified(root / (name + ".csv"), manifest["files"][name + ".csv"])
        saved: dict[tuple[Any, ...], list[Row]] = defaultdict(list)
        for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
            if name == "targets":
                if r["selection"] in {"C", "HYBRID"}:
                    saved[(r["selection"], int(r["slots"]))].append(r)
            elif r["rule"] in CHECKS.values() and r["selection"] == "C":
                saved[r["rule"], int(r["slots"]), int(r["cost"])].append(r)
        archive[name] = saved
    return manifest, archive


def _same(actual: list[Row], prior: list[Row], table: str) -> int:
    if not prior or len(actual) != len(prior):
        raise ValueError(f"changed {table} length")
    for current, historical in zip(actual, prior, strict=True):
        for key, value in historical.items():
            if key in (*KEYS, "selection", "regime"):
                continue
            v = current[key]
            if str(v if v is not None else "") != value:
                raise ValueError(f"{table} differs on {historical['signal_day']} in {key}")
    return len(prior)


def _summary(meta: Row, daily: list[Row], stats: Row, metrics: Row, warnings: list[str]) -> Row:
    summary = {k: v for k, v in metrics.items() if not isinstance(v, (dict, list))}
    for segment in ("first", "second"):
        for key, value in metrics[segment].items():
            summary[segment + "_" + key] = value
    return dict(
        **meta,
        **summary,
        fills=stats["fills"],
        blocked=stats["blocked"],
        waiting=stats.get("waiting_stock_days", 0),
        stopped=stats.get("stopped_stock_days", 0),
        stale=stats["stale_marks"],
        last_day=daily[-1]["day"],
        warnings="|".join(warnings),
    )


def _pair(meta: Row, rule: str, base: str, ledgers: Row, metrics: Row, months: Row) -> Row:
    a, b = ledgers[rule], ledgers[base]
    if [(r["signal_day"], r["day"]) for r in a] != [(r["signal_day"], r["day"]) for r in b]:
        raise ValueError("mismatched daily clocks")
    result = summarize_pair(a, b, metrics[rule], metrics[base])
    changes = [contrast(lhs, rhs) for lhs, rhs in zip(months[rule], months[base], strict=True)]
    p = sensitivity.probability(
        metrics[rule]["monthly_returns"], metrics[base]["monthly_returns"], result
    )["p"]
    return dict(
        **meta,
        vs=base,
        **result,
        win_months=sum(r["excess"] > EPS for r in changes),
        lower_dd_months=sum(r["relief"] > EPS for r in changes),
        both_months=sum(r["both"] for r in changes),
        same_months=sum(abs(r["excess"]) <= EPS for r in changes),
        better_both=result["annual_delta"] > EPS and result["dd_relief"] > EPS,
        p=p,
        holm_p=None,
    )


def _adjust(pairs: list[Row]) -> None:
    """One exploratory family covering every reported net monthly return test."""
    values = sensitivity.holm([r["p"] if r["p"] is not None else 1.0 for r in pairs])
    for r, p in zip(pairs, values, strict=True):
        r["holm_p"] = p if r["p"] is not None else None


def run(database: Path, digest: str, as_of: str) -> tuple[Row, Row]:
    if as_of != AS_OF or datetime.fromisoformat(as_of).date() != END:
        raise ValueError("development cut-off required")
    before = database.stat()
    source, archive = _reference(digest)
    inputs = source["source_sha256"]
    require_sha256(inputs["timing"], field_name="timing")
    prior = load_inputs(REPORTS / "timing" / inputs["timing"], database)
    if any(inputs[k] != v for k, v in prior.provenance["source_sha256"].items()):
        raise ValueError("development sources differ")
    days, bars, actions, rights, _ = prior.market
    if days[0] != START or days[-1] != END or len(days) - 1 != source["sessions"]:
        raise ValueError("invalid development sessions")
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET threads=4")
        # V2 recorded indicators on the union, including the last day of outgoing stocks.
        # Only the C plan below can change membership or give rise to an order.
        scope = list(prior.plans.values())
        for slots in (5, 8):
            other = {
                date.fromisoformat(r["signal_day"]): r["symbols"].split("|") if r["symbols"] else []
                for r in archive["targets"]["HYBRID", slots]
            }
            if list(other) != list(prior.plans[slots]):
                raise ValueError("reference screens are off calendar")
            scope.append(other)
        codes = sorted({c for mapping in scope for group in mapping.values() for c in group})
        check_days, check_bars, *_ = load_market(db, codes, days[0], days[-1])
        if check_days != days:
            raise ValueError("inconsistent signal calendar")
        tape, counts, observed = signals(db, days, scope, check_bars)
        exact = payout_check(db, actions)
    features = observations(prior.levels, prior.breadth)
    paths = {k: path(features, k) for k in ("C", "R6")}
    tables: Row = defaultdict(list)
    tables["signals"] = observed
    checked = Counter()
    checks = []
    for n in (5, 8):
        plan = prior.plans[n]
        targets = [
            dict(
                selection="C", slots=n, signal_day=k.isoformat(), symbols="|".join(v), count=len(v)
            )
            for k, v in plan.items()
        ]
        checked["targets"] += _same(targets, archive["targets"]["C", n], "targets")
        tables["targets"] += targets
        for cost in (1, 2):
            first = len(tables["pairs"])
            ledgers: Row = {}
            metrics: Row = {}
            months: Row = {}
            for base, (market, decisions) in paths.items():
                for suffix, (screen, enter, stop) in SCREENS.items():
                    name = base + suffix
                    meta = dict(rule=name, slots=n, cost=cost)
                    cfg = replace(ANCHOR, enter=enter, exit_low=stop)
                    kwargs = dict(rule=cfg, stock=tape[screen] if screen else {}, market=market)
                    rows, orders, stats = run_timed(
                        plan, n, CAPITAL, cost, days, bars, actions, rights, **kwargs
                    )
                    _annotate(rows, orders, features, decisions)
                    fills = Counter(r["day"] for r in orders if r["filled"])
                    for r in rows:
                        r["fills"] = fills[r["day"]]
                    if any(r["signal_day"] >= r["day"] for r in rows + orders):
                        raise ValueError("same-day execution")
                    if name in CHECKS:
                        key = CHECKS[name], n, cost
                        for table, seq in (("daily", rows), ("orders", orders)):
                            checked[table] += _same(seq, archive[table][key], table)
                    held = {r["day"]: r["holdings"] for r in rows}
                    notes = [
                        w for w, (day, code) in prior.flags.items() if code in held.get(day, {})
                    ]
                    if notes:
                        if notes != ["ACTION_RATIO_MISMATCH CA 000671 ex=2021-07-05"]:
                            raise ValueError("unreviewed distribution")
                        alternate, _, _ = run_timed(
                            plan, n, CAPITAL, cost, days, bars, exact, rights, **kwargs
                        )
                        checks.append(
                            dict(
                                **meta,
                                impact=alternate[-1]["nav"] - rows[-1]["nav"],
                                changed_positions=sum(
                                    a["holdings"] != b["holdings"]
                                    for a, b in zip(rows, alternate, strict=True)
                                ),
                            )
                        )
                    ledgers[name] = rows
                    metrics[name] = evaluate(rows, CAPITAL, SPLIT)
                    months[name] = monthly(rows)
                    tables["summary"].append(_summary(meta, rows, stats, metrics[name], notes))
                    tables["monthly"] += [{**meta, **r} for r in months[name]]
                    tables["orders"] += [{**meta, **r} for r in orders]
                    fields = (
                        "day",
                        "signal_day",
                        "nav",
                        "cash",
                        "claims",
                        "names",
                        "stale",
                        "traded",
                        "fees",
                        "slip",
                        "blocked_orders",
                        "fills",
                        "budget",
                        "waiting",
                        "stopped",
                        "reason",
                    )
                    tables["daily"] += [{**meta, **{k: r[k] for k in fields}} for r in rows]
                    if suffix or name == "R6":
                        tables["pairs"].append(
                            _pair(meta, name, base if suffix else "C", ledgers, metrics, months)
                        )
            windows.analyze(ledgers, metrics, tables["pairs"][first:], tables)
            print("verified", n, cost, dict(checked), flush=True)
    _adjust(tables["pairs"])
    after = database.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("archive changed")
    return dict(
        version="validation-development.v1",
        study=digest,
        asOf=as_of,
        start=days[0].isoformat(),
        end=days[-1].isoformat(),
        sessions=len(days) - 1,
        capital=CAPITAL,
        split=SPLIT,
        sampling=dict(
            draws=windows.DRAWS,
            blockMonths=windows.BLOCKS,
            seed=windows.SEED,
            windows=windows.WINDOWS,
        ),
        screens=SCREENS,
        technical=CONFIG,
        referenceChecks=dict(checked),
        warnings=list(prior.flags),
        precision=checks,
        source=prior.provenance,
        counts=counts,
        news="NO_DATED_NEWS_HISTORY",
        development_only=True,
        point_in_time_certified=False,
        **PERMISSIONS,
    ), tables


def save(manifest: Row, tables: Row, replay: str | None = None) -> Path:
    outputs = {}
    for name, records in tables.items():
        if not records:
            raise ValueError("empty table")
        f = io.StringIO(newline="")
        writer = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in records for k in r)))
        writer.writeheader()
        writer.writerows(records)
        outputs[name + ".csv"] = f.getvalue().encode("utf-8-sig")
    files = [
        Path(__file__),
        *(
            ROOT / "scripts" / (n + ".py")
            for n in (
                "validation_windows",
                "regime_inputs",
                "regime_market",
                "regime_study",
                "diagnosis_study",
                "diagnosis_timing",
                "joint_market",
                "timing_study",
                "timing_inputs",
            )
        ),
    ]
    package = ROOT / "src/ashare_decision_engine"
    files += [
        package / "backtest" / (n + ".py")
        for n in (
            "joint_metrics",
            "joint_account",
            "timing_account",
            "regime",
            "timing",
            "timing_metrics",
            "paired_sensitivity",
            "validation_metrics",
        )
    ]
    files.append(package / "features/diagnosis_zones.py")
    raw = canonical_json_bytes(
        {
            **manifest,
            "implementation": {f.name: sha256_bytes(f.read_bytes()) for f in files},
            "files": {n: sha256_bytes(body) for n, body in outputs.items()},
        }
    )
    key = sha256_bytes(raw)
    if replay is not None and key != replay:
        raise ValueError("development replay differs")
    folder = REPORTS / GROUP / key
    for name, payload in {**outputs, "manifest.json": raw}.items():
        publish_immutable_bytes(
            root=resolve_existing_root(REPORTS), target=folder / name, payload=payload
        )
    return folder


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study", required=True)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--as-of", required=True, choices=[AS_OF])
    parser.add_argument("--replay")
    args = parser.parse_args()
    manifest, tables = run(args.database, args.study, args.as_of)
    print(save(manifest, tables, args.replay).name)
