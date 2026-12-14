"""Independent execution-close outcome labels for early additions during V1 weak spells."""

from datetime import date, timedelta

import pytest

from ashare_decision_engine.backtest.macro_events import diagnose


def _inputs(targets, strong=(), prices=None):
    # Gaps in dates force session-count labels. The index includes pre-formation warm-up.
    dates = [date(2022, 1, 4) + timedelta(days=3 * i) for i in range(len(targets) + 1)]
    levels = {date(2021, 12, 31): 50, **dict.fromkeys(dates, 100)}
    for i, close in (prices or {}).items():
        levels[dates[i + 1]] = close

    def ledger(budgets):
        return [
            {
                "signal_day": dates[i].isoformat(),
                "day": dates[i + 1].isoformat(),
                "level": levels[dates[i]],
                "weak": i not in strong,
                "budget": x,
                "from_budget": budgets[i - 1] if i else 1.0,
                "nav": 100,
                "buy_cny": 0,
            }
            for i, x in enumerate(budgets)
        ]

    return ledger(targets), ledger([1 if i in strong else 0.5 for i in range(len(targets))]), levels


def test_labels_exclude_execution_day_jump_and_use_twenty_subsequent_sessions():
    rows, r6, levels = _inputs(
        [0.5, 0.75] + [1] * 21, strong=range(2, 23), prices={0: 160, 1: 110, 4: 88, 21: 121, 22: 11}
    )
    rows[1].update(nav=80, buy_cny=2000)
    rows[21]["nav"] = 88
    r6[1]["nav"], r6[21]["nav"] = 200, 180
    (event,), totals = diagnose(rows, r6, levels)
    assert event["signal_day"] == event["window_day"] == rows[0]["day"]
    assert event["day"] == rows[1]["day"] and event["end_day"] == rows[21]["day"]
    assert event["first"] and event["complete"] and event["positive_20"]
    assert event["index_return_20"] == pytest.approx(0.1)
    assert event["index_low_20"] == pytest.approx(-0.2)
    assert event["strategy_return_20"] == pytest.approx(0.1)
    assert event["r6_return_20"] == pytest.approx(-0.1)
    assert event["excess_r6_20"] == pytest.approx(0.2)
    assert totals["first_mean_excess_r6"] == totals["mean_excess_r6"] == event["excess_r6_20"]
    assert event["recut_10"] is False and event["buy_cny"] == 2000


def test_count_both_steps_and_reset_first_only_after_v1_restores():
    rows, r6, levels = _inputs(
        [0.25, 0.5, 0.75, 1, 0.5, 0.75, 1, 0.5, 0.75] + [1] * 20,
        strong=[6, *range(9, 29)],
        prices={22: 100, 23: 110, 25: 90, 28: 105},
    )
    events, stats = diagnose(rows, r6, levels)
    assert [e["day"] for e in events] == [rows[i]["day"] for i in (2, 3, 5, 8)]
    assert [e["first"] for e in events] == [True, False, False, True]
    assert [e["positive_20"] for e in events] == [False, True, False, True]
    assert stats["windows"] == stats["first_observed"] == 2
    assert stats["first_positive"] == 1 and stats["positive"] == 2
    assert stats["events"] == stats["observed"] == 4
    assert stats["hit_rate"] == stats["first_hit_rate"] == 0.5
    assert stats["recuts"] == 3 and stats["first_recuts"] == 1
    assert not any(e["buy_cny"] for e in events)  # A target change need not produce a trade.


@pytest.mark.parametrize(("cut", "expected"), [(10, True), (11, False)])
def test_recut_counts_next_ten_sessions_only(cut, expected):
    (event,), stats = diagnose(*_inputs([0.5] + [0.75] * cut + [0.5] * (21 - cut)))
    assert event["recut_10"] is expected and stats["recuts"] == int(expected)


@pytest.mark.parametrize(("remaining", "recut"), [(9, None), (10, True), (19, True)])
def test_incomplete_forward_label_does_not_enter_any_outcome_summary(remaining, recut):
    (event,), stats = diagnose(*_inputs([0.5, 0.75] + [0.5] * remaining))
    assert event["recut_10"] is recut
    assert not event["complete"]
    for name in (
        "end_day",
        "index_return_20",
        "index_low_20",
        "positive_20",
        "strategy_return_20",
        "r6_return_20",
        "excess_r6_20",
    ):
        assert event[name] is None
    assert stats["events"] == 1 and stats["observed"] == stats["recuts"] == 0
    assert stats["hit_rate"] is stats["first_mean_excess_r6"] is None


def test_reference_path_has_no_early_increase_despite_low_exposure_recovery():
    events, stats = diagnose(*_inputs([0, 0.25, 0.5, 1, 0.5, 1], strong=(3, 5)))
    assert not events and stats["windows"] == 2
    assert stats["first_events"] == stats["events"] == 0 and stats["hit_rate"] is None


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("weak", False),
        ("signal_day", "2020-01-01"),
        ("budget", 0.51),
        ("level", 80),
        ("nav", float("nan")),
        ("from_budget", 0.25),
    ],
)
def test_inconsistent_rows_are_rejected(key, bad):
    rows, r6, levels = _inputs([0.5, 0.75])
    r6[1][key] = bad
    with pytest.raises(ValueError):
        diagnose(rows, r6, levels)


def test_missing_or_dropped_sessions_are_rejected():
    rows, r6, levels = _inputs([0.5, 0.75, 0.75])
    with pytest.raises(ValueError):
        diagnose(rows[::2], r6[::2], levels)
    with pytest.raises(ValueError):
        diagnose(rows, r6[:-1], levels)
    del levels[date.fromisoformat(rows[0]["day"])]
    with pytest.raises(ValueError):
        diagnose(rows, r6, levels)
    with pytest.raises(ValueError):
        diagnose([], [], levels)


def test_opportunity_audit_compares_same_date_and_excludes_immature_labels():
    from ashare_decision_engine.backtest.macro_events import opportunity_audit

    def entry(rule, window, day, pos):
        return dict(
            rule=rule,
            mode="primary",
            cost=1,
            slots=8,
            first=True,
            window_day=window,
            day=day,
            complete=pos is not None,
            positive_20=pos,
            index_return_20=None,
        )

    events = [
        entry("M0", 1, 2, True),
        entry("M0", 2, 4, False),
        entry("M0", 3, 6, None),
        entry("M1", 1, 3, False),
        entry("M1", 2, 4, False),
    ]
    pairs, stats = opportunity_audit(events)
    assert [p["decision"] for p in pairs[:3]] == ["delayed", "accepted", "skipped"]
    assert stats["M1"] == dict(
        accepted=1,
        delayed=1,
        skipped=1,
        accepted_positive=0,
        accepted_nonpositive=1,
        deferred_positive=1,
        deferred_nonpositive=0,
    )
    assert stats["M2"]["deferred_nonpositive"] == 1
    with pytest.raises(ValueError):
        opportunity_audit([*events, entry("M2", 1, 1, False)])
