"""V4 ex-post opportunity audit. These outcomes never enter a signal or screen."""

from __future__ import annotations

from math import isfinite
from statistics import fmean
from typing import Any

from ashare_decision_engine.backtest.flow_recovery import CANDIDATES

type Row = dict[str, Any]


def audit(events: list[Row]) -> tuple[list[Row], dict[str, Row]]:
    """Compare first weak-window additions on the primary eight-name, 1x cost path.

    The technical day is F0's first addition. Both delayed and skipped decisions
    defer that opportunity. Classification and mean excess describe F0 at that
    original date, even if the later trial has a different or immature outcome.
    """
    first: dict[tuple[str, str], Row] = {}
    for event in events:
        if (
            event["mode"] != "primary"
            or event["slots"] != 8
            or event["cost"] != 1
            or not event["first"]
            or event["rule"] not in ("F0", *CANDIDATES)
        ):
            continue
        key = event["rule"], event["window_day"]
        if key in first:
            raise ValueError("duplicate first addition in a V4 window")
        first[key] = event

    bases = sorted(window for rule, window in first if rule == "F0")
    pairs: list[Row] = []
    summary: dict[str, Row] = {}
    for rule in CANDIDATES:
        counts = {"accepted": 0, "delayed": 0, "skipped": 0}
        accepted: list[float] = []
        deferred: list[float] = []
        accepted_positive = deferred_positive = 0
        for window in bases:
            base = first["F0", window]
            trial = first.get((rule, window))
            if trial is None:
                decision = "skipped"
            elif trial["day"] < base["day"]:
                raise ValueError("filtered trial precedes F0 technical signal")
            elif trial["day"] == base["day"]:
                decision = "accepted"
            else:
                decision = "delayed"
            counts[decision] += 1
            excess = base["excess_r6_20"]
            if base["complete"]:
                pos = base["positive_20"]
                if (
                    type(pos) is not bool
                    or type(excess) not in (float, int)
                    or not isfinite(excess)
                ):
                    raise ValueError("invalid mature F0 outcome")
                if decision == "accepted":
                    accepted.append(excess)
                    accepted_positive += int(pos)
                else:
                    deferred.append(excess)
                    deferred_positive += int(pos)
            pairs.append(
                {
                    "rule": rule,
                    "window_day": window,
                    "technical_day": base["day"],
                    "decision": decision,
                    "trial_day": trial["day"] if trial else None,
                    "index_return_20_at_technical": base["index_return_20"],
                    "index_return_20_at_trial": trial["index_return_20"] if trial else None,
                    "excess_r6_20_at_technical": excess,
                }
            )
        summary[rule] = {
            **counts,
            "accepted_positive": accepted_positive,
            "accepted_nonpositive": len(accepted) - accepted_positive,
            "deferred_nonpositive": len(deferred) - deferred_positive,
            "deferred_positive": deferred_positive,
            "accepted_mean_excess_r6": fmean(accepted) if accepted else None,
            "deferred_mean_excess_r6": fmean(deferred) if deferred else None,
        }
    return pairs, summary


def execution_audit(daily: list[Row], events: list[Row], windows: list[Row]) -> list[Row]:
    """Pair primary trials with R6 from the signal close, including the execution session."""
    ledger = {
        (r["rule"], r["slots"], r["day"]): r
        for r in daily
        if r["cost"] == 1 and r["mode"] == "primary"
    }
    lead = {
        (w["rule"], w["slots"], w["cut_day"]): w["lead_sessions"]
        for w in windows
        if w["mode"] == "primary" and w["cost"] == 1
    }
    audit_rows = []
    for e in events:
        rule, n = e["rule"], e["slots"]
        if e["mode"] != "primary" or e["cost"] != 1 or rule not in ("F0", *CANDIDATES):
            continue
        row = ledger[rule, n, e["day"]]
        ref = ledger["R6", n, e["day"]]
        if (
            row["budget"] != 0.75
            or ref["budget"] != 0.5
            or not e["first"]
            or row["signal_day"] != e["signal_day"]
        ):
            raise ValueError("unexpected V4 re-entry")
        start = ledger[rule, n, e["signal_day"]]
        base = ledger["R6", n, e["signal_day"]]
        exposure = row["equity_weight_close"] - ref["equity_weight_close"]
        excess = None
        if e["complete"]:
            end = ledger[rule, n, e["end_day"]]
            bench = ledger["R6", n, e["end_day"]]
            excess = end["nav"] / start["nav"] - bench["nav"] / base["nav"]
        audit_rows.append(
            {
                "rule": rule,
                "slots": n,
                "cut_day": e["window_day"],
                **{
                    k: e[k]
                    for k in (
                        "signal_day",
                        "day",
                        "buy_cny",
                        "recut_10",
                        "end_day",
                        "index_return_20",
                        "excess_r6_20",
                    )
                },
                "lead_sessions": lead[rule, n, e["window_day"]],
                "weight_close": row["equity_weight_close"],
                "r6_weight_close": ref["equity_weight_close"],
                "weight_difference": exposure,
                "execution_excess_r6": row["nav"] / start["nav"] - ref["nav"] / base["nav"],
                "including_execution_excess_r6": excess,
            }
        )
    return audit_rows
