"""Common V1 windows, target restoration, execution and censoring."""

from datetime import date, timedelta

import pytest

from ashare_decision_engine.backtest.regime_events import analyze_recovery


def _path(budgets, nav=None):
    # Deliberately leave gaps. Lead and recut windows are measured in sessions.
    days = [(date(2020, 1, 2) + timedelta(days=3 * i)).isoformat() for i in range(len(budgets) + 1)]
    return [
        dict(
            signal_day=days[i],
            day=days[i + 1],
            budget=budget,
            nav=nav[i] if nav else 100,
            buy_cny=0,
        )
        for i, budget in enumerate(budgets)
    ]


def test_windows_start_before_cut_end_before_restoration_and_keep_unrecovered_tail():
    v1 = _path([1, 0.5, 0.5, 0.5, 1, 0.5, 1, 0.5, 0.5], [90, 87, 93, 99, 200, 180, 100, 60, 80])
    c = _path([1] * 9, [80, 79, 82, 96, 160, 128, 105, 110, 140])
    alt = _path(
        [1, 0.5, 0.75, 1, 1, 0.5, 1, 0.5, 0.75], [110, 90, 115, 132, 300, 210, 90, 120, 180]
    )
    alt[2]["buy_cny"] = 25
    (a, b, tail), stats = analyze_recovery(alt, v1, c, 100)
    assert a["cut_day"] == v1[1]["day"] and a["sessions"] == 3
    assert a["end_day"] == v1[3]["day"] and a["restore_day"] == v1[4]["day"]
    assert a["first_add_signal_day"] == v1[1]["day"]
    assert a["first_add_day"] == a["first_above_half_day"] == v1[2]["day"]
    assert a["first_add_buy_cny"] == a["first_above_half_buy_cny"] == 25
    assert a["lead_sessions"] == 2 and a["first_full_day"] == v1[3]["day"]
    assert a["recut_10"] is True
    assert a["strategy_return"] == pytest.approx(0.2)
    assert a["v1_return"] == pytest.approx(0.1)
    assert a["c_return"] == pytest.approx(0.2)
    assert b["first_add_day"] is b["lead_sessions"] is b["recut_10"] is None
    assert b["sessions"] == 1 and b["strategy_return"] == pytest.approx(-0.30)
    assert tail["complete"] is False and tail["restore_day"] is tail["lead_sessions"] is None
    assert tail["first_add_day"] == alt[-1]["day"] and tail["strategy_return"] == 1
    assert stats["completed"] == 2 and stats["open_windows"] == 1
    assert stats["early_count"] == stats["early_buy_count"] == 1
    assert stats["median_lead"] == 2 and stats["win_rate"] == 0.5
    assert stats["mean_excess_v1"] == pytest.approx(-0.05)
    assert stats["mean_excess_c"] == pytest.approx(-0.05)
    assert stats["recut_10_count"] == stats["recut_10_observed"] == 1


def test_multistep_recovery_counts_first_jump_above_half_once_despite_blocked_purchase():
    v1 = _path([0.5] * 6 + [1])
    alt = _path([0, 0.25, 0.5, 0.75, 0.5, 1, 1], [80, 82, 84, 85, 90, 95, 110])
    alt[1]["buy_cny"] = 20
    alt[5]["buy_cny"] = 35
    (e,), stats = analyze_recovery(alt, v1, _path([1] * 7), 100)
    assert e["first_add_day"] == alt[1]["day"] and e["first_add_buy_cny"] == 20
    assert e["first_above_half_day"] == alt[3]["day"] and e["lead_sessions"] == 3
    assert e["first_full_day"] == alt[5]["day"]
    assert e["strategy_return"] == pytest.approx(-0.05)
    assert stats["early_count"] == 1 and stats["early_buy_count"] == 0


@pytest.mark.parametrize(("offset", "expected"), [(10, True), (11, False), (None, None)])
def test_recut_horizon_includes_tenth_session_and_marks_censored_events(offset, expected):
    budgets = [0.5, 0.75] + ([1] * (offset - 1) + [0.5] if offset else [1] * 9)
    v1 = _path([0.5, 0.5] + [1] * (len(budgets) - 2))
    (e,), stats = analyze_recovery(_path(budgets), v1, _path([1] * len(v1)), 100)
    assert e["recut_10"] is expected
    assert stats["recut_10_observed"] == int(expected is not None)


def test_always_invested_and_monthly_rotation_do_not_look_like_an_early_add():
    c = _path([1] * 4)
    c[1]["buy_cny"] = 100
    v1 = _path([0.5, 0.5, 1, 1])
    for candidate in (c, v1):
        (e,), stats = analyze_recovery(candidate, v1, c, 100)
        assert e["first_add_day"] is e["first_full_day"] is None
        assert stats["median_lead"] is None
        assert stats["early_count"] == stats["win_rate"] == 0
    events, stats = analyze_recovery(c, c, c, 100)
    assert events == [] and stats["win_rate"] is stats["mean_excess_v1"] is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("signal_day", "2020-01-02"),
        ("day", "2020-01-14"),
        ("budget", 0.7),
        ("nav", float("inf")),
        ("buy_cny", -1),
    ],
)
def test_rejects_invalid_dates_and_inputs(field, value):
    c = _path([1, 1])
    alt = _path([0.5, 0.5])
    alt[1][field] = value
    with pytest.raises(ValueError):
        analyze_recovery(alt, c, c, 100)


def test_rejects_nonbinary_reference_invalid_baseline_and_incomplete_paths():
    c = _path([1, 1])
    v1 = _path([0.5, 1])
    with pytest.raises(ValueError):
        analyze_recovery(c, _path([0.75, 1]), c, 100)
    with pytest.raises(ValueError):
        analyze_recovery(c, v1, v1, 100)
    with pytest.raises(ValueError):
        analyze_recovery(c, v1[:1], c, 100)
    with pytest.raises(ValueError):
        analyze_recovery(c, v1, c, 0)
