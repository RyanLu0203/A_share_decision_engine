"""Late data is checked only on a new visit, within the original public research scope."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ashare_decision_engine.interfaces import diagnosis_roll as server
from ashare_decision_engine.orchestration import diagnosis_daily as daily
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.orchestration import diagnosis_recheck as late
from ashare_decision_engine.reporting import diagnosis_diary as diary
from test_diagnosis_cycle import NEXT, SEED, SYMBOL, THROUGH, archive
from test_public_research import layout as layout

DAY = THROUGH.isoformat()
NAV = {"sec-fetch-mode": "navigate", "sec-fetch-site": "none"}


def partial():
    data = archive()
    center = data["center"]
    center["market"]["complete"] = 1
    center["sources"] = [
        dict(provider="chinabond", day=DAY, error="FETCH_FAILED"),
        dict(provider="baostock_names", day=DAY, error=None),
    ]
    return data


def stock():
    center = partial()["center"]
    center["details"] = {
        SYMBOL: dict(
            fields={"close_cny": {"support": ["x", "y"]}},
            bars={str(i): {} for i in range(20)},
            disclosures=[],
            sha="detail",
        )
    }
    center["research"] = {
        SYMBOL: dict(
            sha="context",
            news={"items": [{"title": "example"}]},
            candles={period: {"current": True} for period in ("day", "month", "year")},
        )
    }
    center["reports"] = {SYMBOL: dict(activity={"marginChange": 0})}
    return center


def test_cold_start_only_considers_attempts_for_this_session_and_bundle():
    c = stock()
    prev = {"bundle": SEED, "through": DAY, "started": DAY + "T07:31:00+00:00"}
    history = [prev, prev | dict(bundle=NEXT, started=DAY + "T19:00:00+08:00")]
    assert late.next_check(c, history, SEED, 0, SYMBOL) == datetime.fromisoformat(
        DAY + "T17:30:00+08:00"
    )
    for stamp, expected in [
        (DAY + "T17:30:00", DAY + "T19:30:00"),
        (DAY + "T21:55:00", DAY + "T22:00:00"),
        (DAY + "T22:00:00", "2025-05-07T08:00:00"),
        ("2025-05-07T08:05:00", None),
    ]:
        history.append(prev | dict(started=stamp + "+08:00", error="ValueError"))
        assert late.next_check(c, history, SEED, 1, None) == (
            datetime.fromisoformat(expected + "+08:00") if expected else None
        )
    assert late.next_check(c, [prev], SEED, 0, None) is None
    assert late.next_check(c | dict(through="2025-05-07"), [prev], SEED, 1, None) is None
    for key in ("agents", "documents"):
        assert late.next_check(c | {key: {SYMBOL: {}}}, [prev], SEED, 1, None) is None
    c["research"][SYMBOL]["sentiment"] = {"sha": "old"}
    assert late.next_check(c, [prev], SEED, 1, None) is None


def test_match_required_inputs_and_preserve_the_stronger_record():
    c = stock()
    d = deepcopy(c)
    assert late.missing(c) == {"chinabond@" + DAY}
    info = {}
    d["sources"][0]["error"] = None
    assert late.improves(c, d, info)
    assert info["missingAfter"] == [] and info["attemptedContexts"] == {SYMBOL: "context"}
    assert not late.improves(d, c, {}) and not late.improves(c, c, {})
    assert not late.next_check(
        d, [dict(through=DAY, started=DAY + "T15:30:00+08:00", bundle=SEED)], SEED, 1, None
    )
    d["reports"][SYMBOL]["activity"]["marginChange"] = None
    assert not late.missing(d, late_only=True)
    d["details"][SYMBOL].update(fields={}, bars={}, disclosures=None)
    assert late.missing(d) == {SYMBOL + "/" + k for k in ("close", "amount", "margin", "notices")}
    assert not late.improves(c, d, {})
    assert not late.improves(c, partial()["center"], {})
    for key in ("news", "candles", "day", "coverage"):
        d = deepcopy(c)
        d["sources"][0]["error"] = None
        if key == "news":
            d["research"][SYMBOL]["news"]["items"] = []
        if key == "candles":
            d["research"][SYMBOL]["candles"]["day"]["current"] = False
        if key == "day":
            d["market"]["days"] = ["2025-05-05"]
        if key == "coverage":
            d["market"]["quoted"] = 0
        assert not late.improves(c, d, {})


def app_fixture(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    clock = [datetime.fromisoformat(DAY + "T15:31:00+08:00")]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    for module in (daily, server, diary):
        monkeypatch.setattr(module, "datetime", Clock)
    data = partial()
    candidate = partial()
    candidate["center"]["panel"] = NEXT
    monkeypatch.setattr(
        diary, "restore", lambda layout, digest: data if digest == SEED else candidate
    )
    calls = []

    def capture(*args, **kw):
        assert kw["previous"] == data["center"]["panel"]
        calls.append(clock[0])
        return NEXT

    monkeypatch.setattr(market, "capture", capture)
    monkeypatch.setattr(
        market,
        "load_panel",
        lambda *args: SimpleNamespace(
            digest=NEXT, day=DAY, days=[DAY], clocks=candidate["center"]["sources"]
        ),
    )

    def compose(layout, **kw):
        assert kw["panel"] == NEXT and kw["reviews"] == []
        assert "contexts" not in kw and "agents" not in kw
        assert kw["quarterly"] == "c" * 64 and kw["funding"] == "d" * 64
        return candidate

    def reject(*args, **kw):
        raise AssertionError("unexpected extra request")

    monkeypatch.setattr(daily, "compose", compose)
    monkeypatch.setattr(daily.diagnosis_filings, "collect", reject)
    monkeypatch.setattr(daily.diagnosis_funding, "collect", reject)
    monkeypatch.setattr(daily, "build_center", lambda *args: (None, layout.root / (NEXT + ".json")))
    monkeypatch.setattr(daily, "restore", lambda *args, **kw: candidate)
    web = FastAPI()

    @web.get("/")
    def index():
        return {}

    monkeypatch.setattr(server, "create_center", lambda *args, **kw: web)

    def service():
        return server.DailyCenter(
            layout, layout.root, SEED, port=8765, count=0, watch=None, emit=lambda _: None
        )

    return clock, calls, candidate, service


def test_same_day_navigation_retries_once_per_window_and_replays_before_swap(layout, monkeypatch):
    clock, calls, candidate, create = app_fixture(layout, monkeypatch)
    service = create()
    with TestClient(service, base_url="http://127.0.0.1:8765") as client:
        clock[0] = datetime.fromisoformat(DAY + "T17:29:59+08:00")
        client.get("/", headers=NAV)
        clock[0] = datetime.fromisoformat(DAY + "T17:30:00+08:00")
        client.get("/", headers=NAV | {"sec-fetch-site": "cross-site"})
        client.get("/", headers=NAV | {"sec-fetch-mode": "cors"})
        assert not calls
        client.get("/", headers=NAV)
        client.get("/", headers=NAV)
        assert len(calls) == 1 and service.bundle == SEED and service.online
        record = diary.history(layout, SEED)[0]
        assert record["phase"] == "UNCHANGED" and record["lateCheck"] == late.VERSION
        assert record["attemptedPanel"] == NEXT and record["bundle"] == SEED
        assert create().bundle == SEED and len(calls) == 1
        clock[0] = datetime.fromisoformat(DAY + "T19:31:00+08:00")
        candidate["center"]["sources"][0]["error"] = None
        client.get("/", headers=NAV)
        assert len(calls) == 2 and service.bundle == NEXT and service.online
        clock[0] = datetime.fromisoformat(DAY + "T22:02:00+08:00")
        client.get("/", headers=NAV)
        assert len(calls) == 2 and service.next_check is None
        assert diary.history(layout, SEED)[0]["missingAfter"] == []


def test_late_failure_preserves_original_and_does_not_loop(layout, monkeypatch):
    clock, calls, candidate, create = app_fixture(layout, monkeypatch)
    service = create()
    candidate["center"]["sources"][1]["error"] = "FETCH_FAILED"
    with TestClient(service, base_url="http://127.0.0.1:8765") as client:
        clock[0] = datetime.fromisoformat(DAY + "T18:30:00+08:00")
        client.get("/", headers=NAV)
        assert service.bundle == SEED and not service.online
        item = diary.history(layout, SEED)[0]
        assert item["phase"] == "MARKET" and item["error"] == "ValueError"
        client.get("/", headers=NAV)
        assert len(calls) == 1
        assert create().bundle == SEED and len(calls) == 1
        clock[0] = datetime.fromisoformat(DAY + "T19:35:00+08:00")
        candidate["center"]["sources"][1]["error"] = None
        client.get("/", headers=NAV)
        assert len(calls) == 2 and service.online


def test_manual_or_dated_review_keeps_explicit_scope(layout, monkeypatch):
    clock, calls, _, create = app_fixture(layout, monkeypatch)
    create()
    clock[0] = datetime.fromisoformat(DAY + "T18:00:00+08:00")
    for opts in [
        dict(network=False, revisit=True),
        dict(network=True),
        dict(network=True, revisit=True, through=THROUGH),
    ]:
        result = daily.cycle(layout, SEED, **opts)
        assert result[0] == SEED
    assert not calls and len(diary.history(layout, SEED)) == 1


def test_repeat_enriches_existing_symbols_instead_of_adding_another_batch(layout, monkeypatch):
    data = archive()
    monkeypatch.setattr(daily, "priority", lambda *args: pytest.fail("must not advance the queue"))
    monkeypatch.setattr(daily, "compose", lambda _layout, **kw: kw)

    def detail(_layout, symbol, days):
        yield dict(stage="FINAL", detail=dict(sha="verified", symbol=symbol, status="PARTIAL"))

    def context(_layout, base, symbol):
        yield dict(stage="FINAL", symbol=symbol, receipt="verified-context")

    monkeypatch.setattr(daily, "detail_events", detail)
    monkeypatch.setattr(daily, "collect_context", context)
    assert daily._enrich(layout, data, 5, SYMBOL, lambda _: None, repeat=[SYMBOL])["reviews"] == [
        "verified"
    ]


def test_same_session_replaces_prior_reviews_before_replaying_new_bundle(layout, monkeypatch):
    clock, calls, _, _ = app_fixture(layout, monkeypatch)
    prior = archive() | {"center": stock()}
    new = deepcopy(prior)
    c = new["center"]
    c["panel"] = NEXT
    c["sources"][0]["error"] = None
    c["details"][SYMBOL]["sha"] = "new-detail"
    c["research"][SYMBOL]["sha"] = "new-context"
    monkeypatch.setattr(diary, "restore", lambda *args: prior)
    daily.cycle(layout, SEED, network=True, count=1)
    clock[0] = datetime.fromisoformat(DAY + "T17:30:01+08:00")

    def compose(layout, **kw):
        assert kw["panel"] == NEXT
        if not kw["reviews"]:
            assert not kw.get("contexts")
            return {**new, "center": {**c, "details": {}, "research": {}}}
        assert kw["reviews"] == ["new-detail"] and kw["contexts"] == ["new-context"]
        return new

    def quotes(_layout, symbol, days):
        yield dict(stage="FINAL", detail=dict(sha="new-detail", symbol=symbol, status="PARTIAL"))

    def news(_layout, base, symbol):
        assert base["center"]["panel"] == NEXT
        yield dict(stage="FINAL", symbol=symbol, receipt="new-context")

    monkeypatch.setattr(
        market,
        "load_panel",
        lambda *a: SimpleNamespace(day=DAY, days=[DAY], digest=NEXT, clocks=c["sources"]),
    )
    monkeypatch.setattr(daily, "detail_events", quotes)
    monkeypatch.setattr(daily, "collect_context", news)
    monkeypatch.setattr(daily, "compose", compose)
    monkeypatch.setattr(daily, "restore", lambda *a, **kw: new)
    digest, data, record = daily.cycle(layout, SEED, network=True, count=1, revisit=True)
    assert len(calls) == 1 and digest == NEXT and data == new
    assert record["attemptedReviews"] == {SYMBOL: "new-detail"}
    assert record["attemptedContexts"] == {SYMBOL: "new-context"}
    assert prior["center"]["details"][SYMBOL]["sha"] == "detail"
    monkeypatch.setattr(
        market,
        "load_panel",
        lambda *a: SimpleNamespace(day=DAY, days=["2025-05-05", DAY], digest=NEXT, clocks=[]),
    )
    with pytest.raises(ValueError, match="changed the session"):
        daily._fresh(layout, prior, dict(record), lambda e: None)


def supported_stock():
    c = stock()
    days = [(THROUGH - timedelta(days=n)).isoformat() for n in reversed(range(20))]
    c["market"]["days"] = days
    c["details"][SYMBOL].update(
        trade_date=DAY,
        days=days,
        bars=dict.fromkeys(days),
        flow=dict.fromkeys(days[-5:]),
        conflicts={},
        withheld=[],
        status="PARTIAL",
    )
    c["reports"][SYMBOL]["activity"].update(orders=0.0, participation=0, marginChange=0.0)
    return c


@pytest.mark.parametrize("key", ["orders", "participation", "marginChange"])
def test_recovered_rate_never_hides_loss_of_a_verified_activity(key):
    before = supported_stock()
    after = deepcopy(before)
    after["sources"][0]["error"] = None
    after["reports"][SYMBOL]["activity"][key] = None
    run = {}
    assert not late.improves(before, after, run)
    assert run["lostActivity"] == [f"{SYMBOL}/{key}"]
    assert late.reusable_reviews(after) == {}


@pytest.mark.parametrize(
    "override",
    [
        {"disclosures": None},
        {"conflicts": {"close_cny": 1}},
        {"withheld": ["amount_cny"]},
        {"status": "CONFLICT"},
        {"trade_date": "2025-05-05"},
        {"days": [DAY]},
        {"bars": {}},
        {"flow": {}},
        {"fields": {"close_cny": {"support": ["x", "x"]}}},
    ],
)
def test_incomplete_or_mismatched_review_must_be_retried(override):
    c = supported_stock()
    c["details"][SYMBOL].update(override)
    assert not late.reusable_reviews(c)


def test_late_market_repair_replays_complete_review_but_uses_new_context(layout, monkeypatch):
    old = archive() | {"center": supported_stock()}
    c = deepcopy(old["center"])
    c["panel"] = NEXT
    c["sources"][0]["error"] = None
    c["research"] = {}
    run = dict(through=DAY, target="2025-04", lateCheck=late.VERSION, force=False, gaps={})
    monkeypatch.setattr(market, "capture", lambda *a, **kw: NEXT)
    monkeypatch.setattr(
        market,
        "load_panel",
        lambda *a: SimpleNamespace(
            day=DAY, days=c["market"]["days"], digest=NEXT, clocks=c["sources"]
        ),
    )

    def compose(_layout, **kwargs):
        assert kwargs["reviews"] == ["detail"] and kwargs["panel"] == NEXT
        if kwargs.get("contexts"):
            assert kwargs["contexts"] == ["new-context"]
            r = deepcopy(old["center"]["research"][SYMBOL])
            r["sha"] = "new-context"
            return {**old, "center": {**c, "research": {SYMBOL: r}}}
        return {**old, "center": c}

    def context(_layout, base, symbol):
        assert base["center"]["panel"] == NEXT
        yield dict(stage="FINAL", symbol=symbol, receipt="new-context")

    monkeypatch.setattr(daily, "compose", compose)
    monkeypatch.setattr(daily, "collect_context", context)
    monkeypatch.setattr(daily, "detail_events", lambda *a: pytest.fail("unexpected quote call"))
    stage = daily._fresh(layout, old, run, lambda _: None)
    result = daily._enrich(layout, stage, 1, None, lambda _: None, repeat=[SYMBOL])["center"]
    assert late.improves(old["center"], result, run)
    assert run["retainedReviews"] == {SYMBOL: "detail"} and not run["attemptedReviews"]
    assert run["attemptedContexts"] == {SYMBOL: "new-context"}
    assert not run["lostActivity"]
    result["details"][SYMBOL]["sha"] = "wrong"
    assert not late.improves(old["center"], result, run)
