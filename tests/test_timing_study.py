"""Selection uses only the primary development segment and frozen rule names."""

from pathlib import Path
from runpy import run_path

import pytest


@pytest.fixture
def study(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    return run_path(str(scripts / "timing_study.py"))


def test_selection_ignores_later_periods_neighbors_and_stress(study):
    runs = [
        dict(
            mode="primary",
            rule=rule,
            cost=1,
            slots=k,
            first=dict(annualized_return=0.15, max_drawdown=-0.4),
            second={},
        )
        for k in (5, 8)
        for rule in study["NAMES"]
    ]
    pick = study["select_first"]
    assert pick(runs) == ("T0", [])
    for r in runs:
        if r["rule"] == "T4":
            r["first"].update(annualized_return=0.13, max_drawdown=-0.25)
        if r["rule"] == "T3":
            r["first"].update(
                annualized_return=0.129 if r["slots"] == 5 else 0.18, max_drawdown=-0.10
            )
        if r["rule"] == "T2":
            r["first"]["max_drawdown"] = -0.15 if r["slots"] == 5 else -0.30
    extra = [dict(r, mode="constant_75", first={}) for r in runs] + [
        dict(r, cost=2, first={}) for r in runs
    ]
    assert pick(runs + extra) == ("T4", ["T4", "T2"])
    for r in runs:
        r["second"] = {"annualized_return": 99.9, "max_drawdown": 0.0}
        if r["rule"] == "T4":
            r["second"].update(annualized_return=-0.5, max_drawdown=-0.9)
    assert pick(list(reversed(runs))) == ("T4", ["T4", "T2"])


def test_transition_distinguishes_actual_stock_weight_from_budget_and_isolates_accounts(study):
    base = dict(
        mode="primary",
        rule="T4",
        cost=1,
        day="2021-03-01",
        signal_day="2021-02-26",
        level=95,
        index_mean=100,
        volatility=0.2,
        nav=1000,
        cash=300,
        claims=20,
        budget=0.5,
    )
    daily = [
        dict(base, slots=5),
        dict(base, slots=5, day="2021-03-02"),
        dict(base, slots=8),
        dict(base, slots=8, mode="constant_75", budget=0.75),
    ]
    orders = [
        dict(base, slots=5, side="SELL", traded=200, filled=100),
        dict(base, slots=5, side="BUY", traded=0, filled=0),
        dict(base, slots=8, side="BUY", traded=250, filled=100),
    ]
    a, b = study["_transitions"](daily, orders)
    assert a["from_budget"] == 1.0 and a["equity_weight_close"] == 0.68
    assert a["sell_cny"] == 200 and a["blocked_orders"] == 1 and not a["buy_cny"]
    assert b["buy_cny"] == 250 and b["blocked_orders"] == 0 and not b["sell_cny"]


def test_examples_pair_extremes_with_execution_month_not_signal_month(study):
    from timing_report import _examples

    runs = {
        ("primary", 8, "T0", 1): dict(
            months=["2020-01", "2020-02", "2020-03"], monthly_returns=[0.05, -0.08, 0.03]
        ),
        ("primary", 8, "T4", 1): dict(monthly_returns=[0.01, -0.06, 0.02]),
        ("index_60", 8, "T4", 1): dict(monthly_returns=[0.04, -0.04, 0.01]),
    }
    event = dict(
        mode="index_60",
        rule="T4",
        slots=8,
        cost=1,
        signal_day="2020-01-31",
        day="2020-02-03",
        level=95,
        index_mean=100,
        budget=0.5,
        sell_cny=900,
        buy_cny=0,
        equity_weight_close=0.6,
    )
    html = _examples(runs, [event, dict(event, cost=2, sell_cny=9999)])
    assert "2020-02　相对收益最高" in html and "2020-03　相对收益最低" in html
    assert html.count('class="chosen"') == 1 and "60.00%" in html and "9,999" not in html
