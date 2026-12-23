"""Registration, immutable journal, catch-up and foreground-only site behavior."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest

from ashare_decision_engine.backtest import validation_accounts
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.interfaces import validation_live, validation_render
from ashare_decision_engine.orchestration import validation_cycle as cycle
from ashare_decision_engine.reporting import validation_journal as j
from ashare_decision_engine.reporting import validation_report as report
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_validation_accounts import CODE, bar, day, settle, snapshot

SEED = "a" * 64
SPACE = "b" * 64


class Clock(datetime):
    current = day(0) + "T18:10:00+08:00"

    @classmethod
    def now(cls, tz=None):
        return datetime.fromisoformat(cls.current).astimezone(tz)


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(j, "datetime", Clock)
    monkeypatch.setattr(cycle, "datetime", Clock)
    monkeypatch.setattr(Clock, "current", day(0) + "T18:10:00+08:00")
    return SimpleNamespace(reports=tmp_path)


def start(local, extra=None):
    rows = []
    j.append(
        local.reports, SEED, rows, "SIGNAL", dict(workspace=SPACE), snapshot(0) | (extra or {})
    )
    return rows


def test_registration_deadline_includes_timezone_and_rejects_duplicate_orphan_and_backfill(local):
    root = local.reports
    rows = start(local)
    assert rows == j.load(root, SEED) and j.previous_signal(rows) == snapshot(0)
    assert all(rows[0][k] is False for k in PERMISSIONS)
    with pytest.raises(ValueError):
        j.append(root, SEED, rows, "SIGNAL", {}, snapshot(0))
    with pytest.raises(ValueError, match="concurrent"):
        start(local)
    with pytest.raises(ValueError, match="before inception"):
        j._check([], SEED, {**rows[0], "kind": "CLOSE"}, Clock.now())
    Clock.current = day(1) + "T01:15:00+00:00"
    with pytest.raises(ValueError, match="too late"):
        j.append(root, "f" * 64, [], "SIGNAL", {}, snapshot(0))
    Clock.current = day(1) + "T21:10:00+08:00"
    j.append(root, SEED, rows, "CLOSE", {}, settle(0))
    with pytest.raises(ValueError, match="overlapping"):
        j.append(root, SEED, rows, "CLOSE", {}, settle(0))
    with pytest.raises(ValueError, match="clock"):
        j.append(root, SEED, rows, "SIGNAL", {}, snapshot(1))
    payload = snapshot(1) | dict(asOf=Clock.current)
    j.append(root, SEED, rows, "SIGNAL", {}, payload)
    assert j.load(root, SEED) == rows
    assert len(validation_accounts.replay(rows).history) == 1
    pointer = root / j.GROUP / SEED / "00000002.json"
    pointer.rename(pointer.with_suffix(".lost"))
    with pytest.raises(ValueError, match="missing"):
        j.load(root, SEED)


def test_reject_rehashed_permission_change_and_corrupted_payload(local):
    root = local.reports
    rows = start(local)
    first = deepcopy(rows[0])
    sha = first.pop("sha")
    first.update(execution_authorized=True)
    bad = save_receipt(root, j.EVENTS, first).stem
    pointer = root / j.GROUP / SEED / "00000001.json"
    original = pointer.read_text()
    pointer.write_text(original.replace(sha, bad))
    with pytest.raises(ValueError, match="scope"):
        j.load(root, SEED)
    pointer.write_text(original)
    (root / j.EVENTS / (sha + ".json")).write_bytes(b"{}")
    with pytest.raises(ValueError, match="checksum"):
        j.load(root, SEED)


def test_settlement_validates_before_append_and_replays_without_network(local, monkeypatch):
    rows = start(local)
    Clock.current = day(2) + "T21:00:00+08:00"
    panel = SimpleNamespace(
        days=[day(0), day(1), day(2)], day=day(2), digest="D", observed=Clock.current
    )
    monkeypatch.setattr(cycle.validation_quotes, "capture", lambda *a: {CODE: "market"})
    monkeypatch.setattr(cycle.diagnosis_market, "load_panel", lambda *a: panel)
    monkeypatch.setattr(cycle.diagnosis_workbench, "compose", lambda *a, **kw: {})
    monkeypatch.setattr(cycle.validation_inputs, "derive", lambda *a: snapshot(0))
    marks = {day(1): {CODE: bar(prior=900)}, day(2): {CODE: bar()}}
    monkeypatch.setattr(cycle.validation_quotes, "read", lambda *a: (marks, {}))
    with pytest.raises(ValueError, match="prior close"):
        cycle.settle(local, SEED, rows, panel, lambda r: None)
    assert len(j.load(local.reports, SEED)) == 1
    marks[day(1)][CODE] = bar()
    saved = cycle.settle(local, SEED, rows, panel, lambda r: None)
    assert saved["data"]["news"][CODE]["status"] == "MISSING"
    assert saved["data"]["sessions"] == [day(1), day(2)]
    monkeypatch.setattr(
        cycle.validation_quotes, "capture", lambda *a: pytest.fail("no network on replay")
    )
    acc = cycle.verify(local, SEED, rows)
    assert len(acc.books["R6", 1].daily) == 2 and acc.pending is None
    assert acc.history[-1]["signal"] is None
    with pytest.raises(ValueError, match="window"):
        cycle._sessions(acc, panel)
    marks[day(1)][CODE] = bar(opening=1001)
    with pytest.raises(ValueError, match="replay"):
        cycle.verify(local, SEED, j.load(local.reports, SEED))


def test_noop_and_public_failure_preserve_last_usable_signal_without_sensitive_diagnostics(
    local, monkeypatch
):
    rows = start(local)
    monkeypatch.setattr(cycle.diagnosis_workbench, "compose", lambda *a: {"center": {"panel": "p"}})
    monkeypatch.setattr(
        cycle.diagnosis_market, "load_panel", lambda *a: SimpleNamespace(day=day(0))
    )
    with pytest.raises(ValueError):
        cycle.update(local, SEED, SPACE, network=False, emit=print)
    r = cycle.update(local, SEED, SPACE, network=True, emit=print)
    assert r["status"] == "UNCHANGED" and not r["changes"]
    monkeypatch.setattr(
        cycle.diagnosis_market, "load_panel", lambda *a: SimpleNamespace(day=day(1))
    )

    def fail(*args):
        raise ValueError("sensitive URL or payload")

    monkeypatch.setattr(cycle, "settle", fail)
    error = cycle.update(local, SEED, SPACE, network=True, emit=print)
    assert (
        error["error"] == "ValueError"
        and error["status"] == "BLOCKED"
        and error["stage"] == "CLOSE"
    )
    assert "sensitive" not in json.dumps(error)
    assert j.load(local.reports, SEED) == rows
    assert (
        read_report(local.reports, j.RUNS + "/" + SEED, error["sha"])["current"] == rows[0]["sha"]
    )


def test_report_no_data_never_invents_zero_performance_and_is_offline(local, monkeypatch):
    with pytest.raises(ValueError):
        report.build(local, SEED)

    class Empty:
        pass

    audit = dict(
        panel="P",
        newsWeight=0,
        coverage={"pairs": 0},
        asOf=Clock.current,
        horizons=[],
        firstSession=day(0),
        lastSession=day(0),
        **PERMISSIONS,
    )
    sha = save_receipt(local.reports, report.audit.GROUP, audit).stem
    start(local, dict(newsAudit=sha, panel="P"))
    monkeypatch.setattr(report, "load_panel", lambda *a: Empty())
    monkeypatch.setattr(report.validation_news, "examples", lambda *a: [])
    view = report.build(local, SEED, save=True)
    assert view["registered"] and view["cumulative"] is None and view["months"] == []
    assert len(view["preview"]) == 20 and not view["trades"]
    monkeypatch.setattr(
        report.validation_news, "examples", lambda *a: pytest.fail("must read cached evidence")
    )
    assert report.build(local, SEED)["eventAudit"]["coverage"] == {"pairs": 0}
    html = validation_render.render(view | dict(unsafe="</script><b>"), None)
    assert b"connect-src 'none'" in html and b"</script><b>" not in html
    with pytest.raises(ValueError):
        validation_render.render(view | dict(actionable=True), None)


def test_foreground_refresh_is_single_flight_and_separate_from_account(local, monkeypatch):
    tasks = []

    class Worker:
        def __init__(self, target, args, daemon):
            self.run = lambda: target(*args)
            assert daemon

        def start(self):
            tasks.append(self.run)

    monkeypatch.setattr(validation_live, "Thread", Worker)
    record = dict(day=day(0), fresh=True, sha=SPACE)

    def failure(*a, **kw):
        raise ValueError("sensitive")

    monkeypatch.setattr(cycle, "update", failure)
    svc = validation_live.Validation(local, SEED, None, None, lambda r: None)
    svc.check(record | dict(fresh=False))
    assert not tasks
    svc.check(record)
    svc.check(record)
    assert svc.status()["busy"] and len(tasks) == 1
    tasks.pop()()
    assert not svc.status()["busy"] and svc.status()["error"] == "ValueError"
    svc.check(record)
    assert not tasks
    assert b"sensitive" not in svc.page("test")
    assert b"connect-src 'self'" in svc.page("test")
    with pytest.raises(ValueError):
        validation_render.link(b"", "https://example.org")


def test_completed_close_survives_blocked_signal_and_retry_does_not_refill(local, monkeypatch):
    start(local)
    Clock.current = day(1) + "T18:25:00+08:00"
    panel = SimpleNamespace(days=[day(0), day(1)], day=day(1), digest="P", observed=Clock.current)
    monkeypatch.setattr(cycle.diagnosis_market, "load_panel", lambda *a: panel)
    monkeypatch.setattr(cycle.diagnosis_workbench, "compose", lambda *a: {"center": {"panel": "P"}})
    monkeypatch.setattr(cycle.validation_quotes, "capture", lambda *a: {CODE: "Q"})
    monkeypatch.setattr(cycle.validation_quotes, "read", lambda *a: ({day(1): {CODE: bar()}}, {}))

    def fail(*args):
        raise ValueError("missing index or calendar evidence")

    monkeypatch.setattr(cycle.validation_inputs, "acquire", fail)
    r = cycle.update(local, SEED, SPACE, network=True, emit=lambda r: None)
    assert r["status"] == "PARTIAL" and "交易日历" in r["reason"] and r["stage"] == "SIGNAL"
    rows = j.load(local.reports, SEED)
    assert [r["kind"] for r in rows] == ["SIGNAL", "CLOSE"]
    monkeypatch.setattr(cycle, "settle", lambda *a: pytest.fail("duplicate settlement"))
    monkeypatch.setattr(cycle.validation_inputs, "acquire", lambda *a: {"workspace": SPACE})
    monkeypatch.setattr(
        cycle.validation_inputs,
        "register",
        lambda layout, seed, items, base, refs: j.append(
            local.reports, SEED, items, "SIGNAL", refs, dict(snapshot(1), asOf=Clock.current)
        ),
    )
    r = cycle.update(local, SEED, SPACE, network=True, emit=lambda r: None)
    assert r["status"] == "UPDATED" and r["reason"] is None
    recovered = j.load(local.reports, SEED)
    assert recovered[:2] == rows and len(validation_accounts.replay(recovered).history) == 1


def test_validation_view_is_opt_in_local_and_read_only(local, monkeypatch):
    from fastapi.testclient import TestClient

    from ashare_decision_engine.interfaces import diagnosis_service as svc
    from test_diagnosis_workspace import fixture

    data = fixture()
    data["workbench"] = dict(seed=SEED, sha=SPACE, version="version")
    monkeypatch.setattr(svc, "render", lambda data, session: b'<div id="notice" hidden>')
    url = "http://127.0.0.1:8768"
    tokens = []

    def page(token):
        tokens.append(token)
        return b"snapshot"

    def pulse(manual):
        pytest.fail("GET must never refresh the public workbench")

    with TestClient(
        svc.create_center(local, SEED, data, port=8768, network=True, pulse=pulse, validation=page),
        base_url=url,
    ) as client:
        assert client.head("/").headers["X-Research-Validation"] == "2.1"
        assert client.get("/validation", headers={"Host": "wrong"}).status_code == 403
        assert 'href="/validation"' in client.get("/").text
        result = client.get("/validation")
        assert result.content == b"snapshot" and result.headers["cache-control"] == "no-store"
        assert len(tokens) == 1 and tokens[0] and tokens[0] not in str(result.headers)
        assert client.post("/validation").status_code == 405
    with TestClient(
        svc.create_center(local, SEED, data, port=8768, network=True, pulse=pulse), base_url=url
    ) as client:
        assert "X-Research-Validation" not in client.head("/").headers
        assert client.get("/validation").status_code == 404


def test_next_signal_and_later_settlements_cannot_mutate_the_original_tape(local):
    """A reused list must still match all on-disk checkpoints when another close arrives."""
    from ashare_decision_engine.backtest import validation_review

    items = start(local)
    sealed = []
    for n in range(6):
        Clock.current = day(n + 1) + "T19:01:00+08:00"
        before = deepcopy(items)
        validation_accounts.replay(items)
        assert items == before == j.load(local.reports, SEED)
        observations = settle(n, tape={CODE: bar(opening=1000 + n)})
        j.append(local.reports, SEED, items, "CLOSE", {}, observations)
        j.append(
            local.reports,
            SEED,
            items,
            "SIGNAL",
            dict(workspace=SPACE),
            snapshot(n + 1) | dict(asOf=Clock.current),
        )
        snapshot_copy = deepcopy(items)
        first = validation_accounts.replay(items)
        assert items == snapshot_copy == j.load(local.reports, SEED)
        assert observations["bars"][day(n + 1)][CODE]["open"] == 1000 + n
        first.latest[CODE]["close"] = 99
        assert items == snapshot_copy
        second = validation_accounts.replay(items)
        assert first.history == second.history and len(second.history) == n + 1
        result = validation_review.review(second)
        assert len(result["cumulative"]["accounts"]) == 20
        refs = report.close_months(local.reports, items, result["months"])
        if sealed:
            assert refs == sealed
        sealed = refs
    assert len(sealed) == 1 and sealed[0]["month"] == day(0)[:7]
    assert len(items) == 13 and items == j.load(local.reports, SEED)


def test_only_persisted_milestones_advance_a_busy_review_before_peer_lookups(local, monkeypatch):
    items = start(local)
    events = []
    service = validation_live.Validation(local, SEED, None, None, events.append)
    original = service.status()["receipt"]
    service.busy = True
    service._progress(dict(stage="PREVIEW", day=day(1), receipt="x"))
    assert service.status()["receipt"] == original
    with pytest.raises(ValueError, match="unconfirmed"):
        service._progress(dict(stage="VALIDATION_CLOSE", day=day(1), receipt="x"))
    assert service.status()["receipt"] == original
    Clock.current = day(1) + "T20:15:00+08:00"
    closed = j.append(local.reports, SEED, items, "CLOSE", {}, settle(0))
    service._progress(dict(stage="VALIDATION_CLOSE", day=day(1), receipt=closed["sha"]))
    at_close = service.status()
    assert at_close["phase"] == "SIGNAL" and not at_close["registered"] and at_close["busy"]
    assert at_close["through"] == day(1) and at_close["receipt"] == closed["sha"]
    signal = j.append(
        local.reports, SEED, items, "SIGNAL", {}, snapshot(1) | dict(asOf=Clock.current)
    )
    service._progress(dict(stage="VALIDATION_SIGNAL", day=day(1), receipt=signal["sha"]))
    after = service.status()
    assert after["phase"] == "PEERS" and after["registered"] and after["busy"]
    assert after["receipt"] == signal["sha"]
    assert [e["stage"] for e in events] == ["PREVIEW", "VALIDATION_CLOSE", "VALIDATION_SIGNAL"]
    assert not after["opinions"]
    (local.reports / validation_live.diagnosis_opinions.GROUP).mkdir()
    assert service.status()["opinions"] and service.status()["receipt"] == signal["sha"]


def test_retry_only_unavailable_peer_evidence_within_preopening_window(local, monkeypatch):
    items = start(local)
    monkeypatch.setattr(validation_live, "datetime", Clock)
    callbacks = []

    class Worker:
        def __init__(self, target, args, daemon):
            self.invoke = lambda: target(*args)

        def start(self):
            callbacks.append(self.invoke)

    monkeypatch.setattr(validation_live, "Thread", Worker)
    outcomes = iter(["UNAVAILABLE", "CHECKED"])

    def retry(*a, **kw):
        state = next(outcomes)
        return dict(
            status="UNCHANGED",
            stage="LOAD",
            error=None,
            sha=state,
            day=day(0),
            peerReview=dict(status=state),
        )

    monkeypatch.setattr(cycle, "update", retry)
    monkeypatch.setattr(report, "build", lambda *a, **kw: {})
    record = dict(day=day(0), fresh=True, sha=SPACE)
    svc = validation_live.Validation(local, SEED, None, None, lambda e: None)
    svc.check(record)
    assert svc.status()["phase"] == "PEERS"
    callbacks.pop()()
    svc.check(record)
    assert not callbacks and svc.status()["completed"] == "UNAVAILABLE"
    Clock.current = day(0) + "T19:00:00+08:00"
    svc.check(record)
    callbacks.pop()()
    assert svc.status()["completed"] == "CHECKED"
    Clock.current = day(0) + "T20:00:00+08:00"
    svc.check(record)
    assert not callbacks
    # A restart cannot initiate an already expired supplementary screen.
    Clock.current = day(1) + "T09:15:00+08:00"
    validation_live.Validation(local, SEED, None, None, lambda e: None).check(record)
    assert not callbacks and items == j.load(local.reports, SEED)
