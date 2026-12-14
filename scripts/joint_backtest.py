"""Run the locked historical A-E comparison. Reads only a local development archive."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import warnings
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
from joint_market import load_market
from joint_panel import DATABASE, END, PEER, SECTOR, START, plans

from ashare_decision_engine.backtest.joint_account import Event, simulate
from ashare_decision_engine.backtest.joint_metrics import paired, summarize
from ashare_decision_engine.backtest.joint_signals import VERSION
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

CAPITAL = 100_000.0
ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data/reports/joint-value-quality"
type Row = dict[str, Any]


def csv_bytes(rows: list[Row]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprint(root: Path) -> dict[str, str]:
    files = [
        ROOT / "scripts" / f"joint_{name}.py"
        for name in ("backtest", "annual", "market", "panel", "report")
    ]
    package = ROOT / "src/ashare_decision_engine"
    files.extend(
        package / "backtest" / f"joint_{name}.py" for name in ("account", "metrics", "signals")
    )
    files.extend(
        package / "features" / f"{name}.py"
        for name in ("valuation", "financial_quality", "quality_inputs")
    )
    return {
        **{name: digest(root / name) for name in (DATABASE, PEER, SECTOR)},
        **{str(p.relative_to(ROOT)): digest(p) for p in files},
    }


def _action_exposure(
    notes: list[str], events: dict[date, list[Event]], days: list[date], daily: list[Row]
) -> list[str]:
    """Match warnings on the record close. Unknown actions also flag the preceding close."""
    positions = {r["day"]: r["holdings"] for r in daily}
    found = []
    for note in notes:
        code = re.search(r"\b[0-9]{6}\b", note)
        stamp = re.search(r"(?:record|ex)=([0-9-]{10})", note)
        if not code or not stamp:
            raise ValueError("unrecognized market warning")
        symbol = code[0]
        when = date.fromisoformat(stamp[1])
        if stamp[0].startswith("ex"):
            records = [v[1] for v in events.get(when, []) if v[0] == symbol]
            when = records[0] if records else days[days.index(when) - 1]
        if symbol in positions.get(when.isoformat(), {}):
            found.append(note)
    return found


def _benchmark(days: list[date], levels: dict[date, float]) -> list[Row]:
    return [
        {
            "day": d.isoformat(),
            "nav": CAPITAL * levels[d] / levels[days[0]],
            "cash": 0,
            "traded": 0,
            "fees": 0,
            "slip": 0,
            "names": 0,
        }
        for d in days[1:]
    ]


def _relative_wealth(a: Row, b: Row) -> Row:
    """Ex-post attribution only. Never feed deleted months back into an account."""
    spread = [
        (math.log1p(x) - math.log1p(y), month)
        for x, y, month in zip(a["monthly_returns"], b["monthly_returns"], a["months"], strict=True)
    ]
    best = sorted(spread, reverse=True)

    def pct(pairs: list[tuple[float, str]]) -> float:
        return math.expm1(math.fsum(v for v, _ in pairs))

    return {
        "relative_wealth": pct(spread),
        "first_60": pct(spread[:60]),
        "last_59": pct(spread[60:]),
        "best_month": best[0][1],
        "without_top_1": pct(best[1:]),
        "without_top_3": pct(best[3:]),
    }


def compare(root: Path) -> tuple[Row, dict[str, list[Row]]]:
    with duckdb.connect(str(root / DATABASE), read_only=True) as db:
        db.execute("SET threads=4")
        portfolios, counts, diagnostics = plans(db, root)
        codes = sorted(
            {s for plan in portfolios.values() for target in plan.values() for s in target}
        )
        print(f"Frozen plans: {len(portfolios)}. Historical names: {len(codes)}", flush=True)
        with warnings.catch_warnings(record=True) as observed:
            warnings.simplefilter("always")
            days, bars, events, rights, levels = load_market(db, codes, START, END)
        notes = sorted(str(w.message) for w in observed)
    daily: list[Row] = []
    trades: list[Row] = []
    targets = []
    monthly = []
    runs = []
    summary = []
    pairs = []
    benchmarks = _benchmark(days, levels)
    market = summarize(benchmarks, capital=CAPITAL)
    by_key = {}
    for (mode, k, model), plan in sorted(portfolios.items()):
        for day, picks in sorted(plan.items()):
            targets.append(
                dict(
                    mode=mode,
                    slots=k,
                    model=model,
                    formation=day.isoformat(),
                    names=len(picks),
                    codes="|".join(picks),
                )
            )
        for cost in (1,) if mode == "matched" else (1, 2):
            meta = dict(mode=mode, slots=k, model=model, cost=cost)
            ledger, orders, stats = simulate(plan, k, CAPITAL, cost, days, bars, events, rights)
            stats["warnings_held"] = _action_exposure(notes, events, days, ledger)
            metrics = summarize(ledger, capital=CAPITAL)
            if metrics["months"] != market["months"] or len(metrics["months"]) != 119:
                raise ValueError("unpaired strategy dates")
            run = {
                **meta,
                **metrics,
                "account": stats,
                "empty_slots": sum(k - len(t) for t in plan.values()),
            }
            runs.append(run)
            by_key[mode, k, model, cost] = run
            summary.append(
                {
                    **{a: b for a, b in run.items() if not isinstance(b, (list, dict))},
                    **{
                        key: stats[key]
                        for key in (
                            "orders",
                            "fills",
                            "blocked",
                            "rights_waived",
                            "stale_marks",
                            "stale_end",
                        )
                    },
                    "held_warnings": len(stats["warnings_held"]),
                }
            )
            for month, ret, bret in zip(
                metrics["months"],
                metrics["monthly_returns"],
                market["monthly_returns"],
                strict=True,
            ):
                monthly.append({**meta, "month": month, "return": ret, "H00906": bret})
            daily.extend(
                {
                    **meta,
                    **r,
                    "holdings": json.dumps(r["holdings"], sort_keys=True, separators=(",", ":")),
                }
                for r in ledger
            )
            trades.extend({**meta, **r} for r in orders)
    for k in (5, 8):
        for left, right in (("B", "A"), ("C", "B"), ("D", "C"), ("E", "B"), ("C", "A"), ("E", "C")):
            a, b = (by_key["primary", k, m, 1] for m in (left, right))
            if a["months"] != b["months"]:
                raise ValueError("strategy clocks differ")
            pa, pb = (portfolios["primary", k, m] for m in (left, right))
            pairs.append(
                {
                    "slots": k,
                    "left": left,
                    "right": right,
                    "different_targets": sum(pa[d] != pb[d] for d in pa),
                    **paired(a["monthly_returns"], b["monthly_returns"]),
                    **_relative_wealth(a, b),
                }
            )
    counts["blend_shortlist"] = sum(d["blend_top"] for d in diagnostics)
    counts["passed_shortlist"] = sum(d["blend_top"] and d["screen"] == "PASS" for d in diagnostics)
    counts["profitable_shortlist"] = sum(
        d["blend_top"] and d["screen"] == "PASS" and d["profitable"] for d in diagnostics
    )
    report = {
        "policy": VERSION,
        "capital": CAPITAL,
        "formation_start": START.isoformat(),
        "as_of": END.isoformat() + "T15:00:00+08:00",
        "first_trade": days[1].isoformat(),
        "execution": "risk_exit_v2",
        "development_only": True,
        "point_in_time_certified": False,
        "execution_authorized": False,
        "policy_use_authorized": False,
        "status": "RESEARCH_ONLY_DEGRADED",
        "counts": counts,
        "clock": "review close (Asia/Shanghai) to next session open",
        "settings": {
            "commission_bps": 3,
            "minimum_commission_cny": 5,
            "slippage_bps": 5,
            "sell_stamp_bps": {"2014-05-05": 10, "2023-08-28": 5},
            "lot": 100,
            "cash_rate": 0,
            "max_adv20": 0.01,
            "joint_weights": [0.5, 0.5],
            "stress_multiplier": 2,
            "annual_sessions": 252,
        },
        "warnings": notes,
        "warning_types": dict(Counter(s.split()[0] for s in notes)),
        "benchmark": market,
        "benchmark_symbol": "H00906",
        "runs": runs,
        "pairs": pairs,
        "sources": {
            "universe": "dev.top800 + " + SECTOR,
            "valuation": PEER,
            "ratios": "audit.development_pit_quality",
            "annual": ["dev.statement_versions", "dev.statement_sources"],
            "execution": [
                "dev.price_unique",
                "dev.calendar",
                "dev.tradability",
                "dev.capital_actions",
                "dev.fiscal_dividends",
            ],
            "benchmark": "dev.benchmarks",
        },
    }
    return report, {
        "summary": summary,
        "monthly": monthly,
        "daily": daily,
        "orders": trades,
        "targets": targets,
        "pairs": pairs,
        "diagnostics": diagnostics,
        "benchmark": benchmarks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive", type=Path, required=True, help="Directory containing database/ and results/."
    )
    parser.add_argument("--as-of", required=True, choices=[END.isoformat() + "T15:00:00+08:00"])
    parser.add_argument(
        "--replay", help="Verify original SHA-256 and all regenerated files without publishing."
    )
    args = parser.parse_args()
    root = args.archive.resolve(strict=True)
    if args.replay:
        require_sha256(args.replay, field_name="joint report")
    paths = [root / name for name in (DATABASE, PEER, SECTOR)]

    def signature() -> list[tuple[int, int, int]]:
        return [(p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns) for p in paths]

    before = signature()
    proof = fingerprint(root)
    print(json.dumps({"archive": str(root), "sha256": proof, "as_of": args.as_of}), flush=True)
    report, tables = compare(root)
    if signature() != before:
        raise ValueError("archive changed during review")
    from joint_report import render

    outputs = {name + ".csv": csv_bytes(table) for name, table in tables.items()}
    outputs["report.html"] = render(report, tables["daily"])
    report["sha256"] = proof
    report["files"] = {name: sha256_bytes(raw) for name, raw in outputs.items()}
    outputs["manifest.json"] = canonical_json_bytes(report)
    run = sha256_bytes(outputs["manifest.json"])
    if args.replay and run != args.replay:
        raise ValueError("result, inputs or implementation changed")
    folder = OUTPUT / run
    for name, raw in outputs.items():
        if args.replay:
            _, saved = read_regular_file_without_symlinks(folder / name)
            if saved != raw:
                raise ValueError(f"report file failed replay: {name}")
        else:
            publish_immutable_bytes(
                root=resolve_existing_root(ROOT / "data"), target=folder / name, payload=raw
            )
    print(
        json.dumps(
            {
                "report_sha256": run,
                "folder": str(folder),
                "verified": bool(args.replay),
                "runs": len(report["runs"]),
                "counts": report["counts"],
            }
        )
    )


if __name__ == "__main__":
    main()
