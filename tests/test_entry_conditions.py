"""Threshold, missing-data and risk precedence tests. All data are fictional."""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta

import pytest

from ashare_decision_engine.features import diagnosis_signals as signals
from ashare_decision_engine.features.entry_conditions import PERMISSIONS, RULES, evaluate, weighted
from ashare_decision_engine.reporting.diagnosis_examples import examples
from ashare_decision_engine.reporting.diagnosis_sample import sample


@pytest.fixture(scope="module")
def fixture():
    base = sample()
    panel, details = examples(base)
    center = signals.compute(base["stocks"], panel, {}, frozenset())
    return base, panel, details, center


@pytest.fixture
def candidate(fixture):
    base, _, detail, c = fixture
    for stock in base["stocks"]:
        s = stock["id"]
        args = [
            stock,
            c["rows"][s],
            c["sectors"][stock["industry"]],
            c["market"],
            base["date"],
            detail[s],
        ]
        if evaluate(*args)["state"] == "PAPER":
            return deepcopy(args)
    pytest.fail("fixture needs a valid candidate")


def test_score_bounds_and_invalid_inputs():
    w = {"a": 60, "b": 40}
    one = weighted({"a": 50, "b": None}, w)
    assert (one["known"], one["low"], one["high"], one["score"]) == (60, 30, 70, None)
    assert weighted({"a": None, "b": None}, w)["low"] is None
    assert weighted({"a": 0, "b": 100}, w)["score"] == 40
    for bad in (math.nan, math.inf, True, 101, -0.1):
        with pytest.raises(ValueError):
            weighted({"a": bad, "b": 100}, w)
    with pytest.raises(ValueError):
        weighted({"a": 1}, w)


def test_symmetric_loss_growth_and_rank():
    a, b = (
        {"year": 2021, "net_profit": -5, "revenue": 10},
        {"year": 2022, "net_profit": 10, "revenue": 8},
    )
    row = {"status": "PASS", "annual": [a, b]}
    assert signals.growth(row) == pytest.approx((-20, 200))
    b["net_profit"] = -10
    assert signals.growth(row)[1] == pytest.approx(-200 / 3)
    a["year"] = 2020
    assert signals.growth(row) is None
    a.update(year=2021, net_profit=0)
    b.update(net_profit=0)
    assert signals.growth(row) is None
    assert signals._pct_rank({str(i): i for i in range(9)}) == {}
    ranks = signals._pct_rank({str(i): float(i // 2) for i in range(11)})
    assert ranks["10"] == 100 and ranks["1"] == ranks["0"] == 5


def test_return_chain_dates_and_extremes():
    assert signals.technical([None] + [0.0] * 59) is None
    assert signals.technical([0.0] * 60 + [None]) is None
    with pytest.raises(ValueError):
        signals.technical([0.0] * 60 + [-100.0])
    flat = signals.technical([None] + [0.0] * 60)
    assert flat["rsi"] is None and flat["ma60"] == 100
    up = signals.technical([None] + [1.0] * 60)
    assert up["score"] == 100 and up["rsi"] == pytest.approx(100)
    assert up["return20"] == pytest.approx((1.01**20 - 1) * 100)
    assert signals.technical([0.0] * 59 + [-2.0, 3.0])["crossed"]
    assert signals.technical([0.0] * 59 + [2.0, -3.0])["lost"]


def test_cross_section_is_dated_and_external_observation_is_lagged(fixture):
    base, panel, _, center = fixture
    stocks = base["stocks"]
    assert center["market"]["complete"] == len(stocks)
    rates = dict(panel.rates)
    rates["us_treasury" + panel.day] = {"us_10y_pct": "999"}
    del rates["chinabond" + panel.days[-6]]
    prices = dict(panel.prices)
    prices[panel.days[3]] = {}
    names = dict(panel.names)
    sym = stocks[0]["id"]
    names[sym] = ["changed", "0"]
    c = signals.compute(
        stocks, replace(panel, rates=rates, prices=prices, names=names), {}, frozenset()
    )
    assert c["market"]["us"] == 4.1
    assert c["market"]["score"] is None and c["market"]["breadth20"] is None
    assert c["rows"][sym]["issues"] and c["rows"][sym]["suspended"]
    assert c["rows"][sym]["tech"] is None
    with pytest.raises(ValueError):
        signals.compute([stocks[0], stocks[0]], panel, {}, frozenset())


def test_rate_outage_is_named_and_conflicting_status_never_bypasses_review(fixture, candidate):
    base, panel, _, _ = fixture
    stock = candidate[0]
    sym = stock["id"]
    names = panel.names | {sym: ["*ST样本", "1"]}
    c = signals.compute(base["stocks"], replace(panel, rates={}, names=names), {}, frozenset())
    m = c["market"]
    assert m["score"] is None and m["breadth20"] is not None
    assert m["issues"] == [f"未取得中债 10 年期收益率 {d}" for d in [panel.day, panel.days[-6]]]
    candidate[3] = m
    out = evaluate(*candidate)
    assert out["state"] == "UNVERIFIED" and set(m["issues"]) <= set(out["gaps"])
    assert any("择时证据可核" in x for x in out["gaps"])
    candidate[1] = c["rows"][sym]
    out = evaluate(*candidate)
    assert out["state"] == "VETO" and any("BaoStock" in x for x in out["gaps"])


def test_value_does_not_override_timing_or_risk(candidate):
    s, r, _, _, _, d = candidate
    good = evaluate(*candidate)
    assert good["state"] == "PAPER" and good["monthlyC"] and good["dailyC"]
    assert good["timing"]["known"] == 90 and set(PERMISSIONS) == {
        k for k, v in good.items() if v is False
    }
    r["tech"]["checks"][0] = False
    wait = evaluate(*candidate)
    assert wait["state"] == "WAIT" and wait["value"] == good["value"]
    r["selected"] = False
    assert evaluate(*candidate)["state"] == "WATCH"
    d["disclosures"] = [{"title": "关于收到行政处罚决定的公告"}]
    assert evaluate(*candidate)["state"] == "UNVERIFIED"
    s.update(status="FAIL", checks={"cfo": False, "accruals": False, "leverage": False})
    out = evaluate(*candidate)
    assert out["state"] == "VETO" and len(out["veto"]) == 3
    assert all(out[k] is False for k in PERMISSIONS)


@pytest.mark.parametrize(
    "field", ["pe_ttm", "pb_mrq", "total_market_cap_cny", "cn_10y_pct", "close_cny"]
)
def test_mismatch_with_panel_suspends_even_high_score(candidate, field):
    candidate[-1]["fields"][field] = {"value": "9999999999", "support": ["a", "b"]}
    out = evaluate(*candidate)
    assert out["state"] == "UNVERIFIED" and any("不符" in x for x in out["gaps"])


@pytest.mark.parametrize(
    "case,expected",
    [
        ("suspended", "VETO"),
        ("st", "VETO"),
        ("liquidity", "VETO"),
        ("sector", "SPECIAL"),
        ("partial", "UNVERIFIED"),
        ("insufficient", "UNVERIFIED"),
        ("old", "UNVERIFIED"),
        ("sparse", "UNVERIFIED"),
        ("bar", "UNVERIFIED"),
        ("missing", "UNVERIFIED"),
        ("single", "UNVERIFIED"),
        ("conflict", "UNVERIFIED"),
        ("amount", "UNVERIFIED"),
        ("history", "UNVERIFIED"),
        ("heat", "WAIT"),
        ("move", "WAIT"),
        ("market", "WAIT"),
        ("value", "WATCH"),
    ],
)
def test_failure_states(candidate, case, expected):
    s, r, _, m, _, d = candidate
    if case == "suspended":
        r["suspended"] = True
    if case == "st":
        r["riskLabel"] = True
    if case == "liquidity":
        for row in d["bars"].values():
            row["amount_cny"] = "29000000"
    if case == "sector":
        s["status"] = "EXCLUDED"
    if case == "partial":
        s["status"] = "UNKNOWN"
    if case == "insufficient":
        d["disclosures"] = None
    if case == "old":
        candidate[4] = (date.fromisoformat(m["day"]) - timedelta(days=32)).isoformat()
    if case == "sparse":
        d.update(flow={}, margin={})
    if case == "bar":
        d["bars"][d["days"][0]]["close_cny"] = "0.001"
    if case == "missing":
        candidate[-1] = None
    if case == "single":
        d["fields"]["close_cny"]["support"] = ["x", "x"]
    if case == "conflict":
        d["conflicts"] = {"open_cny": {"x": "1", "y": "2"}}
    if case == "amount":
        d["flow"][d["days"][-1]]["main_net_cny"] = "9999999999"
    if case == "history":
        d["bars"].pop(d["days"][0])
    if case == "heat":
        r["tech"]["rsi"] = 80
    if case == "move":
        r["daily"] = -9.8
    if case == "market":
        m["score"] = 39.9
    if case == "value":
        r["valuation"] = 0
    result = evaluate(*candidate)
    assert result["state"] == expected
    assert all(result[k] is False for k in PERMISSIONS)


def test_missing_flow_uses_lower_bound_and_mixed_clocks_are_rejected(candidate):
    _, _, _, m, _, d = candidate
    d["flow"] = {}
    t = evaluate(*candidate)["timing"]
    assert t["known"] == RULES["minimumTimingWeight"] == 84 and t["score"] is None
    assert t["high"] - t["low"] == pytest.approx(100 * 6 / 90)
    d["days"] = [*d["days"][:-1], "2099-12-31"]
    with pytest.raises(ValueError):
        evaluate(*candidate)
    candidate[4] = (date.fromisoformat(m["day"]) + timedelta(days=1)).isoformat()
    with pytest.raises(ValueError):
        evaluate(*candidate)
