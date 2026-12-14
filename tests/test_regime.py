"""Synthetic V2 weak spells, causal decision clocks and account integration."""

from dataclasses import replace
from datetime import date, timedelta
from itertools import pairwise

import pytest

from ashare_decision_engine.backtest.joint_account import Bar
from ashare_decision_engine.backtest.regime import (
    ANCHOR,
    BANDS,
    NAMES,
    Config,
    Participation,
    decide,
    observations,
    path,
)
from ashare_decision_engine.backtest.timing_account import run_timed

CROSS = Participation(0.55, 100, 1_000_000, 1.0)
START = date(2020, 8, 31)


def tape(*prices, cross=CROSS, overrides=None):
    # The last of 60 flat warm-up closes is the first portfolio review.
    levels = {START + timedelta(days=i): v for i, v in enumerate([100] * 60 + list(prices), -59)}
    participation = dict.fromkeys(levels, cross)
    for offset, observation in (overrides or {}).items():
        participation[START + timedelta(days=offset)] = observation
    return observations(dict(reversed(levels.items())), participation)


def targets(snapshots, name):
    return [v.target for d, v in path(snapshots, name)[1].items() if d > START]


def test_warmup_and_all_decisions_are_prefix_invariant():
    short = tape(95, 96, 98, 99)
    full = tape(95, 96, 98, 99, 70, 110)
    assert list(short.values())[58].regime == "WARMUP"
    assert short[START].regime == "NORMAL"
    assert short == {d: full[d] for d in short}
    for name in NAMES:
        states, decisions = path(dict(reversed(full.items())), name)
        assert path(short, name)[1] == {d: decisions[d] for d in short}
        assert all(s.budget(ANCHOR) == decisions[d].target in BANDS for d, s in states.items())
    assert set(targets(full, "C")) == {1}
    assert set(targets(full, "F75")) == {0.75}


def test_reclaim_hold_then_lose_60_before_v1_clears():
    snapshots = tape(95, 100, 99, 97, 104)
    assert targets(snapshots, "V1") == [0.5, 0.5, 0.5, 0.5, 1]
    assert targets(snapshots, "R0") == [0.5, 1, 1, 0.5, 1]


def test_fast_full_step_breadth_and_failed_recovery():
    snapshots = tape(90, 80, 94, 95, 99, 86, overrides={3: replace(CROSS, rising=0.54)})
    assert targets(snapshots, "R1") == [0.5, 0.5, 1, 1, 1, 0.5]
    assert targets(snapshots, "R2") == [0.5, 0.5, 0.75, 0.75, 1, 0.5]
    assert targets(snapshots, "R3") == [0.5, 0.5, 0.5, 0.75, 1, 0.5]
    assert path(snapshots, "R2")[1][START + timedelta(days=4)].reason == "WAIT_SLOW"


@pytest.mark.parametrize(
    ("rising", "ratio", "surge"),
    [
        (0.7, 1.2, True),
        (0.69, 1.2, False),
        (0.7, None, False),
        (0.7, 1.19, False),
    ],
)
def test_surge_requires_advancing_close_and_both_confirmations(rising, ratio, surge):
    cross = replace(CROSS, rising=rising, relative_amount=ratio)
    snapshots = tape(95, 95.1, cross=cross)
    cut, rebound = list(snapshots.values())[-2:]
    assert not cut.surge and not rebound.confirmed
    assert rebound.surge == surge
    assert targets(snapshots, "R3") == [0.5, 0.5]
    assert targets(snapshots, "R4") == [0.5, 0.75 if surge else 0.5]


def test_stress_and_panic_are_inclusive_and_never_raise_exposure():
    # A single 8% decline after a flat window leaves annualized volatility below 30%.
    assert targets(tape(92), "R5") == [0.5]
    snapshots = tape(95, 100, 92, 85, 86, cross=replace(CROSS, rising=0.15))
    assert [s.regime for s in list(snapshots.values())[-3:]] == ["STRESS", "PANIC", "STRESS"]
    assert targets(snapshots, "R5")[-3:] == [0.25, 0, 0]
    assert targets(tape(85, cross=replace(CROSS, rising=0.16)), "R5") == [0.25]


def test_five_bands_reach_the_ledger_only_at_the_following_open():
    snapshots = tape(90, 80, 94, 95, 96, 99, 81, overrides={2: replace(CROSS, rising=0.15)})
    assert targets(snapshots, "R6")[:6] == [0.25, 0, 0.25, 0.5, 0.5, 0.5]
    market, actions = path(snapshots, "R5")
    days = [d for d in snapshots if d >= START]
    bar = Bar(10, 10, 11, 9, "1", 2_000_000, False)
    daily, orders, _ = run_timed(
        {START: ["A"]},
        1,
        12_500,
        1,
        days,
        {(d, "A"): bar for d in days},
        {},
        set(),
        rule=ANCHOR,
        stock={},
        market=market,
    )
    assert [d["budget"] for d in daily] == [1, 0.25, 0, 0.25, 0.5, 0.75, 1]
    assert [d["holdings"].get("A", 0) for d in daily] == [1200, 300, 0, 300, 600, 900, 1200]
    for (prior, day), order in zip(pairwise(days), orders, strict=True):
        assert (order["signal_day"], order["day"]) == (str(prior), str(day))
        assert order["budget"] == actions[prior].target
    assert actions[days[-1]].target < 1  # No execution for the final signal.


@pytest.mark.parametrize(
    "change",
    [
        {"fast": 20},
        {"slow": 60},
        {"breadth": 0.7},
        {"activity": float("inf")},
        {"risk_vol": 0},
        {"stress_drop": 0.15},
    ],
)
def test_invalid_parameters(change):
    with pytest.raises(ValueError):
        Config(**change)


def test_reject_missing_sessions_bad_observations_and_invalid_state():
    with pytest.raises(ValueError):
        observations({START: 100}, {})
    for change in ({"count": 0}, {"rising": 1.1}, {"amount": 0}, {"relative_amount": float("nan")}):
        with pytest.raises(ValueError):
            observations({START: 100}, {START: replace(CROSS, **change)})
    for name, target in (("R99", 0.5), ("R4", 0.6)):
        with pytest.raises(ValueError):
            decide(name, tape()[START], target, False, Config())


@pytest.mark.parametrize("name", ["R7", "R8"])
def test_exploratory_probe_cannot_add_beyond_three_quarters_or_buy_into_falling_trend(name):
    base = tape(92, 93, 94, 95, 96, 97, 98)
    peak = list(base.values())[-1]
    assert peak.anchor_change == pytest.approx(
        peak.index.mean / list(base.values())[-6].index.mean - 1
    )
    assert peak.anchor_change < 0 and peak.confirmed
    positive = replace(peak, anchor_change=0.001)
    for prior in (0.5, 0.75):
        assert decide(name, positive, prior, True, Config()).target == 0.75
        for change in (peak.anchor_change, None, 0):
            assert (
                decide(name, replace(peak, anchor_change=change), prior, True, Config()).target
                == 0.5
            )
    assert decide(name, replace(positive, failed=True), 0.75, True, Config()).target == 0.5
    assert targets(tape(85, cross=replace(CROSS, rising=0.10)), name) == (
        [0] if name == "R7" else [0.5]
    )
