"""Fixed reference levels and same-session outcomes. Purely descriptive, no signals."""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from statistics import fmean
from typing import Any

from ashare_decision_engine.features.diagnosis_candles import pivot_levels

type Row = dict[str, Any]
type Record = tuple[str, str, dict[str, tuple[str, str]]]
VERSION = "retrospective-price-levels.v1"
WINDOW = 20
SEED = 20261215
DRAWS = 10000
BLOCKS = (3, 5, 10)
SIDES = ("support", "resistance")
METHODS = ("pivot", "half_range", "prior_extreme", "channel20")
type Bar = tuple[int, int, int, int]


def cents(raw: list[Any]) -> Bar | None:
    """Require positive unadjusted prices at one-fen precision."""
    if len(raw) != 5:
        return None
    prices = raw[1:]
    if any(type(x) not in (float, int) or not math.isfinite(x) or x <= 0 for x in prices):
        return None
    if any(abs(100 * x - round(100 * x)) > 1e-6 for x in prices):
        return None
    o, h, low, c = (round(100 * v) for v in prices)
    if not 0 < low <= min(o, c) <= max(o, c) <= h:
        return None
    return o, h, low, c


def levels(prior: list[Bar]) -> dict[str, tuple[int, int]]:
    """Sixths of a fen express both thirds and halves exactly. No target bar argument."""
    if len(prior) != WINDOW or prior[-1][1] <= prior[-1][2]:
        raise ValueError("need 20 complete bars and a non-flat last range")
    _, high, low, close = prior[-1]
    twice_p = 4 * (high + low + close)
    radius = 3 * (high - low)
    return {
        "pivot": (twice_p - 6 * high, twice_p - 6 * low),
        "half_range": (6 * close - radius, 6 * close + radius),
        "prior_extreme": (6 * low, 6 * high),
        "channel20": (6 * min(bar[2] for bar in prior), 6 * max(bar[1] for bar in prior)),
    }


def classify(bar: Bar, line: int, side: str) -> str:
    if side not in SIDES or line <= 0:
        raise ValueError("positive reference price and known side required")
    op, hi, lo, close = bar
    sign, extreme = (1, lo) if side == "support" else (-1, hi)
    if (6 * op - line) * sign <= 0:
        return "opened_on_or_beyond"
    if (6 * extreme - line) * sign > 0:
        return "not_reached"
    if 6 * close == line:
        return "at_level"
    return "returned" if (6 * close - line) * sign > 0 else "through"


def intervals(values: list[float], block: int, draws: int = DRAWS) -> list[float] | None:
    """Circular moving-block resampling of paired daily differences, in percentage points."""
    if block < 1 or draws < 1:
        raise ValueError("positive block and draw counts required")
    if len(values) < 2 * block:
        return None
    rng = random.Random(SEED)
    n = len(values)
    spans = [sum(values[(i + j) % n] for j in range(block)) for i in range(n)]
    whole, rest = divmod(n, block)
    tail = [sum(values[(i + j) % n] for j in range(rest)) for i in range(n)]
    estimates = sorted(
        (sum(rng.choices(spans, k=whole)) + rng.choice(tail)) / n for _ in range(draws)
    )
    return [estimates[int(draws * p)] for p in (0.025, 0.975)]


def rate(tally: Counter[str]) -> Row:
    opened = tally["opened_on_or_beyond"]
    tested = sum(tally.values()) - opened
    hits = tested - tally["not_reached"]
    return dict(
        total=sum(tally.values()),
        openedOnOrBeyond=opened,
        tested=tested,
        reached=hits,
        returned=tally["returned"],
        through=tally["through"],
        atLevel=tally["at_level"],
        reachPct=100 * hits / tested if tested else None,
        returnGivenReachPct=100 * tally["returned"] / hits if hits else None,
    )


def summarize(records: list[Record]) -> Row:
    rows: Row = {}
    for j, side in enumerate(SIDES):
        summary = {k: rate(Counter(obs[k][j] for _, _, obs in records)) for k in METHODS}
        paired: dict[str, Counter[str]] = defaultdict(Counter)
        for day, _, obs in records:
            x, y = obs["pivot"][j], obs["half_range"][j]
            if "opened_on_or_beyond" in (x, y):
                continue
            paired[day]["compared"] += 1
            paired[day]["pivot"] += int(x == "returned")
            paired[day]["half"] += int(y == "returned")
        series: list[Row] = [
            dict(
                day=day,
                **counts,
                gapPoints=100 * (counts["pivot"] - counts["half"]) / counts["compared"],
            )
            for day, counts in sorted(paired.items())
        ]
        diffs = [item["gapPoints"] for item in series]
        split = len(diffs) // 2
        rows[side] = dict(
            methods=summary,
            paired=dict(
                daily=series,
                n=sum(r["compared"] for r in series),
                meanGapPoints=fmean(diffs) if diffs else None,
                first=fmean(diffs[:split]) if split else None,
                last=fmean(diffs[split:]) if split else None,
                intervals={str(b): intervals(diffs, b) for b in BLOCKS},
            ),
        )
    return rows


def clean(prices: Row, dates: list[str], bars: list[Bar], symbol: str) -> bool:
    """Sensitivity screen only. An arithmetic mismatch cannot identify a corporate action."""
    for n, day in enumerate(dates):
        quote = prices.get(day, {}).get(symbol)
        if (
            not quote
            or quote[0] is None
            or not math.isclose(100 * float(quote[0]), bars[n][3], abs_tol=1e-6)
        ):
            return False
        if n:
            if quote[1] is None:
                return False
            implied = bars[n - 1][3] * (1 + float(quote[1]) / 100)
            if not math.isfinite(implied) or abs(implied - bars[n][3]) > 0.5 + 1e-7:
                return False
    return True


def collect(
    charts: Row, calendar: list[str], prices: Row
) -> tuple[list[Record], list[Record], Counter[str]]:
    if len(calendar) <= WINDOW or calendar != sorted(set(calendar)):
        raise ValueError("an ordered trading calendar with sufficient history is required")
    raw: list[Record] = []
    checked: list[Record] = []
    excluded: Counter[str] = Counter()
    for symbol, src in sorted(charts.items()):
        by_date: Row = {}
        for row, tag in zip(src["bars"], src["attribution"], strict=True):
            if row[0] in by_date:
                raise ValueError("duplicate daily bar")
            by_date[row[0]] = (row, cents(row), set(tag.split("+")))
        bad = set(src["skipped"])
        for n in range(WINDOW, len(calendar)):
            dates = calendar[n - WINDOW : n + 1]
            if any(d in bad or d not in by_date or by_date[d][1] is None for d in dates):
                excluded["missingOrInvalid"] += 1
                continue
            if any(not {"tencent_day", "sina_day"} <= by_date[d][2] for d in dates):
                excluded["singleSource"] += 1
                continue
            bars = [by_date[d][1] for d in dates]
            if any(b[1] <= b[2] for b in bars[-2:]):
                excluded["flat"] += 1
                continue
            refs = levels(bars[:-1])
            if min(min(pair) for pair in refs.values()) <= 0:
                excluded["nonPositive"] += 1
                continue
            published = pivot_levels([by_date[d][0] for d in dates[-2:]])
            if not published or any(
                abs(published[k] * 600 - v) > 1e-6
                for k, v in zip(("s1", "r1"), refs["pivot"], strict=True)
            ):
                raise ValueError("chart and integer pivot disagree")
            results = {
                name: (classify(bars[-1], pair[0], SIDES[0]), classify(bars[-1], pair[1], SIDES[1]))
                for name, pair in refs.items()
            }
            record = (calendar[n], symbol, results)
            raw.append(record)
            if clean(prices, dates, bars, symbol):
                checked.append(record)
    return raw, checked, excluded
