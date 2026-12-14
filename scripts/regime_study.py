"""Re-entry experiments on frozen C accounts. Development archive only."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date
from pathlib import Path
from statistics import fmean
from typing import Any

from regime_inputs import Inputs, load_inputs
from timing_study import CAPITAL, END, REPORTS, ROOT, START, _csv, _implementation

from ashare_decision_engine.backtest.joint_metrics import paired
from ashare_decision_engine.backtest.regime import (
    ANCHOR,
    BANDS,
    CANDIDATES,
    DEFAULT,
    EXPLORATORY,
    NAMES,
    VERSION,
    Config,
    Decision,
    Snapshot,
    observations,
    path,
)
from ashare_decision_engine.backtest.regime_events import analyze_recovery
from ashare_decision_engine.backtest.regime_selection import (
    DRAWDOWN_GOAL,
    SPLIT,
    TOLERANCE,
    passes,
    select,
)
from ashare_decision_engine.backtest.timing import Rule
from ashare_decision_engine.backtest.timing_account import run_timed
from ashare_decision_engine.backtest.timing_metrics import evaluate
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]
type Tables = dict[str, list[Row]]
type Cache = dict[tuple[str, int, int], list[Row]]

CONFIGS = {"primary": DEFAULT, "fast_3": Config(fast=3), "fast_10": Config(fast=10)}
OUTPUT = REPORTS / "regime-v2"


def _signal(s: Snapshot) -> Row:
    return {
        "regime": s.regime,
        "fast_mean": s.fast_mean,
        "slow_mean": s.slow_mean,
        "peak_gap": s.peak_gap,
        "anchor_change": s.anchor_change,
        "rising": s.participation.rising,
        "traded_names": s.participation.count,
        "turnover_cny": s.participation.amount,
        "relative_amount": s.participation.relative_amount,
        "surge": s.surge,
        "confirmed": s.confirmed,
        "failed": s.failed,
    }


def _annotate(
    rows: list[Row],
    trades: list[Row],
    features: dict[date, Snapshot],
    targets: dict[date, Decision],
) -> None:
    """Pair prior-close signals and next-open attempts; report realized exposure at the close."""
    amounts: dict[str, Counter[str]] = defaultdict(Counter)
    for order in trades:
        a = amounts[order["day"]]
        a[order["side"]] += order["traded"]
        a["blocked"] += int(not order["filled"])
    previous = 1.0
    peak = CAPITAL
    for row in rows:
        d = date.fromisoformat(row["signal_day"])
        target = targets[d]
        if target.target != row["budget"]:
            raise ValueError("decision and account budget differ")
        a = amounts[row["day"]]
        peak = max(peak, row["nav"])
        row.update(
            _signal(features[d]),
            reason=target.reason,
            from_budget=previous,
            buy_cny=a["BUY"],
            sell_cny=a["SELL"],
            blocked_orders=a["blocked"],
            equity_weight_close=(row["nav"] - row["cash"] - row["claims"]) / row["nav"],
            drawdown=row["nav"] / peak - 1,
        )
        previous = row["budget"]


def _period(events: list[Row], early: bool) -> Row:
    # Recut outcomes can extend past the split. Only within-segment returns enter selection.
    subset = [
        e["excess_v1"]
        for e in events
        if e["complete"] and (e["restore_day"] < SPLIT if early else e["cut_day"] >= SPLIT)
    ]
    return {"completed": len(subset), "mean_excess_v1": fmean(subset) if subset else None}


def _diagnose(run: Row, rows: list[Row], ledgers: Cache) -> list[Row]:
    n, cost = run["slots"], run["cost"]
    events, totals = analyze_recovery(rows, ledgers["V1", n, cost], ledgers["C", n, cost], CAPITAL)
    # Include every increase above half exposure, even after a failed first attempt.
    adds = [i for i, r in enumerate(rows) if r["budget"] > max(0.5, r["from_budget"]) and r["weak"]]
    observed = [i for i in adds if i + 10 < len(rows)]
    totals["adds_above_half"] = len(adds)
    totals["adds_observed"] = len(observed)
    totals["recut_all_10"] = sum(
        any(r["budget"] < r["from_budget"] for r in rows[i + 1 : i + 11]) for i in observed
    )
    counts = Counter(r["budget"] for r in rows)
    run.update(
        events=totals,
        first_events=_period(events, True),
        second_events=_period(events, False),
        budget_days={str(round(100 * x)): counts[x] for x in BANDS},
    )
    return events


def _summary(run: Row) -> Row:
    flat = {k: v for k, v in run.items() if not isinstance(v, (list, dict))}
    for key in (
        "first",
        "second",
        "events",
        "first_events",
        "second_events",
        "paired_v1",
        "budget_days",
    ):
        flat.update({f"{key}_{k}": v for k, v in run[key].items()})
    for k in ("fills", "blocked", "stale_marks", "rights_waived", "odd_lot_remainder"):
        flat[k] = run["account"].get(k, 0)
    return flat


def _collect(
    meta: Row, rows: list[Row], trades: list[Row], events: list[Row], metrics: Row, tables: Tables
) -> None:
    tables["windows"].extend({**meta, **e} for e in events)
    for m, r in zip(metrics["months"], metrics["monthly_returns"], strict=True):
        tables["monthly"].append({**meta, "month": m, "net_return": r})
    if meta["mode"] not in ("primary", "exploratory"):
        return
    for row in rows:
        tables["daily"].append(
            {
                **meta,
                **row,
                "holdings": json.dumps(row["holdings"], sort_keys=True, separators=(",", ":")),
            }
        )
        if row["from_budget"] != row["budget"] and meta["rule"] != "F75":
            tables["transitions"].append(
                {
                    **meta,
                    **{
                        k: row[k]
                        for k in (
                            "signal_day",
                            "day",
                            "regime",
                            "reason",
                            "from_budget",
                            "budget",
                            "equity_weight_close",
                            "level",
                            "index_mean",
                            "fast_mean",
                            "slow_mean",
                            "volatility",
                            "peak_gap",
                            "anchor_change",
                            "rising",
                            "traded_names",
                            "relative_amount",
                            "buy_cny",
                            "sell_cny",
                            "blocked_orders",
                        )
                    },
                }
            )
    tables["orders"].extend({**meta, **trade} for trade in trades)


def compare(inputs: Inputs) -> tuple[Row, Tables]:
    days, bars, actions, rights, _ = inputs.market
    runs: list[Row] = []
    tables: Tables = {
        name: [] for name in ("daily", "transitions", "orders", "monthly", "windows", "summary")
    }
    ledgers: Cache = {}
    controls: dict[tuple[str, int, int], Row] = {}
    for mode, cfg in CONFIGS.items():
        features = observations(inputs.levels, inputs.breadth, cfg)
        rules = list(NAMES) if mode == "primary" else [f"R{i}" for i in range(1, 6)]
        for name in rules:
            market, targets = path(features, name, cfg)
            account_rule = Rule(name, market="constant") if name == "F75" else ANCHOR
            for n in (5, 8):
                for cost in (1, 2) if mode == "primary" else (1,):
                    rows, trades, stats = run_timed(
                        inputs.plans[n],
                        n,
                        CAPITAL,
                        cost,
                        days,
                        bars,
                        actions,
                        rights,
                        rule=account_rule,
                        stock={},
                        market=market,
                    )
                    inputs.verify(name, (n, cost), rows)
                    _annotate(rows, trades, features, targets)
                    meta = {
                        "mode": "exploratory" if name in EXPLORATORY else mode,
                        "rule": name,
                        "slots": n,
                        "cost": cost,
                    }
                    metrics = evaluate(rows, CAPITAL, SPLIT)
                    if len(metrics["months"]) != 119:
                        raise ValueError("unsupported development sample")
                    if name in ("C", "V1", "F75"):
                        ledgers[name, n, cost] = rows
                        controls[name, n, cost] = metrics
                    held = {r["day"]: r["holdings"] for r in rows}
                    stats["held_warnings"] = [
                        w for w, (d, c) in inputs.flags.items() if c in held.get(d, {})
                    ]
                    runs.append({**meta, **metrics, "account": stats})
                    if name in ("C", "F75"):
                        # Finish diagnostics once the matching V1 path exists.
                        _collect(meta, rows, trades, [], metrics, tables)
                    else:
                        events = _diagnose(runs[-1], rows, ledgers)
                        _collect(meta, rows, trades, events, metrics, tables)
            print(mode, name, "complete", flush=True)

    for run in runs:
        name, n, cost = run["rule"], run["slots"], run["cost"]
        if name in ("C", "F75"):
            events = _diagnose(run, ledgers[name, n, cost], ledgers)
            meta = {k: run[k] for k in ("mode", "rule", "slots", "cost")}
            tables["windows"].extend({**meta, **e} for e in events)
        base = controls["C", n, cost]
        ref = controls["V1", n, cost]
        if run["months"] != base["months"] or run["months"] != ref["months"]:
            raise ValueError("misaligned evaluation months")
        run["paired_v1"] = paired(run["monthly_returns"], ref["monthly_returns"])
        run["paired_c"] = paired(run["monthly_returns"], base["monthly_returns"])
        run["annual_delta_c"] = run["annualized_return"] - base["annualized_return"]
        run["relief_c"] = run["max_drawdown"] - base["max_drawdown"]
        run["full_goal"] = (
            run["max_drawdown"] >= -DRAWDOWN_GOAL and run["annual_delta_c"] >= -TOLERANCE
        )
        run["first_pass"] = passes(run, base, "first")
        run["second_pass"] = passes(run, base, "second")
        tables["summary"].append(_summary(run))
    eligible = select(runs)
    report = {
        "version": VERSION,
        "as_of": END.isoformat() + "T15:00:00+08:00",
        "formation": START.isoformat(),
        "status": "RESEARCH_ONLY_DEGRADED",
        "actionable": False,
        "development_only": True,
        "point_in_time_certified": False,
        "policy_use_authorized": False,
        "execution_authorized": False,
        "capital": CAPITAL,
        "anchor": asdict(ANCHOR),
        "bands": BANDS,
        "names": NAMES,
        "exploratory": EXPLORATORY,
        "configs": {mode: asdict(cfg) for mode, cfg in CONFIGS.items()},
        "selection": {
            "candidates": CANDIDATES,
            "split": SPLIT,
            "tolerance": TOLERANCE,
            "goal": DRAWDOWN_GOAL,
            "eligible": eligible,
            "pick": eligible[0] if eligible else None,
            "criterion": "Both slots: improve C drawdown, retain C annual return within tolerance, positive mean excess in complete V1 windows. Maximize the worse mean excess, ties by ID.",
        },
        "verified_account_days": sum(len(x) for x in ledgers.values()),
        **inputs.provenance,
        "runs": runs,
    }
    return report, tables


def _code() -> dict[str, str]:
    files = [ROOT / "scripts" / f"regime_{n}.py" for n in ("market", "inputs", "study", "report")]
    files.extend(
        ROOT / "src/ashare_decision_engine/backtest" / f"{n}.py"
        for n in ("regime", "regime_events", "regime_selection")
    )
    return {
        **_implementation(),
        **{str(p.relative_to(ROOT)): sha256_bytes(p.read_bytes()) for p in files},
    }


def publish(report: Row, tables: Tables, replay: str | None) -> Row:
    from regime_report import render

    report["implementation"] = _code()
    payloads = {name + ".csv": _csv(rows) for name, rows in tables.items()}
    payloads["report.html"] = render(report, tables)
    report["files"] = {name: sha256_bytes(data) for name, data in payloads.items()}
    payloads["manifest.json"] = canonical_json_bytes(report)
    digest = sha256_bytes(payloads["manifest.json"])
    if replay and digest != replay:
        raise ValueError("regime study digest changed")
    folder = OUTPUT / digest
    for name, raw in payloads.items():
        if replay:
            _, prior = read_regular_file_without_symlinks(folder / name)
            if prior != raw:
                raise ValueError("regime artifact differs: " + name)
        else:
            publish_immutable_bytes(
                root=resolve_existing_root(ROOT / "data"), target=folder / name, payload=raw
            )
    return {
        "folder": str(folder),
        "report_sha256": digest,
        "verified": bool(replay),
        "runs": len(report["runs"]),
        "selection": report["selection"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--timing", required=True, help="SHA-256 of the V1 timing report")
    parser.add_argument("--as-of", choices=[END.isoformat() + "T15:00:00+08:00"], required=True)
    parser.add_argument("--replay")
    args = parser.parse_args()
    require_sha256(args.timing, field_name="V1 report")
    if args.replay is not None:
        require_sha256(args.replay, field_name="V2 replay")
    folder = REPORTS / "timing" / args.timing
    print(
        json.dumps(
            {"database": str(args.database.resolve()), "timing": str(folder), "as_of": args.as_of}
        ),
        flush=True,
    )
    inputs = load_inputs(folder, args.database.resolve(strict=True))
    report, tables = compare(inputs)
    print(json.dumps(publish(report, tables, args.replay)))


if __name__ == "__main__":
    main()
