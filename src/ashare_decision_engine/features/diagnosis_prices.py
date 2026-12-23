"""Split-aware dual-price research view. No interpolation, backdating or adjusted fills."""

from __future__ import annotations

from bisect import bisect_right
from math import isclose
from statistics import median
from typing import Any

from ashare_decision_engine.data.providers.diagnosis_history import SOURCE
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_evidence import Row

PRICE_POLICY: Row = dict(
    version="close-normalized.v2",
    precisionCny=0.011,
    lotTolerance=100,
    roundedAmountToleranceCny=10000,
    observations=250,
)


def _score_volume(extra: Row, bar: list[Any], detail: Row, reference: list[Any] | None) -> Row:
    """Verify rounded lot and amount scales against an independent feed and the daily range."""
    day, _, high, low, _ = bar
    sina = extra.get("sina_day", {}).get(day)
    qq = extra.get("tencent_day", {}).get(day)
    exact = detail.get("bars", {}).get(day, {})
    base = reference[5] if reference else None
    money = reference[6] if reference else None
    if not qq or not sina or not qq[1]:
        return {"error": "MISSING_TRADES"}
    shares = sina[0]
    amount = qq[1]
    tol = PRICE_POLICY["roundedAmountToleranceCny"]
    if (
        abs(qq[0] - shares) > PRICE_POLICY["lotTolerance"]
        or (base and base != shares)
        or not (low - 0.01) * shares - tol <= amount <= (high + 0.01) * shares + tol
        or (money and abs(amount - money) > tol)
        or day in detail.get("barConflicts", {})
        or (exact.get("amount_cny") and abs(float(exact["amount_cny"]) - amount) > tol)
    ):
        return {"error": "CONFLICT_TRADES"}
    return dict(
        shares=shares,
        amount=money or amount,
        source="baostock" if money else "tencent_rounded",
        provisional=not money,
    )


def _ratio(index: list[float], days: list[str]) -> dict[str, float]:
    if len(days) != len(index) or any(v <= 0 for v in index):
        return {}
    return {d: index[k] / index[k - 1] for k, d in enumerate(days) if k}


def adjusted(
    receipt: Row,
    day_chart: Row,
    market: Row,
    stock: Row,
    detail: Row | None,
) -> Row:
    """A(t) = raw(t) * backward(t)/backward(T), with T fixed to the observation date.

    A disagreement cuts the usable series. Original candles remain available alongside it.
    Trading-session completeness is checked against the 61-day cross section and historical
    traded bars. A missing latest BaoStock quote is provisional, never a confirmed action.
    """
    cutoff = market["day"]
    if (
        receipt["symbol"] != stock["symbol"]
        or receipt["day"] != cutoff
        or market["days"][-1] != cutoff
    ):
        raise ValueError("unbound price scope")
    factors = receipt["observations"].get(SOURCE, [])
    stamps = [a[0] for a in factors]
    if stamps != sorted(set(stamps)) or (stamps and stamps[-1] > cutoff):
        raise ValueError("future or repeated factor")
    histories = {k: {a[0]: a[1:] for a in values} for k, values in receipt["extra"].items()}
    native = histories.get(SOURCE, {})
    bars = day_chart["bars"]
    quotes = {b[0]: (b, src) for b, src in zip(bars, day_chart["attribution"], strict=True)}
    if (
        list(quotes) != sorted(set(quotes))
        or len(quotes) != len(bars)
        or any(d > cutoff for d in quotes)
    ):
        raise ValueError("future or repeated OHLC")
    ratios = _ratio((stock.get("tech") or {}).get("index", []), market["days"])
    first = bars[0][0] if bars else cutoff
    days = sorted(
        set(quotes)
        | {d for d in (*market["days"], *native, *day_chart["skipped"]) if first <= d <= cutoff}
    )
    combined: list[list[Any]] = []
    raw: list[list[Any]] = []
    units: Row = {}
    volumes: Row = {}
    actions: list[Row] = []
    gaps: Row = {}
    problems: Row = {}
    preliminary = []
    prev_day = None
    latest_factor = factors[-1][1] if factors else None
    tol = PRICE_POLICY["precisionCny"]
    for stamp in days:
        native_row = native.get(stamp)
        point = quotes.get(stamp)
        index = bisect_right(stamps, stamp) - 1
        reason = None
        if not point:
            reason = "NO_MATCHING_BAR"
        elif set(point[1].split("+")) != {"sina_day", "tencent_day"}:
            reason = "SINGLE_FEED"
        elif index < 0:
            reason = "FACTOR_UNAVAILABLE"
        elif native_row and native_row[:4] != point[0][1:]:
            reason = "HISTORICAL_OHLC_DIFFERS"
        elif not native_row and stamp != cutoff:
            reason = "UNCONFIRMED_HISTORY"
        elif stamp == cutoff and (point[0][-1] != stock.get("close") or stock.get("suspended")):
            reason = "CLOSE_DISPUTE"
        if reason is None and point and latest_factor:
            bar = point[0]
            factor = factors[index][1]
            units[stamp] = factor / latest_factor
            is_event = bool(index > 0 and stamps[index] == stamp)
            qq = histories.get("tencent_day", {}).get(stamp)
            if not qq or qq[2] != is_event:
                reason = "UNRESOLVED_ACTION"
            if prev_day and raw:
                theoretical = raw[-1][-1] * units[prev_day] / units[stamp]
                reference = native_row[4] if native_row else None
                implied = bar[-1] / ratios[stamp] if stamp in ratios else None
                if (reference and not isclose(theoretical, reference, abs_tol=tol)) or (
                    implied and not isclose(theoretical, implied, abs_tol=tol)
                ):
                    reason = "REFERENCE_PRICE_DIFFERS"
                elif not reference and not implied:
                    reason = "NO_EX_DATE_CHECK"
                elif is_event and reason is None:
                    actions.append(
                        dict(
                            day=stamp,
                            prior=prev_day,
                            rawClose=raw[-1][-1],
                            reference=reference or implied,
                            factor=factor,
                            before=units[prev_day],
                            after=units[stamp],
                        )
                    )
            elif not native_row and stamp not in ratios:
                reason = "NO_EX_DATE_CHECK"
            if reason is None:
                trade = _score_volume(histories, bar, detail or {}, native_row)
                if "error" in trade:
                    problems[stamp] = trade["error"]
                else:
                    volumes[stamp] = trade
                if not native_row:
                    preliminary.append(stamp)
                raw.append(bar)
                combined.append([stamp, *(v * units[stamp] for v in bar[1:])])
                prev_day = stamp
                continue
        if reason:
            gaps[stamp] = reason
        prev_day = None
        combined.clear()
        raw.clear()
        actions.clear()
    usable = [b[0] for b in combined]
    trades = {d: volumes[d] for d in usable if d in volumes}
    twenty = market["days"][-20:]
    complete = len(twenty) == 20 and usable[-20:] == twenty and all(d in trades for d in twenty)
    changes = stock.get("recentChanges", [])
    stats: Row = {}
    if complete:
        amounts = [trades[d]["amount"] for d in twenty]
        amounts5 = amounts[-5:]
        stats = dict(
            median=median(amounts),
            amountRatio=amounts[-1] / median(amounts),
            provisional=any(trades[d]["provisional"] for d in twenty),
        )
        if len(changes) == 5 and None not in changes:
            stats["participation"] = (
                100
                * sum(
                    v * (1 if r > 0 else 0.5 if r == 0 else 0)
                    for v, r in zip(amounts5, changes, strict=True)
                )
                / sum(amounts5)
            )
    return dict(
        policy=PRICE_POLICY,
        asOf=cutoff,
        observed=receipt["observed"],
        anchor=latest_factor,
        adjusted=combined,
        actions=actions,
        coverage=len(combined),
        factors={d: units[d] for d in usable},
        trades=trades,
        gaps=gaps,
        tradeGaps=problems,
        provisional=preliminary,
        amount20=stats,
        **PERMISSIONS,
    )
