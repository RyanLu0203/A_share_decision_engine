"""Paired sensitivity of frozen daily paths. No refitting, permutation of tickers or live input."""

from __future__ import annotations

import itertools
from functools import lru_cache
from math import isclose
from random import Random
from statistics import quantiles
from typing import Any

from ashare_decision_engine.backtest import paired_sensitivity as stats
from ashare_decision_engine.backtest.validation_metrics import CAPITAL, EPS

type Row = dict[str, Any]
# final NAV ratio, peak and trough relative to starting capital, internal drawdown, sessions
type Segment = tuple[float, float, float, float, int]
type Outcomes = list[tuple[float, float]]
WINDOWS = (36, 60)
BLOCKS = (3, 6, 12)
SEED = 21012026
DRAWS = 5000


def merge(segments: list[Segment]) -> Segment:
    """Preserve within-block and cross-block drawdowns, including the entering peak."""
    gross = high = low = 1.0
    dd = 0.0
    days = 0
    for final, peak, trough, internal, n in segments:
        dd = min(dd, internal, gross * trough / high - 1)
        high = max(high, gross * peak)
        low = min(low, gross * trough)
        gross *= final
        days += n
    return gross, high, low, dd, days


@lru_cache(maxsize=16)
def samples(n: int, block: int) -> list[list[int]]:
    if not 1 <= block <= n:
        raise ValueError("invalid circular block length")
    gen = Random(SEED + block)
    return [[gen.randrange(n) for _ in range(0, n, block)] for _ in range(DRAWS)]


def distributions(months: list[Segment], block: int) -> Outcomes:
    """Identical resampled calendar blocks for both legs. Shorten the last to the original length."""
    n = len(months)
    starts = samples(n, block)
    extended = months + months
    chunks = [merge(extended[k : k + block]) for k in range(n)]
    last = (n % block) or block
    tail = [merge(extended[k : k + last]) for k in range(n)]
    draws = []
    for seq in starts:
        total, _, _, drawdown, days = merge([*(chunks[i] for i in seq[:-1]), tail[seq[-1]]])
        draws.append((total ** (252 / days) - 1, drawdown))
    return draws


def paths(rows: list[Row], metrics: Row) -> tuple[dict[int, Outcomes], dict[int, Outcomes]]:
    nav = [CAPITAL, *(r["nav"] for r in rows)]
    ends = stats.month_ends([r["day"] for r in rows], metrics["months"])
    windows = stats.windows(nav, ends, metrics["monthly_returns"], WINDOWS)
    months = []
    for start, end in itertools.pairwise(ends):
        _, dd = stats.period(nav, start, end)
        values = nav[start : end + 1]
        months.append(
            (
                nav[end] / nav[start],
                max(values) / nav[start],
                min(values) / nav[start],
                dd,
                end - start,
            )
        )
    total, _, _, drawdown, days = merge(months)
    if not isclose(
        total ** (252 / days) - 1, metrics["annualized_return"], abs_tol=1e-12
    ) or not isclose(drawdown, metrics["max_drawdown"], abs_tol=1e-12):
        raise ValueError("compressed monthly tape changed the full-path statistics")
    return windows, {k: distributions(months, k) for k in BLOCKS}


def paired(a: Outcomes, b: Outcomes) -> Row:
    if not a or len(a) != len(b):
        raise ValueError("need matched resamples")
    net, dd = zip(*[(u - x, v - y) for (u, v), (x, y) in zip(a, b, strict=True)], strict=True)
    pct = quantiles(net, n=40, method="inclusive")
    loss = quantiles(dd, n=40, method="inclusive")
    return dict(
        draws=len(a),
        annualLow=pct[0],
        annualHigh=pct[-1],
        ddLow=loss[0],
        ddHigh=loss[-1],
        higher=sum(d > EPS for d in net),
        shallower=sum(d > EPS for d in dd),
        both=sum(d > EPS and s > EPS for d, s in zip(net, dd, strict=True)),
    )


def analyze(ledgers: Row, metrics: Row, pairs: list[Row], tables: Row) -> None:
    tapes = {name: paths(rows, metrics[name]) for name, rows in ledgers.items()}
    for p in pairs:
        meta = {k: p[k] for k in ("rule", "vs", "slots", "cost")}
        wins, draws = tapes[p["rule"]]
        ref, matched = tapes[p["vs"]]
        for k in WINDOWS:
            tables["windows"].append(
                dict(**meta, length=k, **stats.compare_windows(wins[k], ref[k]))
            )
        for k in BLOCKS:
            tables["bootstrap"].append(dict(**meta, block=k, **paired(draws[k], matched[k])))
