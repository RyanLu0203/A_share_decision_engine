"""Causal cutoffs and prior-only valuation ranks on synthetic session tapes."""

from dataclasses import replace
from datetime import date

import pytest

from ashare_decision_engine.backtest.macro_context import Curve, Settings, Valuation, contexts

FRI = date(2020, 2, 7)
SAT = date(2020, 2, 8)
MON = date(2020, 2, 10)
TUE = date(2020, 2, 11)
WED = date(2020, 2, 12)
THU = date(2020, 2, 13)
DAYS = [FRI, MON, TUE, WED, THU]
BOND = Curve(0.02, 0.03)
POOL = Valuation(0.05, 0.4, 100)
SHORT = Settings(short=2, long=3)


def test_lag_counts_equity_sessions_and_ignores_weekend_and_unusable_last_quote():
    curves = dict.fromkeys([*DAYS, SAT], BOND)
    bank = {FRI: 0.04, SAT: 0.21, MON: 0.03, TUE: 0.02, WED: 0.01, THU: float("nan")}
    curves[THU] = Curve(float("nan"), 0.0)
    curves[WED] = Curve(0.021, 0.022)
    tape = contexts(DAYS, curves, bank, {}, SHORT)
    assert tape[FRI].rate_day is None and tape[FRI].votes is None
    assert tape[MON].rate_day == FRI and tape[MON].shibor_week == 0.04
    assert tape[WED].votes is None and not tape[WED].liquid
    last = tape[THU]
    assert last.rate_day == WED
    assert last.funding_delta == pytest.approx((0.02 + 0.01) / 2 - (0.03 + 0.02 + 0.01) / 3)
    assert last.one_year_delta == pytest.approx(0.001)
    assert last.term_spread == pytest.approx(0.001)
    assert last.votes == 2 and last.liquid
    assert not contexts(DAYS, curves, bank, {}, replace(SHORT, votes_required=3))[THU].liquid
    delayed = contexts(DAYS, curves, bank, {}, replace(SHORT, lag=2))
    assert delayed[MON].rate_day is None and delayed[TUE].rate_day == FRI
    assert delayed[THU].votes is None


def test_rate_vote_boundaries_and_negative_earnings():
    zero = Curve(0.02, 0.02)
    ctx = contexts(
        DAYS,
        dict.fromkeys(DAYS, zero),
        dict.fromkeys(DAYS, 0.02),
        {TUE: replace(POOL, earnings_yield=-0.01)},
        SHORT,
    )
    assert ctx[MON].review is None and ctx[MON].names == 0
    current = ctx[THU]
    assert current.votes == 2 and current.liquid
    assert current.review == TUE and current.names == 100
    assert current.pe is None and current.pb == pytest.approx(2.5)
    assert current.yield_gap == pytest.approx(-0.03)
    assert not current.cheap and not current.relative_value


@pytest.mark.parametrize("which", ["curve", "bank"])
def test_a_missing_required_rate_is_not_backfilled(which):
    curves = dict.fromkeys(DAYS, BOND)
    bank = dict.fromkeys(DAYS, 0.02)
    del (curves if which == "curve" else bank)[MON]
    with pytest.raises(ValueError, match="missing dated rate"):
        contexts(DAYS, curves, bank, {})


@pytest.mark.parametrize(
    ("one", "ten", "week"),
    [
        (2.5, 0.03, 0.02),
        (0.01, 0.03, float("nan")),
        (-0.1, 0.03, 0.02),
        (0.01, float("inf"), 0.02),
        (0.01, 0.03, 0.5),
    ],
)
def test_invalid_units_or_missing_numeric_values_stop_computation(one, ten, week):
    with pytest.raises(ValueError, match="invalid yield"):
        contexts([FRI, MON], {FRI: Curve(one, ten)}, {FRI: week}, {})


@pytest.mark.parametrize(
    "change",
    [
        {"count": 0},
        {"count": True},
        {"count": 1.5},
        {"earnings_yield": float("nan")},
        {"book_yield": float("inf")},
        {"book_yield": 0.0},
    ],
)
def test_invalid_monthly_pool_stops_computation(change):
    with pytest.raises(ValueError, match="invalid monthly valuation"):
        contexts([FRI], {}, {}, {FRI: replace(POOL, **change)})


@pytest.mark.parametrize(
    "change",
    [
        {"lag": 0},
        {"lag": 1.5},
        {"lag": True},
        {"short": 2.5},
        {"long": 20.5},
        {"history": 12.5},
        {"minimum": 12.1},
        {"votes_required": 1.5},
        {"lag": 6},
        {"history": 11},
        {"history": 61},
        {"minimum": 10},
        {"minimum": 37},
        {"short": 1},
        {"short": 20},
        {"long": 5},
        {"votes_required": 0},
        {"votes_required": 4},
        {"percentile": 0},
        {"percentile": 1},
        {"percentile": float("nan")},
    ],
)
def test_invalid_settings(change):
    with pytest.raises(ValueError):
        Settings(**change)


def test_window_excludes_current_review_uses_midrank_and_holds_pool_not_gap():
    prior = [date(2017, m, 28) for m in range(1, 13)]
    review, next_day, next_review = date(2018, 1, 31), date(2018, 2, 1), date(2018, 2, 28)
    sessions = [date(2016, 12, 30), *prior, review, next_day, next_review]
    rates = dict.fromkeys(sessions, BOND)
    # Applies on the next session, never on the review date.
    rates[review] = Curve(0.02, 0.045)
    bank = dict.fromkeys(sessions, 0.02)
    past = [replace(POOL, earnings_yield=x) for x in [0.04] * 5 + [0.05] * 4 + [0.06] * 3]
    pools = dict(zip(prior, past, strict=True))
    pools.update({review: POOL, next_review: POOL})
    cfg = Settings(history=12)
    tape = contexts(sessions, rates, bank, pools, cfg)
    assert tape[prior[-1]].previous_months == 11 and tape[prior[-1]].ep_rank is None
    v = tape[review]
    assert v.previous_months == 12 and v.ep_rank == pytest.approx(7 / 12)
    assert v.bp_rank == 0.5 and v.gap_rank == v.ep_rank and v.cheap and v.relative_value
    assert v.pe == 20 and v.pb == 2.5
    u = tape[next_day]
    assert u.review == review and u.ep_rank == v.ep_rank and u.bp_rank == v.bp_rank
    assert u.gap_rank == 0 and not u.relative_value
    # Evict the oldest cheaper earnings yield and append the prior review once.
    end = tape[next_review]
    assert end.previous_months == 12 and end.ep_rank == pytest.approx(6.5 / 12)
    assert end.gap_rank == end.ep_rank
    prefix = contexts(
        sessions[:-2],
        {d: rates[d] for d in sessions[:-3]},
        {d: bank[d] for d in sessions[:-3]},
        {d: p for d, p in pools.items() if d <= review},
        cfg,
    )
    assert prefix == {d: c for d, c in tape.items() if d <= review}
    changed = contexts(
        sessions, rates, bank, {**pools, next_review: Valuation(0.08, 0.7, 150)}, cfg
    )
    assert all(changed[d] == tape[d] for d in sessions[:-1])


@pytest.mark.parametrize("days", [[], [FRI, FRI], [MON, FRI]])
def test_bad_clock(days):
    with pytest.raises(ValueError):
        contexts(days, {}, {}, {})


def test_reject_off_calendar_review():
    with pytest.raises(ValueError):
        contexts(DAYS, {}, {}, {SAT: POOL})
