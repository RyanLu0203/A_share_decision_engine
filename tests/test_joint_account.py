"""Synthetic order, cash and corporate-action checks for the monthly comparison."""

from dataclasses import replace
from datetime import date

import pytest

from ashare_decision_engine.backtest.joint_account import Bar, simulate

REVIEW = date(2023, 7, 31)
OPEN = date(2023, 8, 1)
SECOND = date(2023, 8, 31)
SALE = date(2023, 9, 1)
RETRY = date(2023, 9, 4)
FINAL = date(2023, 9, 5)
DAYS = [REVIEW, OPEN, SECOND, SALE, RETRY, FINAL]
QUOTE = Bar(10, 10, 11, 9, "1", 1_000_000, False)
PLAN = {REVIEW: ["A"], SECOND: []}


def run(
    *,
    bars=None,
    events=None,
    rights=None,
    days=None,
    plan=None,
    multiplier=1,
    capital=1500,
    slots=1,
):
    quotes = {(d, c): QUOTE for d in DAYS for c in ("A", "B")}
    for key, value in (bars or {}).items():
        if value is None:
            del quotes[key]
        else:
            quotes[key] = value
    return simulate(
        PLAN if plan is None else plan,
        slots,
        capital,
        multiplier,
        days or DAYS,
        quotes,
        events or {},
        rights or set(),
    )


@pytest.mark.parametrize("multiplier", [1, 2])
def test_cash_ledger_buys_at_next_open_and_stamps_sell_only(multiplier):
    daily, orders, stats = run(multiplier=multiplier)
    assert [o["day"] for o in orders] == [str(OPEN), str(SALE)]
    assert [o["side"] for o in orders] == ["BUY", "SELL"]
    assert [o["filled"] for o in orders] == [100, 100]
    entry = 1000 * (1 + 0.0005 * multiplier)
    exit_value = 1000 * (1 - 0.0005 * multiplier)
    assert daily[0]["cash"] == pytest.approx(1500 - entry - 5 * multiplier)
    expected = 1500 - entry + exit_value - 10 * multiplier - 0.0005 * exit_value
    assert daily[-1]["nav"] == daily[-1]["cash"] == pytest.approx(expected)
    assert sum(d["traded"] for d in daily) == pytest.approx(2000)
    assert sum(d["fees"] for d in daily) == stats["fees_cny"]
    assert sum(d["slip"] for d in daily) == pytest.approx(multiplier)
    assert stats["orders"] == stats["fills"] == 2 and not stats["blocked"]


def test_tax_schedule_at_cutover_and_buys_do_not_use_future_closes():
    review = date(2023, 6, 30)
    start = date(2023, 7, 3)
    days = [review, start, REVIEW, OPEN]
    bars = {(d, "A"): QUOTE for d in days}
    bars[start, "A"] = replace(QUOTE, cl=11)
    daily, orders, _ = simulate({review: ["A"], REVIEW: []}, 1, 1500, 1, days, bars, {}, set())
    assert orders[0]["filled"] == 100 and daily[0]["nav"] == pytest.approx(1594.5)
    assert orders[1]["fees"] == pytest.approx(5 + 999.5 * 0.001)


@pytest.mark.parametrize(
    ("bar", "reason"),
    [
        (None, "no_quote"),
        (replace(QUOTE, op=float("nan")), "no_quote"),
        (replace(QUOTE, halted=True), "suspended"),
        (replace(QUOTE, status="3"), "status"),
        (replace(QUOTE, status="2"), "status"),
        (replace(QUOTE, status=None), "status"),
        (replace(QUOTE, up=0), "no_limits"),
        (replace(QUOTE, op=10.999), "price_limit"),
        (replace(QUOTE, adv=0), "no_liquidity"),
        (replace(QUOTE, adv=float("nan")), "no_liquidity"),
        (replace(QUOTE, adv=99_999), "cash_volume_or_lock"),
    ],
)
def test_unfilled_entry_expires_after_first_open(bar, reason):
    daily, orders, stats = run(bars={(OPEN, "A"): bar})
    assert len(orders) == stats["blocked"] == 1
    assert orders[0]["reason"] == reason and orders[0]["filled"] == 0
    assert all(d["cash"] == d["nav"] == 1500 for d in daily)


def test_blocked_exit_keeps_slot_then_retries_sell_only_status():
    plan = {REVIEW: ["A"], SECOND: ["B"]}
    bars = {(SALE, "A"): None, (RETRY, "A"): replace(QUOTE, status="3")}
    daily, orders, stats = run(bars=bars, plan=plan)
    assert [o["reason"] for o in orders] == ["ok", "no_quote", "holdings_cap", "ok"]
    assert stats["stale_marks"] == 1 and stats["stale_end"] == 0
    assert stats["risk_exit_fills"] == 1 and stats["risk_exit_shares"] == 100
    assert stats["skipped_position_cap"] == 1 and daily[-1]["names"] == 0


def test_incomplete_targets_unaffordable_lots_and_capacity():
    daily, orders, _ = run(slots=2, capital=4000)
    assert orders[0]["filled"] == 200 and daily[0]["cash"] > 1900
    _, orders, stats = run(capital=999)
    assert not orders and stats["skipped_lot"] == 1
    _, orders, stats = run(capital=2000)
    assert orders[0]["filled"] == 100 and stats["partial"] == 1
    _, orders, stats = run(capital=3500, bars={(OPEN, "A"): replace(QUOTE, adv=101_000)})
    assert orders[0]["filled"] == 100 and orders[0]["requested"] == 300
    assert stats["partial"] == 1


def test_dividend_claim_survives_exit_and_cannot_fund_payment_open():
    events = {SALE: [("A", SECOND, RETRY, None, 1.0, 0.0)]}
    daily, orders, stats = run(events=events, rights={(SECOND, "A")})
    assert stats["rights_waived"] == 1 and stats["dividends_cny"] == 100
    assert daily[2]["names"] == 0 and daily[2]["claims"] == 100
    assert daily[3]["claims"] == 0 and daily[3]["nav"] == daily[2]["nav"]
    assert orders[1]["side"] == "SELL"


def test_bonus_shares_remain_locked_then_odd_lot_exits_in_full():
    events = {SALE: [("A", SECOND, None, RETRY, 0.0, 0.105)]}
    daily, orders, stats = run(events=events)
    assert [o["filled"] for o in orders] == [100, 100, 10]
    assert daily[2]["names"] == 1 and daily[3]["names"] == 0
    assert stats["bonus_shares"] == 10 and stats["odd_floor"] == 1
    assert stats["partial"] == 1


def test_missing_close_is_marked_stale_and_ex_rights_adjusted():
    events = {SALE: [("A", SECOND, FINAL, None, 0.5, 0.0)]}
    daily, _, stats = run(events=events, bars={(d, "A"): None for d in [SALE, RETRY, FINAL]})
    assert daily[1]["nav"] == daily[-1]["nav"] and daily[-1]["stale"] == 1
    assert stats["stale_marks"] == 3 and stats["stale_end"] == 1
    with pytest.raises(ValueError, match="closing mark"):
        run(bars={(OPEN, "A"): replace(QUOTE, cl=0)})
    _, orders, stats = run(bars={(REVIEW, "A"): None})
    assert not orders and stats["skipped_no_review_quote"] == 1


def test_invalid_cashflow_evidence_and_duplicate_targets_are_rejected():
    event = ("A", SECOND, SALE, None, 1, 0)
    for events in (
        [event, event],
        [("A", SECOND, None, None, 1, 0)],
        [("A", SECOND, None, None, 0, 1)],
    ):
        with pytest.raises(ValueError):
            run(events={SALE: events})
    for plan in (
        {REVIEW: ["A"]},
        {REVIEW: ["A", "A"], SECOND: []},
        {REVIEW: ["A", "B", "C"], SECOND: []},
    ):
        with pytest.raises(ValueError):
            run(plan=plan, slots=2)
    with pytest.raises(ValueError):
        run(days=[*DAYS, FINAL])
    with pytest.raises(ValueError):
        run(capital=0)
