"""V3 R6 recovery experiment. Only local, digest-verified inputs are used here."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from datetime import date
from math import prod
from pathlib import Path
from statistics import fmean
from typing import Any

from macro_inputs import Evidence, evidence
from macro_rates import AS_OF, SOURCES
from regime_study import _annotate, _code, _collect
from timing_study import CAPITAL, REPORTS, ROOT, START, _csv

from ashare_decision_engine.backtest.joint_metrics import paired
from ashare_decision_engine.backtest.macro_context import DEFAULT, Context, Settings, contexts
from ashare_decision_engine.backtest.macro_events import diagnose, opportunity_audit
from ashare_decision_engine.backtest.macro_recovery import (
    CANDIDATES,
    CONTROLS,
    EXPLORATORY,
    MIN_WINDOWS,
    NAMES,
    RETURN_TOLERANCE,
    RISK_TOLERANCE,
    STOP_BUFFER,
    VERSION,
    passes,
    rapid_signals,
    recovery_path,
    screen,
    technical,
)
from ashare_decision_engine.backtest.regime import ANCHOR, observations
from ashare_decision_engine.backtest.regime_events import analyze_recovery
from ashare_decision_engine.backtest.regime_selection import DRAWDOWN_GOAL, SPLIT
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
type Paths = dict[tuple[str, int, int], list[Row]]
OUTPUT = REPORTS / "macro-v3"
SCENARIOS = {
    "primary": (DEFAULT, (*CONTROLS, *CANDIDATES)),
    "exploratory": (DEFAULT, EXPLORATORY),
    "lag5": (Settings(lag=5), ("M1", "M3", "M4", "M5", "M7")),
    "history24": (Settings(history=24), ("M2", "M3", "M4", "M5", "M7")),
    "history60": (Settings(history=60), ("M2", "M3", "M4", "M5", "M7")),
}


def _context(c: Context) -> Row:
    return {k: (v.isoformat() if isinstance(v, date) else v) for k, v in asdict(c).items()}


def _segments(windows: list[Row], early: bool | None) -> Row:
    group = [
        w
        for w in windows
        if w["complete"]
        and (early is None or (w["restore_day"] < SPLIT if early else w["cut_day"] >= SPLIT))
    ]
    return {
        "count": len(group),
        "early": sum(w["lead_sessions"] is not None for w in group),
        "wins": sum(w["excess_r6"] > 0 for w in group),
        "mean_vs_r6": fmean(w["excess_r6"] for w in group) if group else None,
    }


def _concentration(run: Row, defense: Row) -> Row:
    """Exclude a month only from compounded returns, never from the account path."""
    if run["months"] != defense["months"]:
        raise ValueError("misaligned R6 months")
    ratios = [
        (1 + a) / (1 + b)
        for a, b in zip(run["monthly_returns"], defense["monthly_returns"], strict=True)
    ]
    best = max(range(len(ratios)), key=lambda i: ratios[i])
    growth = prod(ratios)
    return {
        "wealth_vs_r6": growth - 1,
        "best_month": run["months"][best],
        "without_best": growth / ratios[best] - 1,
        "without_feb2020": growth / ratios[run["months"].index("2020-02")] - 1,
    }


def _summary(run: Row) -> Row:
    out = {k: v for k, v in run.items() if not isinstance(v, (dict, list))}
    for key in (
        "first",
        "second",
        "first_windows",
        "second_windows",
        "all_windows",
        "diagnostics",
        "paired_r6",
    ):
        out.update({f"{key}_{k}": v for k, v in run[key].items()})
    for k in ("fills", "blocked", "stale_marks", "rights_waived"):
        out[k] = run["account"].get(k, 0)
    return out


def _attach(
    meta: Row,
    run: Row,
    rows: list[Row],
    controls: Paths,
    levels: dict[date, float],
    r6_windows: dict[tuple[int, int], dict[str, float]],
    tables: Tables,
) -> None:
    n, cost = meta["slots"], meta["cost"]
    windows, _ = analyze_recovery(rows, controls["V1", n, cost], controls["C", n, cost], CAPITAL)
    ref = r6_windows[n, cost]
    if [w["cut_day"] for w in windows] != list(ref):
        raise ValueError("different V1 defense spells")
    for w in windows:
        w.update(r6_return=ref[w["cut_day"]], excess_r6=w["strategy_return"] - ref[w["cut_day"]])
        tables["windows"].append({**meta, **w})
    events, diagnostics = diagnose(rows, controls["R6", n, cost], levels)
    tables["events"].extend({**meta, **e} for e in events)
    run.update(
        first_windows=_segments(windows, True),
        second_windows=_segments(windows, False),
        all_windows=_segments(windows, None),
        diagnostics=diagnostics,
    )


def compare(source: Evidence) -> tuple[Row, Tables]:
    data = source.prior
    days, bars, actions, rights, _ = data.market
    features = observations(data.levels, data.breadth)
    rapid = rapid_signals(features)
    tables: Tables = {
        name: []
        for name in (
            "daily",
            "transitions",
            "orders",
            "monthly",
            "windows",
            "events",
            "summary",
            "context",
        )
    }
    runs: list[Row] = []
    controls: Paths = {}
    metrics: dict[tuple[str, int, int], Row] = {}
    r6_windows: dict[tuple[int, int], dict[str, float]] = {}
    for mode, (settings, names) in SCENARIOS.items():
        indicators = contexts(
            sorted(features), source.curve, source.shibor, source.values, settings
        )
        for day in days[:-1]:
            tables["context"].append(
                {
                    "mode": mode,
                    "signal_day": day.isoformat(),
                    **_context(indicators[day]),
                    "technical": technical(features[day]),
                    "rapid": rapid[day],
                    "regime": features[day].regime,
                }
            )
        for name in names:
            market, targets = recovery_path(features, indicators, name)
            for n in (5, 8):
                for cost in (1, 2) if mode in ("primary", "exploratory") else (1,):
                    key = (name, n, cost)
                    meta = {
                        "mode": mode,
                        "rule": name,
                        "slots": n,
                        "cost": cost,
                    }
                    rows, trades, account = run_timed(
                        data.plans[n],
                        n,
                        CAPITAL,
                        cost,
                        days,
                        bars,
                        actions,
                        rights,
                        rule=ANCHOR,
                        stock={},
                        market=market,
                    )
                    _annotate(rows, trades, features, targets)
                    held = {r["day"]: r["holdings"] for r in rows}
                    account["held_warnings"] = [
                        w for w, (d, c) in data.flags.items() if c in held.get(d, {})
                    ]
                    run = {**meta, **evaluate(rows, CAPITAL, SPLIT), "account": account}
                    if name in CONTROLS:
                        source.verify(key, rows)
                        controls[key] = rows
                        metrics[key] = run
                        if name == "R6":
                            windows, _ = analyze_recovery(
                                rows, controls["V1", n, cost], controls["C", n, cost], CAPITAL
                            )
                            r6_windows[n, cost] = {
                                w["cut_day"]: w["strategy_return"] for w in windows
                            }
                    else:
                        _attach(meta, run, rows, controls, data.levels, r6_windows, tables)
                    _collect(meta, rows, trades, [], run, tables)
                    runs.append(run)
            print(mode, name, "complete", flush=True)

    for run in runs:
        n, cost, name = run["slots"], run["cost"], run["rule"]
        if name in CONTROLS:
            meta = {k: run[k] for k in ("mode", "rule", "slots", "cost")}
            _attach(meta, run, controls[name, n, cost], controls, data.levels, r6_windows, tables)
        c = metrics["C", n, cost]
        defense = metrics["R6", n, cost]
        if run["months"] != c["months"] or len(run["months"]) != 119:
            raise ValueError("different return months")
        run.update(
            **_concentration(run, defense),
            paired_r6=paired(run["monthly_returns"], defense["monthly_returns"]),
            paired_c=paired(run["monthly_returns"], c["monthly_returns"]),
            annual_delta_c=run["annualized_return"] - c["annualized_return"],
            annual_delta_r6=run["annualized_return"] - defense["annualized_return"],
            dd_relief_c=run["max_drawdown"] - c["max_drawdown"],
            dd_relief_r6=run["max_drawdown"] - defense["max_drawdown"],
            first_pass=passes(run, c, defense, "first"),
            second_pass=passes(run, c, defense, "second"),
            full_goal=run["max_drawdown"] >= -DRAWDOWN_GOAL
            and run["annualized_return"] >= c["annualized_return"] - RETURN_TOLERANCE,
        )
        tables["summary"].append(_summary(run))
    eligible = screen(runs)
    tables["opportunities"], opportunities = opportunity_audit(tables["events"])
    dates = {(r["mode"], r["signal_day"]): r for r in tables["context"]}
    for kind in ("transitions", "events"):
        for row in tables[kind]:
            observed = dates[row["mode"], row["signal_day"]]
            row.update(
                {
                    k: observed[k]
                    for k in (
                        "review",
                        "rate_day",
                        "votes",
                        "ep_rank",
                        "bp_rank",
                        "gap_rank",
                        "liquid",
                        "cheap",
                        "relative_value",
                        "technical",
                        "rapid",
                    )
                }
            )
    report = {
        "version": VERSION,
        "as_of": AS_OF,
        "formation": START.isoformat(),
        "capital": CAPITAL,
        "status": "RESEARCH_ONLY_DEGRADED",
        "actionable": False,
        "development_only": True,
        "point_in_time_certified": False,
        "policy_use_authorized": False,
        "execution_authorized": False,
        "verified_account_days": sum(len(x) for x in controls.values()),
        "names": NAMES,
        "exploratory": EXPLORATORY,
        "opportunities": opportunities,
        "settings_by_mode": {
            m: {"settings": asdict(cfg), "rules": names} for m, (cfg, names) in SCENARIOS.items()
        },
        "selection": {
            "eligible": eligible,
            "pick": eligible[0] if eligible else None,
            "candidates": CANDIDATES,
            "split": SPLIT,
            "min_early_windows": MIN_WINDOWS,
            "c_annual_tolerance": RETURN_TOLERANCE,
            "r6_drawdown_tolerance": RISK_TOLERANCE,
            "full_goal": DRAWDOWN_GOAL,
            "stop_buffer": STOP_BUFFER,
            "criterion": "First period both sizes, improve R6 annual and mean spell return, improve C drawdown within tolerances. Rank by weaker mean advantage then ID.",
        },
        **source.provenance,
        "runs": runs,
    }
    return report, tables


def _implementation() -> dict[str, str]:
    files = [
        ROOT / "scripts" / f"{name}.py"
        for name in (
            "joint_panel",
            "macro_rates",
            "macro_shibor",
            "macro_valuation",
            "macro_inputs",
            "macro_study",
            "macro_report",
        )
    ]
    files.extend(
        ROOT / "src/ashare_decision_engine/backtest" / f"macro_{name}.py"
        for name in ("context", "recovery", "events")
    )
    files.append(ROOT / "src/ashare_decision_engine/data/providers/public_rates.py")
    return {**_code(), **{str(p.relative_to(ROOT)): sha256_bytes(p.read_bytes()) for p in files}}


def publish(report: Row, tables: Tables, replay: str | None) -> Row:
    from macro_report import render

    report["implementation"] = _implementation()
    payloads = {name + ".csv": _csv(rows) for name, rows in tables.items()}
    payloads["report.html"] = render(report, tables)
    report["files"] = {name: sha256_bytes(raw) for name, raw in payloads.items()}
    payloads["manifest.json"] = canonical_json_bytes(report)
    digest = sha256_bytes(payloads["manifest.json"])
    if replay is not None and digest != replay:
        raise ValueError("macro study digest changed")
    folder = OUTPUT / digest
    for name, raw in payloads.items():
        if replay is not None:
            _, prior = read_regular_file_without_symlinks(folder / name)
            if prior != raw:
                raise ValueError("macro artifact differs: " + name)
        else:
            publish_immutable_bytes(
                root=resolve_existing_root(ROOT / "data"), target=folder / name, payload=raw
            )
    return {
        "folder": str(folder),
        "report_sha256": digest,
        "verified": replay is not None,
        "runs": len(report["runs"]),
        "selection": report["selection"],
    }


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--as-of", required=True, choices=[AS_OF])
    cli.add_argument("--database", type=Path, required=True)
    cli.add_argument("--regime", required=True, help="V2 SHA-256")
    cli.add_argument("--rates", required=True, help="Public rate archive SHA-256")
    cli.add_argument("--replay")
    args = cli.parse_args()
    if args.replay is not None:
        require_sha256(args.replay, field_name="V3 replay")
    database = args.database.resolve(strict=True)
    print(
        json.dumps(
            {
                "database": str(database),
                "regime": args.regime,
                "rates": args.rates,
                "as_of": AS_OF,
                "endpoints": SOURCES,
            }
        ),
        flush=True,
    )
    source = evidence(database, args.regime, args.rates)
    print(json.dumps(publish(*compare(source), args.replay)))


if __name__ == "__main__":
    main()
