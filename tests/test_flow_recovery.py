"""V4 rules never override R6 stress, time travel or reuse a failed trial."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from ashare_decision_engine.backtest.flow_context import Flow
from ashare_decision_engine.backtest.flow_recovery import (
    CANDIDATES,
    CONTROLS,
    NAMES,
    flow_path,
    screen,
)
from ashare_decision_engine.backtest.macro_context import Curve, Valuation, contexts
from ashare_decision_engine.backtest.macro_recovery import recovery_path
from ashare_decision_engine.backtest.regime import ANCHOR, Participation, Snapshot
from ashare_decision_engine.backtest.timing import MarketState

READY = Snapshot(
    MarketState(101, 105, 0.1, True, False),
    Participation(0.55, 100, 1000, 1),
    100,
    103,
    0,
    True,
    True,
    False,
    False,
    "RECOVERY",
    None,
)
CLEAR = replace(READY, index=READY.index._replace(weak=False), regime="NORMAL")
PANIC = replace(READY, regime="PANIC", confirmed=False)
FAIL = replace(READY, index=READY.index._replace(level=97.99), confirmed=False, regime="WEAK")


def case(*states):
    days = [date(2022, 1, 1) + timedelta(days=i) for i in range(260 + len(states))]
    macro = contexts(
        days,
        dict.fromkeys(days, Curve(0.02, 0.03)),
        dict.fromkeys(days, 0.02),
        dict.fromkeys(days[:261:20], Valuation(0.05, 0.75, 100)),
    )
    tape = dict(zip(days[260:], states, strict=True))
    signals = {
        d: Flow(d - timedelta(days=1), 100, 10, 12, 8, 11, 0.3, 0.6, 1, True, True, True, True)
        for d in tape
    }
    return tape, {d: macro[d] for d in tape}, signals


@pytest.mark.parametrize("name", NAMES)
def test_prefix_and_control_parity(name):
    tape, c, f = case(
        CLEAR, READY, READY, FAIL, READY, CLEAR, PANIC, READY, READY, READY, PANIC, CLEAR
    )
    market, decisions = flow_path(dict(reversed(tape.items())), c, f, name)
    assert [market[d].budget(ANCHOR) for d in tape] == [t.target for t in decisions.values()]
    if name in CONTROLS:
        assert decisions == recovery_path(tape, c, name)[1]
    else:
        assert [t.target for t in decisions.values()] == [
            1,
            0.5,
            0.75,
            0.5,
            0.5,
            1,
            0,
            0.25,
            0.5,
            0.75,
            0,
            1,
        ]
        assert list(decisions.values())[4].reason == "RETRY_LOCK"
    short = dict(list(tape.items())[:7])
    assert flow_path(short, {d: c[d] for d in short}, {d: f[d] for d in short}, name)[1] == {
        d: decisions[d] for d in short
    }


@pytest.mark.parametrize(
    ("field", "rules"),
    [
        ("margin_ok", ("F4", "F5")),
        ("turnover_ok", ("F2",)),
        ("diffusion_ok", ("F3",)),
        ("sentiment_ok", ("F1",)),
    ],
)
def test_unknown_or_failed_vote_delays_without_vetoing_other_components(field, rules):
    tape, c, f = case(READY, READY, READY)
    _, trial, late = tape
    for value in (None, False):
        f[trial] = replace(f[trial], **{field: value})
        for k in (*CANDIDATES, "F0"):
            decisions = flow_path(tape, c, f, k)[1]
            assert decisions[trial].target == (0.5 if k in rules else 0.75)
            assert decisions[late].target == 0.75
    f[trial] = replace(f[trial], sentiment_ok=None, turnover_ok=False)
    for k in ("F5", "F6"):
        assert flow_path(tape, c, f, k)[1][trial].target == 0.5


@pytest.mark.parametrize("field", ["liquid", "cheap", "confirmed", "rising"])
def test_common_gates(field):
    tape, c, f = case(READY, READY)
    day = max(tape)
    if field == "confirmed":
        tape[day] = replace(READY, confirmed=False)
    elif field == "rising":
        tape[day] = replace(READY, participation=replace(READY.participation, rising=0.549))
    else:
        c[day] = replace(c[day], **{field: False})
    for k in (*CANDIDATES, "F0"):
        assert flow_path(tape, c, f, k)[1][day].target == 0.5


def test_disallow_future_data_even_on_days_with_no_signal():
    tape, c, f = case(CLEAR)
    d = min(tape)
    for invalid in (d, None, d + timedelta(days=1)):
        with pytest.raises(ValueError):
            flow_path(tape, c, {d: replace(f[d], margin_day=invalid)}, "F1")
        with pytest.raises(ValueError):
            flow_path(tape, {d: replace(c[d], rate_day=invalid)}, f, "F1")
    for bad in ("M1", "", "F10"):
        with pytest.raises(ValueError):
            flow_path(tape, c, f, bad)
    with pytest.raises(ValueError):
        flow_path(tape, c, {}, "F0")


def test_no_selection_on_later_or_stress_results():
    rows = [
        dict(
            rule=k,
            mode="primary",
            cost=1,
            slots=n,
            first=dict(
                annualized_return=0.12 if k == "R6" else 0.13,
                max_drawdown=-0.35 if k == "C" else -0.22,
            ),
            first_windows=dict(
                early=2 if k == "F1" and n == 5 else 3, mean_vs_r6=0.03 if k == "F5" else 0.01
            ),
        )
        for k in NAMES
        for n in (5, 8)
    ]
    assert screen(rows) == ["F5", "F2", "F3", "F4", "F6"]
    assert screen([*rows, *(dict(r, mode="net_proxy", first={}) for r in rows)]) == screen(rows)
