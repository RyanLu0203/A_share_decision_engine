"""V4 early re-entry after R6 cuts. Research only, verified offline inputs."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import macro_study
from flow_inputs import Evidence, evidence
from flow_margin import endpoint
from macro_rates import AS_OF, SOURCES
from macro_study import _attach, _concentration, _context, _summary
from regime_study import _annotate, _collect
from timing_study import CAPITAL, REPORTS, ROOT, START, _csv

from ashare_decision_engine.backtest.flow_context import THRESHOLDS, Sector, flows
from ashare_decision_engine.backtest.flow_events import audit, execution_audit
from ashare_decision_engine.backtest.flow_recovery import (
    CANDIDATES,
    CONTROLS,
    NAMES,
    VERSION,
    fast,
    flow_path,
    screen,
)
from ashare_decision_engine.backtest.joint_metrics import paired
from ashare_decision_engine.backtest.macro_context import Settings, contexts
from ashare_decision_engine.backtest.macro_recovery import (
    MIN_WINDOWS,
    RETURN_TOLERANCE,
    RISK_TOLERANCE,
    STOP_BUFFER,
    passes,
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
OUTPUT = REPORTS / "flow-v4"
# Margin lag, rate lag, use vendor-reported buy less repayment, rules.
SCENARIOS: dict[str, tuple[int, int, bool, tuple[str, ...]]] = {
    "primary": (1, 1, False, (*CONTROLS, "F0", *CANDIDATES)),
    "margin_lag5": (5, 1, False, ("F4", "F5", "F6")),
    "net_proxy": (1, 1, True, ("F4", "F5", "F6")),
    "rates_lag5": (1, 5, False, ("F0", *CANDIDATES)),
}


def compare(source: Evidence) -> tuple[Row, Tables]:
    data = source.base.prior
    days, bars, actions, rights, _ = data.market
    features = observations(data.levels, data.breadth)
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
    for mode, (lag, rate_lag, use_net, names) in SCENARIOS.items():
        macro = contexts(
            sorted(features),
            source.base.curve,
            source.base.shibor,
            source.base.values,
            Settings(lag=rate_lag),
        )
        signals = flows(
            features, source.sentiment, source.sectors, source.margin, lag, use_net=use_net
        )
        for day in days[:-1]:
            f = signals[day]
            tables["context"].append(
                {
                    "mode": mode,
                    "signal_day": day.isoformat(),
                    **_context(macro[day]),
                    **asdict(source.sentiment[day]),
                    **asdict(source.sectors.get(day, Sector(None, 0, 0, None, None))),
                    **asdict(f),
                    "flow_votes": f.votes,
                    "fast": fast(features[day]),
                    "regime": features[day].regime,
                    "relative_amount": features[day].participation.relative_amount,
                    "margin_basis": "buy_less_repaid" if use_net else "balance",
                }
            )
        for name in names:
            market, targets = flow_path(features, macro, signals, name)
            for n in (5, 8):
                for cost in (1, 2) if mode == "primary" else (1,):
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
    tables["opportunities"], opportunities = audit(tables["events"])
    tables["execution"] = execution_audit(tables["daily"], tables["events"], tables["windows"])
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
                        "margin_day",
                        "margin_basis",
                        "balance_change_3",
                        "net_3",
                        "fast",
                        "coverage",
                        "break_rate",
                        "directional_share_3",
                        "diffusion_3",
                        "sentiment_ok",
                        "turnover_ok",
                        "diffusion_ok",
                        "margin_ok",
                        "flow_votes",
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
        "thresholds": asdict(THRESHOLDS),
        "news_sentiment": {
            "available": False,
            "reason": "No time-certified news corpus in this research snapshot.",
        },
        "opportunities": opportunities,
        "settings_by_mode": {
            m: {"margin_lag": lag, "rate_lag": rl, "use_net": net, "rules": names}
            for m, (lag, rl, net, names) in SCENARIOS.items()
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
    return {
        **macro_study._implementation(),
        **{
            str(p.relative_to(ROOT)): sha256_bytes(p.read_bytes())
            for folder in (ROOT / "scripts", ROOT / "src/ashare_decision_engine/backtest")
            for p in folder.glob("flow_*.py")
        },
    }


def publish(report: Row, tables: Tables, replay: str | None) -> Row:
    from flow_report import render

    report["implementation"] = _implementation()
    payloads = {name + ".csv": _csv(rows) for name, rows in tables.items()}
    payloads["report.html"] = render(report, tables)
    report["files"] = {name: sha256_bytes(raw) for name, raw in payloads.items()}
    payloads["manifest.json"] = canonical_json_bytes(report)
    digest = sha256_bytes(payloads["manifest.json"])
    if replay is not None and digest != replay:
        raise ValueError("flow study digest changed")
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
    cli.add_argument("--macro", required=True, help="V3 SHA-256")
    cli.add_argument("--margin", required=True, help="Public financing archive SHA-256")
    cli.add_argument("--replay")
    args = cli.parse_args()
    if args.replay is not None:
        require_sha256(args.replay, field_name="V4 replay")
    database = args.database.resolve(strict=True)
    print(
        json.dumps(
            {
                "database": str(database),
                "macro": args.macro,
                "margin": args.margin,
                "as_of": AS_OF,
                "rate_endpoints": SOURCES,
                "financing_example_urls": {
                    k: endpoint(k, 2014) for k in ("sse", "em-sh", "em-sz", "szse")
                },
            }
        ),
        flush=True,
    )
    source = evidence(database, args.macro, args.margin)
    print(json.dumps(publish(*compare(source), args.replay)))


if __name__ == "__main__":
    main()
