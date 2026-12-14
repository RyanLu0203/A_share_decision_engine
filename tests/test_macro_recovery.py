"""Frozen R6, a single recovery trial per weak spell and development-only selection."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from ashare_decision_engine.backtest.joint_account import Bar
from ashare_decision_engine.backtest.macro_context import Curve, Valuation, contexts
from ashare_decision_engine.backtest.macro_recovery import (
    CANDIDATES,
    CONTROLS,
    passes,
    recovery_path,
    screen,
    technical,
)
from ashare_decision_engine.backtest.regime import ANCHOR, Participation, Snapshot, path
from ashare_decision_engine.backtest.timing import MarketState
from ashare_decision_engine.backtest.timing_account import run_timed

START = date(2020, 8, 31)
CROSS = Participation(0.55, 100, 100_000, 1)
READY = Snapshot(
    index=MarketState(102, 102, 0.1, True, False),
    participation=CROSS,
    fast_mean=101,
    slow_mean=100,
    peak_gap=0.0,
    advancing=True,
    confirmed=True,
    surge=False,
    failed=False,
    regime="RECOVERY",
    anchor_change=None,
)
CLEAR = replace(READY, index=READY.index._replace(weak=False, level=105), regime="NORMAL")
STRESS = replace(
    READY,
    index=READY.index._replace(level=90, volatility=0.4),
    regime="STRESS",
    failed=True,
    confirmed=False,
)
PANIC = replace(STRESS, regime="PANIC", participation=replace(CROSS, rising=0.1))


def _case(*snapshots):
    # Flat rates and equal trailing valuations pass all three macro gates.
    days = [START + timedelta(days=i) for i in range(-260, len(snapshots))]
    history = contexts(
        days,
        dict.fromkeys(days, Curve(0.02, 0.03)),
        dict.fromkeys(days, 0.02),
        dict.fromkeys(days[:261:20], Valuation(0.06, 0.7, 200)),
    )
    tape = dict(zip(days[260:], snapshots, strict=True))
    return tape, {d: history[d] for d in tape}


def _targets(decisions):
    return [d.target for d in decisions.values()]


def test_frozen_controls_and_prefix_invariance_for_every_policy():
    tape, data = _case(CLEAR, STRESS, READY, READY, READY, PANIC, CLEAR)
    for rule in (*CONTROLS, *CANDIDATES):
        market, decisions = recovery_path(dict(reversed(tape.items())), data, rule)
        if rule in CONTROLS:
            assert decisions == path(tape, rule)[1]
        assert all(market[d].budget(ANCHOR) == decisions[d].target for d in tape)
        short = dict(list(tape.items())[:5])
        assert recovery_path(short, {d: data[d] for d in short}, rule)[1] == {
            d: decisions[d] for d in short
        }
    assert _targets(recovery_path(tape, data, "C")[1]) == [1] * 7
    assert _targets(recovery_path(tape, data, "R6")[1]) == [1, 0.25, 0.5, 0.5, 0.5, 0, 1]


@pytest.mark.parametrize(
    ("field", "blocked", "reason"),
    [
        ("liquid", ("M1", "M3", "M4", "M5"), "WAIT_RATES"),
        ("cheap", ("M2", "M3", "M4", "M5"), "WAIT_VALUE"),
        ("relative_value", ("M4", "M5"), "WAIT_SPREAD"),
    ],
)
def test_separate_filters_do_not_consume_the_trial(field, blocked, reason):
    tape, data = _case(READY, READY, READY)
    d0, d1, d2 = tape
    data[d1] = replace(data[d1], **{field: False})
    for rule in CANDIDATES:
        _, decisions = recovery_path(tape, data, rule)
        assert decisions[d0].target == 0.5
        assert decisions[d1] == ((0.5, reason) if rule in blocked else (0.75, "EARLY_STEP"))
        assert decisions[d2].target == 0.75


def test_technical_gate_and_separate_rate_and_valuation_clocks():
    assert technical(READY)
    for invalid in (
        replace(READY, fast_mean=None),
        replace(READY, slow_mean=101),
        replace(READY, participation=replace(CROSS, rising=0.549)),
        replace(READY, confirmed=False, surge=True),
    ):
        assert not technical(invalid)
    tape, data = _case(READY, replace(READY, confirmed=False), READY)
    a, b, c = tape
    assert data[a].review == a and data[a].rate_day < a
    assert recovery_path(tape, data, "M5")[1][b] == (0.5, "WAIT_TECHNICAL")
    for change in ({"rate_day": b}, {"rate_day": c}, {"review": c}):
        with pytest.raises(ValueError):
            recovery_path(tape, {**data, b: replace(data[b], **change)}, "M0")
    with pytest.raises(ValueError):
        recovery_path(tape, {a: data[a]}, "M1")
    with pytest.raises(ValueError):
        recovery_path(tape, data, "M99")


def test_m5_requires_a_fresh_confirmation_to_fill_and_respects_the_stop_boundary():
    below = replace(READY, index=READY.index._replace(level=101.5))
    boundary = replace(READY, index=READY.index._replace(level=98), confirmed=False)
    stop = replace(boundary, index=boundary.index._replace(level=97.99))
    tape, data = _case(
        READY, READY, below, READY, READY, boundary, stop, READY, CLEAR, READY, READY
    )
    d = list(tape)
    data[d[3]] = replace(data[d[3]], liquid=False)
    _, decisions = recovery_path(tape, data, "M5")
    assert _targets(decisions) == [0.5, 0.75, 0.75, 0.75, 1, 1, 0.5, 0.5, 1, 0.5, 0.75]
    assert decisions[d[4]].reason == "EARLY_FULL"
    assert decisions[d[6]].reason == "TRIAL_FAILED"
    assert decisions[d[7]].reason == "RETRY_LOCK"
    for rule in CANDIDATES[:-1]:
        assert recovery_path(tape, data, rule)[1][d[4]].target == 0.75


def test_stress_preempts_adds_and_only_executed_next_session_targets_enter_positions():
    tape, data = _case(CLEAR, PANIC, READY, READY, READY, STRESS, READY, READY, CLEAR)
    market, decisions = recovery_path(tape, data, "M5")
    assert _targets(decisions) == [1, 0, 0.25, 0.5, 0.75, 0.25, 0.5, 0.5, 1]
    assert list(decisions.values())[-2].reason == "RETRY_LOCK"
    bar = Bar(10, 10, 11, 9, "1", 2_000_000, False)
    daily, orders, _ = run_timed(
        {START: ["A"]},
        1,
        12_500,
        1,
        list(tape),
        {(d, "A"): bar for d in tape},
        {},
        set(),
        rule=ANCHOR,
        stock={},
        market=market,
    )
    assert [r["budget"] for r in daily] == _targets(decisions)[:-1]
    assert [r["holdings"].get("A", 0) for r in daily] == [1200, 0, 300, 600, 900, 300, 600, 600]
    trial = next(o for o in orders if o["budget"] == 0.75)
    assert (trial["signal_day"], trial["day"]) == (str(list(tape)[4]), str(list(tape)[5]))


def test_screen_ignores_later_outcomes_and_ranks_by_weaker_account():
    runs = []
    for rule in ("C", "R6", *CANDIDATES):
        for n in (5, 8):
            ret, dd = {"C": (0.15, -0.4), "R6": (0.12, -0.25)}.get(rule, (0.13, -0.27))
            runs.append(
                dict(
                    rule=rule,
                    slots=n,
                    mode="primary",
                    cost=1,
                    first=dict(annualized_return=ret, max_drawdown=dd),
                    first_windows=dict(early=3, mean_vs_r6=0.02),
                )
            )
    table = {(r["rule"], r["slots"]): r for r in runs}
    table["M0", 8]["first_windows"]["early"] = 2
    table["M1", 5]["first_windows"]["mean_vs_r6"] = 0
    table["M2", 5]["first"]["max_drawdown"] = -0.271
    table["M3", 8]["first_windows"]["mean_vs_r6"] = 0.01
    table["M3", 5]["first_windows"]["mean_vs_r6"] = 0.50
    assert screen(runs) == ["M4", "M5", "M3"]
    second = [dict(r, cost=2, first={}) for r in runs] + [
        dict(r, mode="lag_2", first={}) for r in runs
    ]
    for r in runs:
        r.update(second=dict(annualized_return=-1), second_windows={}, hit_rate=0)
    assert screen(second + list(reversed(runs))) == ["M4", "M5", "M3"]
    candidate = table["M4", 8]
    c, defense = table["C", 8], table["R6", 8]
    candidate["first"]["annualized_return"] = 0.129
    assert not passes(candidate, c, defense, "first")  # Too far below C.
    candidate["first"]["annualized_return"] = 0.13
    defense["first"]["annualized_return"] = 0.13
    assert not passes(candidate, c, defense, "first")  # Equal to R6.
    defense["first"]["annualized_return"] = 0.12
    c["first"]["max_drawdown"] = -0.27
    assert not passes(candidate, c, defense, "first")  # No improvement over C.


@pytest.mark.parametrize("name", ["M6", "M7"])
def test_fast_reversal_requires_prior_stress_and_two_broad_sessions(name):
    surge = replace(READY, surge=True)
    tape, data = _case(CLEAR, READY, surge, READY, CLEAR, STRESS, surge, READY, READY, CLEAR)
    targets = _targets(recovery_path(tape, data, name)[1])
    assert targets == [1, 0.5, 0.5, 0.5, 1, 0.25, 0.5, 0.75, 0.75, 1]
    blocked = {day: replace(c, relative_value=False) for day, c in data.items()}
    assert _targets(recovery_path(tape, blocked, name)[1])[7] == (0.5 if name == "M7" else 0.75)
    tape, data = _case(CLEAR, STRESS, READY, READY, CLEAR)
    assert _targets(recovery_path(tape, data, name)[1]) == [1, 0.25, 0.5, 0.5, 1]
