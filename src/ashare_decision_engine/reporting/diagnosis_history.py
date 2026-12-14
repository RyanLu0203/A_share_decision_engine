"""Project frozen V4 research ledgers into aggregate, clock-separated chart series."""

from __future__ import annotations

import csv
import io
import json
import math
from collections.abc import Iterable, Iterator
from pathlib import Path

from ashare_decision_engine.backtest.flow_recovery import NAMES, VERSION
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, verified
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256

CAP_VERSION = "diagnosis-capped-budgets.v1"
RULES = ("C", "R6", "F2")
CAPS = {5: 0.75, 8: 0.90}
AS_OF = "2024-03-29T15:00:00+08:00"


def flow_report(reports: Path, digest: str) -> tuple[Path, Row]:
    require_sha256(digest, field_name="flow study")
    folder = reports / "flow-v4" / digest
    report = json.loads(verified(folder / "manifest.json", digest))
    if (
        report["version"] != VERSION
        or report["as_of"] != AS_OF
        or report["names"] != NAMES
        or report["development_only"] is not True
        or report["point_in_time_certified"] is not False
        or report["formation"] != "2014-04-30"
        or report["capital"] != 100000
        or any(
            report[k] is not False
            for k in ("actionable", "execution_authorized", "policy_use_authorized")
        )
    ):
        raise ValueError("expected frozen development-only V4 report")
    return folder, report


def csv_rows(folder: Path, report: Row, name: str) -> Iterator[dict[str, str]]:
    raw = verified(folder / name, report["files"][name])
    with io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def paths(folder: Path, report: Row, names: Iterable[str]) -> dict[tuple[str, int, int], list[Row]]:
    result: dict[tuple[str, int, int], list[Row]] = {
        (rule, slots, cost): [] for rule in names for slots in CAPS for cost in (1, 2)
    }
    for row in csv_rows(folder, report, "daily.csv"):
        key = row["rule"], int(row["slots"]), int(row["cost"])
        if row["mode"] == "primary" and key in result:
            result[key].append(row)
    for ledger in result.values():
        previous = report["formation"]
        for entry in ledger:
            if entry["signal_day"] != previous or entry["day"] <= previous:
                raise ValueError("discontinuous V4 sessions")
            previous = entry["day"]
        if len(ledger) != 2413 or previous != report["as_of"][:10]:
            raise ValueError("incomplete V4 ledger")
    return result


def summarize(run: Row, ledger: list[Row]) -> Row:
    """Keep daily NAVs for drawdowns, no security-level history or positions."""
    summary = {
        k: run[k]
        for k in (
            "rule",
            "slots",
            "cost",
            "annualized_return",
            "max_drawdown",
            "sharpe",
            "annualized_one_way_turnover",
            "average_cash_weight",
            "peak_day",
            "trough_day",
            "recovery_day",
            "underwater_sessions",
            "yearly_returns",
            "final_nav",
            "total_fees",
            "total_slip",
            "average_names",
        )
    }
    summary["account"] = {
        k: value
        for k, value in run["account"].items()
        if k.startswith("block") or k in ("fills", "orders", "partial", "skipped_lot")
    }
    navs, weights, budgets = [], [], []
    peak, worst = 100000.0, 0.0
    for day in ledger:
        nav = float(day["nav"])
        if not 0 < nav < math.inf:
            raise ValueError("invalid account value")
        peak = max(peak, nav)
        worst = min(worst, nav / peak - 1)
        navs.append(round(nav, 2))
        weights.append(round(10000 * (1 - (float(day["cash"]) + float(day["claims"])) / nav)))
        budgets.append(round(100 * float(day["budget"])))
    if not math.isclose(worst, run["max_drawdown"], abs_tol=1e-9) or not math.isclose(
        navs[-1], run["final_nav"], abs_tol=0.006
    ):
        raise ValueError("V4 metrics and ledger disagree")
    summary.update(nav=navs, weights=weights, budgets=budgets)
    return summary


_FIELDS = (
    "signal_day",
    "regime",
    "fast",
    "liquid",
    "cheap",
    "turnover_ok",
    "sentiment_ok",
    "diffusion_ok",
    "margin_ok",
    "rate_day",
    "margin_day",
    "review",
    "relative_amount",
    "up_share",
    "pe",
    "pb",
    "ten_year",
    "balance_change_3",
    "limit_up",
    "limit_down",
    "break_rate",
    "flow_votes",
    "diffusion_3",
    "shibor_week",
    "yield_gap",
    "term_spread",
)


def _context(folder: Path, report: Row, dates: list[str]) -> list[Row]:
    sessions: list[Row] = [
        {key: row[key] or None for key in _FIELDS}
        for row in csv_rows(folder, report, "context.csv")
        if row["mode"] == "primary"
    ]
    if [r["signal_day"] for r in sessions] != [report["formation"], *dates[:-1]]:
        raise ValueError("incorrect historical signal days")
    for row in sessions:
        day = row["signal_day"]
        if any(row[k] and row[k] >= day for k in ("margin_day", "rate_day")) or (
            row["review"] and row["review"] > day
        ):
            raise ValueError("historical context uses future information")
    return sessions


def _events(folder: Path, report: Row, sessions: list[Row]) -> list[Row]:
    context = {r["signal_day"]: r for r in sessions}
    signals = [r["signal_day"] for r in sessions]
    next_days = dict(zip(signals, [*signals[1:], AS_OF[:10]], strict=True))
    result: list[Row] = []
    for r in csv_rows(folder, report, "execution.csv"):
        if r["rule"] != "F2":
            continue
        day = r["signal_day"]
        c = context[day]
        if (
            next_days[day] != r["day"]
            or not r["cut_day"] <= day < r["day"] <= r["end_day"] <= AS_OF[:10]
        ):
            raise ValueError("invalid historical event clock")
        result.append(
            {
                "slots": int(r["slots"]),
                "signal": day,
                "execution": r["day"],
                "cut": r["cut_day"],
                "lead": int(r["lead_sessions"]),
                "recut": r["recut_10"] == "True",
                "excess": float(r["execution_excess_r6"]) if r["execution_excess_r6"] else None,
                "weight": float(r["weight_close"]),
                "base": float(r["r6_weight_close"]),
                "context": c,
            }
        )
    return result


def _capped(reports: Path, digest: str, flow: str, runs: list[Row]) -> list[Row]:
    archive = read_report(reports, "diagnosis-caps", digest)
    expected = {(rule, n, c) for rule in RULES for n in CAPS for c in (1, 2)}
    if (
        archive["version"] != CAP_VERSION
        or archive["flow_sha256"] != flow
        or archive["as_of"] != AS_OF
        or archive["execution_authorized"] is not False
        or archive["caps"] != {str(k): v for k, v in CAPS.items()}
        or archive["verified_account_days"] != 2413 * len(expected)
    ):
        raise ValueError("unexpected capped experiment")
    base = {(r["rule"], r["slots"], r["cost"]): r for r in runs}
    for path in archive["runs"]:
        key = path["rule"], path["slots"], path["cost"]
        if key not in expected or any(len(path[k]) != 2413 for k in ("budgets", "weights", "nav")):
            raise ValueError("invalid capped paths")
        expected.remove(key)
        peak, worst = 100000.0, 0.0
        for nav, weight in zip(path["nav"], path["weights"], strict=True):
            if not 0 < nav < math.inf or not 0 <= weight <= 10000:
                raise ValueError("invalid capped account mark")
            peak = max(peak, nav)
            worst = min(worst, nav / peak - 1)
        if not math.isclose(worst, path["max_drawdown"], abs_tol=5e-7) or not math.isclose(
            path["nav"][-1], path["final_nav"], abs_tol=0.006
        ):
            raise ValueError("capped series and summary disagree")
        if path["budgets"] != [min(b, round(100 * CAPS[key[1]])) for b in base[key]["budgets"]]:
            raise ValueError("targets changed outside cap")
    if expected:
        raise ValueError("incomplete capped grid")
    return list(archive["runs"])


def history(reports: Path, flow: str, caps: str | None) -> Row:
    folder, report = flow_report(reports, flow)
    # V4 uses the same plan and clock. Only aggregate portfolio series leave the archive.
    ledgers = paths(folder, report, report["names"])
    dates = [r["day"] for r in ledgers["C", 8, 1]]
    sessions = _context(folder, report, dates)
    runs: list[Row] = []
    for run in report["runs"]:
        if run["mode"] != "primary":
            continue
        ledger = ledgers.pop((run["rule"], run["slots"], run["cost"]))
        if dates != [r["day"] for r in ledger]:
            raise ValueError("misaligned account clocks")
        item = summarize(run, ledger)
        item["wealth_vs_r6"] = run.get("wealth_vs_r6")
        item["without_feb2020"] = run.get("without_feb2020")
        runs.append(item)
    if ledgers:
        raise ValueError("missing study path")
    return {
        "asOf": report["as_of"],
        "capital": report["capital"],
        "formation": report["formation"],
        "days": dates,
        "names": report["names"],
        "runs": runs,
        "events": _events(folder, report, sessions),
        "context": sessions,
        "capped": _capped(reports, caps, flow, runs) if caps else [],
        "eligible": report["selection"]["eligible"],
        "ref": {
            k: report["source_sha256"][k] for k in ("joint_report", "macro", "margin", "database")
        },
    }
