"""Causal signal and threshold checks, independent of account execution."""

from dataclasses import replace
from datetime import date, timedelta
from math import sqrt
from statistics import stdev

import pytest

from ashare_decision_engine.backtest.timing import (
    RULES,
    MarketState,
    Rule,
    market_states,
    scenarios,
    stock_states,
)


def levels(*values):
    return {date(2019, 4, 1) + timedelta(days=i): v for i, v in enumerate(values)}


def test_observed_closes_only_per_symbol_with_strict_prior_low():
    days = list(levels(*range(7)))
    # The missing quote at d1 is neither a repeated price nor a reason to use B.
    data = {(days[i], "A"): v for i, v in ((0, 8), (2, 10), (3, 9), (4, 8), (5, 7))}
    data.update({(d, "B"): 100 for d in days})
    out = stock_states(dict(reversed(data.items())), 3)
    assert (days[1], "A") not in out
    assert out[days[2], "A"].mean is None and not out[days[2], "A"].enter
    first = out[days[3], "A"]
    assert first.mean == 9 and first.enter and first.previous_low is None
    tie = out[days[4], "A"]
    assert tie.previous_low == 8 and not tie.exit and not tie.enter
    assert out[days[5], "A"].exit and out[days[5], "A"].previous_low == 8
    assert out[days[5], "B"].mean == 100
    assert stock_states(data, 2)[days[4], "A"].exit


def test_trend_band_is_strict_on_both_edges_and_holds_state_inside():
    # 80 equals the lower band of 100; 60 equals the upper band of 50.
    rule = Rule("gate", index_window=2, market="flat", band=0.2)
    states = list(market_states(levels(120, 80, 40, 60, 90, 140), rule).values())
    assert states[0].mean is None
    assert [s.weak for s in states] == [False, False, True, True, True, False]
    assert [s.budget(rule) for s in states] == [1, 1, 0, 0, 0, 1]
    assert all(s.volatility is None for s in states)


def test_volatility_counts_returns_not_closes_and_carries_between_inclusive_limits():
    high = stdev([0.125, 0]) * sqrt(252)
    rule = Rule("vol", market="vol", vol_window=2, vol_low=0, vol_high=high)
    states = list(market_states(levels(128, 144, 144, 153, 153, 153), rule).values())
    assert states[1].volatility is None
    assert states[2].volatility == high and states[3].volatility == high / 2
    assert [s.turbulent for s in states] == [False, False, True, True, True, False]
    assert [s.budget(rule) for s in states] == [1, 1, 0.5, 0.5, 0.5, 1]
    assert all(s.mean is None for s in states)


@pytest.mark.parametrize(
    ("weak", "turbulent", "budgets"),
    [
        (False, False, [1, 1, 1, 1, 1]),
        (True, False, [1, 0.5, 0, 1, 0.5]),
        (False, True, [1, 1, 1, 0.5, 0.5]),
        (True, True, [1, 0.5, 0, 0.5, 0]),
    ],
)
def test_market_budgets(weak, turbulent, budgets):
    state = MarketState(100, 100, 0.25, weak, turbulent)
    assert [
        state.budget(Rule("test", market=kind)) for kind in ("none", "half", "flat", "vol", "steps")
    ] == budgets


def test_all_sensitivity_rules_are_unique_and_have_causal_prefixes():
    cases = scenarios()
    assert [r for label, r in cases if label == "primary"] == list(RULES)
    assert len({(label, r.name) for label, r in cases}) == len(cases)
    index = levels(*([100, 103, 97, 99] * 52), 1000, 1)
    prefix = dict(list(index.items())[:-2])
    stock = {(d, "A"): v for d, v in index.items()}
    shorter = {(d, "A"): v for d, v in prefix.items()}
    for window in {rule.stock_window for _, rule in cases}:
        tape = stock_states(stock, window)
        assert stock_states(shorter, window) == {k: tape[k] for k in shorter}
    for _, rule in cases:
        full = market_states(dict(reversed(index.items())), rule)
        assert market_states(prefix, rule) == {d: full[d] for d in prefix}


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_invalid_closes_never_form_signals(bad):
    with pytest.raises(ValueError):
        stock_states({(date(2020, 1, 2), "A"): bad}, 2)
    with pytest.raises(ValueError):
        market_states(levels(100, bad), Rule("invalid"))


def test_reject_incoherent_windows_bands_and_volatility():
    with pytest.raises(ValueError):
        stock_states({}, 1)
    for change in (
        {"vol_window": 1},
        {"index_window": 1},
        {"band": 1},
        {"band": -0.01},
        {"vol_low": 0.30},
        {"vol_low": -0.1},
    ):
        with pytest.raises(ValueError):
            market_states({}, replace(RULES[0], **change))


def test_fixed_exposure_control_never_uses_market_conditions():
    variant = next(r for mode, r in scenarios() if mode == "constant_75")
    assert all(
        MarketState(100, 100, 0.30, weak, risk).budget(variant) == 0.75
        for weak in (True, False)
        for risk in (True, False)
    )
