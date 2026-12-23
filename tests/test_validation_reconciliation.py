"""Fail before journal append when independent cash, inventory or source checks disagree."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from ashare_decision_engine.backtest import validation_accounts as accounts
from ashare_decision_engine.backtest.validation_reconciliation import reconcile
from ashare_decision_engine.orchestration import validation_cycle as cycle
from ashare_decision_engine.reporting import validation_journal as journal
from test_validation_accounts import CODE, bar, coverage, day, settle, snapshot
from test_validation_session import SEED, Clock, start
from test_validation_session import local as local


def run(pairs):
    entries = [
        dict(kind=k, data=r)
        for signal, close in pairs
        for k, r in [("SIGNAL", signal), ("CLOSE", close)]
    ]
    original = deepcopy(entries)
    t = accounts.replay(entries)
    reconcile(t, entries)
    assert entries == original
    return t, entries


def test_reconstruct_dividends_bonus_locks_and_sale_costs_after_a_partial_fill():
    split = dict(record=day(1), ex=day(2), pay=day(4), listing=day(3), cash="0.10", bonus="0.10")
    t, items = run(
        [
            (snapshot(0, volume=550_000), settle(0)),
            (snapshot(1), settle(1, tape={CODE: bar(action=split, opening=900, close=900)})),
            (
                snapshot(2, close=900, state="VETO"),
                settle(2, tape={CODE: bar(opening=930, prior=900, close=920)}),
            ),
            (
                snapshot(3, close=920),
                settle(3, tape={CODE: bar(opening=920, prior=920, close=910)}),
            ),
        ]
    )
    book = t.books["C", 2]
    assert book.trades[0]["reason"] == "partial" and book.trades[1]["filled"] == 550
    assert book.daily[-2]["claims"] == 50 and book.daily[-1]["claims"] == 0
    items[3]["data"]["bars"][day(2)][CODE]["action"]["listing"] = day(4)
    with pytest.raises(ValueError, match="reconcile"):
        reconcile(t, items)


def test_no_backfilled_orders_or_use_of_unknown_news_across_unattended_sessions():
    close = settle(0, news=coverage(negative=True))
    close.update(day=day(3), sessions=[day(i) for i in (1, 2, 3)])
    close["bars"].update(
        {day(2): {CODE: bar(close=970)}, day(3): {CODE: bar(prior=970, close=990)}}
    )
    t, items = run(
        [
            (snapshot(0), close),
            (
                snapshot(3, close=990),
                settle(3, tape={CODE: bar(prior=990)}, news=coverage(missing=True)),
            ),
        ]
    )
    assert t.books["C_NEWS", 1].trades[0]["day"] == day(4)
    t.books["C", 1].trades[0]["day"] = day(2)
    with pytest.raises(ValueError, match="reconcile"):
        reconcile(t, items)


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("traded", 0),
        ("price", 10),
        ("slip", 0),
        ("fees", 0),
        ("filled", 1),
        ("requested", 1),
        ("reason", "suspended"),
        ("code", "unknown"),
        ("signal_day", day(1)),
        ("day", day(2)),
    ],
)
def test_invalid_fill_must_not_pass_just_because_the_nav_is_unchanged(field, changed):
    t, items = run([(snapshot(0), settle(0))])
    t.books["C", 1].trades[0][field] = changed
    with pytest.raises(ValueError, match="reconcile"):
        reconcile(t, items)


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("nav", 100000),
        ("cash", 0),
        ("claims", 1),
        ("fills", 0),
        ("blocked_orders", 1),
        ("names", 0),
        ("holdings", {}),
    ],
)
def test_balances_checked_for_every_book_including_stress_cost_and_news(field, changed):
    t, items = run([(snapshot(0), settle(0))])
    t.books["R6_TECH_NEWS", 2].daily[0][field] = changed
    with pytest.raises(ValueError, match="reconcile"):
        reconcile(t, items)


def test_source_shift_new_pause_or_missing_account_prevents_reconciliation():
    t, items = run([(snapshot(0), settle(0))])
    for change in (
        dict(halt=True),
        dict(ordinary=False),
        dict(prior=999),
        dict(open=1001),
        dict(ceiling=1000),
    ):
        modified = deepcopy(items)
        modified[1]["data"]["bars"][day(1)][CODE].update(change)
        with pytest.raises(ValueError, match="reconcile"):
            reconcile(t, modified)
    for key, value in [("meanAmount", 10), ("eligible", False)]:
        modified = deepcopy(items)
        modified[0]["data"]["stocks"][CODE][key] = value
        with pytest.raises(ValueError, match="reconcile"):
            reconcile(t, modified)
    modified = deepcopy(items)
    modified[1]["data"]["news"] = coverage(negative=True)
    with pytest.raises(ValueError, match="reconcile"):
        reconcile(t, modified)
    del t.books["C_ENTER", 2]
    with pytest.raises(ValueError, match="reconcile"):
        reconcile(t, items)


def test_blocked_openings_cannot_charge_fees():
    t, items = run([(snapshot(0), settle(0, tape={CODE: bar(halt=True)}))])
    t.books["C", 1].trades[0]["fees"] = 1
    with pytest.raises(ValueError, match="reconcile"):
        reconcile(t, items)


def test_a_failed_reconciliation_keeps_the_initial_receipt_until_a_correct_retry(
    local, monkeypatch
):
    items = start(local)
    Clock.current = day(1) + "T19:15:00+08:00"
    panel = SimpleNamespace(days=[day(0), day(1)], day=day(1), digest="p", observed=Clock.current)
    monkeypatch.setattr(cycle.validation_quotes, "capture", lambda *a: {CODE: "q"})
    monkeypatch.setattr(cycle.validation_quotes, "read", lambda *a: ({day(1): {CODE: bar()}}, {}))
    real = accounts.Ledger.mark

    def corrupt(self, *a, **kw):
        real(self, *a, **kw)
        self.daily[-1]["cash"] += 0.01

    monkeypatch.setattr(accounts.Ledger, "mark", corrupt)
    with pytest.raises(ValueError, match="reconcile"):
        cycle.settle(local, SEED, items, panel, lambda _: None)
    assert len(items) == 1 and items == journal.load(local.reports, SEED)
    monkeypatch.setattr(accounts.Ledger, "mark", real)
    cycle.settle(local, SEED, items, panel, lambda _: None)
    assert len(items) == 2 and items == journal.load(local.reports, SEED)
