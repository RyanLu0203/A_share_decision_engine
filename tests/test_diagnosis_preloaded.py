"""The daily page's first search may reuse fresh, same-day public work exactly once per cache."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from ashare_decision_engine.interfaces import diagnosis_service as service
from test_public_research import layout as layout

DAY = "2025-05-06"
NOW = datetime.fromisoformat(DAY + "T18:30:00+08:00")
SYMBOL = "000099.SZ"


@pytest.fixture()
def prepared(monkeypatch):
    class Time(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(service, "datetime", Time)
    monkeypatch.setattr(service, "monotonic", lambda: 1000)

    def save(layout, bundle, data, symbol, detail):
        return dict(detail=detail, receipt="saved-review", report={"symbol": symbol})

    monkeypatch.setattr(service, "save_review", save)
    d = dict(
        symbol=SYMBOL,
        trade_date=DAY,
        decision_time=(NOW - timedelta(seconds=610)).isoformat(),
        status="PARTIAL",
        sha="daily",
    )
    c = dict(
        symbol=SYMBOL,
        day=DAY,
        observed=(NOW - timedelta(seconds=760)).isoformat(),
        attempts=[dict(error=None)],
        sha="daily-context",
    )
    return dict(
        center=dict(market=dict(day=DAY, days=[]), details={SYMBOL: d}, research={SYMBOL: c}),
        diary=[dict(day=DAY)],
    )


@pytest.mark.parametrize("context", [True, False])
def test_no_new_worker_or_ttl_extension_and_explicit_refresh_wins(
    layout, prepared, monkeypatch, context
):
    calls = []

    def detail(*args):
        calls.append("detail")
        yield dict(stage="FINAL", detail=dict(status="PARTIAL", sha="new"))

    def news(*args):
        calls.append("context")
        yield dict(stage="FINAL", attempts=[dict(error=None)], receipt="new-context")

    monkeypatch.setattr(service, "detail_events", detail)
    monkeypatch.setattr(service, "collect_context", news)
    cls = service.ContextCache if context else service.ReviewCache
    cache = cls(layout, "bundle", prepared)

    def get(force=False):
        return [json.loads(v) for v in cache.get(SYMBOL, force)]

    events = get()
    assert [v["stage"] for v in events] == ["CACHE", "FINAL"]
    assert events[-1] == cache.latest(SYMBOL)
    assert get() == events and not calls
    assert cache.jobs[SYMBOL].expires == 1000 + (140 if context else 290)
    (fresh,) = get(True)
    assert fresh["stage"] == "FINAL"
    assert (fresh["receipt"] == "new-context") if context else (fresh["detail"]["sha"] == "new")
    assert get()[-1] == fresh and len(calls) == 1
    cache.jobs[SYMBOL].expires = 0
    assert get() == [fresh] and len(calls) == 2
    again = cls(layout, "bundle", prepared)
    assert [json.loads(x) for x in again.get(SYMBOL, True)] == [fresh]
    assert len(calls) == 3


@pytest.mark.parametrize("age", [-1, 900, 910])
def test_old_or_future_archive_not_treated_as_new(layout, prepared, age):
    stamp = (NOW - timedelta(seconds=age)).isoformat()
    prepared["center"]["details"][SYMBOL]["decision_time"] = stamp
    prepared["center"]["research"][SYMBOL]["observed"] = stamp
    for cls in (service.ReviewCache, service.ContextCache):
        assert cls(layout, "b", prepared)._prepared(SYMBOL) is None


@pytest.mark.parametrize("failed", ["CONFLICT", "UNAVAILABLE", "day", "symbol"])
def test_incompatible_receipts_cannot_seed_a_cache(layout, prepared, failed):
    d = prepared["center"]["details"][SYMBOL]
    c = prepared["center"]["research"][SYMBOL]
    if failed == "day":
        c["day"] = d["trade_date"] = "2025-05-05"
    elif failed == "symbol":
        c["symbol"] = d["symbol"] = "000100.SZ"
    else:
        d["status"] = failed
        c["attempts"][0]["error"] = "TIMEOUT"
    assert service.ReviewCache(layout, "b", prepared)._prepared(SYMBOL) is None
    assert service.ContextCache(layout, "b", prepared)._prepared(SYMBOL) is None


def test_invalid_prepared_packet_fails_closed_without_leaking_details(
    layout, prepared, monkeypatch
):
    def broken(*args):
        raise OSError("private local path")

    monkeypatch.setattr(service, "save_review", broken)
    cache = service.ReviewCache(layout, "b", prepared)
    assert [json.loads(v) for v in cache.get(SYMBOL, False)] == [
        dict(stage="ERROR", symbol=SYMBOL, error="REVIEW_UNAVAILABLE")
    ]
    assert cache.latest(SYMBOL) is None
