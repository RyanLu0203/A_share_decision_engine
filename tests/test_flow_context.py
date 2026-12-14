"""Synthetic trading-session tests for market sentiment and financing signals."""

from dataclasses import replace
from datetime import date

import pytest

from ashare_decision_engine.backtest.flow_context import Margin, Sector, Sentiment, flows
from ashare_decision_engine.backtest.regime import Participation, observations

# Irregular spacing distinguishes a trading-session lag from a calendar-day lag.
DAYS = [date(2020, 1, i) for i in (2, 3, 6, 7, 8, 9, 10, 13, 14, 15)]
MOOD = Sentiment(100, 1000, 0.6, 0.3, 95, 3, 2, 6, 3, 0.5, 1)


@pytest.fixture
def tapes():
    snapshots = observations(
        dict.fromkeys(DAYS, 3000),
        dict.fromkeys(DAYS, Participation(0.6, 100, 1000, 1.0)),
    )
    sentiment = dict.fromkeys(DAYS, MOOD)
    sectors = dict.fromkeys(DAYS, Sector(0.55, 20, 300, None, None))
    margin = {d: Margin(1000 + i, 10, 9) for i, d in enumerate(DAYS)}
    return snapshots, sentiment, sectors, margin


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, True),
        ({"eligible": 94}, None),
        ({"limit_down": 3}, False),
        ({"touched": 7, "broken": 4, "break_rate": 4 / 7}, False),
        ({"limit_up": 0, "touched": 0, "broken": 0, "break_rate": None}, None),
    ],
)
def test_limit_vote_requires_coverage_touches_and_controlled_breaks(tapes, changes, expected):
    snapshots, sentiment, _, _ = tapes
    sentiment[DAYS[0]] = replace(MOOD, **changes)
    first = flows(snapshots, sentiment, {}, {})[DAYS[0]]
    assert first.coverage == sentiment[DAYS[0]].eligible / 100
    assert first.sentiment_ok is expected
    assert first.votes == int(expected is True)
    assert first.directional_share_3 is first.diffusion_3 is first.margin_day is None


@pytest.mark.parametrize(("ratio", "vote"), [(1.0, True), (0.999, False), (None, None)])
def test_direction_is_turnover_weighted_and_requires_current_relative_volume(tapes, ratio, vote):
    snapshots, sentiment, _, _ = tapes
    for i, day in enumerate(DAYS[:4]):
        amount = 4000 if i == 0 else 1000
        snapshots[day] = replace(
            snapshots[day],
            participation=Participation(0.6, 100, amount, ratio if i == 2 else 1.0),
        )
        sentiment[day] = replace(
            MOOD,
            amount=amount,
            up_share=0.75 if i == 0 else 0.0,
            down_share=0.0 if i == 0 else 1.0,
        )
    tape = flows(*tapes)
    assert tape[DAYS[1]].turnover_ok is None
    assert tape[DAYS[2]].directional_share_3 == pytest.approx(1000 / 6000)
    assert tape[DAYS[2]].turnover_ok is vote
    assert tape[DAYS[3]].directional_share_3 == -1
    assert tape[DAYS[3]].turnover_ok is False


def test_equal_rising_and_falling_turnover_has_no_vote(tapes):
    for day in DAYS[:3]:
        tapes[1][day] = replace(MOOD, up_share=0.4, down_share=0.4)
    last = flows(*tapes)[DAYS[2]]
    assert last.directional_share_3 == 0 and last.turnover_ok is False


def test_sector_requires_all_three_sessions_and_includes_exact_threshold(tapes):
    snapshots, sentiment, sectors, _ = tapes
    sectors.pop(DAYS[1])
    sectors[DAYS[2]] = replace(sectors[DAYS[2]], diffusion=None)
    sectors[DAYS[6]] = replace(sectors[DAYS[6]], diffusion=0.52)
    tape = flows(snapshots, sentiment, sectors, {})
    assert all(tape[d].diffusion_ok is None for d in DAYS[:5])
    assert tape[DAYS[5]].diffusion_3 == 0.55 and tape[DAYS[5]].diffusion_ok is True
    assert tape[DAYS[6]].diffusion_3 == pytest.approx(0.54)
    assert tape[DAYS[6]].diffusion_ok is False


@pytest.mark.parametrize("lag", [1, 5])
def test_financing_uses_three_completed_changes_after_disclosure_lag(tapes, lag):
    tape = flows(*tapes, lag=lag)
    assert all(tape[d].margin_day is None for d in DAYS[:lag])
    assert tape[DAYS[lag]].margin_day == DAYS[0]
    assert tape[DAYS[lag + 1]].net_3 is None
    assert tape[DAYS[lag + 2]].net_3 == 3
    assert tape[DAYS[lag + 2]].balance_change is None
    assert tape[DAYS[lag + 2]].margin_ok is None
    observed = tape[DAYS[lag + 3]]
    assert observed.margin_day == DAYS[3]
    assert observed.balance == 1003 and observed.net == 1
    assert observed.balance_change == 1 and observed.balance_change_3 == 3
    assert observed.margin_ok is True and observed.votes == 4


@pytest.mark.parametrize(
    ("balances", "net", "balance_vote", "net_vote"),
    [
        ((100, 100, 101, 101), (1, 1, 1), False, True),
        ((100, 99, 98, 99), (1, 1, 1), False, True),
        ((100, 100, 101, 102), (1, 1, 0), True, False),
        ((100, 100, 101, 102), (-2, 1, 1), True, False),
    ],
)
def test_net_sensitivity_does_not_replace_balance_signal(
    tapes, balances, net, balance_vote, net_vote
):
    margin = tapes[3]
    for day, balance, flow in zip(DAYS[:4], balances, (100, *net), strict=True):
        margin[day] = Margin(balance, 100 + flow, 100)
    primary = flows(*tapes)[DAYS[4]]
    alternate = flows(*tapes, use_net=True)[DAYS[4]]
    assert primary.margin_ok is balance_vote and alternate.margin_ok is net_vote
    assert primary.net_3 == sum(net)
    assert primary.balance_change_3 == balances[3] - balances[0]
    assert replace(primary, margin_ok=net_vote) == alternate


def test_financing_gap_never_reuses_a_stale_observation(tapes):
    del tapes[3][DAYS[3]]
    tape = flows(*tapes)
    gap = tape[DAYS[4]]
    assert gap.margin_day is gap.net is gap.balance is None
    assert all(tape[d].margin_ok is None for d in DAYS[4:8])
    assert tape[DAYS[6]].net_3 is None
    assert tape[DAYS[8]].margin_ok is True


@pytest.mark.parametrize("lag", [1, 5])
def test_prefix_unchanged_by_current_unreleased_and_future_data(tapes, lag):
    snapshots, sentiment, sectors, margin = tapes
    cutoff = DAYS[7]
    prefix = flows(
        {d: snapshots[d] for d in DAYS[:8]},
        {d: sentiment[d] for d in DAYS[:8]},
        {d: sectors[d] for d in DAYS[:8]},
        {d: margin[d] for d in DAYS[: 8 - lag]},
        lag,
    )
    for day in DAYS[8 - lag :]:
        margin[day] = Margin(1, 0, 1000)
    sentiment[DAYS[8]] = replace(MOOD, up_share=0, down_share=1)
    sectors[DAYS[8]] = replace(sectors[DAYS[8]], diffusion=0)
    full = flows(*tapes, lag=lag)
    assert prefix == {d: f for d, f in full.items() if d <= cutoff}
    assert full[DAYS[8]].margin_ok is False


@pytest.mark.parametrize(
    "bad",
    [
        {"count": 99},
        {"amount": 999},
        {"up_share": 0.8},
        {"down_share": -0.1},
        {"eligible": 101},
        {"limit_down": 93},
        {"touched": 2},
        {"broken": 2},
        {"break_rate": 0.4},
    ],
)
def test_rejects_inconsistent_sentiment_or_participation(tapes, bad):
    tapes[1][DAYS[0]] = replace(MOOD, **bad)
    with pytest.raises(ValueError, match="sentiment"):
        flows(*tapes)


@pytest.mark.parametrize("lag", [0, 2, True, 1.0])
def test_unsupported_or_same_close_lag_rejected(tapes, lag):
    with pytest.raises(ValueError, match="lag"):
        flows(*tapes, lag=lag)


def test_inconsistent_calendar_and_invalid_sector_fail(tapes):
    tapes[2][DAYS[0]] = replace(tapes[2][DAYS[0]], diffusion=1.01)
    with pytest.raises(ValueError, match="diffusion"):
        flows(*tapes)
    del tapes[1][DAYS[1]]
    with pytest.raises(ValueError, match="calendar"):
        flows(*tapes)


@pytest.mark.parametrize("amounts", [(0, 1, 0), (1, -1, 1), (5, 2.0, 1), (1, 1, True)])
def test_financing_amounts_are_whole_nonnegative_cny_with_positive_balance(amounts):
    with pytest.raises(ValueError, match="financing"):
        Margin(*amounts)
