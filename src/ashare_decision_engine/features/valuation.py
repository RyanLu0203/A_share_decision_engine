"""Monthly, non-financial A-share research factors. No I/O or portfolio permissions."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class ValuationPolicy(_Frozen):
    version: Literal["industry-value.fy.v1"] = "industry-value.fy.v1"
    minimum_peers_including_self: Literal[10] = 10
    maximum_year_end_age_days: Literal[550] = 550
    rank_weights: tuple[Literal[1], Literal[1], Literal[1]] = (1, 1, 1)
    selected_fraction: Literal["1/5"] = "1/5"


POLICY = ValuationPolicy()


class Observation(_Frozen):
    """An already PIT-filtered cross-section. Monetary quantities are CNY, not ten-thousands."""

    symbol: Annotated[str, Field(pattern=r"^(?:60[0-9]{4}\.SH|00[0-9]{4}\.SZ)$")]
    industry: Annotated[str, Field(min_length=1)] | None = None
    market_cap: Decimal | None = None
    pb_mrq: Decimal | None = None
    pe_ttm: Decimal | None = None
    period_end: date | None = None
    equity: Decimal | None = None
    profit: Decimal | None = None
    cfo: Decimal | None = None
    ebit: Decimal | None = None
    interest_bearing_debt: Decimal | None = None
    preferred_equity: Decimal | None = None
    minority_interest: Decimal | None = None
    cash_equivalents: Decimal | None = None

    @model_validator(mode="after")
    def _annual_dates(self) -> Self:
        if self.industry is not None and self.industry != self.industry.strip():
            raise ValueError("noncanonical industry")
        if self.period_end is not None:
            if (self.period_end.month, self.period_end.day) != (12, 31):
                raise ValueError("annual period required")
        elif any(
            v is not None
            for v in (
                self.equity,
                self.profit,
                self.cfo,
                self.ebit,
                self.interest_bearing_debt,
                self.preferred_equity,
                self.minority_interest,
                self.cash_equivalents,
            )
        ):
            raise ValueError("annual amounts require period_end")
        return self


class Factors(_Frozen):
    # The first two are diagnostics only. They never fill the FY columns below.
    bp_mrq: Decimal | None
    ep_ttm: Decimal | None
    bp: Decimal | None
    ep: Decimal | None
    cfo_p: Decimal | None
    enterprise_value: Decimal | None
    ebit_ev: Decimal | None
    issues: tuple[str, ...]


class Ranking(_Frozen):
    peers: int
    bp_percentile: Decimal
    ep_percentile: Decimal
    cfo_p_percentile: Decimal
    blend3: Decimal
    bp_position: int
    blend3_position: int
    bp_selected: bool
    blend3_selected: bool


class ValuationRow(_Frozen):
    observation: Observation
    factors: Factors
    ranking: Ranking | None
    exclusions: tuple[str, ...]


def _bridge(r: Observation, cap: Decimal) -> Decimal | None:
    debt, preferred = r.interest_bearing_debt, r.preferred_equity
    minority, cash = r.minority_interest, r.cash_equivalents
    if debt is None or preferred is None or minority is None or cash is None:
        return None
    if min(debt, preferred, minority, cash) < 0:
        return None
    return cap + debt + preferred + minority - cash


def _factors(r: Observation, day: date) -> Factors:
    issues: list[str] = []
    mrq = 1 / r.pb_mrq if r.pb_mrq is not None and r.pb_mrq > 0 else None
    ttm = 1 / r.pe_ttm if r.pe_ttm else None
    if mrq is None:
        issues.append("PB_MRQ_MISSING_OR_NONPOSITIVE")
    if ttm is None:
        issues.append("PE_TTM_MISSING_OR_ZERO")
    cap = r.market_cap
    if cap is None or cap <= 0:
        issues.append("MARKET_CAP_MISSING_OR_NONPOSITIVE")
    if r.period_end is None:
        issues.append("NO_VISIBLE_FY")
    elif r.period_end > day:
        raise ValueError("future financial period")
    elif (day - r.period_end).days > POLICY.maximum_year_end_age_days:
        issues.append("STALE_FY")
    else:
        if r.equity is None or r.equity <= 0:
            issues.append("EQUITY_MISSING_OR_NONPOSITIVE")
        if r.profit is None:
            issues.append("MISSING_PROFIT")
        if r.cfo is None:
            issues.append("MISSING_CFO")
        if cap is not None and cap > 0:
            ev = _bridge(r, cap)
            if ev is None or ev <= 0:
                issues.append("EV_INCOMPLETE_OR_NONPOSITIVE")
            if r.ebit is None:
                issues.append("MISSING_EBIT")
            return Factors(
                bp_mrq=mrq,
                ep_ttm=ttm,
                bp=r.equity / cap if r.equity is not None and r.equity > 0 else None,
                ep=r.profit / cap if r.profit is not None else None,
                cfo_p=r.cfo / cap if r.cfo is not None else None,
                enterprise_value=ev,
                ebit_ev=r.ebit / ev if r.ebit is not None and ev is not None and ev > 0 else None,
                issues=tuple(issues),
            )
    return Factors(
        bp_mrq=mrq,
        ep_ttm=ttm,
        bp=None,
        ep=None,
        cfo_p=None,
        enterprise_value=None,
        ebit_ev=None,
        issues=tuple(issues),
    )


def _twice_midrank(values: list[Decimal]) -> list[int]:
    # Integer half-ranks keep exact ties intact even when 1/n has no decimal expansion.
    indices = sorted(range(len(values)), key=values.__getitem__)
    result = [0] * len(values)
    left = 0
    while left < len(values):
        end = left + 1
        while end < len(values) and values[indices[end]] == values[indices[left]]:
            end += 1
        for index in indices[left:end]:
            result[index] = left + 1 + end
        left = end
    return result


def _rank(group: dict[str, tuple[Decimal, Decimal, Decimal]]) -> dict[str, Ranking]:
    symbols = sorted(group)
    n = len(symbols)
    bp, ep, cfo = (_twice_midrank([group[s][i] for s in symbols]) for i in range(3))
    w_bp, w_ep, w_cfo = POLICY.rank_weights
    blend = [w_bp * b + w_ep * e + w_cfo * c for b, e, c in zip(bp, ep, cfo, strict=True)]
    slots = int(n * Fraction(POLICY.selected_fraction))

    def positions(scores: list[int]) -> dict[int, int]:
        ordered = sorted(range(n), key=scores.__getitem__, reverse=True)
        return {index: pos for pos, index in enumerate(ordered, start=1)}

    base_pos, blend_pos = positions(bp), positions(blend)
    scale = Decimal(2 * n)
    return {
        s: Ranking(
            peers=n,
            bp_percentile=bp[i] / scale,
            ep_percentile=ep[i] / scale,
            cfo_p_percentile=cfo[i] / scale,
            blend3=blend[i] / (sum(POLICY.rank_weights) * scale),
            bp_position=base_pos[i],
            blend3_position=blend_pos[i],
            bp_selected=base_pos[i] <= slots,
            blend3_selected=blend_pos[i] <= slots,
        )
        for i, s in enumerate(symbols)
    }


def score_month(
    observations: Iterable[Observation], *, trade_date: date, excluded_industries: frozenset[str]
) -> tuple[ValuationRow, ...]:
    """Use the same signed, complete, positive-book sample for both monthly screens."""
    if type(trade_date) is not date:
        raise ValueError("expected a trade date")
    rows: dict[str, ValuationRow] = {}
    groups: dict[str, dict[str, tuple[Decimal, Decimal, Decimal]]] = defaultdict(dict)
    with localcontext(Context(prec=38)):
        for r in observations:
            if r.symbol in rows:
                raise ValueError("duplicate monthly symbol")
            f = _factors(r, trade_date)
            blocked = []
            if r.industry is None:
                blocked.append("MISSING_INDUSTRY")
            elif r.industry in excluded_industries:
                blocked.append("EXCLUDED_INDUSTRY")
            if f.bp is None or f.ep is None or f.cfo_p is None:
                blocked.append("INCOMPLETE_FY_FACTORS")
            elif not blocked and r.industry is not None:
                groups[r.industry][r.symbol] = (f.bp, f.ep, f.cfo_p)
            rows[r.symbol] = ValuationRow(
                observation=r, factors=f, ranking=None, exclusions=tuple(blocked)
            )
        for group in groups.values():
            if len(group) < POLICY.minimum_peers_including_self:
                for s in group:
                    rows[s] = rows[s].model_copy(update={"exclusions": ("INSUFFICIENT_PEERS",)})
            else:
                for s, ranking in _rank(group).items():
                    rows[s] = rows[s].model_copy(update={"ranking": ranking})
    return tuple(rows[s] for s in sorted(rows))
