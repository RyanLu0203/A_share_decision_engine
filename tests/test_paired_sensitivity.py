"""Keep multiple comparisons descriptive and align drawdown windows by the same closes."""

from __future__ import annotations

from math import inf, nan

import pytest

from ashare_decision_engine.backtest import paired_sensitivity as compare
from ashare_decision_engine.backtest.joint_metrics import paired


def test_step_down_controls_one_family_in_original_order_with_ties():
    # Sorted raw .01, .02, .02, .03, .99 maps to .05, .08, .08, .08, .99.
    assert compare.holm([0.99, 0.02, 0.03, 0.01, 0.02]) == pytest.approx(
        [0.99, 0.08, 0.08, 0.05, 0.08]
    )
    assert compare.holm([0.8, 0.8, 1]) == [1, 1, 1]
    assert compare.holm([0, 0.01, 1]) == pytest.approx([0, 0.02, 1])
    for sample in ([], [inf], [nan], [1.1], [-0.1]):
        with pytest.raises(ValueError):
            compare.holm(sample)


def test_identical_returns_do_not_create_a_statistic_and_bad_references_fail():
    a = [0.02, -0.01, 0.03, 0.002, -0.004]
    b = [0.0] * 5
    equal = compare.probability(a, a, paired(a, a))
    assert equal["identical"] and equal["p"] is None
    ab = compare.probability(a, b, paired(a, b))
    ba = compare.probability(b, a, paired(b, a))
    assert 0 < ab["p"] == ba["p"] < 1 and ab["mean"] == -ba["mean"]
    with pytest.raises(ValueError):
        compare.probability(a, b, paired(a, b) | {"nw_lags": 1})
    with pytest.raises(ValueError):
        compare.probability([0.01] * 5, b, paired([0.01] * 5, b))
    with pytest.raises(ValueError):
        compare.probability(a[:3], b[:3], paired(a[:3], b[:3]))


def test_month_ends_cross_year_and_retain_the_previous_close_not_the_previous_peak():
    days = ["2024-12-23", "2024-12-31", "2025-01-02", "2025-01-27", "2025-02-05"]
    labels = ["2024-12", "2025-01", "2025-02"]
    ends = compare.month_ends(days, labels)
    assert ends == [0, 2, 4, 5]
    # A positive monthly return can conceal a 20% drawdown between month ends.
    stats = compare.windows([100, 120, 100, 80, 110, 99], ends, [0, 0.1, -0.1], (1, 2))
    assert [loss for annual, loss in stats[1]] == pytest.approx([-1 / 6, -0.2, -0.1])
    assert [loss for annual, loss in stats[2]] == pytest.approx([-1 / 3, -0.2])
    assert stats[2][-1][0] == pytest.approx(0.99**84 - 1)
    for seq, labs in ((days[::-1], labels), (days[:-1], labels), (days[::4], labels[::2])):
        with pytest.raises(ValueError):
            compare.month_ends(seq, labs)
    with pytest.raises(ValueError):
        compare.period([1, 2], 0, 2)


@pytest.mark.parametrize(
    "marks,ends,months,width",
    [
        ([100, 101], [0, 1], [0.02], (1,)),
        ([100, nan], [0, 1], [0.01], (1,)),
        ([100, 101], [0, 1], [0.01], (2,)),
        ([100, 101], [0, 0, 1], [0, 0.01], (2,)),
        ([100, 101], [0, 1], [0.01], (0,)),
    ],
)
def test_unmatched_daily_close_or_return_never_creates_a_window(marks, ends, months, width):
    with pytest.raises(ValueError):
        compare.windows(marks, ends, months, width)


def test_same_windows_require_two_strict_gains():
    observations = compare.compare_windows(
        [(0.2, -0.12), (0.1, -0.2), (0.3, -0.08), (0.1, -0.09)],
        [(0.1, -0.2), (0.1, -0.2), (0.1, -0.08), (0.1, -0.18)],
    )
    assert (
        observations["count"],
        observations["higher"],
        observations["shallower"],
        observations["both"],
    ) == (4, 2, 2, 1)
    assert observations["lastAnnual"] == 0
    assert observations["lastRelief"] == pytest.approx(0.09)
    with pytest.raises(ValueError):
        compare.compare_windows([(0.1, -0.2)], [])
