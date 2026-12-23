"""Replay a frozen V4 study with common C plans, costs, clocks and V2 technical overlays."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import warnings
from collections import defaultdict
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import diagnosis_enterprise_plans as enterprise
import duckdb
import flow_inputs
from diagnosis_timing import restore_filter, signals
from flow_study import OUTPUT as V4
from joint_market import load_market
from regime_study import _annotate
from timing_inputs import check_baseline
from timing_study import CAPITAL, REPORTS, ROOT, _flags

from ashare_decision_engine.backtest.flow_context import flows
from ashare_decision_engine.backtest.flow_recovery import CONTROLS, flow_path
from ashare_decision_engine.backtest.joint_metrics import paired, summarize
from ashare_decision_engine.backtest.macro_context import Settings, contexts
from ashare_decision_engine.backtest.regime import ANCHOR, observations
from ashare_decision_engine.backtest.regime_events import analyze_recovery
from ashare_decision_engine.backtest.regime_selection import SPLIT
from ashare_decision_engine.backtest.timing_account import run_timed
from ashare_decision_engine.backtest.timing_metrics import evaluate, exposure_control
from ashare_decision_engine.features.diagnosis_zones import CONFIG
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    require_sha256,
    resolve_existing_root,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]
REFERENCE = "2ea076126f6000d714bd4bb96565e2c357a15b72b561ecb892932def9790955a"
OUTPUT = REPORTS / "diagnosis-comparison"
SPECS = {name: (name, None, False) for name in ("C", "V1", "R6", "M3", "F0", "F6")} | {
    "VOLUME": ("R6", "volume", True),
    "TREND": ("R6", "trend", True),
    "ZONES": ("R6", "zones", True),
    "TECH": ("R6", "combined", True),
    "EXIT": ("R6", "combined", False),
    "F6_TECH": ("F6", "combined", True),
    "F0_CONFIRM": ("F0", None, False),
    "F6_CONFIRM": ("F6", None, False),
}
METRICS = ("total_return", "annualized_return", "max_drawdown", "sharpe", "average_cash_weight")


def read_reference(digest: str) -> tuple[Row, Row]:
    require_sha256(digest, field_name="V4")
    root = V4 / digest
    raw = (root / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    if (
        sha256_bytes(raw) != digest
        or canonical_json_bytes(manifest) != raw
        or not manifest["development_only"]
        or manifest["point_in_time_certified"]
        or manifest["capital"] != CAPITAL
        or manifest["execution_authorized"]
        or manifest["actionable"]
    ):
        raise ValueError("V4 archive contract differs")
    saved: Row = defaultdict(list)
    daily = root / "daily.csv"
    if sha256_bytes(daily.read_bytes()) != manifest["files"]["daily.csv"]:
        raise ValueError("daily V4 reference changed")
    with daily.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if r["mode"] == "primary" and r["rule"] in SPECS:
                saved[(r["rule"], int(r["slots"]), int(r["cost"]))].append(r)
    return manifest, saved


def _windows(rows: list[Row]) -> list[Row]:
    """Sequential yearly returns. Never refit parameters or reset positions at a window edge."""
    results = []
    initial = CAPITAL
    for year in sorted({r["day"][:4] for r in rows}):
        block = [r for r in rows if r["day"].startswith(year)]
        result = summarize(block, capital=initial)
        results.append(
            dict(
                year=year,
                from_day=block[0]["day"],
                through=block[-1]["day"],
                **{k: result[k] for k in METRICS},
            )
        )
        initial = block[-1]["nav"]
    return results


def summarize_pair(rows: list[Row], baseline: list[Row], metrics: Row, ref: Row) -> Row:
    if ref["months"] != metrics["months"] or len(rows) != len(baseline):
        raise ValueError("unaligned accounts")
    pair = paired(metrics["monthly_returns"], ref["monthly_returns"])
    ex = exposure_control(baseline, rows, CAPITAL)
    return dict(
        annual_delta=metrics["annualized_return"] - ref["annualized_return"],
        dd_relief=metrics["max_drawdown"] - ref["max_drawdown"],
        exposure_scale=ex["scale"],
        matched_annual=ex["annualized_return"],
        matched_dd=ex["max_drawdown"],
        matched_annual_delta=metrics["annualized_return"] - ex["annualized_return"],
        matched_dd_relief=metrics["max_drawdown"] - ex["max_drawdown"],
        **pair,
    )


def _compare(
    rows: list[Row],
    trades: list[Row],
    stats: Row,
    base: Row,
    reference: Row,
    meta: Row,
    tables: Row,
) -> Row:
    metrics = evaluate(rows, CAPITAL, SPLIT)
    base[meta["rule"]] = rows
    reference[meta["rule"]] = metrics
    if any(r["signal_day"] >= r["day"] for r in trades + rows):
        raise ValueError("a signal reached its own opening auction")
    for r in rows:
        tables["daily"].append(
            {
                **meta,
                **{
                    k: r[k]
                    for k in (
                        "signal_day",
                        "day",
                        "nav",
                        "cash",
                        "claims",
                        "names",
                        "budget",
                        "traded",
                        "fees",
                        "slip",
                        "buy_cny",
                        "sell_cny",
                        "blocked_orders",
                        "stale",
                    )
                },
            }
        )
    tables["orders"] += [{**meta, **r} for r in trades]
    tables["years"] += [{**meta, **r} for r in _windows(rows)]
    tables["months"] += [
        dict(**meta, month=m, net_return=r)
        for m, r in zip(metrics["months"], metrics["monthly_returns"], strict=True)
    ]
    summary = {
        **meta,
        **{k: v for k, v in metrics.items() if not isinstance(v, (dict, list))},
        "attempts": len(trades),
        "blocked": sum(not r["filled"] for r in trades),
        "waiting_days": stats.get("waiting_stock_days", 0),
        "stopped_days": stats.get("stopped_stock_days", 0),
        "first_annual": metrics["first"]["annualized_return"],
        "second_annual": metrics["second"]["annualized_return"],
    }
    if "R6" in base:
        for other in ("C", "R6", "F6", "MATCH", "ISSUER_MATCH", "HYBRID", "HYBRID_FLOW"):
            if other not in base or other == meta["rule"]:
                continue
            contrast = summarize_pair(rows, base[other], metrics, reference[other])
            tables["pairs"].append({**meta, "vs": other, **contrast})
            if other == "R6":
                summary.update({"r6_" + k: v for k, v in contrast.items()})
        events, measures = analyze_recovery(rows, base["V1"], base["C"], CAPITAL)
        tables["recoveries"] += [{**meta, **event} for event in events]
        summary.update({"recovery_" + k: v for k, v in measures.items()})
    tables["summary"].append(summary)
    return summary


def payout_check(db: Any, actions: Row) -> Row:
    """Sensitivity only. Reconcile an announced per-share precision difference, never rewrite input."""
    day = date(2021, 7, 5)
    record = date(2021, 7, 2)
    event = ("000671", record, day, None, 0.380643, 0.0)
    other = db.execute(
        """
        SELECT DISTINCT (payload->>'Amount')::DOUBLE FROM dev.capital_actions
        WHERE security_id='000671' AND ex_date=? AND logical_table='TRD_Cptl' AND source_state='CA'
    """,
        [day],
    ).fetchall()
    if actions.get(day, []).count(event) != 1 or other != [(0.3806425,)]:
        raise ValueError("unresolved cash distribution precision")
    return {
        **actions,
        day: [(*row[:4], other[0][0], row[5]) if row == event else row for row in actions[day]],
    }


def run(database: Path, digest: str) -> tuple[Row, Row]:
    before = database.stat()
    manifest, saved = read_reference(digest)
    inputs = manifest["source_sha256"]
    src = flow_inputs.evidence(database, inputs["macro"], inputs["margin"])
    study = src.base.prior
    days, bars, actions, rights, _ = study.market
    configs = {**SPECS, **enterprise.CONFIGS}
    plans = {"C": study.plans}
    features = observations(study.levels, study.breadth)
    macro = contexts(
        sorted(features), src.base.curve, src.base.shibor, src.base.values, Settings(lag=1)
    )
    flow = flows(features, src.sentiment, src.sectors, src.margin, 1, use_net=False)
    paths = {
        r: flow_path(features, macro, flow, r) for r in sorted({a[0] for a in configs.values()})
    }
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET threads=4")
        extended, enterprise_meta = enterprise.prepare(db, database, inputs["joint_report"])
        plans.update(extended)
        codes = sorted(
            {c for p in plans.values() for x in p.values() for group in x.values() for c in group}
        )
        with warnings.catch_warnings(record=True) as logs:
            warnings.simplefilter("always")
            timeline, bars, actions, rights, index = load_market(db, codes, days[0], days[-1])
        if timeline != days or any(study.levels[d] != v for d, v in index.items()):
            raise ValueError("universe extension changed the benchmark or trading dates")
        flags = _flags(sorted(str(x.message) for x in logs), actions, days)
        exact = payout_check(db, actions)
        tape, diag, observed = signals(
            db, days, [*plans["C"].values(), *plans["HYBRID"].values()], bars
        )
    tables: Row = defaultdict(list)
    tables["signals"] = observed
    tables["targets"] = [
        dict(selection=k, slots=n, signal_day=d.isoformat(), symbols="|".join(g), count=len(g))
        for k, p in plans.items()
        for n, plan in p.items()
        for d, g in plan.items()
    ]
    checked = 0
    for slots in (5, 8):
        for cost in (1, 2):
            controls: Row = {}
            metrics: Row = {}
            for name, (mode, screen, entry) in configs.items():
                scope = name if name in plans else ("HYBRID" if name in enterprise.CONFIGS else "C")
                target = plans[scope][slots]
                market, decisions = (
                    restore_filter(paths[mode], target, tape)
                    if name.endswith("_CONFIRM")
                    else paths[mode]
                )
                config = replace(ANCHOR, enter=entry, exit_low=screen is not None)
                rows, trades, stats = run_timed(
                    target,
                    slots,
                    CAPITAL,
                    cost,
                    days,
                    bars,
                    actions,
                    rights,
                    rule=config,
                    stock=tape[screen] if screen else {},
                    market=market,
                )
                _annotate(rows, trades, features, decisions)
                if name == mode and not screen:
                    key = (name, slots, cost)
                    if name in CONTROLS:
                        src.verify(key, rows)
                    check_baseline(rows, saved[key])
                    if any(
                        a["budget"] != float(b["budget"]) or a["signal_day"] != b["signal_day"]
                        for a, b in zip(rows, saved[key], strict=True)
                    ):
                        raise ValueError("changed archived budget or signal")
                    checked += len(rows)
                meta = dict(rule=name, slots=slots, cost=cost, selection=scope, regime=mode)
                summary = _compare(rows, trades, stats, controls, metrics, meta, tables)
                owned = {r["day"]: r["holdings"] for r in rows}
                encountered = [w for w, (d, c) in flags.items() if c in owned.get(d, {})]
                summary.update(
                    held_action_warnings=len(encountered), action_notes="|".join(encountered)
                )
                if encountered:
                    if encountered != ["ACTION_RATIO_MISMATCH CA 000671 ex=2021-07-05"]:
                        raise ValueError("unreviewed action on a held date")
                    precise, _, _ = run_timed(
                        target,
                        slots,
                        CAPITAL,
                        cost,
                        days,
                        bars,
                        exact,
                        rights,
                        rule=config,
                        stock=tape[screen] if screen else {},
                        market=market,
                    )
                    tables["payout_precision"].append(
                        dict(
                            **meta,
                            source_amount=0.380643,
                            announced_amount=0.3806425,
                            final_nav=rows[-1]["nav"],
                            alternate_nav=precise[-1]["nav"],
                            nav_difference=precise[-1]["nav"] - rows[-1]["nav"],
                            affected_positions=sum(
                                x["holdings"] != y["holdings"]
                                for x, y in zip(rows, precise, strict=True)
                            ),
                        )
                    )
            print("replayed", slots, cost, len(controls), flush=True)
    after = database.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("input changed during run")
    report = dict(
        version="diagnosis-comparison.v2",
        reference=digest,
        start=days[0].isoformat(),
        end=days[-1].isoformat(),
        sessions=len(days) - 1,
        split=SPLIT,
        capital=CAPITAL,
        experiments=configs,
        exploratory=["F0_CONFIRM", "F6_CONFIRM", *enterprise.CONFIGS],
        enterprise=enterprise_meta,
        action_warnings=list(flags),
        precision_source="https://pdf.dfcfw.com/pdf/H2_AN202106251499975801_1.pdf#page=3",
        technical=CONFIG,
        counts=diag,
        verifiedAccountDays=checked,
        settings=manifest["settings"],
        files={},
        development_only=True,
        point_in_time_certified=False,
        source_sha256=inputs,
        news={"eligible": False, "reason": "NO_DATED_NEWS_HISTORY"},
        **PERMISSIONS,
    )
    return report, tables


def save(report: Row, tables: Row, replay: str | None) -> Path:
    import io

    outputs = {}
    for name, records in tables.items():
        if not records:
            raise ValueError("empty experiment table")
        data = io.StringIO(newline="")
        fields = list(dict.fromkeys(k for r in records for k in r))
        writer = csv.DictWriter(data, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)
        outputs[name + ".csv"] = data.getvalue().encode("utf-8-sig")
    report["files"] = {n: sha256_bytes(b) for n, b in outputs.items()}
    sources = [
        Path(__file__),
        Path(__file__).with_name("diagnosis_timing.py"),
        Path(__file__).with_name("diagnosis_enterprise_plans.py"),
        ROOT / "src/ashare_decision_engine/backtest/timing_account.py",
        ROOT / "src/ashare_decision_engine/backtest/joint_account.py",
        ROOT / "src/ashare_decision_engine/features/diagnosis_zones.py",
    ]
    report["implementation"] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    raw = canonical_json_bytes(report)
    digest = sha256_bytes(raw)
    if replay is not None and digest != replay:
        raise ValueError("replay fingerprints differ")
    folder = OUTPUT / digest
    for name, body in {**outputs, "manifest.json": raw}.items():
        publish_immutable_bytes(
            root=resolve_existing_root(REPORTS), target=folder / name, payload=body
        )
    return folder


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--reference", default=REFERENCE)
    parser.add_argument("--replay")
    args = parser.parse_args()
    result, records = run(args.database, args.reference)
    print(save(result, records, args.replay))
