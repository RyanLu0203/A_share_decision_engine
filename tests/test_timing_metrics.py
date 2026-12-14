"""Drawdown episodes, split boundaries, and exposure-controlled timing diagnostics."""

import math
from datetime import date, timedelta
from statistics import fmean, stdev

import pytest

from ashare_decision_engine.backtest.joint_metrics import summarize
from ashare_decision_engine.backtest.timing_metrics import evaluate, exposure_control


def _ledger(*marks, cash=0):
    rows = []
    for i, nav in enumerate(marks):
        rows.append(
            dict(
                day=(date(2019, 4, 29) + timedelta(days=i)).isoformat(),
                nav=nav,
                cash=nav * cash,
                names=1,
                traded=10,
                fees=1,
                slip=0.01,
            )
        )
    return rows


def test_peak_origin_and_ties_use_first_deepest_episode():
    daily = _ledger(80, 80, 100, 120, 96, 121)
    result = evaluate(daily, 100)
    for field, v in summarize(daily, capital=100).items():
        assert result[field] == v
    assert result["peak_day"] == "2014-04-30"
    assert result["trough_day"] == daily[0]["day"]
    assert result["recovery_day"] == daily[2]["day"]
    assert result["underwater_sessions"] == 3
    assert result["calmar"] == pytest.approx(result["annualized_return"] / 0.2)


def test_peak_is_last_equal_high_and_only_recovery_after_trough_counts():
    daily = _ledger(100, 110, 110, 105, 88, 99, 110, 111)
    risk = evaluate(daily, 100)
    assert risk["peak_day"] == daily[2]["day"]
    assert risk["trough_day"] == daily[4]["day"]
    assert risk["recovery_day"] == daily[6]["day"]
    assert risk["underwater_sessions"] == 4


def test_unrecovered_episode_stops_at_last_session():
    risk = evaluate(_ledger(105, 95, 106, 80, 99), 100)
    assert risk["recovery_day"] is None
    assert risk["underwater_sessions"] == 2
    assert risk["max_drawdown"] == pytest.approx(80 / 106 - 1)
    assert risk["calmar"] < 0


@pytest.mark.parametrize("marks", [(100, 100, 100), (100, 101, 102)])
def test_no_drawdown_has_no_episode_or_calmar(marks):
    risk = evaluate(_ledger(*marks), 100)
    assert risk["underwater_sessions"] == risk["max_drawdown"] == 0
    assert all(risk[k] is None for k in ("peak_day", "trough_day", "recovery_day", "calmar"))


def test_segments_rebase_at_previous_close_and_do_not_leak_future():
    ledger = _ledger(120, 110, 99, 108.9, cash=0.25)
    result = evaluate(ledger, 100)
    assert result["first"]["max_drawdown"] == pytest.approx(110 / 120 - 1)
    assert result["second"]["max_drawdown"] == pytest.approx(-0.1)
    assert result["second"]["total_return"] == pytest.approx(-0.01)
    assert result["second"]["annualized_return"] == pytest.approx(0.99**126 - 1)
    assert result["second"]["sharpe"] == pytest.approx(0)
    assert result["second"]["average_cash_weight"] == pytest.approx(0.25)
    ledger[-1]["nav"] = 60
    assert evaluate(ledger, 100)["first"] == result["first"]


@pytest.mark.parametrize("split", ["2019-04-29", "2019-05-05", "20190501", "not-a-day"])
def test_split_must_be_iso_and_have_two_nonempty_sides(split):
    with pytest.raises(ValueError):
        evaluate(_ledger(100, 90, 100), 100, split)


def test_initial_mark_must_precede_observations():
    ledger = _ledger(100, 90, 100)
    ledger[0]["day"] = "2014-04-30"
    with pytest.raises(ValueError):
        evaluate(ledger, 100)


def test_control_matches_average_weight_and_compounds_scaled_daily_returns():
    base = _ledger(110, 88, 96.8, 96.8, cash=0.2)
    variant = _ledger(100, 100, 100, 100, cash=0.5)
    variant[0]["cash"] = 90
    # Baseline average exposure 80%, variant 40%. Account fees are already in NAV.
    control = exposure_control(base, variant, 100)
    assert control["scale"] == pytest.approx(0.5)
    assert control["ex_post_only"]
    assert control["max_drawdown"] == pytest.approx(-0.1)
    expected = (1.05 * 0.9 * 1.05) ** 63 - 1
    assert control["annualized_return"] == pytest.approx(expected)
    returns = [0.05, -0.1, 0.05, 0]
    assert control["sharpe"] == pytest.approx(fmean(returns) * math.sqrt(252) / stdev(returns))
    assert variant[0]["cash"] == 90 and base[0]["nav"] == 110


def test_identity_and_zero_exposure():
    base = _ledger(110, 100, 99)
    same = exposure_control(base, base, 100)
    assert same["scale"] == 1
    for field in ("max_drawdown", "annualized_return", "sharpe"):
        assert same[field] == summarize(base, capital=100)[field]
    zero = exposure_control(base, _ledger(100, 100, 100, cash=1), 100)
    assert zero["scale"] == zero["max_drawdown"] == zero["annualized_return"] == 0
    assert zero["sharpe"] is None


def test_control_rejects_disjoint_clocks_and_empty_baseline_exposure():
    base = _ledger(100, 98, 100)
    variant = _ledger(100, 98, 100)
    variant[-1]["day"] = "2019-05-02"
    with pytest.raises(ValueError):
        exposure_control(base, variant, 100)
    with pytest.raises(ValueError):
        exposure_control(_ledger(100, 100, 100, cash=1), base, 100)
