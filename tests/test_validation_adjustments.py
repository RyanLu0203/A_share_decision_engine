"""Independent tests of split dates, provider overlap and per-bar price scales."""

from copy import deepcopy

import pytest

from ashare_decision_engine.features.diagnosis_prices import adjusted
from ashare_decision_engine.features.validation_adjustments import verify
from test_diagnosis_technical import history


def sample():
    r, c, m, s = history()
    return c, adjusted(r, c, m, s, None)


def test_anchor_and_prior_scale_replay_without_altering_candles():
    chart, prices = sample()
    before = deepcopy((chart, prices))
    verify(chart, prices)
    assert (chart, prices) == before
    assert prices["adjusted"][0][-1] * 2 == chart["bars"][0][-1]


@pytest.mark.parametrize(
    "field",
    ["factor", "rawClose", "before", "after", "prior", "day", "reference"],
)
def test_action_must_bridge_the_correct_pair_of_raw_prices(field):
    chart, prices = sample()
    action = prices["actions"][0]
    action[field] = "2024-01-01" if field in ("prior", "day") else action[field] * 1.1
    with pytest.raises(ValueError, match="adjustment basis"):
        verify(chart, prices)


@pytest.mark.parametrize(
    "issue",
    [
        "missing",
        "duplicate",
        "shift",
        "skipped",
        "raw",
        "adjusted",
        "one-provider",
        "scale",
        "provisional",
        "negative",
        "unannounced",
        "origin",
        "clock",
        "bad-type",
    ],
)
def test_wrong_history_fails_even_when_anchor_close_is_unchanged(issue):
    chart, prices = sample()
    day = chart["bars"][4][0]
    if issue == "missing":
        prices["actions"].clear()
    elif issue == "duplicate":
        prices["actions"] *= 2
    elif issue == "shift":
        chart["bars"][4][0] = chart["bars"][3][0]
    elif issue == "skipped":
        chart["skipped"].append(day)
    elif issue == "raw":
        chart["bars"][4][2] += 0.01
    elif issue == "adjusted":
        prices["adjusted"][4][3] += 0.01
    elif issue == "one-provider":
        chart["attribution"][4] = "sina_day"
    elif issue == "scale":
        prices["factors"][day] *= 1.1
    elif issue == "provisional":
        prices["provisional"].append(day)
    elif issue == "negative":
        prices["factors"][day] = -0.5
    elif issue == "unannounced":
        prices["factors"][day] = 1.0
        prices["adjusted"][4] = chart["bars"][4]
    elif issue == "origin":
        prices["anchor"] *= 2
    elif issue == "clock":
        prices["asOf"] = day
    else:
        prices["factors"][prices["asOf"]] = True
    with pytest.raises(ValueError, match="adjustment basis"):
        verify(chart, prices)
