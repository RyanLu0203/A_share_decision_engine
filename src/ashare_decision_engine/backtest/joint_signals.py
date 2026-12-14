"""Monthly A-E research targets. No forward return, execution price or live policy input."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Any

from ashare_decision_engine.features.financial_quality import _metrics, _screen_group
from ashare_decision_engine.features.quality_inputs import Amounts
from ashare_decision_engine.features.valuation import POLICY, Observation, score_month

MODELS = ("A", "B", "C", "D", "E")
VERSION = "main-board-value-quality.v1"


@dataclass(frozen=True)
class HistoricalInput:
    day: date
    code: str
    industry: str
    fy: int
    cap: Decimal | None
    book: Decimal | None
    earnings: Decimal | None
    cfo: Decimal | None
    accruals: Decimal | None
    leverage: Decimal | None
    years: tuple[Amounts, Amounts, Amounts]
    last_input: date

    def observation(self) -> Observation:
        period = date(self.fy, 12, 31)
        if (
            not self.code.startswith(("60", "00"))
            or self.industry.startswith("J")
            or not period < self.last_input <= self.day
            or (self.day - period).days > POLICY.maximum_year_end_age_days
        ):
            raise ValueError("invalid historical universe or evidence clock")
        return Observation(
            symbol=self.code + (".SH" if self.code.startswith("60") else ".SZ"),
            industry=self.industry,
            period_end=period,
            market_cap=self.cap,
            equity=self.book,
            profit=self.earnings,
            cfo=self.cfo,
        )


def _quality(x: HistoricalInput) -> dict[str, Any]:
    issues: list[str] = []
    metrics = _metrics(list(x.years), issues)
    # These two ratios use the archived current and prior assets and consolidated income.
    metrics.update(accruals=x.accruals, leverage=x.leverage, cfo=x.cfo)
    profits = (x.years[0].get("net_profit"), x.years[0].get("profit"))
    return {
        "code": x.code,
        "industry": x.industry,
        "metrics": metrics,
        "issues": issues,
        "fy": x.fy,
        "last_input": x.last_input.isoformat(),
        "profitable": all(p is not None and p > 0 for p in profits),
        "checks": {
            "cfo": x.cfo > 0 if x.cfo is not None else None,
            "accruals": None,
            "leverage": None,
        },
        "components": {},
        "screen": "UNKNOWN",
        "score": None,
    }


def rank_month(day: date, inputs: list[HistoricalInput]) -> list[dict[str, Any]]:
    """Compute quality on the whole industry before applying the value eligibility mask."""
    if any(x.day != day for x in inputs):
        raise ValueError("mixed signal dates")
    values = score_month(
        (x.observation() for x in inputs), trade_date=day, excluded_industries=frozenset()
    )
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    with localcontext(Context(prec=38)):
        for x in inputs:
            groups[x.industry].append(_quality(x))
        for group in groups.values():
            _screen_group(group)
        by_code = {r["code"]: r for group in groups.values() for r in group}
        result = []
        for v in values:
            rank = v.ranking
            if rank is None:
                continue
            row = by_code[v.observation.symbol[:6]]
            score = row["score"]
            joint = (rank.blend3 + Decimal(score) / 100) / 2 if score is not None else None
            result.append(
                {
                    **row,
                    "bp": rank.bp_percentile,
                    "blend3": rank.blend3,
                    "bp_top": rank.bp_selected,
                    "blend_top": rank.blend3_selected,
                    "joint": joint,
                }
            )
    return result


def choose(
    ranked: list[dict[str, Any]], slots: int, *, matched: bool = False
) -> dict[str, list[str]]:
    """Keep industry budgets fixed. A rejected name never reallocates its slot elsewhere."""
    if slots < 1:
        raise ValueError("expected a positive number of slots")
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in ranked:
        groups[row["industry"]].append(row)
    selected: dict[str, list[str]] = {m: [] for m in MODELS}
    for industry in sorted(groups, key=lambda k: (-len(groups[k]), k))[:slots]:
        pool = groups[industry]
        if matched:
            # Sensitivity only. Freeze industry choices, scores and top-quintile cutoffs.
            pool = [r for r in pool if r["score"] is not None and r["screen"] != "UNKNOWN"]
        b = [r for r in pool if r["blend_top"]]
        c = [r for r in b if r["screen"] == "PASS"]
        for name, eligible, key in (
            ("A", [r for r in pool if r["bp_top"]], "bp"),
            ("B", b, "blend3"),
            ("C", c, "blend3"),
            ("D", [r for r in c if r["profitable"]], "blend3"),
            ("E", [r for r in pool if r["joint"] is not None], "joint"),
        ):
            if eligible:
                selected[name].append(min(eligible, key=lambda r: (-r[key], r["code"]))["code"])
    return selected
