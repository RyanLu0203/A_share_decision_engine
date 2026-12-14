"""Small hand-calculated net-return and serial-correlation fixtures."""

from __future__ import annotations

import math

import pytest

from ashare_decision_engine.backtest.joint_metrics import paired, summarize


def _daily():
    rows = [
        ("2020-12-30", 90, 0, 2, 100, 1, 0.1),
        ("2020-12-31", 99, 9, 2, 0, 0, 0),
        ("2021-01-29", 108.9, 5.445, 4, 49.5, 0.5, 0.05),
        ("2021-02-02", 98.01, 98.01, 0, 108.9, 2, 0.2),
    ]
    keys = ("day", "nav", "cash", "names", "traded", "fees", "slip")
    return [dict(zip(keys, row, strict=True)) for row in rows]


def test_exposure_costs_and_turnover_use_initial_and_drifted_nav():
    result = summarize(_daily(), capital=100)
    assert result["days"] == 4 and result["final_nav"] == 98.01
    assert result["total_return"] == pytest.approx(-0.0199)
    assert result["annualized_return"] == pytest.approx(0.9801**63 - 1)
    assert result["max_drawdown"] == pytest.approx(-0.1)
    assert result["annualized_volatility"] == pytest.approx(math.sqrt(0.04 / 3 * 252))
    assert result["sharpe"] == pytest.approx(0)
    assert result["annualized_one_way_turnover"] == pytest.approx(2.5 / 2 * 63)
    assert result["average_names"] == 2
    assert result["average_cash_weight"] == pytest.approx((9 / 99 + 0.05 + 1) / 4)
    assert result["total_fees"] == 3.5
    assert result["total_slip"] == pytest.approx(0.35)
    assert result["total_traded"] == pytest.approx(258.4)


def test_months_and_partial_years_compound_without_double_deducting_costs():
    result = summarize(_daily(), capital=100)
    assert result["months"] == ["2020-12", "2021-01", "2021-02"]
    assert result["monthly_returns"] == pytest.approx([-0.01, 0.1, -0.1])
    assert result["yearly_returns"] == pytest.approx({"2020": -0.01, "2021": -0.01})
    assert math.prod(1 + r for r in result["monthly_returns"]) == pytest.approx(0.9801)


def test_first_day_drawdown_and_undefined_statistics():
    result = summarize(_daily()[:1], capital=100)
    assert result["max_drawdown"] == pytest.approx(-0.1)
    assert result["annualized_volatility"] is None and result["sharpe"] is None
    flat = [{**row, "nav": 100} for row in _daily()]
    result = summarize(flat, capital=100)
    assert result["annualized_volatility"] == result["max_drawdown"] == 0
    assert result["sharpe"] is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("day", "2020-12-30"),
        ("day", "2020-12-29"),
        ("day", "20201231"),
        ("nav", 0),
        ("cash", -1),
        ("cash", 110),
        ("names", 1.5),
        ("names", True),
        ("traded", -10),
        ("fees", float("nan")),
        ("slip", float("inf")),
    ],
)
def test_invalid_daily_records_rejected(field, value):
    daily = _daily()
    daily[1][field] = value
    with pytest.raises(ValueError):
        summarize(daily, capital=100)


def test_missing_data_fails_closed():
    with pytest.raises(ValueError):
        summarize([], capital=100)
    with pytest.raises(ValueError):
        summarize(_daily(), capital=0)
    with pytest.raises(ValueError):
        summarize([{}], capital=100)


def test_three_lag_newey_west_bartlett_interval():
    left = [0.01, 0.02, 0.03, 0.04, 0.05]
    right = [0.03] * 5
    result = paired(left, right)
    assert result["months"] == 5 and result["nw_lags"] == 3
    assert result["mean_difference"] == pytest.approx(0)
    assert result["win_rate"] == pytest.approx(2 / 5)
    # In percentage points, lag cross-products are 10, 4, -1, -4.
    se = math.sqrt(10 + 2 * (0.75 * 4 - 0.50 - 0.25 * 4)) / 500
    assert result["nw_se"] == pytest.approx(se)
    assert result["ci95_low"] == pytest.approx(-1.959963984540054 * se)
    assert result["ci95_high"] == pytest.approx(1.959963984540054 * se)


def test_pairing_sign_minimum_history_and_constant_differences():
    short = paired([0.01, 0.1, 0.12], [0, 0.1, 0])
    assert short["mean_difference"] == pytest.approx(0.13 / 3)
    assert short["win_rate"] == pytest.approx(2 / 3)
    assert all(short[k] is None for k in ("nw_lags", "nw_se", "ci95_low", "ci95_high"))
    constant = paired([0] * 4, [0.01] * 4)
    assert constant["ci95_low"] == constant["ci95_high"] == -0.01
    assert constant["nw_se"] == constant["win_rate"] == 0


@pytest.mark.parametrize("left,right", [([], []), ([0], []), ([float("nan")], [0])])
def test_invalid_pairing(left, right):
    with pytest.raises(ValueError):
        paired(left, right)
