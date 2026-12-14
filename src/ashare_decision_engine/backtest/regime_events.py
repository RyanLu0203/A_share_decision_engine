"""Ex-post, paired replay of V1 half-exposure windows. Never used to form signals."""

from __future__ import annotations

from datetime import date
from math import isfinite
from statistics import fmean, median
from typing import Any

type Row = dict[str, Any]


def _validate(paths: tuple[list[Row], ...], capital: float) -> None:
    if not paths[0] or not isfinite(capital) or capital <= 0:
        raise ValueError("expected nonempty paths and positive starting capital")
    previous = None
    for rows in zip(*paths, strict=True):
        signal, day = rows[0]["signal_day"], rows[0]["day"]
        if (
            date.fromisoformat(signal).isoformat() != signal
            or date.fromisoformat(day).isoformat() != day
            or signal >= day
            or (previous is not None and signal != previous)
            or any(r["day"] != day or r["signal_day"] != signal for r in rows)
        ):
            raise ValueError("unaligned recovery window clocks")
        previous = day
        if (
            rows[1]["budget"] not in (0.5, 1.0)
            or rows[2]["budget"] != 1.0
            or any(
                r["budget"] not in (0, 0.25, 0.5, 0.75, 1)
                or not 0 < r["nav"] < float("inf")
                or not 0 <= r["buy_cny"] < float("inf")
                for r in rows
            )
        ):
            raise ValueError("invalid recovery account or reference budget")


def _recut(daily: list[Row], first: int | None) -> bool | None:
    """Check the next ten sessions, including any after the V1 restoration."""
    if first is None:
        return None
    stop = first + 11
    for i in range(first + 1, min(stop, len(daily))):
        if daily[i]["budget"] < daily[i - 1]["budget"]:
            return True
    return False if stop <= len(daily) else None


def analyze_recovery(
    daily: list[Row], reference: list[Row], baseline: list[Row], capital: float
) -> tuple[list[Row], Row]:
    """Pair strategy, V1 and C over identical [cut, restore) execution days.

    Returns include the cut day and exclude the entire V1 restoration day.
    Only upward target changes count as adds. Same-day aggregate buys can
    include monthly rotations, and a higher target can have no fills. Lead
    measures the first add targeting more than 50%, in trading sessions.
    Open windows are reported separately and never enter aggregate metrics.
    """
    paths = (daily, reference, baseline)
    _validate(paths, capital)
    events: list[Row] = []
    stop = 0
    for start, row in enumerate(reference):
        if row["budget"] != 0.5 or start < stop:
            continue
        stop = start + 1
        while stop < len(reference) and reference[stop]["budget"] == 0.5:
            stop += 1
        complete = stop < len(reference)
        adds = [i for i in range(start, stop) if i and daily[i]["budget"] > daily[i - 1]["budget"]]
        first = adds[0] if adds else None
        above = next((i for i in adds if daily[i]["budget"] > 0.5), None)
        full = next((i for i in adds if daily[i]["budget"] == 1), None)
        strategy, v1, c = (
            path[stop - 1]["nav"] / (path[start - 1]["nav"] if start else capital) - 1
            for path in paths
        )
        events.append(
            {
                "cut_day": row["day"],
                "restore_day": reference[stop]["day"] if complete else None,
                "end_day": reference[stop - 1]["day"],
                "complete": complete,
                "sessions": stop - start,
                "first_add_signal_day": daily[first]["signal_day"] if first is not None else None,
                "first_add_day": daily[first]["day"] if first is not None else None,
                "first_add_buy_cny": daily[first]["buy_cny"] if first is not None else None,
                "first_above_half_day": daily[above]["day"] if above is not None else None,
                "first_above_half_buy_cny": daily[above]["buy_cny"] if above is not None else None,
                "lead_sessions": stop - above if complete and above is not None else None,
                "first_full_day": daily[full]["day"] if full is not None else None,
                "recut_10": _recut(daily, first),
                "strategy_return": strategy,
                "v1_return": v1,
                "c_return": c,
                "excess_v1": strategy - v1,
                "excess_c": strategy - c,
            }
        )

    done = [e for e in events if e["complete"]]
    early = [e for e in done if e["lead_sessions"] is not None]
    return events, {
        "completed": len(done),
        "open_windows": len(events) - len(done),
        "early_count": len(early),
        "early_buy_count": sum(e["first_above_half_buy_cny"] > 0 for e in early),
        "median_lead": median(e["lead_sessions"] for e in early) if early else None,
        "recut_10_observed": sum(e["recut_10"] is not None for e in done),
        "recut_10_count": sum(e["recut_10"] is True for e in done),
        "win_rate": fmean(e["excess_v1"] > 0 for e in done) if done else None,
        "mean_excess_v1": fmean(e["excess_v1"] for e in done) if done else None,
        "mean_excess_c": fmean(e["excess_c"] for e in done) if done else None,
    }
