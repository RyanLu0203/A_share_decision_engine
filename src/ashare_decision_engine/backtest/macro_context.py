"""Historical close-only macro and valuation context for the R6 recovery experiment."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import date
from math import isfinite
from statistics import fmean


@dataclass(frozen=True, slots=True)
class Valuation:
    earnings_yield: float
    book_yield: float
    count: int


@dataclass(frozen=True, slots=True)
class Curve:
    one_year: float
    ten_year: float


@dataclass(frozen=True, slots=True)
class Settings:
    lag: int = 1
    history: int = 36
    minimum: int = 12
    short: int = 5
    long: int = 20
    votes_required: int = 2
    percentile: float = 0.5

    def __post_init__(self) -> None:
        if not (
            all(
                type(x) is int
                for x in (
                    self.lag,
                    self.minimum,
                    self.history,
                    self.short,
                    self.long,
                    self.votes_required,
                )
            )
            and 1 <= self.lag <= 5
            and 12 <= self.minimum <= self.history <= 60
            and 1 < self.short < self.long
            and 1 <= self.votes_required <= 3
            and 0 < self.percentile < 1
        ):
            raise ValueError("invalid macro settings")


DEFAULT = Settings()


@dataclass(frozen=True, slots=True)
class Context:
    rate_day: date | None
    shibor_week: float | None
    one_year: float | None
    ten_year: float | None
    funding_delta: float | None
    one_year_delta: float | None
    term_spread: float | None
    votes: int | None
    review: date | None
    names: int
    ep: float | None
    bp: float | None
    pe: float | None
    pb: float | None
    yield_gap: float | None
    previous_months: int
    ep_rank: float | None
    bp_rank: float | None
    gap_rank: float | None
    liquid: bool
    cheap: bool
    relative_value: bool


def _rank(x: float, previous: list[float]) -> float:
    return fmean(1.0 if x > y else 0.5 if x == y else 0.0 for y in previous)


def contexts(
    days: list[date],
    curve: dict[date, Curve],
    shibor: dict[date, float],
    valuations: dict[date, Valuation],
    settings: Settings = DEFAULT,
) -> dict[date, Context]:
    """Rates use source dates at least one full equity session earlier.

    Each monthly valuation is held to the next review. Compare today's gap to
    *prior* review dates only, always using the lag applied on each such date.
    """
    if not days or days != sorted(set(days)) or not valuations.keys() <= set(days):
        raise ValueError("invalid macro session or review calendar")
    history: deque[tuple[Valuation, float]] = deque(maxlen=settings.history)
    pool: Valuation | None = None
    review = None
    past: list[tuple[Valuation, float]] = []
    result = {}
    for i, day in enumerate(days):
        j = i - settings.lag
        rate_day = days[j] if j >= 0 else None
        week = one = ten = funding = change = spread = None
        votes = None
        if rate_day is not None:
            if rate_day not in curve or rate_day not in shibor:
                raise ValueError(f"missing dated rate for {rate_day}")
            week = shibor[rate_day]
            one, ten = curve[rate_day].one_year, curve[rate_day].ten_year
            if not all(isfinite(x) and -0.1 < x < 0.5 for x in (week, one, ten)):
                raise ValueError("invalid yield or wrong units")
            spread = ten - one
            if j >= settings.long:
                bank = [shibor[d] for d in days[j - settings.long + 1 : j + 1]]
                funding = fmean(bank[-settings.short :]) - fmean(bank)
                change = one - curve[days[j - settings.long]].one_year
                votes = int(funding <= 0) + int(change <= 0) + int(spread > 0)
        if day in valuations:
            review = day
            pool = valuations[day]
            if not (
                type(pool.count) is int
                and pool.count > 0
                and isfinite(pool.earnings_yield)
                and 0 < pool.book_yield < float("inf")
            ):
                raise ValueError("invalid monthly valuation")
            past = list(history)
            if ten is not None:
                history.append((pool, pool.earnings_yield - ten))
        ep = bp = pe = pb = gap = ep_rank = bp_rank = gap_rank = None
        if pool is not None:
            ep, bp = pool.earnings_yield, pool.book_yield
            pe = 1 / ep if ep > 0 else None
            pb = 1 / bp
            if ten is not None:
                gap = ep - ten
            if len(past) >= settings.minimum and gap is not None:
                ep_rank = _rank(ep, [v.earnings_yield for v, _ in past])
                bp_rank = _rank(bp, [v.book_yield for v, _ in past])
                gap_rank = _rank(gap, [g for _, g in past])
        result[day] = Context(
            rate_day,
            week,
            one,
            ten,
            funding,
            change,
            spread,
            votes,
            review,
            pool.count if pool else 0,
            ep,
            bp,
            pe,
            pb,
            gap,
            len(past),
            ep_rank,
            bp_rank,
            gap_rank,
            votes is not None and votes >= settings.votes_required,
            ep_rank is not None
            and bp_rank is not None
            and (ep_rank + bp_rank) / 2 >= settings.percentile,
            gap_rank is not None and gap_rank >= settings.percentile,
        )
    return result
