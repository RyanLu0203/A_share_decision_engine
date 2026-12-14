"""Cohort C, retrospective technical timing study. No acquisition or live trading."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import warnings
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
from joint_market import _calendar, load_market
from timing_inputs import check_baseline, load_reference
from timing_prices import load_indicators

from ashare_decision_engine.backtest.joint_metrics import paired
from ashare_decision_engine.backtest.timing import (
    VERSION,
    MarketState,
    StockTape,
    market_states,
    scenarios,
    stock_states,
)
from ashare_decision_engine.backtest.timing_account import run_timed
from ashare_decision_engine.backtest.timing_metrics import evaluate, exposure_control
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "data/reports"
START = date(2014, 4, 30)
END = date(2024, 3, 29)
CAPITAL = 100000.0
type Row = dict[str, Any]
NAMES = {
    "T0": "原始 C 组",
    "T1": "个股站上 20 日均线才新开仓",
    "T2": "跌破此前 20 日收盘低点退出",
    "T3": "同时使用 T1 入场与 T2 退出",
    "T4": "指数走弱时降至半仓",
    "T5": "指数走弱时退出全部仓位",
    "T6": "指数高波动时降至半仓",
    "T7": "指数走弱、高波动各减半档",
    "T8": "T3 个股择时叠加 T7 分档仓位",
}


def select_first(runs: list[Row]) -> tuple[str, list[str]]:
    """Screen only the first 60 months of the main-cost paths, jointly across account sizes."""
    early = {
        (r["rule"], r["slots"]): r["first"]
        for r in runs
        if r["mode"] == "primary" and r["cost"] == 1
    }
    eligible = []
    for code in NAMES:
        if code == "T0":
            continue
        if all(
            early[code, k]["max_drawdown"] > early["T0", k]["max_drawdown"]
            and early[code, k]["annualized_return"] >= early["T0", k]["annualized_return"] - 0.02
            for k in (5, 8)
        ):
            eligible.append(code)
    eligible.sort(key=lambda code: (-min(early[code, k]["max_drawdown"] for k in (5, 8)), code))
    return eligible[0] if eligible else "T0", eligible


def _summary(r: Row) -> Row:
    row = {k: v for k, v in r.items() if not isinstance(v, (dict, list))}
    for prefix in ("first", "second", "control"):
        row.update({f"{prefix}_{k}": v for k, v in r[prefix].items()})
    for field in (
        "fills",
        "blocked",
        "odd_lot_remainder",
        "stale_marks",
        "stale_end",
        "rights_waived",
        "budget_changes",
        "waiting_stock_days",
        "filled_DELAYED_ENTRY",
        "filled_BREAKDOWN",
        "filled_RISK_CUT",
        "filled_MARKET_EXIT",
        "filled_RISK_RESTORE",
        "half_days",
        "flat_days",
    ):
        row[field] = r["account"].get(field, 0)
    return row


def _transitions(daily: list[Row], orders: list[Row]) -> list[Row]:
    """All transactions on the effective day, including coincident monthly rotations."""
    trades: dict[tuple[Any, ...], list[Row]] = {}
    keys = ("mode", "rule", "slots", "cost")
    for order in orders:
        trades.setdefault((*[order[k] for k in keys], order["day"]), []).append(order)
    prior: dict[tuple[Any, ...], float] = {}
    changes = []
    for row in daily:
        if row["mode"] == "constant_75":
            continue
        key = tuple(row[k] for k in keys)
        before = prior.get(key, 1.0)
        prior[key] = row["budget"]
        if row["budget"] == before:
            continue
        fills = trades.get((*key, row["day"]), [])
        changes.append(
            {
                **{
                    k: row[k]
                    for k in (*keys, "signal_day", "day", "level", "index_mean", "volatility")
                },
                "from_budget": before,
                "budget": row["budget"],
                "buy_cny": sum(t["traded"] for t in fills if t["side"] == "BUY"),
                "sell_cny": sum(t["traded"] for t in fills if t["side"] == "SELL"),
                "blocked_orders": sum(t["filled"] == 0 for t in fills),
                "equity_weight_close": (row["nav"] - row["cash"] - row["claims"]) / row["nav"],
            }
        )
    return changes


def _flags(
    notes: list[str], events: dict[date, Any], days: list[date]
) -> dict[str, tuple[str, str]]:
    """Resolve action diagnostics to the relevant held date, before taking any positions."""
    result = {}
    for note in notes:
        parts = note.split()
        field = next((p for p in parts if p.startswith("record=")), None)
        code = next(v for v in parts if v.isdigit() and len(v) == 6)
        if field:
            when = field.split("=")[1]
        else:
            ex = date.fromisoformat(next(v for v in parts if v.startswith("ex=")).split("=")[1])
            records = [e[1] for e in events.get(ex, []) if e[0] == code]
            when = (records[0] if records else days[days.index(ex) - 1]).isoformat()
        result[note] = when, code
    return result


def compare(reference: Path, database: Path) -> tuple[Row, dict[str, list[Row]]]:
    def signature() -> tuple[int, int, int]:
        stat = database.stat()
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

    before = signature()
    plans, saved, manifest = load_reference(reference, database)
    codes = sorted({code for p in plans.values() for group in p.values() for code in group})
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET threads=4")
        with warnings.catch_warnings(record=True) as logs:
            warnings.simplefilter("always")
            days, bars, events, rights, benchmark = load_market(db, codes, START, END)
        _, _, levels = _calendar(db, date(2014, 4, 2), END)
        if any(levels[d] != v for d, v in benchmark.items()):
            raise ValueError("inconsistent benchmark tape")
        adjusted, diagnostics = load_indicators(db, codes, days, bars)
    if signature() != before:
        raise ValueError("research archive changed during run")
    print(
        f"verified {len(codes)} C names, {len(days) - 1} sessions, {len(adjusted)} observations",
        flush=True,
    )
    notes = sorted(str(w.message) for w in logs)
    flags = _flags(notes, events, days)
    states: dict[int, StockTape] = {}
    markets: dict[tuple[int, float, float], dict[date, MarketState]] = {}
    ledgers: dict[tuple[int, int], list[Row]] = {}
    controls: dict[tuple[int, int], Row] = {}
    runs: list[Row] = []
    orders: list[Row] = []
    daily: list[Row] = []
    monthly: list[Row] = []
    for mode, rule in scenarios():
        if rule.stock_window not in states:
            states[rule.stock_window] = stock_states(adjusted, rule.stock_window)
        index_key = (rule.index_window, rule.vol_high, rule.vol_low)
        if index_key not in markets:
            markets[index_key] = market_states(levels, rule)
        detail = mode in ("primary", "constant_75") or (mode == "index_60" and rule.name == "T4")
        for slots in (5, 8):
            for cost in (1, 2) if detail else (1,):
                key = (slots, cost)
                rows, trades, stats = run_timed(
                    plans[slots],
                    slots,
                    CAPITAL,
                    cost,
                    days,
                    bars,
                    events,
                    rights,
                    rule=rule,
                    stock=states[rule.stock_window],
                    market=markets[index_key],
                )
                meta = {"mode": mode, "rule": rule.name, "slots": slots, "cost": cost}
                metrics = evaluate(rows, CAPITAL)
                if rule.name == "T0" and mode == "primary":
                    check_baseline(rows, saved[key])
                    ledgers[key] = rows
                    controls[key] = metrics
                base = controls[key]
                if metrics["months"] != base["months"] or len(metrics["months"]) != 119:
                    raise ValueError("unequal evaluation windows")
                held = {r["day"]: r["holdings"] for r in rows}
                stats["held_warnings"] = [w for w, (d, c) in flags.items() if c in held.get(d, {})]
                run = {
                    **meta,
                    **metrics,
                    "account": stats,
                    "control": exposure_control(ledgers[key], rows, CAPITAL),
                    "annual_delta": metrics["annualized_return"] - base["annualized_return"],
                    "drawdown_relief": metrics["max_drawdown"] - base["max_drawdown"],
                    "paired": paired(metrics["monthly_returns"], base["monthly_returns"]),
                }
                runs.append(run)
                if detail:
                    orders.extend({**meta, **trade} for trade in trades)
                    peak = CAPITAL
                    for row in rows:
                        peak = max(peak, row["nav"])
                        daily.append(
                            {
                                **meta,
                                **row,
                                "drawdown": row["nav"] / peak - 1,
                                "holdings": json.dumps(
                                    row["holdings"], sort_keys=True, separators=(",", ":")
                                ),
                            }
                        )
                for month, ret, original in zip(
                    metrics["months"],
                    metrics["monthly_returns"],
                    base["monthly_returns"],
                    strict=True,
                ):
                    monthly.append(
                        {**meta, "month": month, "net_return": ret, "baseline": original}
                    )
        if mode == "primary":
            print(rule.name, "verified", flush=True)
    pick, eligible = select_first(runs)
    report = {
        "version": VERSION,
        "status": "RESEARCH_ONLY_DEGRADED",
        "development_only": True,
        "actionable": False,
        "policy_use_authorized": False,
        "execution_authorized": False,
        "point_in_time_certified": False,
        "as_of": manifest["as_of"],
        "formation": START.isoformat(),
        "capital": CAPITAL,
        "settings": manifest["settings"],
        "source_tables": manifest["sources"],
        "source_sha256": {
            "joint_report": reference.name,
            "database": manifest["sha256"]["database/fin3083.duckdb"],
            **{k: manifest["files"][k] for k in ("targets.csv", "daily.csv")},
        },
        "price_diagnostics": diagnostics,
        "warnings": notes,
        "c_names": len(codes),
        "baseline_account_days_verified": sum(len(v) for v in ledgers.values()),
        "scenarios": [{"mode": mode, **asdict(rule)} for mode, rule in scenarios()],
        "descriptions": NAMES,
        "pick": pick,
        "eligible": eligible,
        "runs": runs,
        "selection": {
            "split": "2019-05-01",
            "annual_return_tolerance": 0.02,
            "cost": 1,
            "criterion": "Improve both drawdowns in first 60 months, minimize worse drawdown subject to annual return tolerance, ties by ID.",
        },
    }
    return report, {
        "daily": daily,
        "summary": [_summary(r) for r in runs],
        "orders": orders,
        "monthly": monthly,
        "transitions": _transitions(daily, orders),
    }


def _csv(rows: list[Row]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def _implementation() -> dict[str, str]:
    files = [
        ROOT / "scripts" / (n + ".py")
        for n in ("timing_study", "timing_inputs", "joint_market", "timing_prices", "timing_report")
    ]
    files.extend(
        ROOT / "src/ashare_decision_engine/backtest" / (n + ".py")
        for n in ("timing", "timing_account", "timing_metrics", "joint_metrics", "joint_account")
    )
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database", type=Path, required=True, help="Local development archive (read-only)."
    )
    parser.add_argument("--reference", required=True, help="Verified joint-model report SHA-256.")
    parser.add_argument("--as-of", choices=[END.isoformat() + "T15:00:00+08:00"], required=True)
    parser.add_argument(
        "--replay", help="Recalculate a pinned timing study and compare all artifacts."
    )
    args = parser.parse_args()
    require_sha256(args.reference, field_name="joint report")
    if args.replay:
        require_sha256(args.replay, field_name="timing study")
    source = REPORTS / "joint-value-quality" / args.reference
    print(
        json.dumps(
            {
                "database": str(args.database.resolve()),
                "reference": str(source),
                "as_of": args.as_of,
            }
        ),
        flush=True,
    )
    report, tables = compare(source, args.database.resolve(strict=True))
    from timing_report import render

    report["implementation"] = _implementation()
    outputs = {name + ".csv": _csv(table) for name, table in tables.items()}
    outputs["report.html"] = render(
        report,
        [r for r in tables["daily"] if r["cost"] == 1 and r["mode"] == "primary"],
        tables["transitions"],
    )
    report["files"] = {name: sha256_bytes(raw) for name, raw in outputs.items()}
    outputs["manifest.json"] = canonical_json_bytes(report)
    digest = sha256_bytes(outputs["manifest.json"])
    if args.replay and digest != args.replay:
        raise ValueError("timing study inputs or outcome changed")
    folder = REPORTS / "timing" / digest
    for name, raw in outputs.items():
        if args.replay:
            _, old = read_regular_file_without_symlinks(folder / name)
            if raw != old:
                raise ValueError("timing artifact mismatch: " + name)
        else:
            publish_immutable_bytes(
                root=resolve_existing_root(ROOT / "data"), target=folder / name, payload=raw
            )
    print(
        json.dumps(
            {
                "folder": str(folder),
                "report_sha256": digest,
                "verified": bool(args.replay),
                "runs": len(report["runs"]),
                "pick": report["pick"],
                "eligible": report["eligible"],
            }
        )
    )


if __name__ == "__main__":
    main()
