"""Reprice the same archive under uniform target caps. No new signal search."""

from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

from flow_inputs import evidence
from timing_inputs import check_baseline

from ashare_decision_engine.backtest.regime import ANCHOR
from ashare_decision_engine.backtest.timing import MarketState, Rule
from ashare_decision_engine.backtest.timing_account import run_timed
from ashare_decision_engine.backtest.timing_metrics import evaluate
from ashare_decision_engine.reporting.diagnosis_evidence import Row, save_receipt
from ashare_decision_engine.reporting.diagnosis_history import (
    AS_OF,
    CAP_VERSION,
    CAPS,
    RULES,
    flow_report,
    paths,
    summarize,
)


def _budget_type(value: float) -> type[MarketState]:
    class FixedBudget(MarketState):
        def budget(self, rule: Rule) -> float:
            return value

    return FixedBudget


def overlay(saved: list[Row], cap: float) -> dict[date, MarketState]:
    factories: dict[float, type[MarketState]] = {}
    market = {}
    for row in saved:
        budget = float(row["budget"])
        if budget not in (0.0, 0.25, 0.5, 0.75, 1.0) or cap not in (1.0, *CAPS.values()):
            raise ValueError("unexpected V4 budget or cap")
        target = min(cap, budget)
        if target not in factories:
            factories[target] = _budget_type(target)
        day = date.fromisoformat(row["signal_day"])
        if day in market or day >= date.fromisoformat(row["day"]):
            raise ValueError("invalid V4 execution clock")
        market[day] = factories[target](
            float(row["level"]),
            float(row["index_mean"]) if row["index_mean"] else None,
            float(row["volatility"]) if row["volatility"] else None,
            row["weak"] == "True",
            row["turbulent"] == "True",
        )
    return market


def compare(reports: Path, database: Path, flow: str) -> Path:
    folder, report = flow_report(reports, flow)
    hashes = report["source_sha256"]
    source = evidence(database.resolve(strict=True), hashes["macro"], hashes["margin"])
    if source.provenance["source_sha256"] != hashes:
        raise ValueError("historical inputs differ from pinned V4")
    data = source.base.prior
    days, bars, actions, rights, _ = data.market
    ledgers = paths(folder, report, RULES)
    runs = []
    for (rule, slots, cost), saved in ledgers.items():
        for cap in (1.0, CAPS[slots]):
            daily, _, account = run_timed(
                data.plans[slots],
                slots,
                report["capital"],
                cost,
                days,
                bars,
                actions,
                rights,
                rule=ANCHOR,
                stock={},
                market=overlay(saved, cap),
            )
            if cap == 1:
                check_baseline(daily, saved)
                continue
            result = summarize(
                {
                    "rule": rule,
                    "slots": slots,
                    "cost": cost,
                    "account": account,
                    **evaluate(daily, report["capital"]),
                },
                daily,
            )
            runs.append(result)
            print(
                rule,
                slots,
                cost,
                cap,
                result["annualized_return"],
                result["max_drawdown"],
                flush=True,
            )
    return save_receipt(
        reports,
        "diagnosis-caps",
        {
            "version": CAP_VERSION,
            "flow_sha256": flow,
            "as_of": AS_OF,
            "policy_use_authorized": False,
            "execution_authorized": False,
            "caps": {str(k): v for k, v in CAPS.items()},
            "verified_account_days": 2413 * len(runs),
            "runs": runs,
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flow", required=True)
    parser.add_argument("--as-of", required=True, choices=[AS_OF])
    parser.add_argument("--database", type=Path, required=True)
    args = parser.parse_args()
    print(compare(Path("data/reports").resolve(), args.database, args.flow))
