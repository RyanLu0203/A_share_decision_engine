"""Timing decisions consume prior closes and preserve the frozen C account constraints."""

from dataclasses import replace
from datetime import date

import pytest

from ashare_decision_engine.backtest.joint_account import Bar, simulate
from ashare_decision_engine.backtest.timing import RULES, MarketState, StockState
from ashare_decision_engine.backtest.timing_account import run_timed

M0, D1, D2, D3, D4, M1, D6, D7 = DAYS = [
    date(2020, 3, 31),
    date(2020, 4, 1),
    date(2020, 4, 2),
    date(2020, 4, 3),
    date(2020, 4, 7),
    date(2020, 4, 30),
    date(2020, 5, 6),
    date(2020, 5, 7),
]
BAR = Bar(10.0, 10.0, 11.0, 9.0, "1", 2_000_000.0, False)
HALT = replace(BAR, halted=True)
PASS = StockState(10, 10, 9)
WAIT = StockState(9, 10, 9)
BREAK = StockState(8, 10, 9)
FULL = MarketState(105, 100, 0.1, False, False)
WEAK = MarketState(95, 100, 0.1, True, False)
BOTH = MarketState(95, 100, 0.4, True, True)
CAPITAL = 10_500.0


def account(rule, *, plan=None, quotes=None, states=None, market=None, days=DAYS):
    bars = {(d, s): BAR for d in days for s in ("A", "B")}
    for k, v in (quotes or {}).items():
        if v is None:
            del bars[k]
        else:
            bars[k] = v
    stock = {k: PASS for k in bars}
    stock.update(states or {})
    return run_timed(
        {M0: ["A"], M1: ["A"]} if plan is None else plan,
        1,
        CAPITAL,
        1,
        days,
        bars,
        {},
        set(),
        rule=RULES[rule],
        stock=stock,
        market={**dict.fromkeys(days, FULL), **(market or {})},
    )


@pytest.mark.parametrize("multiplier", [1, 2])
def test_t0_reproduces_c_including_cash_actions_blocked_exit_and_buy(multiplier):
    plan = {M0: ["A"], M1: ["B"]}
    bars = {(d, c): BAR for d in DAYS for c in ("A", "B")}
    bars[D6, "A"] = HALT
    args = (
        plan,
        1,
        CAPITAL,
        multiplier,
        DAYS,
        bars,
        {D2: [("A", D1, D3, None, 0.1, 0)]},
        {(D4, "A")},
    )
    base = simulate(*args)
    timed = run_timed(
        *args, rule=RULES[0], stock=dict.fromkeys(bars, BREAK), market=dict.fromkeys(DAYS, BOTH)
    )
    for legacy, new in zip(base[:2], timed[:2], strict=True):
        for expected, actual in zip(legacy, new, strict=True):
            assert {k: actual[k] for k in expected} == expected
    assert {k: timed[2][k] for k in base[2]} == base[2]
    assert timed[0][-1]["names"] == 0 and timed[2]["rights_waived"] == 1


def test_wait_for_entry_does_not_trade_signal_close_or_reuse_expired_candidate():
    daily, orders, stats = account(1, states={(M0, "A"): WAIT, (D1, "A"): WAIT})
    assert [d["waiting"] for d in daily[:3]] == ["A", "A", ""]
    assert stats["waiting_stock_days"] == 2
    assert [(o["signal_day"], o["day"], o["trigger"]) for o in orders] == [
        (str(D2), str(D3), "DELAYED_ENTRY")
    ]
    # A's first qualifying close is the very same close when the portfolio drops it.
    daily, orders, _ = account(
        1, states={(d, "A"): WAIT for d in DAYS[:5]}, plan={M0: ["A"], M1: ["B"]}
    )
    assert [(o["code"], o["day"]) for o in orders] == [("B", str(D6))]
    assert daily[-1]["holdings"] == {"B": 1000}


def test_failed_entry_expires_and_breakdown_retries_until_filled_then_locks():
    daily, orders, _ = account(1, states={(M0, "A"): WAIT}, quotes={(D2, "A"): HALT})
    assert [(o["day"], o["filled"]) for o in orders] == [(str(D2), 0), (str(D6), 1000)]
    daily, orders, stats = account(3, states={(D1, "A"): BREAK}, quotes={(D2, "A"): HALT})
    assert [o["trigger"] for o in orders] == ["MONTHLY", "BREAKDOWN", "BREAKDOWN", "MONTHLY"]
    assert orders[1]["reason"] == "suspended" and orders[2]["day"] == str(D3)
    assert orders[2]["filled"] == 1000
    assert stats["filled_BREAKDOWN"] == 1
    assert all(d["stopped"] == "A" for d in daily[1:5])
    assert not daily[4]["holdings"] and daily[5]["holdings"] == {"A": 1000}


def test_risk_cut_carries_fixed_share_cap_across_partial_fill_and_recovery():
    # A 1% ADV cap limits the risk cut to one lot on D2. D2's lower price must
    # not increase the original target on D3, and no new cut should run on D4.
    daily, orders, _ = account(
        4,
        market={D1: WEAK, D2: WEAK, D3: WEAK},
        quotes={(D2, "A"): replace(BAR, adv=100_000.0, cl=9.0)},
    )
    assert [d["holdings"]["A"] for d in daily[:5]] == [1000, 900, 500, 500, 1000]
    assert [(o["trigger"], o["filled"]) for o in orders[1:]] == [
        ("RISK_CUT", 100),
        ("RISK_CUT", 400),
        ("RISK_RESTORE", 500),
    ]
    assert orders[1]["reason"] == "partial"


def test_missing_cut_signal_close_waits_for_next_valid_close():
    daily, orders, _ = account(
        4, market={D2: WEAK, D3: WEAK, D4: WEAK, M1: WEAK, D6: WEAK}, quotes={(D2, "A"): None}
    )
    assert daily[1]["stale"] == 1 and daily[2]["holdings"] == {"A": 1000}
    assert [(o["signal_day"], o["day"]) for o in orders[1:]] == [(str(D3), str(D4))]


def test_market_exit_retries_and_restoration_rechecks_stock_entry():
    daily, orders, _ = account(
        8, market={D1: BOTH, D2: BOTH}, quotes={(D2, "A"): HALT}, states={(D3, "A"): WAIT}
    )
    assert [r["names"] for r in daily] == [1, 1, 0, 0, 1, 1, 1]
    assert daily[3]["waiting"] == "A"
    assert [(o["trigger"], o["filled"]) for o in orders[1:]] == [
        ("MARKET_EXIT", 0),
        ("MARKET_EXIT", 1000),
        ("DELAYED_ENTRY", 1000),
    ]


def test_appending_a_new_month_has_no_effect_on_earlier_execution():
    partial = account(8, plan={M0: ["A"]}, days=DAYS[:6], market={D2: WEAK})
    full = account(
        8,
        plan={M0: ["A"], M1: ["B"]},
        market={D2: WEAK, M1: BOTH},
        states={(M1, "A"): BREAK, (M1, "B"): WAIT},
        quotes={(D6, "A"): HALT},
    )
    assert full[0][:5] == partial[0]
    assert [o for o in full[1] if o["day"] <= str(M1)] == partial[1]


def test_monthly_switch_sells_before_buying_new_target():
    daily, orders, _ = account(3, plan={M0: ["A"], M1: ["B"]})
    assert [(o["code"], o["side"]) for o in orders if o["day"] == str(D6)] == [
        ("A", "SELL"),
        ("B", "BUY"),
    ]
    assert daily[-1]["holdings"] == {"B": 1000}


@pytest.mark.parametrize("already_weak", [False, True])
def test_market_cut_retries_across_a_monthly_review(already_weak):
    # With a trading halt spanning the review, the cut stays actionable even
    # if this candidate is renewed and the budget does not change again.
    market = {M1: WEAK, D6: WEAK}
    if already_weak:
        market[D4] = WEAK
    daily, orders, _ = account(4, market=market, quotes={(M1, "A"): HALT, (D6, "A"): HALT})
    assert daily[-2]["holdings"] == {"A": 1000}
    assert daily[-1]["holdings"] == {"A": 500}
    assert orders[-1]["day"] == str(D7) and orders[-1]["trigger"] == "RISK_CUT"


def test_held_through_market_halt_still_reduces_on_recovery():
    daily, orders, _ = account(
        7,
        market={D1: BOTH, D2: WEAK, D3: WEAK, D4: WEAK},
        quotes={(D2, "A"): HALT, (D3, "A"): HALT},
    )
    assert daily[2]["holdings"] == {"A": 1000}
    assert daily[3]["holdings"] == {"A": 500}
    assert orders[3]["trigger"] == "RISK_CUT" and orders[3]["filled"] == 500


def test_bonus_odd_remainder_is_not_retried_and_still_sells_on_exit():
    bars = {(d, c): BAR for d in DAYS for c in ("A", "B")}
    daily, orders, stats = run_timed(
        {M0: ["A"], M1: ["B"]},
        1,
        CAPITAL,
        1,
        DAYS,
        bars,
        {D2: [("A", D1, None, D2, 0.0, 0.05)]},
        set(),
        rule=RULES[4],
        stock=dict.fromkeys(bars, PASS),
        market={d: FULL if d < D2 else WEAK for d in DAYS},
    )
    assert stats["odd_lot_remainder"] == 1
    assert daily[3]["holdings"]["A"] == 550
    assert [(o["day"], o["filled"]) for o in orders if o["side"] == "SELL"] == [
        (str(D3), 500),
        (str(D6), 550),
    ]
