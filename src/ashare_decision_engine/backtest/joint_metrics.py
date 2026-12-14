"""Performance of marked daily portfolios and paired monthly research comparisons."""

from __future__ import annotations

import math
from datetime import date
from statistics import NormalDist, fmean, stdev
from typing import Any

_SESSIONS = 252
_LAGS = 3
_REQUIRED = frozenset({"day", "nav", "cash", "names", "traded", "fees", "slip"})


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"expected finite numeric {field}")
    return float(value)


def _returns(ends: dict[str, float], capital: float) -> dict[str, float]:
    out = {}
    previous = capital
    for period, nav in ends.items():
        out[period] = nav / previous - 1
        previous = nav
    return out


def summarize(daily: list[dict[str, Any]], *, capital: float) -> dict[str, Any]:
    """Use net closing marks, including first-day costs and any partial calendar periods.

    Costs are informational totals already reflected in NAV. Turnover uses the pre-session
    NAV, with each unit of buy or sell notional counting as half a round trip.
    """
    initial = _number(capital, "capital")
    if initial <= 0 or not daily:
        raise ValueError("expected positive initial capital and at least one daily observation")

    previous = peak = initial
    last = ""
    drawdown = 0.0
    returns: list[float] = []
    turnover: list[float] = []
    cash_weights: list[float] = []
    month_end: dict[str, float] = {}
    year_end: dict[str, float] = {}
    for row in daily:
        if not _REQUIRED.issubset(row):
            raise ValueError("missing daily observation field")
        day = row["day"]
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day or day <= last:
            raise ValueError("daily dates must be increasing ISO dates")
        nav = _number(row["nav"], "nav")
        cash = _number(row["cash"], "cash")
        names = _number(row["names"], "names")
        traded = _number(row["traded"], "traded")
        fees = _number(row["fees"], "fees")
        slip = _number(row["slip"], "slip")
        if nav <= 0 or not 0 <= cash <= nav or names < 0 or not names.is_integer():
            raise ValueError("invalid long-only portfolio mark")
        if min(traded, fees, slip) < 0:
            raise ValueError("negative notional or costs")
        returns.append(nav / previous - 1)
        turnover.append(0.5 * traded / previous)
        cash_weights.append(cash / nav)
        peak = max(peak, nav)
        drawdown = min(drawdown, nav / peak - 1)
        month_end[day[:7]] = year_end[day[:4]] = nav
        previous, last = nav, day

    monthly = _returns(month_end, initial)
    sigma = stdev(returns) if len(returns) > 1 else None
    return {
        "days": len(daily),
        "final_nav": previous,
        "total_return": previous / initial - 1,
        "annualized_return": (previous / initial) ** (_SESSIONS / len(daily)) - 1,
        "max_drawdown": drawdown,
        "annualized_volatility": sigma * math.sqrt(_SESSIONS) if sigma is not None else None,
        "sharpe": fmean(returns) * math.sqrt(_SESSIONS) / sigma if sigma else None,
        "annualized_one_way_turnover": fmean(turnover) * _SESSIONS,
        "total_fees": math.fsum(row["fees"] for row in daily),
        "total_slip": math.fsum(row["slip"] for row in daily),
        "total_traded": math.fsum(row["traded"] for row in daily),
        "average_names": fmean(row["names"] for row in daily),
        "average_cash_weight": fmean(cash_weights),
        "months": list(monthly),
        "monthly_returns": list(monthly.values()),
        "yearly_returns": _returns(year_end, initial),
    }


def paired(left: list[float], right: list[float]) -> dict[str, Any]:
    """Compare aligned monthly net returns, left minus right, without annualizing.

    Use Bartlett weights and the same denominator n for every lag covariance.
    The caller must check calendar alignment. A three-lag interval needs at least four months.
    """
    if not left or len(left) != len(right):
        raise ValueError("expected nonempty monthly return lists of equal length")
    differences = [
        _number(a, "left return") - _number(b, "right return")
        for a, b in zip(left, right, strict=True)
    ]
    n = len(differences)
    mean = fmean(differences)
    se = low = high = None
    if n > _LAGS:
        residuals = [d - mean for d in differences]
        terms = [math.fsum(u * u for u in residuals)]
        for lag in range(1, _LAGS + 1):
            weight = 1 - lag / (_LAGS + 1)
            cross = math.fsum(residuals[i] * residuals[i - lag] for i in range(lag, n))
            terms.append(2 * weight * cross)
        se = math.sqrt(max(0.0, math.fsum(terms))) / n
        margin = NormalDist().inv_cdf(0.975) * se
        low, high = mean - margin, mean + margin
    return {
        "months": n,
        "mean_difference": mean,
        "win_rate": sum(d > 0 for d in differences) / n,
        "nw_lags": _LAGS if se is not None else None,
        "nw_se": se,
        "ci95_low": low,
        "ci95_high": high,
    }
