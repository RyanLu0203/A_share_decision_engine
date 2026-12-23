"""Public R6 bounds, calendar/level evidence, and hard C screening on small fixtures."""

from __future__ import annotations

import calendar
import json
from copy import deepcopy
from datetime import datetime, timedelta
from itertools import product
from random import Random
from types import SimpleNamespace

import pytest

from ashare_decision_engine.backtest import regime
from ashare_decision_engine.backtest import validation_plan as policy
from ashare_decision_engine.backtest import validation_regime as risk
from ashare_decision_engine.data.providers import validation_index as source
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import validation_index as ix
from ashare_decision_engine.orchestration import validation_inputs as freeze
from ashare_decision_engine.orchestration import validation_quotes
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.reporting.diagnosis_evidence import read_report

AT = "2025-01-23T19:00:00+08:00"
NOW = datetime.fromisoformat(AT)
DAY = NOW.date()


def test_public_boolean_path_matches_original_r6_for_every_prior_state():
    rng = Random(2)
    levels = {DAY - timedelta(days=399 - i): rng.uniform(86.0, 114.0) for i in range(400)}
    visited = set()
    for rising, activity in product((0.1, 0.15, 0.17, 0.50, 0.55, 0.7, 0.9), (0.8, 1.2)):
        breadth = {d: regime.Participation(rising, 100, 1e6, activity) for d in levels}
        snapshots = regime.observations(levels, breadth)
        tape = list(snapshots.values())
        for j, obs in enumerate(tape[59:], 59):
            x = obs.index
            cond = risk.Conditions(
                x.level, x.mean, x.volatility, obs.peak_gap, obs.fast_mean, obs.advancing
            )
            for state in risk.INITIAL:
                weak, budget = state
                # The reference index has already carried the real preceding weak flag
                # through its hysteresis band. Compare only logically consistent priors.
                if weak != tape[j - 1].index.weak:
                    continue
                visited.add(state)
                ref = regime.decide("R6", obs, budget, weak, regime.DEFAULT)
                observed, reason = risk.step(
                    cond, state, rising, activity >= regime.DEFAULT.activity
                )
                assert observed == (x.weak, ref.target)
                assert reason == ref.reason
    assert visited == risk.INITIAL


def test_uncertain_volume_does_not_force_the_fast_recovery_case():
    s = risk.Conditions(90, 100, 0.1, -0.1, 93, True)
    assert risk.step(s, (True, 0.25), 0.79, False)[0] == (True, 0.25)
    assert risk.step(s, (True, 0.25), 0.79, True)[0] == (True, 0.5)
    assert risk.step(s, (True, 0.25), 0.79, True)[1] == "SURGE"
    assert risk.step(s._replace(volatility=0.4, gap=-0.17), (True, 0.5), 0.1, False)[0] == (
        True,
        0.0,
    )
    assert risk.step(s._replace(level=102), (True, 0.5), 0.8, True)[0] == (True, 0.5)


def series(n=140):
    days = [(DAY - timedelta(days=n - 1 - i)).isoformat() for i in range(n)]
    moves = {"000001.SZ": [1, 1], "600001.SH": [1, -1], "600002.SH": [1, 0], "300002.SZ": [1, 1]}
    return dict.fromkeys(days, "100"), days, {d: moves.copy() for d in days}


def test_unknown_pre_history_can_only_freeze_after_convergence():
    levels, days, prices = series()
    assert risk.breadth(prices[days[0]]) == dict(count=3, up=1, flat=1, low=1 / 3, high=0.5)
    with pytest.raises(ValueError, match="multiple"):
        risk.resolve(levels, days[-61:], prices)
    levels[days[-2]] = "106"
    prev = risk.resolve({k: v for k, v in levels.items() if k < days[-1]}, days[-62:-1], prices)
    assert not prev["weak"] and prev["ambiguousWarmup"] > 0
    levels[days[-1]] = "97"
    today = risk.resolve(levels, days[-61:], prices, prior=prev)
    # A 106-to-97 move exceeds the stress threshold and overrides the usual cut.
    assert today["target"] == 0.25 and today["weak"] and today["reasons"] == ["STRESS"]
    assert risk.resolve(levels, days[-61:], prices)["target"] == today["target"]
    # Month rollover can shorten the calendar. An adjacent state has its own sealed warm-up.
    shorter = {d: levels[d] for d in days[-101:]}
    assert risk.resolve(shorter, days[-61:], prices, prior=prev) == today
    with pytest.raises(ValueError, match="warm-up"):
        risk.resolve(shorter, days[-61:], prices)
    levels[days[-2]] = "105"
    with pytest.raises(ValueError, match="revised"):
        risk.resolve(levels, days[-61:], prices, prior=prev)
    with pytest.raises(ValueError, match="warm-up"):
        risk.resolve(levels, days[-61:-1], prices)
    prices[days[-1]] = {"600002.SH": [1, 1]}
    with pytest.raises(ValueError, match="coverage"):
        risk.resolve(levels, days[-61:], prices)
    with pytest.raises(ValueError):
        risk.breadth({"600001.SH": [3, 0]})


def indexed():
    cal = {}
    for d in reversed(source.months(DAY)):
        for i in range(1, calendar.monthrange(d.year, d.month)[1] + 1):
            day = d.replace(day=i)
            cal[day.isoformat()] = "1" if day.weekday() < 5 else "0"
    days = [d for d, k in cal.items() if k == "1" and d <= DAY.isoformat()]
    levels = {d: "100.07" for d in days}
    panel = SimpleNamespace(day=DAY.isoformat(), days=days[-61:])
    record = dict(
        version=ix.VERSION,
        symbol=source.CODE,
        day=panel.day,
        start=source.months(DAY)[-1].isoformat(),
        observed=AT,
        started=AT,
        attempts=[
            dict(
                provider=p,
                endpoint=url,
                started=AT,
                observed=AT,
                error=None,
                count=len(levels if p == source.SOURCE else cal),
                values=levels if p == source.SOURCE else cal.copy(),
            )
            for p, url in source.ENDPOINTS.items()
        ],
        **PERMISSIONS,
    )
    return panel, record


def test_calendar_verification_and_capture_retains_every_source(tmp_path, monkeypatch):
    p, item = indexed()
    result = ix.validate(item, p, NOW)
    assert result["nextSession"] == "2025-01-24"

    def fake(providers, symbol, day, *, timeout_seconds, fetch):
        assert symbol == source.CODE and set(providers) == set(source.ENDPOINTS)
        assert fetch is source.fetch and timeout_seconds > 0
        from datetime import UTC

        start = datetime.now(UTC)
        for r in item["attempts"]:
            yield QuoteAttempt(r["provider"], start, datetime.now(UTC), 1, r["values"], None)

    monkeypatch.setattr(ix, "race_quotes", fake)
    notes = []
    key = ix.capture(tmp_path, DAY, notes.append)
    data = read_report(tmp_path, ix.GROUP, key)
    assert len(notes) == len(data["attempts"]) == 3 and all(x["provisional"] for x in notes)
    assert data["policy_use_authorized"] is False
    assert (
        ix.load(tmp_path, key, p, datetime.fromisoformat(data["observed"]))["levels"]
        == result["levels"]
    )
    for patch in [
        dict(actionable=True),
        dict(symbol="000906"),
        dict(day="2024-01-01"),
        dict(version="legacy"),
    ]:
        with pytest.raises(ValueError):
            ix.validate(item | patch, p, NOW)
    for i, change in [(0, dict(error="TIMEOUT")), (1, dict(endpoint="other")), (2, dict(count=0))]:
        altered = deepcopy(item)
        altered["attempts"][i].update(change)
        with pytest.raises(ValueError):
            ix.validate(altered, p, NOW)
    missing = deepcopy(item)
    del missing["attempts"][0]["values"][p.day]
    missing["attempts"][0]["count"] -= 1
    with pytest.raises(ValueError, match="disagree"):
        ix.validate(missing, p, NOW)
    item["attempts"][-1]["values"][p.day] = "0"
    with pytest.raises(ValueError, match="conflicting"):
        ix.validate(item, p, NOW)


def test_parse_only_official_total_return_series():
    value = dict(
        indexCode="H00906", indexNameCnAll="中证800全收益指数", tradeDate="20250123", close=1245.67
    )

    def raw(*rows):
        return json.dumps(dict(code="200", success=True, data=rows)).encode()

    assert source.parse(raw(value), DAY) == {"2025-01-23": "1245.67"}
    for patch in [
        dict(indexCode="000906"),
        dict(close=0),
        dict(close=None),
        dict(close=True),
        dict(tradeDate="20250124"),
        dict(indexNameCnAll="price"),
    ]:
        with pytest.raises(ValueError):
            source.parse(raw(value | patch), DAY)
    with pytest.raises(ValueError):
        source.parse(raw(value, value), DAY)
    with pytest.raises(ValueError):
        source.parse(raw(), DAY)


def public():
    return [
        dict(
            id=f"600{a}{i:02d}.SH",
            industry="C" + str(a),
            rank=i,
            blend3=round(1 - i / 11, 3),
            count=10,
            selected=i <= 2,
            status="PASS",
            trading="1",
            flags=[],
            price=12,
            score=i * 10,
            name="synthetic",
            checks=dict(cfo=True, accruals=True, leverage=True),
        )
        for a in range(6)
        for i in range(1, 11)
    ]


def test_top_industries_quality_gate_without_reordering_or_backfilling():
    stocks = public()
    stocks[0]["checks"]["cfo"] = False
    stocks[10]["status"] = "FAIL"
    stocks[11]["flags"] = ["gap"]
    basket = policy.roster(stocks[::-1])
    assert len(basket) == 5 and basket[0]["rank"] == 2 and basket[1]["symbol"] is None
    assert len(policy.codes(basket)) == 4 and basket[2]["rank"] == 1
    assert "C5" not in [s["industry"] for s in basket]
    with pytest.raises(ValueError):
        policy.roster(stocks + stocks)
    with pytest.raises(ValueError):
        policy.roster([])
    data = dict(
        date="2024-12-31",
        stocks=stocks,
        center=dict(market=dict(day=DAY.isoformat())),
        refs={"monthly-quality": "q"},
    )
    assert freeze.period(data, None) == (basket, True)
    prev = dict(formation=data["date"], quality="q", roster=basket, day="2025-01-22")
    assert freeze.period(data, prev) == (basket, False)
    with pytest.raises(ValueError):
        freeze.period(data, prev | dict(quality="r"))
    with pytest.raises(ValueError):
        freeze.period(data | dict(date="2024-11-30"), None)


def test_confirmation_must_use_yesterdays_frozen_levels():
    previous = "2025-01-22"
    prices = dict(asOf=DAY.isoformat(), provisional=[], coverage=61)
    zones = dict(
        available=True,
        asOf=DAY.isoformat(),
        frozenAt=previous,
        researchFlags=dict(combined=dict(enter=True, exit=False)),
        price=10,
        ma20=9,
        ma60=8,
        adx=22,
        plusDI=20,
        minusDI=10,
        volumeRatio=1.2,
        obvChange=200,
        breakout=True,
        below=False,
        bounce=False,
        support=None,
        resistance=None,
    )
    assert policy.technical(prices, zones, prices["asOf"], previous)["available"]
    assert not policy.technical(prices, zones, prices["asOf"], prices["asOf"])["available"]
    assert not policy.technical(
        prices | dict(provisional=["one"]), zones, prices["asOf"], previous
    )["available"]


def test_quote_uses_last_20_observations_and_checks_prior(monkeypatch):
    _, days, prices = series()
    panel = SimpleNamespace(days=days, prices=prices)
    monkeypatch.setattr(validation_quotes.paper_quotes, "bar", lambda *x: dict(prior=100))
    native = {d: dict(amount="100") for d in days}
    native[days[-1]] = dict(amount="400")
    row = dict(symbol="000001.SZ", feeds={"baostock_paper": dict(quotes=native)})
    assert validation_quotes.quote(panel, row, days[-1])["meanAmount"] == 115
    prices[days[-2]]["000001.SZ"] = [2, 0]
    with pytest.raises(ValueError, match="revised"):
        validation_quotes.quote(panel, row, days[-1])
    with pytest.raises(ValueError):
        validation_quotes.quote(panel, row, days[0])


def test_build_and_replay_public_evidence_without_models_or_network(tmp_path, monkeypatch):
    day = DAY.isoformat()
    days = [(DAY - timedelta(days=i)).isoformat() for i in range(60, -1, -1)]
    stocks = public()
    ids = policy.codes(policy.roster(stocks))
    local = SimpleNamespace(reports=tmp_path)
    details = {sym: dict(sha="detail" + sym) for sym in ids}
    contexts = {sym: dict(sha="context" + sym, news=dict(fingerprint=sym, items=[])) for sym in ids}
    center = dict(
        panel="P",
        market=dict(day=day, days=days, score=73),
        details=details,
        research=contexts,
        documents={},
    )
    base = dict(
        sample=False,
        date="2024-12-31",
        refs={"monthly-quality": "Q"},
        stocks=stocks,
        center=center,
        workbench=dict(sha="W", seed="S", bundle="B", asOf=AT, fresh=True, newsAudit=dict(sha="A")),
    )
    panel = SimpleNamespace(day=day, days=days, digest="P", prices={})
    spec = dict(panel="P", reviews=["detail"], contexts=["news"], documents=[])
    observations = []
    monkeypatch.setattr(freeze, "load_panel", lambda *a: panel)
    monkeypatch.setattr(freeze.validation_index, "capture", lambda *a: "X")
    monkeypatch.setattr(
        freeze.validation_index,
        "load",
        lambda *a: dict(sources=[], levels={}, nextSession="2025-01-24"),
    )
    monkeypatch.setattr(freeze, "resolve", lambda *a, **kw: dict(target=0.5))

    def extra(layout, data, count, watch, emit, *, repeat):
        assert count == 0 and repeat == ids
        return data

    monkeypatch.setattr(freeze.diagnosis_daily, "_enrich", extra)
    monkeypatch.setattr(freeze.diagnosis_center, "inputs", lambda data: deepcopy(spec))
    monkeypatch.setattr(freeze.diagnosis_center, "compose", lambda layout, **refs: base)
    monkeypatch.setattr(freeze.diagnosis_workspace, "_documents", lambda *a: {})
    monkeypatch.setattr(freeze.diagnosis_orders, "resolve", lambda *a: {ids[0]: "O"})
    monkeypatch.setattr(freeze.diagnosis_orders, "load", lambda *a: dict(observed=AT))
    prices = {sym: dict(close=1200, meanAmount=1000, ordinary=True) for sym in ids}
    monkeypatch.setattr(validation_quotes, "capture", lambda *a: {s: "quotes" for s in ids})
    monkeypatch.setattr(validation_quotes, "read", lambda *a: ({day: prices}, {}))
    from ashare_decision_engine.features.diagnosis_prices import PRICE_POLICY
    from ashare_decision_engine.features.diagnosis_zones import evaluate_prices

    history = dict(
        policy=PRICE_POLICY,
        anchor=1,
        actions=[],
        adjusted=[[d, 12, 12, 12, 12] for d in days],
        trades={d: dict(shares=100) for d in days},
        factors=dict.fromkeys(days, 1.0),
        coverage=len(days),
        provisional=[],
        asOf=day,
    )
    for context in contexts.values():
        day_chart = dict(
            bars=deepcopy(history["adjusted"]),
            attribution=["sina_day+tencent_day"] * len(days),
            skipped=[],
        )
        context.update(
            candles={"day": day_chart},
            prices=history,
            zones=evaluate_prices(history, center["market"]),
        )
    verdict = dict(state="WAIT", veto=[], gaps=[], waiting=[], newsWeight=0)

    def inspect(layout, data, **kwargs):
        assert kwargs["model"] is None and kwargs["observed"] == AT
        return dict(result=verdict, quant=42, comparison=dict(value=75, timing=54))

    monkeypatch.setattr(freeze.diagnosis_opinions, "_opinion", inspect)
    refs = freeze.acquire(local, base, None, observations.append)
    assert observations[0]["receipt"] == "X"
    result = freeze.derive(local, base, refs, None, NOW)
    assert result["reset"] and result["newsSince"] == days[-3]
    assert all(s["eligible"] for s in result["stocks"].values())
    assert result["newsAudit"] == "A" and result["asOf"] == AT
    original = contexts[ids[0]].pop("candles")
    with pytest.raises(ValueError, match="technical adjustment"):
        freeze.derive(local, base, refs, None, NOW)
    contexts[ids[0]]["candles"] = original
    with pytest.raises(ValueError, match="mixed"):
        freeze.derive(local, base, dict(refs, workspace="another"), None, NOW)
    with pytest.raises(ValueError, match="window"):
        freeze.derive(local, base, refs, None, policy.deadline("2025-01-24"))
    with pytest.raises(ValueError, match="monthly"):
        freeze.derive(local, base, dict(refs, inputs=dict(spec, contexts=[])), None, NOW)
    with pytest.raises(ValueError, match="lineage"):
        freeze.register(local, "another", [], base, refs)
    verdict["newsWeight"] = 0.01
    with pytest.raises(ValueError, match="non-quantitative"):
        freeze.derive(local, base, refs, None, NOW)
    verdict.update(state="UNVERIFIED", newsWeight=0)
    with pytest.raises(ValueError, match="common"):
        freeze.derive(local, base, refs, None, NOW)
    del prices[ids[1]]
    with pytest.raises(ValueError, match="roster"):
        freeze.derive(local, base, refs, None, NOW)


def test_execution_cache_requires_all_days_in_time_and_exact_panel(tmp_path, monkeypatch):
    q = validation_quotes
    syms = ["600001.SH", "600002.SH"]
    panel = SimpleNamespace(digest="P", day=DAY.isoformat())
    folder = tmp_path / q.paper_quotes.GROUP
    folder.mkdir()
    evidence = {}
    for key, panel_id, at in [
        ("old", "old", AT),
        ("incomplete", "P", AT),
        ("good", "P", "2025-01-23T19:30:00+08:00"),
    ]:
        (folder / (key + ".json")).touch()
        evidence[key] = dict(panel=panel_id, symbol=syms[0], observed=at, key=key, attempts=[])
    monkeypatch.setattr(q, "read_report", lambda root, g, k: evidence[k])
    monkeypatch.setattr(q.paper_quotes, "load", lambda root, p, c, k: evidence[k])

    def quote(p, row, d):
        if row["key"] == "incomplete" and d == "2025-01-22":
            raise ValueError("incomplete source")
        return dict(close=100)

    monkeypatch.setattr(q, "quote", quote)
    calls = []

    def capture(root, p, sym, emit):
        calls.append(sym)
        evidence["new"] = dict(panel="P", symbol=sym, key="new", observed=AT, attempts=[])
        return "new"

    monkeypatch.setattr(q.paper_quotes, "capture", capture)
    dates = ["2025-01-22", panel.day]
    sources = q.capture(tmp_path, panel, syms, dates, lambda ev: None)
    assert calls == [syms[1]] and sources == dict(zip(syms, ["good", "new"], strict=True))
    with pytest.raises(ValueError, match="future"):
        q.read(tmp_path, panel, sources, dates, NOW)
    bars, proof = q.read(tmp_path, panel, sources, dates, NOW + timedelta(hours=1))
    assert list(bars) == dates and bars[panel.day][syms[1]]["close"] == 100
    assert proof[syms[0]]["receipt"] == "good"
