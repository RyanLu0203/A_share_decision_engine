"""Reorder and interrupt source completions without sleeping or any public network."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from threading import Barrier, Event, Lock, get_ident
from types import SimpleNamespace

import pytest

from ashare_decision_engine.orchestration import diagnosis_daily as daily
from ashare_decision_engine.orchestration import stock_requests as requests
from ashare_decision_engine.orchestration import validation_quotes as quotes
from test_diagnosis_cycle import SYMBOL, archive
from test_public_research import layout as layout

A, B, C, D = SYMBOL, "600001.SH", "000001.SZ", "000002.SZ"


def test_fill_slots_continuously_preserve_order_and_limit_source_pressure():
    started = []
    active = set()
    sizes = []
    caller = get_ident()
    allow = Event()
    preview = Event()
    pair = Barrier(2, timeout=5)
    lock = Lock()

    def work(code, emit):
        with lock:
            started.append(code)
            active.add(code)
            sizes.append(len(active))
        if code in (A, B):
            pair.wait()
        if code == A:
            assert allow.wait(5)
        elif code == B:
            emit(dict(symbol=B, stage="PREVIEW"))
            assert preview.wait(5)
        elif code == C:
            allow.set()
        with lock:
            active.remove(code)
        return code

    def handle(msg):
        assert get_ident() == caller
        assert msg == dict(symbol=B, stage="PREVIEW")
        preview.set()

    result = requests.collect([A, B, A, C, D], work, handle)
    assert list(result) == list(result.values()) == [A, B, C, D]
    assert Counter(started) == Counter([A, B, C, D]) and max(sizes) == requests.MAX_ACTIVE == 2
    assert not active and requests.collect([], work, handle) == {}


@pytest.mark.parametrize("symbols", [[A], [A, B]])
def test_mixed_progress_symbol_rejected_for_one_or_many(symbols):
    with pytest.raises(ValueError, match="symbol"):
        requests.collect(symbols, lambda code, emit: emit(dict(symbol=C)), pytest.fail)


def test_source_exception_never_yields_a_partial_watchlist(layout, monkeypatch):
    original = archive()
    original["center"]["rows"][B] = {}
    data = deepcopy(original)
    observed = []

    def detail(layout, code, days):
        yield dict(stage="PREVIEW")
        if code == B:
            raise OSError("unavailable")
        yield dict(stage="FINAL", detail=dict(symbol=code, status="READY", sha=code))

    monkeypatch.setattr(daily, "detail_events", detail)
    monkeypatch.setattr(
        daily, "collect_context", lambda *a: iter([dict(stage="FINAL", receipt="c")])
    )
    monkeypatch.setattr(daily, "compose", lambda *a, **kw: pytest.fail("unsealed partial set"))
    with pytest.raises(OSError, match="unavailable"):
        daily._enrich(layout, data, 0, None, observed.append, repeat=[A, B])
    assert all(e["stage"] == "PREVIEW" for e in observed) and data == original


def test_reuse_existing_details_and_bind_new_receipts_in_plan_order(layout, monkeypatch):
    data = archive()
    data["center"]["rows"].update({B: {}, C: {}})
    data["center"]["details"] = {C: {"sha": "saved-detail"}}
    data["center"]["research"] = {C: {"sha": "saved-context"}}
    seen = Event()
    first = Barrier(2, timeout=5)
    caller = get_ident()
    events = []
    calls = []

    def detail(layout, code, days):
        calls.append(code)
        first.wait()
        if code == A:
            assert seen.wait(5)
        else:
            yield dict(stage="PREVIEW", provisional=True)
        yield dict(stage="FINAL", detail=dict(symbol=code, sha=f"d-{code}", status="PARTIAL"))

    def context(layout, data, code):
        yield dict(stage="FINAL", symbol=code, receipt=f"c-{code}")

    def handle(event):
        assert get_ident() == caller
        events.append(event)
        if event["stage"] == "PREVIEW":
            seen.set()

    monkeypatch.setattr(daily, "detail_events", detail)
    monkeypatch.setattr(daily, "collect_context", context)
    monkeypatch.setattr(daily, "compose", lambda layout, **kw: kw)
    result = daily._enrich(layout, data, 0, None, handle, repeat=[A, B, C, B])
    assert sorted(calls) == sorted([A, B])
    assert result["reviews"] == ["saved-detail", f"d-{A}", f"d-{B}"]
    assert result["contexts"] == ["saved-context", f"c-{A}", f"c-{B}"]
    assert [(e["stage"], e["symbol"]) for e in events] == [
        ("PREVIEW", B),
        ("REVIEW", A),
        ("CONTEXT", A),
        ("REVIEW", B),
        ("CONTEXT", B),
    ]
    assert daily._enrich(layout, data, 0, None, handle, repeat=[C]) is data


def test_quote_callbacks_run_on_caller_and_same_panel_evidence_is_reused(tmp_path, monkeypatch):
    main = get_ident()
    panel = SimpleNamespace(digest="market", day="2025-01-17")
    seen = Event()
    pair = Barrier(2, timeout=5)
    folder = tmp_path / quotes.paper_quotes.GROUP
    folder.mkdir()
    (folder / "archived.json").write_bytes(b"{}")
    monkeypatch.setattr(
        quotes, "read_report", lambda *a: dict(panel=panel.digest, symbol=B, observed="1")
    )
    monkeypatch.setattr(quotes, "_load", lambda *a: {})
    monkeypatch.setattr(quotes, "quote", lambda *a: {})

    def capture(root, p, code, emit):
        assert code in (A, C)
        pair.wait()
        if code == C:
            emit(dict(stage="PAPER_PREVIEW", symbol=code, provisional=True))
        assert seen.wait(5)
        return "raw-" + code

    events = []

    def handle(event):
        assert get_ident() == main
        events.append(event)
        if event["stage"] == "PAPER_PREVIEW":
            seen.set()

    monkeypatch.setattr(quotes.paper_quotes, "capture", capture)
    actual = quotes.capture(tmp_path, panel, [A, B, C], [panel.day], handle)
    assert list(actual.items()) == [(A, "raw-" + A), (B, "archived"), (C, "raw-" + C)]
    assert [x["symbol"] for x in events] == [C, A, B, C]
    assert all(x["stage"] == "VALIDATION_QUOTES" for x in events[1:])
