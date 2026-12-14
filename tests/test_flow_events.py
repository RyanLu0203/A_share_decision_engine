"""V4 decisions and ex-post labels on a fixed set of F0 opportunities."""

from typing import Any

import pytest

from ashare_decision_engine.backtest.flow_events import audit


def _event(
    rule: str,
    window: int,
    day: int,
    index_return: float | None,
    excess: float | None,
    **changes: object,
) -> dict[str, Any]:
    return {
        "rule": rule,
        "mode": "primary",
        "cost": 1,
        "slots": 8,
        "first": True,
        "window_day": f"2020-01-{window:02d}",
        "day": f"2020-01-{day:02d}",
        "complete": index_return is not None,
        "positive_20": index_return > 0 if index_return is not None else None,
        "index_return_20": index_return,
        "excess_r6_20": excess,
        **changes,
    }


def test_original_f0_return_and_excess_are_used_even_when_trial_outcomes_differ() -> None:
    events = [
        _event("F0", 2, 3, 0.03, 0.02),
        _event("F0", 6, 7, 0, -0.01),
        _event("F0", 9, 10, -0.03, -0.04),
        _event("F0", 13, 14, 0.02, 0.03),
        _event("F1", 2, 3, 0.03, -0.20),
        _event("F1", 6, 7, 0, -0.07),
        _event("F1", 9, 13, 0.15, 0.10),
    ]
    rows, stats = audit(events)
    assert list(stats) == [f"F{i}" for i in range(1, 7)]
    assert len(rows) == 4 * 6
    assert [row["decision"] for row in rows[:4]] == ["accepted", "accepted", "delayed", "skipped"]
    assert rows[2] == {
        "rule": "F1",
        "window_day": "2020-01-09",
        "technical_day": "2020-01-10",
        "decision": "delayed",
        "trial_day": "2020-01-13",
        "index_return_20_at_technical": -0.03,
        "index_return_20_at_trial": 0.15,
        "excess_r6_20_at_technical": -0.04,
    }
    assert rows[3]["trial_day"] is rows[3]["index_return_20_at_trial"] is None
    assert stats["F1"] == {
        "accepted": 2,
        "delayed": 1,
        "skipped": 1,
        "accepted_positive": 1,
        "accepted_nonpositive": 1,
        "deferred_positive": 1,
        "deferred_nonpositive": 1,
        "accepted_mean_excess_r6": pytest.approx(0.005),
        "deferred_mean_excess_r6": pytest.approx(-0.005),
    }
    assert stats["F2"]["skipped"] == 4
    assert stats["F2"]["accepted_mean_excess_r6"] is None
    assert stats["F2"]["deferred_mean_excess_r6"] == pytest.approx(0)
    assert audit(events[::-1]) == (rows, stats)


def test_only_original_maturity_controls_observed_outcomes() -> None:
    events = [
        _event("F0", 2, 3, 0.10, -0.01),
        _event("F6", 2, 6, None, None),
        _event("F0", 9, 10, None, None),
        _event("F6", 9, 10, None, None),
    ]
    _, stats = audit(events)
    assert stats["F6"]["delayed"] == stats["F6"]["accepted"] == 1
    assert stats["F6"]["deferred_positive"] == 1
    assert stats["F6"]["deferred_mean_excess_r6"] == -0.01
    assert stats["F6"]["accepted_mean_excess_r6"] is None
    assert stats["F6"]["accepted_positive"] == stats["F6"]["accepted_nonpositive"] == 0
    assert stats["F3"]["skipped"] == 2
    assert stats["F3"]["deferred_nonpositive"] == 0


def test_uses_one_primary_path_and_first_additions_only() -> None:
    base = _event("F0", 2, 3, 0.04, 0.01)
    events = [
        base,
        _event("F0", 2, 6, 0.12, 0.06, first=False),
        _event("F1", 2, 3, 0.04, 0.03, mode="stress"),
        _event("F1", 2, 3, 0.04, 0.03, cost=2),
        _event("F1", 2, 3, 0.04, 0.03, slots=5),
        _event("F1", 2, 6, -0.03, 0.05, first=False),
        _event("F1", 9, 10, 0.10, 0.05),
        _event("M0", 9, 10, 0.10, 0.05),
    ]
    assert audit(events) == audit([base])
    assert audit(events[1:]) == audit([])


def test_conflicting_first_events_are_rejected() -> None:
    base = _event("F0", 2, 6, -0.01, 0.03)
    with pytest.raises(ValueError, match="precedes"):
        audit([base, _event("F2", 2, 3, 0.02, 0.01)])
    with pytest.raises(ValueError, match="duplicate"):
        audit([base, base])


@pytest.mark.parametrize("excess", [None, float("inf"), float("nan"), True])
def test_mature_excess_must_be_observed_and_finite(excess: float | None) -> None:
    with pytest.raises(ValueError, match="mature"):
        audit([_event("F0", 2, 3, 0.01, excess)])


def test_reentry_spread_counts_execution_once_and_censors_missing_future():
    from ashare_decision_engine.backtest.flow_events import execution_audit

    dates = ("2020-01-05", "2020-01-06", "2020-02-10")
    event = _event(
        "F2", 1, 6, 0.02, 0.01, signal_day=dates[0], end_day=dates[2], buy_cny=5, recut_10=True
    )
    daily = [
        dict(
            rule=k,
            mode="primary",
            slots=8,
            cost=1,
            day=d,
            signal_day=dates[0],
            nav=value,
            budget=0.5 if k == "R6" else 0.75,
            equity_weight_close=0.44 if k == "R6" else 0.69,
        )
        for k, values in [("R6", [200, 220, 230]), ("F2", [100, 120, 130])]
        for d, value in zip(dates, values, strict=True)
    ]
    windows = [
        dict(mode="primary", cost=1, slots=8, rule="F2", cut_day="2020-01-01", lead_sessions=9)
    ]
    (a,) = execution_audit(daily, [event], windows)
    assert a["execution_excess_r6"] == pytest.approx(0.10)
    assert a["including_execution_excess_r6"] == pytest.approx(0.15)
    assert a["weight_difference"] == pytest.approx(0.25)
    event.update(complete=False, end_day=None)
    assert execution_audit(daily, [event], windows)[0]["including_execution_excess_r6"] is None
    event.update(first=False)
    with pytest.raises(ValueError):
        execution_audit(daily, [event], windows)
