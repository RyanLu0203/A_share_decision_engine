"""Completed Shanghai dates, exact-source recovery and last-known-good archive behavior."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ashare_decision_engine.interfaces import diagnosis_roll as app
from ashare_decision_engine.orchestration import diagnosis_daily as daily
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.orchestration import diagnosis_month as month
from ashare_decision_engine.reporting import diagnosis_diary as diary
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_diagnosis_panel import DAY, market_race
from test_monthly_quality import cli as cli
from test_monthly_quality import pg as pg
from test_public_research import layout as layout
from test_public_research import obs

SEED = "a" * 64
NEXT = "b" * 64
SYMBOL = "000099.SZ"
THROUGH = date(2025, 5, 6)


def archive():
    return dict(
        sample=False,
        date="2025-04-30",
        refs={"monthly-quality": "q" * 64},
        stocks=[{}],
        center=dict(
            through=str(THROUGH),
            panel="f" * 64,
            market={"day": str(THROUGH), "days": [str(THROUGH)], "quoted": 1},
            rows={SYMBOL: {}},
            details={},
            sources=[],
            quarterly={"sha": "c" * 64, "sources": [], "complete": 1},
            funding={"sha": "d" * 64, "sources": [], "complete": 1},
        ),
    )


def test_recover_exact_rates_only_after_failure_and_replay_both_observations(layout, monkeypatch):
    monkeypatch.setattr(market, "race_quotes", market_race)
    first = market.capture(layout.reports, until=DAY)
    prior = market.load_panel(layout.reports, first)

    def unavailable(keys, *args, **kwargs):
        if set(keys) <= {"chinabond", "us_treasury"}:
            yield obs(keys[0], error="TIMEOUT")
        else:
            yield from market_race(keys, *args, **kwargs)

    monkeypatch.setattr(market, "race_quotes", unavailable)
    notices = []
    ref = market.capture(layout.reports, until=DAY, previous=first, emit=notices.append)
    panel = market.load_panel(layout.reports, ref)
    assert (
        len(notices[-1]["recovered"]) == 3 and len(panel.rates) == 3 and panel.rates == prior.rates
    )
    assert any(e["stage"] == "FAILED" for e in notices)
    record = read_report(layout.reports, market.PANELS, ref)
    recovered = [r for r in record["attempts"] if "fallback" in r]
    assert all(k["fallback"]["error"] == "TIMEOUT" for k in recovered)
    recovered[0]["fallback"] = recovered[1]["fallback"]
    bad = save_receipt(layout.reports, market.PANELS, record)
    with pytest.raises(ValueError):
        market.load_panel(layout.reports, bad.stem)
    new = market.capture(layout.reports, until=DAY + timedelta(days=1), previous=first)
    assert market.load_panel(layout.reports, new).rates == {}


def test_month_boundaries_weekend_and_cutoff():
    before = datetime.fromisoformat("2025-01-31T16:00:00+08:00")
    after = datetime.fromisoformat("2025-02-01T00:01:00+08:00")
    assert month.target(market.last_cutoff(before), before) == "2024-12"
    assert month.target(market.last_cutoff(after), after) == "2025-01"
    assert market.last_cutoff(datetime.fromisoformat("2025-12-01T07:29:59+00:00")) == date(
        2025, 11, 30
    )
    assert market.last_cutoff(datetime.fromisoformat("2025-12-01T07:30:00+00:00")) == date(
        2025, 12, 1
    )
    with pytest.raises(ValueError):
        month.target(THROUGH, after)


def test_dry_run_no_jobs_same_day_is_idempotent_and_failures_retain_seed(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    data = archive()
    monkeypatch.setattr(diary, "restore", lambda *a: data)
    seen = []

    def failing(*a, **kw):
        seen.append(True)
        raise ValueError("internal detail")

    monkeypatch.setattr(daily, "_fresh", failing)
    assert daily.cycle(layout, SEED, through=THROUGH)[2]["phase"] == "PLAN"
    assert not diary.history(layout, SEED)
    one = daily.cycle(layout, SEED, network=True, through=THROUGH)
    two = daily.cycle(layout, SEED, network=True, through=THROUGH)
    assert one == two and len(diary.history(layout, SEED)) == 1 and not seen
    digest, view, record = daily.cycle(layout, SEED, network=True, through=THROUGH, force=True)
    assert digest == SEED and view == data and record["error"] == "ValueError" and len(seen) == 1
    assert "internal detail" not in str(record)
    assert diary.latest(layout, SEED, THROUGH) == (SEED, data)
    with pytest.raises(ValueError):
        daily.cycle(layout, SEED, count=26, network=True)
    with pytest.raises(ValueError):
        daily.cycle(layout, SEED, through=THROUGH, watch="OUTSIDE", network=True)


def test_rollover_rebinds_every_day_specific_receipt_and_refuses_quality_loss(layout, monkeypatch):
    data = archive()
    data["date"] = "2025-03-31"
    c = data["center"]
    c.update(
        through="2025-04-30",
        market=dict(day="2025-04-30", days=["2025-04-30"]),
        details={SYMBOL: {"sha": "old"}},
        research={SYMBOL: dict(sha="context", sentiment={"sha": "old-tone"})},
        agents={SYMBOL: {"sha": "old-model"}},
        documents={SYMBOL: {"sha": "old-document"}},
    )
    run = dict(target="2025-04", through=str(THROUGH), force=False, gaps={})

    def monthly(layout, scope, *, emit):
        emit({"stage": "MONTH_READY", "receipt": "roll"})
        return dict(quality="quality", tape="tape")

    monkeypatch.setattr(month, "rollover", monthly)
    monkeypatch.setattr(market, "capture", lambda *a, **k: NEXT)
    monkeypatch.setattr(
        market,
        "load_panel",
        lambda *a: SimpleNamespace(day=str(THROUGH), days=[str(THROUGH)], clocks=[], digest=NEXT),
    )
    monkeypatch.setattr(daily.diagnosis_filings, "collect", lambda *a, **k: "q")
    monkeypatch.setattr(daily.diagnosis_funding, "collect", lambda *a, **k: "f")

    def bound(layout, **args):
        assert args["quality"] == "quality" and args["panel"] == NEXT
        assert args["funding"] == "f" and args["quarterly"] == "q"
        assert args["reviews"] == [] and not (
            {"documents", "agents", "sentiments", "contexts"} & args.keys()
        )
        return archive()

    monkeypatch.setattr(daily, "compose", bound)
    assert daily._fresh(layout, data, run, lambda _: None) == archive()
    assert run["monthReceipt"] == "roll"
    base = archive()
    weakened = deepcopy(base)
    weakened["center"]["quarterly"]["complete"] = 0
    monkeypatch.setattr(daily, "compose", lambda *a, **k: weakened)
    with pytest.raises(ValueError, match="would lose"):
        daily._fresh(layout, base, run | {"force": True}, lambda _: None)


def test_enrichment_saves_detail_with_existing_context_once(layout, monkeypatch):
    data = archive()
    data["center"]["research"] = {SYMBOL: dict(sha="context", sentiment={"sha": "old-tone"})}
    data["center"]["documents"] = {SYMBOL: {"sha": "pdf"}}
    data["center"]["agents"] = {SYMBOL: {"sha": "model"}}
    monkeypatch.setattr(daily, "priority", lambda data: [])
    monkeypatch.setattr(
        daily,
        "detail_events",
        lambda *a: iter(
            [
                dict(stage="PREVIEW"),
                dict(stage="FINAL", detail=dict(sha="review", status="PARTIAL")),
            ]
        ),
    )
    monkeypatch.setattr(daily, "compose", lambda layout, **kwargs: kwargs)
    events = []
    args = daily._enrich(layout, data, 0, SYMBOL, events.append)
    assert args["contexts"] == ["context"] and args["reviews"] == ["review"]
    assert not args["documents"] and not args["agents"] and not args["sentiments"]
    assert events[-1]["stage"] == "REVIEW"


def test_server_refresh_only_on_same_origin_top_level_navigation(layout, monkeypatch):
    from fastapi import FastAPI

    fake = FastAPI()
    calls = []

    @fake.get("/")
    def home():
        return {}

    def cycle(*a, **k):
        calls.append(True)
        return SEED, archive(), dict(error="ValueError")

    monkeypatch.setattr(app.diagnosis_daily, "cycle", cycle)
    monkeypatch.setattr(app, "create_center", lambda *a, **k: fake)
    service = app.DailyCenter(
        layout, layout.root, SEED, port=8784, count=0, watch=None, emit=lambda r: None
    )
    assert not service.online
    with TestClient(service, base_url="http://127.0.0.1:8784") as client:
        assert client.get("/").status_code == 200
        client.get("/", headers={"sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate"})
        assert len(calls) == 1
        client.get("/", headers={"sec-fetch-site": "none", "sec-fetch-mode": "navigate"})
        assert len(calls) == 2


def test_before_april_deadline_recovery_uses_one_year_across_valuation_and_quality(
    cli, monkeypatch
):
    from ashare_decision_engine.orchestration import annual_review, quality_review
    from ashare_decision_engine.reporting.diagnosis_snapshot import snapshot
    from test_monthly_quality import _quality_values
    from test_observed_valuation import SYMBOLS, _values
    from test_valuation_cli import _monthly

    _, layout = cli
    _monthly(layout, SYMBOLS)
    market_sha = next((layout.reports / "public-research").glob("*.json")).stem
    calls = []

    def annual(keys, period, day, **kwargs):
        assert period == "2023-12-31"
        calls.append(keys)
        for k in keys:
            if k == annual_review.INDUSTRY:
                yield obs(k, _values(k, SYMBOLS)) if len(calls) > 1 else obs(k, error="TIMEOUT")
            else:
                yield obs(
                    k,
                    _values(
                        k,
                        SYMBOLS,
                        period_end=period,
                        disclosed="2024-03-01",
                        updated="2024-03-01" if k.startswith("eastmoney_fy_") else None,
                    ),
                )

    def quality(jobs, *args, **kwargs):
        for k in jobs:
            assert 2021 <= int(k.split("@")[1]) <= 2023
            yield obs(k, _quality_values(k))

    monkeypatch.setattr(annual_review, "race_quotes", annual)
    monkeypatch.setattr(quality_review, "race_quotes", quality)
    pins = {}
    month._statements(layout, market_sha, DAY, pins, lambda e: None)
    assert len(calls) == 2 and calls[-1] == (annual_review.INDUSTRY,)
    assert pins["annual"] != pins["initialAnnual"]
    result = snapshot(layout, pins["quality"], None)
    assert result["period"] == "2023-12-31"
    assert [c["year"] for c in result["stocks"][0]["annual"]] == [2021, 2022, 2023]
    with pytest.raises(ValueError):
        annual_review.check_period(DAY, date(2023, 12, 31))


@pytest.mark.parametrize("preview", ["detail", "context"])
def test_enrichment_exposes_first_preview_before_either_terminal_record(
    layout, monkeypatch, preview
):
    from threading import Barrier, Event, get_ident

    data = archive()
    monkeypatch.setattr(daily, "priority", lambda _: [SYMBOL])
    monkeypatch.setattr(daily, "compose", lambda layout, **kw: kw)
    started = Barrier(2, timeout=5)
    observed = Event()
    caller = get_ident()
    events = []

    def fetch(kind):
        started.wait()
        if preview == kind:
            yield dict(stage="PREVIEW", provider=kind)
        # Neither stream can finish until the caller has seen the fastest response.
        if not observed.wait(5):
            raise TimeoutError("preview was buffered")
        if kind == "detail":
            yield dict(stage="FINAL", detail=dict(sha="verified", symbol=SYMBOL, status="PARTIAL"))
        else:
            yield dict(stage="FINAL", symbol=SYMBOL, receipt="raw-context")

    def receive(event):
        assert get_ident() == caller
        if event["stage"] == "PREVIEW":
            assert event["provider"] == preview
            observed.set()
        events.append(event)

    monkeypatch.setattr(daily, "detail_events", lambda *_: fetch("detail"))
    monkeypatch.setattr(daily, "collect_context", lambda *_: fetch("context"))
    args = daily._enrich(layout, data, 1, SYMBOL, receive)
    assert [r["stage"] for r in events] == ["PREVIEW", "REVIEW", "CONTEXT"]
    assert all(r["symbol"] == SYMBOL for r in events)
    assert args["reviews"] == ["verified"] and args["contexts"] == ["raw-context"]
    assert data == archive()


def test_broken_context_cannot_publish_a_partial_reference_update():
    from ashare_decision_engine.orchestration.diagnosis_enrichment import enrich_stock

    def broken():
        yield {"stage": "PREVIEW"}
        raise RuntimeError("source failed")

    detail = {"stage": "FINAL", "detail": {"symbol": SYMBOL, "status": "PARTIAL", "sha": "detail"}}
    context = {"stage": "FINAL", "symbol": SYMBOL, "receipt": "context"}
    params = {"reviews": []}
    for seq in ([], [context, context], [context | {"symbol": "600001.SH"}], broken()):
        stream = enrich_stock(SYMBOL, {}, params, detail=iter([detail]), context=iter(seq))
        with pytest.raises((RuntimeError, ValueError)):
            list(stream)
        assert params == {"reviews": []}
    mixed = detail | {"detail": detail["detail"] | {"symbol": "600001.SH"}}
    with pytest.raises(ValueError, match="mismatch"):
        list(enrich_stock(SYMBOL, {}, params, detail=iter([mixed]), context=None))
    assert params == {"reviews": []}
