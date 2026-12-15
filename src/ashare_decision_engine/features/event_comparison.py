"""Forward-only paired event diagnostic. Form pairs without inspecting future quotes."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from itertools import combinations
from math import fsum, isfinite, prod
from statistics import fmean
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.features.entry_conditions import PERMISSIONS

type Row = dict[str, Any]
SHANGHAI = ZoneInfo("Asia/Shanghai")
HORIZONS = (3, 5, 10, 20)
CALIPER = 5
VERSION = "prospective-event-pairs.v1"


def _signal(item: Row) -> Row | None:
    result, controls = item["result"], item["comparison"]
    labels: Counter[str] = Counter(item["eventLabels"])
    if (
        result["state"] not in {"PAPER", "WAIT", "WATCH"}
        or not controls["industry"]
        or controls["industry"] == "--"
        or not any(labels[k] for k in ("正向", "负向", "中性"))
        or any(controls[k] is None or not 0 <= controls[k] <= 100 for k in ("value", "timing"))
    ):
        return None
    net = labels["正向"] - labels["负向"]
    return dict(
        symbol=item["symbol"],
        opinion=item["sha"],
        eventReceipt=item["eventReceipt"],
        observed=item["observed"],
        close=item["day"],
        date=datetime.fromisoformat(item["observed"]).astimezone(SHANGHAI).date().isoformat(),
        state=result["state"],
        baseline=result["baseline"],
        direction=(net > 0) - (net < 0),
        **controls,
    )


def match(history: list[Row]) -> tuple[list[Row], Row]:
    """First saved V1.5 result per company/close. Greedy nearest-neighbour, no replacement."""
    ordered = sorted(history, key=lambda i: (datetime.fromisoformat(i["observed"]), i["sha"]))
    counts: Row = dict(total=len(ordered), withoutModel=0, repeated=0, excluded=0, eligible=0)
    cohorts: dict[tuple[str, ...], list[Row]] = defaultdict(list)
    seen, saved = set(), set()
    for row in ordered:
        if not row["eventReceipt"]:
            counts["withoutModel"] += 1
            continue
        key = (row["symbol"], row["day"])
        if key in seen or row["eventReceipt"] in saved:
            counts["repeated"] += 1
            continue
        seen.add(key)
        saved.add(row["eventReceipt"])
        signal = _signal(row)
        if signal is None:
            counts["excluded"] += 1
            continue
        cohort = tuple(signal[k] for k in ("date", "close", "industry", "baseline", "state"))
        cohorts[cohort].append(signal)
        counts["eligible"] += 1
    pairs = []
    for cohort, signals in sorted(cohorts.items()):
        choices = []
        for left, right in combinations(signals, 2):
            if left["direction"] == right["direction"]:
                continue
            gaps = [abs(left[k] - right[k]) for k in ("value", "timing")]
            if max(gaps) <= CALIPER:
                a, b = (left, right) if left["direction"] > right["direction"] else (right, left)
                choices.append((fsum(gaps), a["symbol"], b["symbol"], a, b))
        used: set[str] = set()
        for distance, high, low, a, b in sorted(choices, key=lambda r: r[:3]):
            if high in used or low in used:
                continue
            used.update([high, low])
            pairs.append(
                dict(date=cohort[0], close=cohort[1], distance=distance, higher=a, lower=b)
            )
    counts.update(pairs=len(pairs), unmatched=counts["eligible"] - 2 * len(pairs))
    return pairs, counts


def _forward(symbol: str, window: list[str], quotes: Row) -> float | None:
    daily = []
    for day in window:
        row = quotes.get(day, {}).get(symbol)
        if not row or row[0] is None or not isfinite(float(row[0])) or float(row[0]) <= 0:
            return None
        if day == window[0]:
            continue
        if row[1] is None or not -100 < float(row[1]) < 10000:
            return None
        daily.append(1 + float(row[1]) / 100)
    return prod(daily) - 1


def _paired(pair: Row, sessions: list[str], quotes: Row, h: int, available: str) -> Row:
    # Use the close of the first full session AFTER the opinion, never the earlier news cutoff.
    if pair["date"] < sessions[0]:
        return {"status": "OUTSIDE_WINDOW"}
    days = [s for s in sessions if s > pair["date"]][: h + 1]
    if len(days) != h + 1:
        return {"status": "PENDING"}
    values = dict(start=days[0], end=days[-1], availableAt=available)
    high = _forward(pair["higher"]["symbol"], days, quotes)
    low = _forward(pair["lower"]["symbol"], days, quotes)
    if high is None or low is None:
        return {**values, "status": "INCOMPLETE"}
    control = (high + low) / 2
    return dict(
        **values,
        status="OBSERVED",
        equalPairPct=control * 100,
        higherPct=high * 100,
        lowerPct=low * 100,
        differenceBps=(high - control) * 10000,
    )


def compare(history: list[Row], days: list[str], quotes: Row, available: str) -> Row:
    if (
        not days
        or sorted(set(days)) != days
        or datetime.fromisoformat(available).utcoffset() is None
    ):
        raise ValueError("explicit ordered official sessions and availability required")
    pairs, counts = match(history)
    summary = []
    for h in HORIZONS:
        by_date: dict[str, list[float]] = defaultdict(list)
        coverage: Counter[str] = Counter()
        for pair in pairs:
            result = _paired(pair, days, quotes, h, available)
            pair.setdefault("outcomes", {})[str(h)] = result
            coverage[result["status"]] += 1
            if result["status"] == "OBSERVED":
                by_date[pair["date"]].append(result["differenceBps"])
        daily = [fmean(values) for values in by_date.values()]
        summary.append(
            dict(
                sessions=h,
                matched=len(pairs),
                observed=coverage["OBSERVED"],
                signalDates=len(daily),
                pending=coverage["PENDING"],
                incomplete=coverage["INCOMPLETE"],
                outsideWindow=coverage["OUTSIDE_WINDOW"],
                meanDailyDifferenceBps=fmean(daily) if daily else None,
            )
        )
    return dict(
        version=VERSION,
        maxControlDifference=CALIPER,
        coverage=counts,
        horizons=summary,
        pairs=pairs,
        evidence="DESCRIPTIVE_ONLY" if any(x["observed"] for x in summary) else "INSUFFICIENT",
        newsWeight=0,
        blockers=[
            "OBSERVATIONAL_MATCHES",
            "SELECTION_BIAS",
            "VENDOR_PRICE_CHANGES",
            "NO_COST_OR_FILL_TEST",
            "NO_INDEPENDENT_HOLDOUT",
        ],
        **PERMISSIONS,
    )
