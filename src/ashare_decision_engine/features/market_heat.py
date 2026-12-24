"""Display-only participation and relative strength from the frozen diagnosis panel.

Historical points describe the SAME present cohort. They are not tradable historical
signals. No model, event, score, selection, holding or permission consumes this view.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date
from math import isfinite
from typing import Any

from ashare_decision_engine.features.entry_conditions import PERMISSIONS, RULES

type Row = dict[str, Any]

VERSION = "industry-participation.v1"
# One common panel and one observation clock. Price changes are linked from 100.
SESSIONS = 61
HISTORY = 21
FAST = 5
SLOW = 20
MOVE = 10
LOW = 30
HIGH = 70
PRECISION = 1  # Published heat points; displayed changes and stages use this precision.
RETURN_PRECISION = 4  # Percentage points. Ties share the midpoint of their ranks.


INDEX_SCALE = 100_000  # technical() publishes a five-decimal return index.


def _ratio(numerator: int, denominator: int, precision: int = PRECISION) -> float:
    """Round once, half to even, before breaking ties. Avoid float division at a midpoint."""
    scale: int = 10**precision
    whole, rem = divmod(numerator * scale, denominator)
    if 2 * rem > denominator or (2 * rem == denominator and whole % 2):
        whole += 1
    return whole / scale


def _phase(level: float, change: float) -> str:
    if change >= MOVE:
        return "WARMING"
    if change <= -MOVE:
        return "COOLING"
    return "HIGH" if level >= HIGH else "LOW" if level <= LOW else "STEADY"


def _summary(series: list[float]) -> Row:
    deltas = [round(b - a, PRECISION) for a, b in zip(series, series[FAST:], strict=False)]
    phases = [_phase(x, d) for x, d in zip(series[FAST:], deltas, strict=True)]
    count = 0
    for phase in reversed(phases):
        if phase != phases[-1]:
            break
        count += 1
    return dict(
        series=series,
        change=deltas[-1],
        phase=phases[-1],
        consecutive=count,
        atLeast=count == len(phases),
    )


def _complete(record: Row, symbol: str) -> list[int] | None:
    if not isinstance(record, dict):
        return None
    tech = record.get("tech")
    close, move = record.get("close"), record.get("daily")
    if (
        not isinstance(tech, dict)
        or not isinstance(close, (int, float))
        or isinstance(close, bool)
        or not isfinite(close)
        or close <= 0
        or not isinstance(move, (int, float))
        or isinstance(move, bool)
        or not isfinite(move)
        or record.get("riskLabel") is not False
        or record.get("symbol") != symbol
        or record.get("issues") != []
        or record.get("suspended") is not False
    ):
        return None
    values = tech.get("index")
    if (
        not isinstance(values, list)
        or len(values) != SESSIONS
        or values[0] != 100
        or any(
            type(x) not in (int, float) or not 1 / INDEX_SCALE <= x < 2**53 / INDEX_SCALE
            for x in values
        )
    ):
        return None
    return [round(x * INDEX_SCALE) for x in values]


def _breadth(
    size: int, active: int, up: list[int], above: list[int], minimum: int, coverage: float
) -> Row:
    result = dict(total=size, valid=active)
    if active < minimum or not size or active / size < coverage:
        return result
    # Two equally weighted breadth measures. Unchanged / on-line observations
    # count half; an entirely flat market therefore scores 50, not zero.
    series = [_ratio(25 * (u + a), active) for u, a in zip(up, above, strict=True)]
    return dict(**result, rising=up[-1] / 2, above=above[-1] / 2, **_summary(series))


def _relative(returns: list[float]) -> list[int]:
    """Count two per lower peer, one per tie, excluding the stock itself."""
    ordered = sorted(returns)
    return [bisect_left(ordered, v) + bisect_right(ordered, v) - 1 for v in returns]


def _panel_valid(days: list[str], through: str, formation: str, max_age: int) -> bool:
    if not isinstance(days, list) or len(days) != SESSIONS or days[-1] != through:
        return False
    try:
        parsed = [date.fromisoformat(s) for s in days]
        age = (parsed[-1] - date.fromisoformat(formation)).days
    except (ValueError, TypeError):
        return False
    return 0 <= age <= max_age and parsed == sorted(set(parsed))


def market_heat(data: Row) -> Row:
    """One fixed, point-in-time industry membership. Do not fill absent daily bars."""
    center = data["center"]
    market = center["market"]
    days = market.get("days")
    config = center["policy"]
    minimum = config.get("minPeers")
    coverage = config.get("minCoverage")
    age = config.get("maxMonthAge")
    rows = center.get("rows")
    result = dict(
        version=VERSION,
        through=market["day"],
        formation=data["date"],
        panel=center.get("panel"),
        observed=center.get("observed"),
        policy=dict(
            minPeers=minimum,
            minCoverage=coverage,
            fast=FAST,
            slow=SLOW,
            move=MOVE,
            low=LOW,
            high=HIGH,
        ),
        **PERMISSIONS,
    )
    if (
        center.get("through") != market["day"]
        or type(age) is not int
        or not 0 <= age <= RULES["maxMonthAge"]
        or not _panel_valid(days, market["day"], data["date"], age)
        or not isinstance(rows, dict)
        or type(minimum) is not int
        or minimum < RULES["minPeers"]
        or type(coverage) not in (int, float)
        or not RULES["minCoverage"] <= coverage <= 1
    ):
        return dict(**result, status="STALE_OR_INCOMPLETE")
    counts: dict[str, int] = defaultdict(int)
    cohorts: dict[str, list[tuple[str, list[int]]]] = defaultdict(list)
    names: dict[str, str] = {}
    seen: set[str] = set()
    for stock in data["stocks"]:
        sym = stock["id"]
        if sym in seen:
            return dict(**result, status="DUPLICATE")
        seen.add(sym)
        industry = stock["industry"]
        if not isinstance(industry, str) or not industry.strip() or industry == "--":
            continue
        if names.setdefault(industry, stock["sector"]) != stock["sector"]:
            return dict(**result, status="CONFLICTING_INDUSTRY")
        counts[industry] += 1
        index = _complete(rows.get(sym, {}), sym)
        if index:
            cohorts[industry].append((sym, index))

    groups: dict[str, Row] = {}
    stocks: dict[str, Row] = {}
    total_up, total_above = [0] * HISTORY, [0] * HISTORY
    active = 0
    for industry, total in counts.items():
        members = cohorts[industry]
        valid = len(members)
        active += valid
        up, above = [0] * HISTORY, [0] * HISTORY
        comparable = valid - 1 >= minimum and valid / total >= coverage
        paths: dict[str, list[float]] = {sym: [] for sym, _ in members}
        for j, i in enumerate(range(SESSIONS - HISTORY, SESSIONS)):
            short: list[float] = []
            medium: list[float] = []
            for _, values in members:
                last = values[i]
                earlier = values[i - FAST]
                gap = SLOW * last - sum(values[i - SLOW + 1 : i + 1])
                up[j] += 2 if last > earlier else int(last == earlier)
                above[j] += 2 if gap > 0 else int(gap == 0)
                if comparable:
                    start = values[i - SLOW]
                    short.append(_ratio(100 * (last - earlier), earlier, RETURN_PRECISION))
                    medium.append(_ratio(100 * (last - start), start, RETURN_PRECISION))
            total_up[j] += up[j]
            total_above[j] += above[j]
            if comparable:
                participants = zip(members, _relative(short), _relative(medium), strict=True)
                for k, ((sym, _), a, b) in enumerate(participants):
                    paths[sym].append(_ratio(25 * (a + b), valid - 1))
                    if j == HISTORY - 1:
                        stocks[sym] = dict(
                            industry=industry,
                            peers=valid - 1,
                            return5=short[k],
                            return20=medium[k],
                            rank5=_ratio(50 * a, valid - 1),
                            rank20=_ratio(50 * b, valid - 1),
                            **_summary(paths[sym]),
                        )
        groups[industry] = dict(
            name=names[industry],
            **_breadth(total, valid, up, above, minimum, coverage),
        )
    return dict(
        **result,
        status="OBSERVED",
        days=days[-HISTORY:],
        market=_breadth(len(seen), active, total_up, total_above, minimum, coverage),
        sectors=groups,
        stocks=stocks,
    )
