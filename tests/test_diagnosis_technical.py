"""Synthetic adjustment shocks, frozen levels, indicator reference cases and replay guards."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from ashare_decision_engine.backtest.regime import Decision
from ashare_decision_engine.backtest.timing import MarketState
from ashare_decision_engine.data.providers import diagnosis_history as provider
from ashare_decision_engine.features.diagnosis_prices import adjusted
from ashare_decision_engine.features.diagnosis_zones import (
    Candle,
    diagnose,
    evaluate_prices,
    screens,
    wilder,
)
from ashare_decision_engine.orchestration import diagnosis_context as intake
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_diagnosis_research import OBS, SYM, real
from test_public_research import layout as layout
from test_public_research import obs


def history():
    dates = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(98) if i % 7 < 5]
    candles = []
    native = []
    qq = []
    sn = []
    for i, d in enumerate(dates):
        p = 20 if i < 60 else 10
        candles.append([d, p, p + 1, p - 1, p])
        native.append([*candles[-1], p, 10000, p * 10000])
        qq.append([d, 10000, p * 10000, i == 60])
        sn.append([d, 10000, None, False])
    receipt = dict(
        symbol=SYM,
        day=dates[-1],
        observed=dates[-1] + "T12:00:00+00:00",
        observations={provider.SOURCE: [[dates[0], 1], [dates[60], 2]]},
        extra={provider.SOURCE: native, "tencent_day": qq, "sina_day": sn},
    )
    chart = dict(bars=candles, attribution=["tencent_day+sina_day"] * len(candles), skipped=[])
    market = dict(day=dates[-1], days=dates[-61:])
    row = dict(close=10, symbol=SYM, tech={"index": [100] * 61}, recentChanges=[0] * 5)
    return receipt, chart, market, row


def test_split_normalized_raw_preserved_and_last_bar_provisional():
    r, c, m, s = history()
    result = adjusted(r, c, m, s, None)
    assert len(result["actions"]) == 1 and result["coverage"] == 70
    assert result["adjusted"][0][1:] == [10, 10.5, 9.5, 10] and c["bars"][0][-1] == 20
    assert result["amount20"]["participation"] == 50
    assert not result["amount20"]["provisional"]
    assert evaluate_prices(result, m)["vwap20"] is None
    r["extra"][provider.SOURCE].pop()
    provisional = adjusted(r, c, m, s, None)
    assert provisional["amount20"]["provisional"] and provisional["provisional"] == [m["day"]]
    s.pop("tech")
    assert adjusted(r, c, m, s, None)["coverage"] == 0


@pytest.mark.parametrize("failure", ["factor", "event", "missing", "origin", "source", "suspended"])
def test_price_dispute_cuts_history_without_inventing_signal(failure):
    r, c, m, s = history()
    if failure == "factor":
        r["observations"][provider.SOURCE][-1][1] = 3
    elif failure == "event":
        r["extra"]["tencent_day"][60][-1] = False
    elif failure == "missing":
        c["bars"].pop(-4)
        c["attribution"].pop(-4)
    elif failure == "origin":
        r["observations"][provider.SOURCE] = []
    elif failure == "source":
        c["attribution"][-1] = "sina_day"
    else:
        s["suspended"] = True
    result = adjusted(r, c, m, s, None)
    assert result["gaps"] and not result["amount20"] and not evaluate_prices(result, m)["available"]
    assert not result["actionable"] and not result["historical_signal_authorized"]


def test_no_provisional_volume_on_scale_mismatch_or_previous_conflict():
    r, c, m, s = history()
    r["extra"]["tencent_day"][-1][1] = 100
    result = adjusted(r, c, m, s, None)
    assert result["tradeGaps"] == {m["day"]: "CONFLICT_TRADES"} and not result["amount20"]
    assert evaluate_prices(result, m)["obvChange"] is None
    r["observations"][provider.SOURCE].append(["2099-01-01", 3])
    with pytest.raises(ValueError):
        adjusted(r, c, m, s, None)


def test_history_adapter_binds_code_date_price_basis_and_amount():
    day = date(2025, 1, 2)
    event = ["sz.000099", "2024-01-02", "1", "1", "1"]
    quote = ["2025-01-02", "sz.000099", "10", "11", "9", "10", "10", "100", "1000", "3", "1"]
    assert provider.project(quote[1], day, [event], [quote])[1][0][-2:] == [100, 1000]
    for k, v in [(0, "2025-01-03"), (1, "sh.600000"), (8, "100000"), (9, "1"), (10, "2")]:
        bad = quote[:]
        bad[k] = v
        with pytest.raises(ValueError):
            provider.project(quote[1], day, [event], [bad])
    with pytest.raises(ValueError):
        provider.project(quote[1], day, [event, event], [quote])
    with pytest.raises(ValueError):
        provider.project(quote[1], day, [event], [quote, quote])


def test_seven_receipts_bind_auxiliary_data_and_clock(layout, monkeypatch):
    layout.reports.mkdir(parents=True)
    data = real()

    def race(providers, *a, **kw):
        for name in providers:
            if name == provider.SOURCE:
                yield obs(name, {"observations": json.dumps([["2024-01-02", 1]]), "extra": "[]"})
            elif name in OBS:
                yield obs(
                    name,
                    {
                        "observations": json.dumps(OBS[name]),
                        **({"extra": "[]"} if name.endswith("_day") else {}),
                    },
                )
            else:
                yield obs(name, error="TIMEOUT")

    monkeypatch.setattr(intake, "race_quotes", race)
    dg = list(intake.collect_context(layout, data, SYM))[-1]["receipt"]
    result = intake.load_context(layout, data, SYM, dg)
    assert len(result["attempts"]) == 7 and result["version"] == "stock-context.v2"
    raw = read_report(layout.reports, intake.GROUP, dg)
    raw["extra"]["sina_day"] = [["2025-01-21", 100, None, False]]
    bad = save_receipt(layout.reports, intake.GROUP, raw)
    with pytest.raises(ValueError, match="historical observations"):
        intake.load_context(layout, data, SYM, bad.stem)


def chart(n=90):
    return [
        Candle(
            str(i).zfill(3),
            10,
            11 if i % 10 == 5 else 10.2,
            9 if i % 10 == 0 else 9.8,
            10,
            100,
            1000,
        )
        for i in range(n)
    ]


def test_prior_levels_unchanged_by_breakout_bar_confirmed_before_close_and_retest():
    bars = chart()
    before = diagnose(bars)
    bars[-1] = Candle("089", 10, 12.5, 9.9, 12, 200, 2200)
    after = diagnose(bars)
    for k in ("priorAtr", "frozenAt", "support", "resistance"):
        assert after[k] == before[k]
    assert after["breakout"] and after["volumeRatio"] == 2 and after["obvChange"] == 200
    assert all(a["day"] < a["confirmed"] < after["asOf"] for a in after["resistance"]["tests"])
    assert before["vwap20"] == 10 and not before["breakout"]
    assert screens(after)["zones"] == (True, False)
    continued = diagnose([*bars, Candle("090", 11.4, 11.7, 11, 11.5, 100, 1120)])
    assert continued["retest"]["breakout"] == "089"
    bars[-1] = replace(bars[-1], volume=50)
    assert not diagnose(bars)["breakout"]
    with pytest.raises(ValueError):
        diagnose([*bars, bars[-1]])


def test_directional_strength_wilder_and_missing_trade_coverage():
    trend = [Candle(str(i).zfill(3), 10 + i, 11 + i, 9 + i, 10 + i, 100) for i in range(80)]
    assert wilder(trend) == pytest.approx((2, 50, 0, 100))
    trend[-1] = replace(trend[-1], volume=None)
    z = diagnose(trend, market_return=1.5)
    assert z["volumeRatio"] is None and z["obvChange"] is None
    assert z["relative20"] == pytest.approx(100 * (89 / 69 - 1) - 1.5)
    assert screens(z)["trend"] == (True, False)
    assert screens(z)["volume"] == (False, False)
    assert not z["support"] and not z["resistance"]
    with pytest.raises(ValueError):
        wilder(trend[:20])
    with pytest.raises(ValueError):
        replace(trend[0], lo=12)


def test_development_replay_reset_and_conservative_reentry(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from diagnosis_timing import Flags, in_scope, restore_filter, sequences

    days = [date(2015, 1, 1) + timedelta(days=i) for i in range(90)]
    plan = {days[0]: ["a", "b", "c"]}
    keys = in_scope(days, [{days[0]: ["a"]}])
    rows = [("a", d, 10, 11, 9, 10, 10, 100, 1000) for d in days if d != days[-4]]
    books = dict.fromkeys(keys, SimpleNamespace(cl=10))
    tape, stats, _ = sequences(days, rows, keys, books)
    assert stats["resets"] == 1 and stats["missing_rows"] == 1
    assert (days[-5], "a") in tape["zones"] and (days[-2], "a") not in tape["zones"]
    with pytest.raises(ValueError):
        sequences(days, rows[:1] * 2, keys, books)
    decisions = {
        d: Decision(w, "x") for d, w in zip(days[:5], [0.5, 0.75, 0.75, 0.25, 1], strict=True)
    }
    check = Flags(10, 10, 9, True, False)
    flags = {(days[1], "a"): check, (days[2], "a"): check, (days[2], "b"): check}
    state = MarketState(10, None, None, False, False)
    _, path = restore_filter(
        (dict.fromkeys(decisions, state), decisions),
        plan,
        dict(volume=flags, zones=flags, trend={}),
    )
    assert [x.target for x in path.values()] == [0.5, 0.5, 0.75, 0.25, 1]
