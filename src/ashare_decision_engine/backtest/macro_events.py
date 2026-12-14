"""Ex-post reversal labels for V3. Never read by the policy or the candidate screen."""

from __future__ import annotations

from datetime import date
from math import isfinite
from statistics import fmean
from typing import Any

from ashare_decision_engine.backtest.regime import BANDS

type Row = dict[str, Any]
_FORWARD = 20
_RECUT = 10


def _closes(rows: list[Row], r6: list[Row], levels: dict[date, float]) -> list[float]:
    """Align execution closes to both accounts, checking prior-close signal dates."""
    if not rows:
        raise ValueError("empty recovery ledger")
    first = date.fromisoformat(rows[0]["signal_day"])
    last = date.fromisoformat(rows[-1]["day"])
    sessions = sorted(d for d in levels if first <= d <= last)
    if len(sessions) != len(rows) + 1 or any(
        not isfinite(levels[d]) or levels[d] <= 0 for d in sessions
    ):
        raise ValueError("invalid development index calendar or levels")
    for i, (row, ref) in enumerate(zip(rows, r6, strict=True)):
        signal, day = sessions[i : i + 2]
        if not isinstance(row["weak"], bool) or ref["weak"] is not row["weak"]:
            raise ValueError("mismatched V1 window")
        for account, ledger in ((row, rows), (ref, r6)):
            if (
                account["signal_day"] != signal.isoformat()
                or account["day"] != day.isoformat()
                or account["level"] != levels[signal]
                or not 0 < account["nav"] < float("inf")
                or not 0 <= account["buy_cny"] < float("inf")
                or account["budget"] not in BANDS
                or account["from_budget"] not in BANDS
                or (i and account["from_budget"] != ledger[i - 1]["budget"])
            ):
                raise ValueError("inconsistent recovery ledger")
    return [levels[d] for d in sessions[1:]]


def _stats(events: list[Row]) -> Row:
    mature = [e for e in events if e["complete"]]
    positive = sum(e["positive_20"] for e in mature)
    return {
        "events": len(events),
        "observed": len(mature),
        "positive": positive,
        "hit_rate": positive / len(mature) if mature else None,
        "mean_excess_r6": fmean(e["excess_r6_20"] for e in mature) if mature else None,
        "recuts": sum(e["recut_10"] for e in mature),
    }


def diagnose(rows: list[Row], r6: list[Row], levels: dict[date, float]) -> tuple[list[Row], Row]:
    """Audit each weak-market increase above half, even when an order did not fill.

    Window membership uses the previous close's V1 flag. Outcomes start at the
    execution-day close, exclude that day's return, and may span a V1 recovery.
    'index_low_20' is the minimum return from the start to closes 1 through 20.
    The ten-session recut flag matures separately. All outcome summaries require
    twenty subsequent sessions. Multiple events can have overlapping outcomes.
    """
    closes = _closes(rows, r6, levels)
    events: list[Row] = []
    windows = 0
    window_day = None
    for i, row in enumerate(rows):
        if not row["weak"]:
            window_day = None
            continue
        if window_day is None:
            window_day = row["day"]
            windows += 1
        if row["budget"] <= max(row["from_budget"], 0.5):
            continue
        end = i + _FORWARD
        complete = end < len(rows)
        index_return = strategy = reference = low = excess = None
        if complete:
            index_return = closes[end] / closes[i] - 1
            low = min(closes[i + 1 : end + 1]) / closes[i] - 1
            strategy = rows[end]["nav"] / row["nav"] - 1
            reference = r6[end]["nav"] / r6[i]["nav"] - 1
            excess = strategy - reference
        recut = None
        if i + _RECUT < len(rows):
            recut = any(x["budget"] < x["from_budget"] for x in rows[i + 1 : i + _RECUT + 1])
        events.append(
            {
                "window_day": window_day,
                **{k: row[k] for k in ("signal_day", "day", "from_budget", "budget", "buy_cny")},
                "first": not events or events[-1]["window_day"] != window_day,
                "complete": complete,
                "end_day": rows[end]["day"] if complete else None,
                "index_return_20": index_return,
                "index_low_20": low,
                "positive_20": index_return > 0 if index_return is not None else None,
                "strategy_return_20": strategy,
                "r6_return_20": reference,
                "excess_r6_20": excess,
                "recut_10": recut,
            }
        )
    first = _stats([e for e in events if e["first"]])
    return events, {
        "windows": windows,
        **_stats(events),
        **{"first_" + k: v for k, v in first.items()},
    }


def opportunity_audit(events: list[Row]) -> tuple[list[Row], dict[str, Row]]:
    """Hold M0 dates fixed. Separate a delay from a veto and label the original opportunity.

    Use one standard-cost path; index and target signals do not vary by portfolio size.
    Classifications are deliberately computed after simulation, never inside screening.
    """
    first = {
        (e["rule"], e["window_day"]): e
        for e in events
        if e["mode"] == "primary" and e["slots"] == 8 and e["cost"] == 1 and e["first"]
    }
    audit = []
    summary = {}
    for rule in ("M1", "M2", "M3", "M4", "M5"):
        accepted = delayed = skipped = tp = fp = tn = fn = 0
        for (source, window), base in first.items():
            if source != "M0":
                continue
            trial = first.get((rule, window))
            if trial and trial["day"] < base["day"]:
                raise ValueError("filtered trial precedes technical signal")
            decision = (
                "skipped"
                if trial is None
                else "accepted"
                if trial["day"] == base["day"]
                else "delayed"
            )
            accepted += int(decision == "accepted")
            delayed += int(decision == "delayed")
            skipped += int(decision == "skipped")
            if base["complete"]:
                yes = decision == "accepted"
                pos = base["positive_20"]
                tp += int(yes and pos)
                fp += int(yes and not pos)
                tn += int(not yes and not pos)
                fn += int(not yes and pos)
            audit.append(
                {
                    "rule": rule,
                    "window_day": window,
                    "technical_day": base["day"],
                    "decision": decision,
                    "trial_day": trial["day"] if trial else None,
                    "index_return_20_at_technical": base["index_return_20"],
                    "index_return_20_at_trial": trial["index_return_20"] if trial else None,
                }
            )
        summary[rule] = {
            "accepted": accepted,
            "delayed": delayed,
            "skipped": skipped,
            "accepted_positive": tp,
            "accepted_nonpositive": fp,
            "deferred_nonpositive": tn,
            "deferred_positive": fn,
        }
    return audit, summary
