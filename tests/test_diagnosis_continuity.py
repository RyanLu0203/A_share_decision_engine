"""Exact-session gap repair, quoted precision, replay and no false historical eligibility."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import httpx
import pytest

from ashare_decision_engine.data.providers import diagnosis_context as sources
from ashare_decision_engine.data.providers import public_quotes, public_rates, tencent_quote
from ashare_decision_engine.orchestration import diagnosis_continuity as closing
from ashare_decision_engine.orchestration import diagnosis_detail as detail
from ashare_decision_engine.orchestration import diagnosis_rate_history as rates
from ashare_decision_engine.orchestration import diagnosis_recheck as retry
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_public_research import FULL, SYMBOL
from test_public_research import layout as layout

DAYS = ["2025-01-02", "2025-01-03", "2025-01-06"]


def test_tencent_exact_close_context_extra_and_limit(monkeypatch):
    rows = [[s, "11", "12", "13", "10", "100", {}, "0", "12"] for s in DAYS[:2]]

    def payload():
        return json.dumps({"code": 0, "data": {"sz000001": {"day": rows}}}).encode("utf8")

    assert tencent_quote._parse_daily(payload(), "sz000001", DAYS[1])["close_cny"] == "12"
    day = date.fromisoformat(DAYS[1])
    monkeypatch.setitem(sources.LIMITS, "day", 1)
    monkeypatch.setattr(sources, "_get", lambda *a: payload())
    raw = sources.fetch("tencent_day", SYMBOL, day)
    assert json.loads(raw["observations"]) == [[DAYS[1], 11, 13, 10, 12]]
    assert json.loads(raw["extra"]) == [[DAYS[1], 10000, 120000, False]]
    with pytest.raises(ValueError):
        tencent_quote._parse_daily(payload(), "sz000001", DAYS[0])
    rows[0][0] = DAYS[1]
    with pytest.raises(ValueError):
        sources.fetch("tencent_day", SYMBOL, day)
    with pytest.raises(ValueError):
        tencent_quote._parse_daily(payload(), "sz000001", DAYS[1])


def test_eastmoney_unadjusted_scope_and_conflicts(monkeypatch):
    data = dict(code="000001", market=0, klines=[d + ",10,10,11,9,10,10000,0,0,0,0" for d in DAYS])
    original = httpx.Client

    def handler(req):
        assert req.url.params["fqt"] == "0" and req.url.params["secid"] == "0.000001"
        return httpx.Response(200, json=dict(rc=0, data=data))

    monkeypatch.setattr(
        httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handler))
    )
    result = public_quotes.eastmoney_window(SYMBOL, tuple(DAYS))
    assert result == dict.fromkeys(DAYS, FULL)
    receipt = dict(
        days=DAYS,
        marketBars=result,
        bars={DAYS[0]: {**FULL, "volume_shares": "8000", "amount_cny": "80000"}},
    )
    reviewed = detail.reconcile_history(receipt)
    assert DAYS[0] in reviewed["barConflicts"] and DAYS[0] not in reviewed["bars"]
    assert reviewed["barSources"][DAYS[-1]]["amount_cny"] == "eastmoney"
    data["market"] = 1
    with pytest.raises(ValueError):
        public_quotes.eastmoney_window(SYMBOL, tuple(DAYS))
    data["market"] = 0
    data["klines"] = [data["klines"][0]] * 2
    with pytest.raises(ValueError):
        public_quotes.eastmoney_window(SYMBOL, tuple(DAYS))


def test_source_bound_yield_cache_replay_and_conflicts(layout, monkeypatch):
    target = layout.reports
    target.mkdir(parents=True, exist_ok=True)
    rows = [dict(qxmc="中债国债收益率曲线", workTime=d, oneYear="1", tenYear="2") for d in DAYS[:2]]
    monkeypatch.setattr(public_rates, "_download", lambda p, args: json.dumps(rows))
    requests = [dict(failures=["chinabond@" + s for s in DAYS])]
    assert rates.supplement(target, requests, DAYS[-1], False, print)["outstanding"] == [
        "chinabond@" + d for d in DAYS[:2]
    ]
    events = []
    info = rates.supplement(target, requests, DAYS[-1], True, events.append)
    assert not info["outstanding"] and len(events) == 1 and len(info["observations"]) == 2
    assert rates.supplement(target, requests, DAYS[-1], True, pytest.fail) == info
    rates.verify_checks(target, requests, DAYS[-1], info, datetime.now(UTC))
    with pytest.raises(ValueError):
        rates.verify_checks(
            target,
            requests,
            DAYS[-1],
            {**info, "receipts": info["receipts"] * 2},
            datetime.now(UTC),
        )
    rows[0]["tenYear"] = "3"
    changed = rates._read("chinabond", DAYS[:2])
    save_receipt(target, rates.GROUP, changed)
    result = rates.supplement(target, requests, DAYS[-1], False, pytest.fail)
    assert result["outstanding"] == ["chinabond@" + DAYS[0]]
    rows[1] = rows[0]
    assert rates._read("chinabond", DAYS[:2])["error"] == "INVALID"
    assert rates._read("us_treasury", DAYS[:1])["error"] == "INVALID"


def test_sequential_supplements_no_lookahead_and_verified_replay(layout, monkeypatch):
    layout.reports.mkdir(parents=True, exist_ok=True)
    panels = {}
    current = {}
    for d in DAYS:
        sha = save_receipt(
            layout.reports,
            "diagnosis-center",
            {"day": d, "inputs": {"panel": d}, "policy_use_authorized": False},
        ).stem
        panels[d] = SimpleNamespace(
            day=d, digest=d, observed=datetime.now(UTC).isoformat(), clocks=[]
        )
        current[d] = sha
    base = current[DAYS[0]]
    seed = dict(center=dict(market=dict(day=DAYS[0])))
    latest = dict(center=dict(through=DAYS[-1], market=dict(day=DAYS[-1], days=DAYS)))
    history = []
    monkeypatch.setattr(closing.market, "panel_window", lambda _, k: panels[k])
    monkeypatch.setattr(closing.market, "last_cutoff", lambda _: date.fromisoformat(DAYS[-1]))
    monkeypatch.setattr(closing.diary, "history", lambda *a: history)
    monkeypatch.setattr(closing, "restore", lambda _, k: seed if k == base else latest)

    def cycle(layout, seed, *, network, through=None, **kwargs):
        d = through.isoformat() if through else DAYS[-1]
        if through:
            assert "watch" not in kwargs and through.isoformat() < DAYS[-1]
        row = dict(
            day=d,
            through=d,
            sha=d,
            error=None,
            bundle=current[d],
            phase="CURRENT",
            started=datetime.now(UTC).isoformat(),
            finished=datetime.now(UTC).isoformat(),
        )
        if network:
            history.append(row)
        return current[d], latest, row

    monkeypatch.setattr(closing.daily, "cycle", cycle)
    assert closing.reconcile(layout, base, network=False)["missing"] == DAYS[1:]
    info = closing.reconcile(layout, base, network=True, limit=0)
    assert info["missing"] == DAYS[1:2]
    result = closing.reconcile(layout, base, network=True)
    assert not result["missing"] and not result["historical_signal_authorized"]
    assert len(result["attempts"]) == 1 and result["sessions"][1]["reconstructed"]
    assert closing.replay(layout, result["sha"], base) == result
    body = read_report(layout.reports, closing.GROUP, result["sha"])
    body["sessions"][1]["reconstructed"] = False
    bad = save_receipt(layout.reports, closing.GROUP, body)
    with pytest.raises(ValueError, match="window mismatch"):
        closing.replay(layout, bad.stem, base)
    with pytest.raises(ValueError):
        closing.reconcile(layout, base, network=True, limit=-1)


def test_monotonic_promotion_and_no_forward_filled_days():
    assert retry._strict_gain({"x/amount"}, {"x/confirmation"})
    assert retry._strict_gain({"x/confirmation"}, set())
    assert not retry._strict_gain({"x/amount"}, {"x/confirmation", "y/confirmation"})
    assert not retry._strict_gain({"x/confirmation", "y/close"}, {"x/amount"})
    history = [
        dict(day=DAYS[0], through=DAYS[1], sha="x", finished="1", error=None, bundle="a"),
        dict(day=DAYS[-1], through=DAYS[-1], sha="u", finished="2", error="ERR", bundle="b"),
    ]
    assert [r["bundle"] for r in closing.coverage(DAYS, history, DAYS[0], "seed")] == [
        "seed",
        None,
        None,
    ]
    with pytest.raises(ValueError):
        closing.coverage(DAYS[::-1], history, DAYS[0], "seed")
