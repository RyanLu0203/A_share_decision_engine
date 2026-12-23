"""A second calculation from candles may reject a signal, never rewrite one."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from random import Random

import pytest

from ashare_decision_engine.backtest.validation_accounts import Trial
from ashare_decision_engine.features import diagnosis_zones as screen
from ashare_decision_engine.features.validation_technical import verify
from test_validation_accounts import CODE, settle, snapshot


def fixture(*, n=121, last=10.0):
    days = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(n)]
    adjusted = []
    trades = {}
    for i, d in enumerate(days):
        close = last if i == n - 1 else 10.0
        high = 11.0 if i % 10 == 2 else 10.1
        low = 9.0 if i % 10 == 7 else 9.9
        adjusted.append([d, 10.0, max(high, close), min(low, close), close])
        trades[d] = dict(shares=300 if i == n - 1 else 100)
    prices = dict(
        adjusted=adjusted,
        trades=trades,
        factors=dict.fromkeys(days, 1.0),
        coverage=n,
        provisional=[],
        asOf=days[-1],
    )
    return prices, days[-61:]


@pytest.mark.parametrize(("close", "flag"), [(12.0, "enter"), (8.0, "exit"), (10.0, None)])
@pytest.mark.parametrize("n", [61, 120, 121, 250])
def test_independent_wilder_swing_and_volume_checks_at_window_edges(close, flag, n):
    prices, days = fixture(n=n, last=close)
    z = screen.evaluate_prices(prices, {})
    before = deepcopy((prices, z))
    assert z["support"] and z["resistance"]
    assert z["researchFlags"]["combined"] == {"enter": flag == "enter", "exit": flag == "exit"}
    verify(prices, z, days, round(close * 100))
    assert (prices, z) == before


@pytest.mark.parametrize(
    "metric",
    [
        "price",
        "ma20",
        "ma60",
        "adx",
        "atr",
        "priorAtr",
        "plusDI",
        "minusDI",
        "obvChange",
        "volumeRatio",
    ],
)
def test_dating_and_numeric_errors_must_never_be_promoted(metric):
    prices, days = fixture()
    z = screen.evaluate_prices(prices, {})
    z[metric] += 0.001
    with pytest.raises(ValueError, match="technical evidence mismatch"):
        verify(prices, z, days, 1000)


@pytest.mark.parametrize(
    "damage",
    [
        "confirmation",
        "entry",
        "clock",
        "basis",
        "omission",
        "provisional",
        "wrong_close",
        "volume",
        "touch",
        "radius",
        "last",
    ],
)
def test_bad_source_binding_fails_closed(damage):
    prices, days = fixture()
    z = screen.evaluate_prices(prices, {})
    if damage == "confirmation":
        z["resistance"]["tests"][-1]["confirmed"] = days[-1]
    if damage == "entry":
        z["researchFlags"]["combined"]["enter"] = True
    if damage == "clock":
        z["frozenAt"] = days[-1]
    if damage == "basis":
        prices["factors"][days[-1]] = 1.1
    if damage == "omission":
        del days[10]
    if damage == "provisional":
        prices["provisional"] = [days[-1]]
    if damage == "volume":
        del prices["trades"][days[-2]]
    if damage == "touch":
        z["support"]["hits"] += 1
    if damage == "radius":
        z["resistance"]["low"] += 0.02
    if damage == "last":
        prices["adjusted"][-1][1] = 0
    with pytest.raises(ValueError, match="technical evidence mismatch"):
        verify(prices, z, days, 1001 if damage == "wrong_close" else 1000)


def test_mixed_adjustment_units_and_gapped_history_are_not_silently_accepted():
    rng = Random(124)
    for _ in range(75):
        prices, days = fixture(n=rng.randrange(61, 210))
        for b in prices["adjusted"]:
            value = rng.randrange(900, 1100) / 100
            b[1:] = [value, value + 0.1, value - 0.04, value]
            prices["trades"][b[0]]["shares"] = rng.randrange(100, 2000)
        z = screen.evaluate_prices(prices, {})
        verify(prices, z, days, round(prices["adjusted"][-1][-1] * 100))
        with pytest.raises(ValueError):
            verify(
                prices,
                z,
                [*days[:-2], "2000-01-01", days[-1]],
                round(prices["adjusted"][-1][-1] * 100),
            )


def test_veto_is_not_also_counted_as_waiting_for_technical_entry():
    trial = Trial()
    trial.accept("SIGNAL", snapshot(0, state="VETO", enter=False))
    trial.accept("CLOSE", settle(0))
    for ledger in trial.books.values():
        assert ledger.daily[-1]["stopped"] == [CODE]
        assert not ledger.daily[-1]["waiting"] and not ledger.trades
