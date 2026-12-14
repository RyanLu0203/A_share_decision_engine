"""Post-trade risk attribution for monthly C-account timing comparisons."""

from __future__ import annotations

from bisect import bisect_left
from datetime import date
from typing import Any

from ashare_decision_engine.backtest.joint_metrics import summarize

type Row = dict[str, Any]
_FORMATION_DAY = "2014-04-30"
_WINDOW = ("total_return", "max_drawdown", "annualized_return", "average_cash_weight", "sharpe")


def _episode(daily: list[Row], capital: float) -> Row:
    # The last high before a fall sets its start. Keep the first equally deep trough.
    marks = [capital, *(r["nav"] for r in daily)]
    days = [_FORMATION_DAY, *(r["day"] for r in daily)]
    high = peak = trough = 0
    worst = 0.0
    for i, nav in enumerate(marks):
        if nav >= marks[high]:
            high = i
        drawdown = nav / marks[high] - 1
        if drawdown < worst:
            worst = drawdown
            peak, trough = high, i
    recovery = (
        next((j for j in range(trough + 1, len(marks)) if marks[j] >= marks[peak]), None)
        if trough
        else None
    )
    return {
        "peak_day": days[peak] if trough else None,
        "trough_day": days[trough] if trough else None,
        "recovery_day": days[recovery] if recovery is not None else None,
        "underwater_sessions": ((recovery or len(daily)) - peak) if trough else 0,
    }


def evaluate(daily: list[Row], capital: float, split: str = "2019-05-01") -> Row:
    """Identify the deepest episode and split before the first session on or after split.

    Duration counts trading intervals from the peak to the first recovery, or to
    the last observed session if still underwater. The initial capital is the
    formation close. Each segment starts from the preceding close's NAV.
    """
    result = summarize(daily, capital=capital)
    if daily[0]["day"] <= _FORMATION_DAY:
        raise ValueError("expected sessions after the initial formation close")
    if not isinstance(split, str) or date.fromisoformat(split).isoformat() != split:
        raise ValueError("expected ISO split date")
    cut = bisect_left(daily, split, key=lambda row: row["day"])
    if not 0 < cut < len(daily):
        raise ValueError("expected sessions on both sides of the split")
    result.update(_episode(daily, capital))
    loss = -result["max_drawdown"]
    result["calmar"] = result["annualized_return"] / loss if loss else None
    for key, segment, initial in (
        ("first", daily[:cut], capital),
        ("second", daily[cut:], daily[cut - 1]["nav"]),
    ):
        metrics = summarize(segment, capital=initial)
        result[key] = {name: metrics[name] for name in _WINDOW}
    return result


def exposure_control(baseline: list[Row], variant: list[Row], capital: float) -> Row:
    """Ex-post diagnostic only. The full-window exposure ratio cannot enter signals.

    Scale baseline daily net returns by a constant to match the variant's mean
    invested weight (one minus mean cash weight), with a zero-rate cash leg.
    This statistical comparison does not simulate rebalancing costs or borrowing.
    """
    base = summarize(baseline, capital=capital)
    alt = summarize(variant, capital=capital)
    if [r["day"] for r in baseline] != [r["day"] for r in variant]:
        raise ValueError("expected the same sessions for both accounts")
    invested = 1 - base["average_cash_weight"]
    if invested <= 0:
        raise ValueError("baseline has no invested exposure")
    scale = (1 - alt["average_cash_weight"]) / invested
    control = base
    if scale != 1:
        previous = nav = capital
        synthetic = []
        for row in baseline:
            nav *= 1 + scale * (row["nav"] / previous - 1)
            previous = row["nav"]
            synthetic.append(
                dict(day=row["day"], nav=nav, cash=0, names=0, traded=0, fees=0, slip=0)
            )
        control = summarize(synthetic, capital=capital)
    return {
        "ex_post_only": True,
        "scale": scale,
        **{key: control[key] for key in ("annualized_return", "max_drawdown", "sharpe")},
    }
