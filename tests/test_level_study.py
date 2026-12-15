"""Synthetic OHLC, exact-price, denominator and data-quality boundaries."""

from collections import Counter
from copy import deepcopy

import pytest

from ashare_decision_engine.features import level_study as study


def fixture():
    dates = [f"2025-01-{k:02d}" for k in range(1, 22)]
    chart = dict(
        bars=[[d, 10, 11, 9, 10] for d in dates],
        skipped=[],
        attribution=["sina_day+tencent_day"] * len(dates),
    )
    chart["bars"][-1] = [dates[-1], 10, 12, 8, 9.50]
    prices = {d: {"DEMO": ["10", "0"]} for d in dates}
    prices[dates[-1]]["DEMO"] = ["9.50", "-5"]
    return {"DEMO": chart}, dates, prices


def test_sixths_of_fen_no_rounding_or_lookahead():
    prior = [(1000, 1100, 900, 1000)] * 19
    with pytest.raises(ValueError):
        study.levels(prior)
    ref = study.levels([*prior, (1000, 1021, 999, 1000)])
    assert ref["pivot"] == (4 * (1021 + 999 + 1000) - 6 * 1021, 4 * (1021 + 999 + 1000) - 6 * 999)
    assert ref["prior_extreme"] == (5994, 6126)
    assert ref["channel20"] == (5400, 6600)
    assert ref["half_range"] == (5934, 6066)
    bar = (1020, 1040, 990, 1000)
    assert study.classify(bar, 5999, "support") == "returned"
    assert study.classify(bar, 6001, "support") == "through"
    assert study.classify(bar, 6000, "support") == "at_level"
    assert study.classify(bar, 6300, "resistance") == "not_reached"
    assert study.classify(bar, 6100, "resistance") == "opened_on_or_beyond"
    with pytest.raises(ValueError):
        study.classify(bar, 0, "support")


@pytest.mark.parametrize(
    "bad",
    [[1], [1, True, 2, 1, 1], [1, 1, 2, 1, float("nan")], [1, 1, 2, 1, 1.001], [1, 1, 2, 1, 3]],
)
def test_invalid_price_precision_and_ohlc(bad):
    assert study.cents(bad) is None


def test_consistent_denominator_and_sensitivity_screen():
    charts, dates, prices = fixture()
    backup = deepcopy(charts)
    raw, matched, excluded = study.collect(charts, dates, prices)
    assert charts == backup and len(raw) == 1 and matched == raw and not excluded
    assert raw[0][2]["pivot"] == ("returned", "returned")
    prices[dates[-1]]["DEMO"][1] = "3"
    assert study.collect(charts, dates, prices)[:2] == (raw, [])
    prices[dates[-1]]["DEMO"][1] = None
    assert study.collect(charts, dates, prices)[1] == []
    del prices[dates[-1]]
    assert study.collect(charts, dates, prices)[1] == []
    charts["DEMO"]["bars"][-1][4] = 9
    assert study.collect(charts, dates, prices)[0][0][2]["pivot"] == ("at_level", "returned")
    charts["DEMO"]["bars"][-1] = [dates[-1], 12, 12, 12, 12]
    assert study.collect(charts, dates, prices)[2] == {"flat": 1}


def test_gaps_disagreements_and_duplicate_candles():
    charts, dates, prices = fixture()
    with pytest.raises(ValueError):
        study.collect(charts, dates[::-1], prices)
    x = charts["DEMO"]
    x["attribution"][0] = "tencent_day"
    assert study.collect(charts, dates, prices)[2] == {"singleSource": 1}
    x["skipped"] = [dates[-2]]
    assert study.collect(charts, dates, prices)[2] == {"missingOrInvalid": 1}
    x["bars"][0] = x["bars"][1]
    with pytest.raises(ValueError, match="duplicate"):
        study.collect(charts, dates, prices)


def test_paired_comparison_filters_and_averages_by_date():
    def obs(day, name, p, base):
        return (day, name, {k: (p if k == "pivot" else base, "not_reached") for k in study.METHODS})

    report = study.summarize(
        [
            obs("01", "A", "returned", "through"),
            obs("01", "B", "returned", "through"),
            obs("02", "C", "through", "returned"),
            obs("02", "A", "returned", "opened_on_or_beyond"),
        ]
    )
    pairs = report["support"]["paired"]
    assert pairs["n"] == 3 and pairs["meanGapPoints"] == 0
    assert pairs["first"] == 100 and pairs["last"] == -100
    assert report["resistance"]["methods"]["pivot"]["returnGivenReachPct"] is None
    assert study.rate(Counter())["reachPct"] is None
    assert study.summarize([])["support"]["paired"]["meanGapPoints"] is None
    assert study.intervals([1.0], 3) is None
    with pytest.raises(ValueError):
        study.intervals([0.0], 0)
    seq = [float(i) for i in range(41)]
    assert study.intervals(seq, 5, 100) == study.intervals(seq, 5, 100)
    assert study.intervals([3.0] * 12, 3, 100) == [3.0, 3.0]
