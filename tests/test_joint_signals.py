"""Known-rank examples force every incremental selection rule to bind."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from ashare_decision_engine.backtest.joint_signals import HistoricalInput, choose, rank_month

DAY = date(2022, 6, 30)


def _stock(i):
    now = {"profit": D(5 + i), "equity": D(50), "net_profit": D(5 + i), "revenue": D(50 + i)}
    return HistoricalInput(
        DAY,
        f"600{i:03}",
        "C31",
        2021,
        D(100),
        D(50 + i),
        D(5 + i),
        D(1 + i),
        D(-i) / 100,
        D("0.3"),
        (now, now, now),
        DAY,
    )


def test_historical_input_reuses_all_four_quality_components():
    universe = [_stock(i) for i in range(10)]
    ranked = rank_month(DAY, universe)
    assert ranked == rank_month(DAY, list(reversed(universe)))
    assert len(ranked) == 10 and ranked[-1]["screen"] == "PASS"
    assert ranked[0]["screen"] == "FAIL"
    assert set(ranked[-1]["components"]) == {"roe", "accruals", "leverage", "margin_volatility"}
    assert D(ranked[-1]["score"]) == 75
    assert ranked[-1]["joint"] == D(".875")
    assert choose(ranked, 1) == {m: ["600009"] for m in "ABCDE"}
    assert not rank_month(DAY, universe[:-1])


def test_historical_quality_does_not_require_value_membership():
    universe = [_stock(i) for i in range(10)]
    extra = replace(_stock(11), book=None)
    rows = rank_month(DAY, [*universe, extra])
    assert len(rows) == 10
    assert rows[0]["peers"]["score"] == 11
    assert rows[0]["peers"]["accruals"] == 11


@pytest.mark.parametrize(
    "change",
    [
        {"last_input": date(2022, 7, 1)},
        {"fy": 2018},
        {"code": "688001"},
        {"day": date(2022, 7, 31)},
        {"industry": "J66"},
    ],
)
def test_no_future_stale_or_ineligible_inputs(change):
    with pytest.raises(ValueError):
        rank_month(DAY, [replace(_stock(0), **change)])


def test_all_five_can_diverge_and_filters_never_fill_from_below_cutoff():
    def candidate(code, industry="C31"):
        return dict(
            code=code,
            industry=industry,
            bp_top=code == "A",
            bp=D(".8"),
            blend_top=code in "BCD",
            blend3=D({"B": ".99", "C": ".96", "D": ".94"}.get(code, ".7")),
            screen="PASS" if code in "CDE" else "FAIL",
            profitable=code != "C",
            joint=D(".95" if code == "E" else ".6"),
            score="51",
        )

    rows = [candidate(c) for c in "ABCDE"]
    assert choose(rows, 1) == {m: [m] for m in "ABCDE"}
    rows[2]["score"] = None
    rows[2]["joint"] = None
    assert choose(rows, 1, matched=True)["C"] == ["D"]
    assert choose(rows, 1)["C"] == ["C"]
    rows[3]["screen"] = "UNKNOWN"
    assert choose(rows, 1)["D"] == []
    # No industry substitution when the largest sector fails a screen.
    assert choose([*rows, candidate("D", "C32")], 1)["D"] == []
    assert choose([*rows, candidate("D", "C32")], 2)["D"] == ["D"]


def test_rejected_cash_flow_and_incomplete_three_year_data():
    cohort = [_stock(i) for i in range(11)]
    last = cohort[-1]
    cohort[-1] = replace(last, years=(*last.years[:2], {}), cfo=D(-1))
    obs = rank_month(DAY, cohort)[-1]
    assert obs["screen"] == "FAIL" and obs["score"] is None and obs["joint"] is None
