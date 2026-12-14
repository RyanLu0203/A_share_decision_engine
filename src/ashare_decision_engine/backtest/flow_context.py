"""Daily market behaviour features available at the decision close."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import fsum, isclose

from ashare_decision_engine.backtest.regime import Snapshot


@dataclass(frozen=True, slots=True)
class Thresholds:
    limit_coverage: float = 0.95
    maximum_break_rate: float = 0.50
    relative_amount: float = 1.0
    industry_diffusion: float = 0.55
    votes: int = 3


THRESHOLDS = Thresholds()


@dataclass(frozen=True, slots=True)
class Sentiment:
    count: int
    amount: float
    up_share: float
    down_share: float
    eligible: int
    limit_up: int
    limit_down: int
    touched: int
    broken: int
    break_rate: float | None
    max_streak: int


@dataclass(frozen=True, slots=True)
class Sector:
    diffusion: float | None
    industries: int
    members: int
    top3_share: float | None
    leader: str | None


@dataclass(frozen=True, slots=True)
class Margin:
    balance: int
    bought: int
    repaid: int

    def __post_init__(self) -> None:
        if self.balance <= 0 or any(
            type(x) is not int or x < 0 for x in (self.balance, self.bought, self.repaid)
        ):
            raise ValueError("invalid financing amount")

    @property
    def net(self) -> int:
        return self.bought - self.repaid


@dataclass(frozen=True, slots=True)
class Flow:
    margin_day: date | None
    balance: int | None
    net: int | None
    net_3: int | None
    balance_change: int | None
    balance_change_3: int | None
    directional_share_3: float | None
    diffusion_3: float | None
    coverage: float
    sentiment_ok: bool | None
    turnover_ok: bool | None
    diffusion_ok: bool | None
    margin_ok: bool | None

    @property
    def votes(self) -> int:
        return sum(
            v is True
            for v in (self.sentiment_ok, self.turnover_ok, self.diffusion_ok, self.margin_ok)
        )


def flows(
    snapshots: dict[date, Snapshot],
    sentiment: dict[date, Sentiment],
    sectors: dict[date, Sector],
    margin: dict[date, Margin],
    lag: int = 1,
    *,
    use_net: bool = False,
) -> dict[date, Flow]:
    """Three consecutive sessions only. Unknown inputs never earn a vote."""
    days = sorted(snapshots)
    if (
        not days
        or snapshots.keys() != sentiment.keys()
        or type(lag) is not int
        or lag not in (1, 5)
    ):
        raise ValueError("inconsistent close calendar or lag")
    result = {}
    for i, day in enumerate(days):
        t = sentiment[day]
        p = snapshots[day].participation
        if not (
            t.count == p.count
            and t.count > 0
            and isclose(t.amount, p.amount, rel_tol=1e-10)
            and 0 <= t.up_share <= 1
            and 0 <= t.down_share <= 1
            and t.up_share + t.down_share <= 1.0000000001
            and 0 <= t.limit_up <= t.touched <= t.eligible <= t.count
            and 0 <= t.limit_down <= t.eligible - t.limit_up
            and t.broken == t.touched - t.limit_up
            and t.break_rate == (t.broken / t.touched if t.touched else None)
        ):
            raise ValueError(f"invalid sentiment or V2 turnover mismatch on {day}")
        coverage = t.eligible / t.count
        mood = None
        if coverage >= THRESHOLDS.limit_coverage and t.break_rate is not None:
            mood = t.limit_up > t.limit_down and t.break_rate <= THRESHOLDS.maximum_break_rate
        window = days[max(0, i - 2) : i + 1]
        diffusion = tilt = None
        if len(window) == 3:
            amount = fsum(sentiment[d].amount for d in window)
            tilt = (
                fsum(
                    sentiment[d].amount * (sentiment[d].up_share - sentiment[d].down_share)
                    for d in window
                )
                / amount
            )
            shares = [sectors[d].diffusion for d in window if d in sectors]
            rates = [x for x in shares if x is not None]
            if any(not 0 <= x <= 1 for x in rates):
                raise ValueError("invalid sector diffusion")
            if len(rates) == 3:
                diffusion = fsum(rates) / 3
        j = i - lag
        last = days[j] if j >= 0 else None
        obs = margin.get(last) if last else None
        net3 = change = delta = None
        if j >= 2 and all(d in margin for d in days[j - 2 : j + 1]):
            net3 = sum(margin[d].net for d in days[j - 2 : j + 1])
            if j >= 3 and days[j - 3] in margin:
                delta = margin[days[j]].balance - margin[days[j - 1]].balance
                change = margin[days[j]].balance - margin[days[j - 3]].balance
        result[day] = Flow(
            last if obs else None,
            obs.balance if obs else None,
            obs.net if obs else None,
            net3,
            delta,
            change,
            tilt,
            diffusion,
            coverage,
            mood,
            tilt > 0 and p.relative_amount >= THRESHOLDS.relative_amount
            if tilt is not None and p.relative_amount is not None
            else None,
            diffusion >= THRESHOLDS.industry_diffusion if diffusion is not None else None,
            (obs.net > 0 and net3 > 0 if use_net else delta > 0 and change > 0)
            if obs and net3 is not None and change is not None and delta is not None
            else None,
        )
    return result
