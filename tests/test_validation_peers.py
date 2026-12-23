"""Peer leads are causal, isolated, and never enough for event attribution."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from ashare_decision_engine.features import validation_peers as peers
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import validation_peers as records
from ashare_decision_engine.reporting import validation_controls as controls
from ashare_decision_engine.reporting.diagnosis_evidence import save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes

DAY = "2023-01-04"
AT = datetime.fromisoformat("2023-01-04T19:00:00+08:00")
UNTIL = "2023-01-05T09:15:00+08:00"


def gate(sym, **changes):
    return (
        dict(
            symbol=sym,
            day=DAY,
            industry="C36",
            state="WAIT",
            baseline="WAIT",
            value=78.0,
            timing=51.0,
            panel="P",
            headlines=1,
            context="c",
            quant="q",
            detail="d",
        )
        | changes
    )


def base():
    return dict(
        day=DAY,
        nextSession="2023-01-05",
        formation="2022-12-30",
        panel="P",
        stocks={"A": gate("A")},
        roster=[dict(symbol="A", name="Anchor", industry="C36")],
    )


def screen(symbol, **changes):
    return (
        dict(
            symbol=symbol, industry="C36", value=78.0, low=41.0, high=63.0, watch=False, name=symbol
        )
        | changes
    )


def test_rank_is_blind_to_events_and_returns_and_deterministic(monkeypatch):
    data = dict(
        date="2022-12-30",
        stocks=[
            screen("A"),
            screen("C", value=79.0),
            screen("B", value=79.0),
            screen("D", industry="C37"),
            screen("E", value=84.0),
            screen("F", watch=True),
            screen("G", value=83.0),
            screen("H", low=58.0),
            screen("I", high=45.0),
        ],
        center=dict(panel="P", market={"day": DAY}),
    )
    monkeypatch.setattr(peers, "_screen", lambda data, x: x)
    initial = peers.shortlist(data, base())
    assert initial[0]["eligible"] == 3
    assert [c["symbol"] for c in initial[0]["candidates"]] == ["B", "C"]
    data["stocks"].reverse()
    data["center"].update(opinions={"B": "disagree"}, research={"B": {"model": "favorable"}})
    assert initial == peers.shortlist(data, base())
    assert not peers.shortlist(data, base() | dict(stocks={"A": gate("A", state="VETO")}))[0][
        "candidates"
    ]
    with pytest.raises(ValueError):
        peers.shortlist(data, base() | dict(panel="other"))
    data["stocks"].append(screen("B"))
    with pytest.raises(ValueError):
        peers.shortlist(data, base())


def test_common_screen_uses_only_shared_terms_and_financial_gate(monkeypatch):
    report = dict(
        value={"score": 75},
        timing=dict(known=70, low=41, high=63),
        gaps=["尚未完成单股多源核对"],
        veto=[],
        waiting=[],
        state="UNVERIFIED",
        dailyC=True,
        monthlyC=True,
    )

    def evaluate(*args):
        assert args[-1] is None
        return report

    monkeypatch.setattr(peers, "evaluate", evaluate)
    data = dict(center=dict(rows={"B": {}}, sectors={"C36": {}}, market={}), date=DAY)
    stock = dict(id="B", status="PASS", name="B", industry="C36")
    assert peers._screen(data, stock) is None
    data["center"]["quarterly"] = dict(rows={"B": dict(issues=[], points=[], complete=True)})
    assert not peers._screen(data, stock)["watch"]
    assert peers._screen(data, stock | dict(status="FAIL")) is None
    report["dailyC"] = False
    assert peers._screen(data, stock)["watch"]
    report["timing"]["known"] = 90
    assert peers._screen(data, stock) is None
    report["timing"]["known"] = 70
    report["gaps"].append("unverified")
    assert peers._screen(data, stock) is None


def test_no_replacement_after_direction_or_a_changing_risk_state():
    for changes, status in [
        (dict(value=73, timing=56), "COMPARABLE"),
        (dict(value=72.999), "SCORES"),
        (dict(baseline="PAPER"), "STATE"),
        (dict(timing=None), "RISK"),
        (dict(timing=float("nan")), "RISK"),
        (dict(state="VETO"), "RISK"),
        (dict(headlines=0), "NO_TITLES"),
    ]:
        assert peers.compare(gate("A"), gate("B", **changes))["status"] == status
    for changes in (dict(industry="C37"), dict(panel="revised"), dict(day="2023-01-05")):
        with pytest.raises(ValueError):
            peers.compare(gate("A"), gate("B", **changes))
    with pytest.raises(ValueError):
        peers.compare(gate("A"), gate("A"))


def study():
    return dict(
        signal="a" * 64,
        version=peers.VERSION,
        day=DAY,
        panel="P",
        sha="key",
        until=UNTIL,
        asOf=AT.isoformat(),
        newsWeight=0,
        plans=[{"eligible": 9}],
        checks=[dict(anchor=gate("A"), peer=gate(sym), status="COMPARABLE") for sym in ("B", "C")],
        **PERMISSIONS,
    )


def opinion(symbol, n=5, **changes):
    return (
        dict(
            symbol=symbol,
            observed=(AT + timedelta(minutes=n)).isoformat(),
            panel="P",
            sha=symbol + str(n),
            eventReceipt="model-" + symbol,
            day=DAY,
        )
        | changes
    )


def test_two_labels_cannot_approve_a_match_and_the_same_anchor_is_not_counted_twice():
    saved = [
        opinion("A"),
        opinion("B"),
        opinion("C"),
        opinion("A", 7),
        opinion("B", 1, eventReceipt=None),
        opinion("D", 90),
    ]
    now = AT + timedelta(hours=1)
    first = controls._first(saved, now)
    assert len(first) == 3 and first["A", DAY]["sha"] == "A5"
    signal = controls._status(study(), first, set(), now)
    assert signal["open"] and signal["independentCap"] == 1 and signal["submitted"] == 2
    assert signal["matched"] == 0
    paired = controls._status(study(), first, {frozenset(["A5", "B5"])}, now)
    assert paired["matched"] == 1
    assert paired["checks"][0]["matched"] and not paired["checks"][1]["matched"]
    with pytest.raises(ValueError, match="reused"):
        controls._status(study(), first, {frozenset(["A5", "B5"]), frozenset(["A5", "C5"])}, now)


def test_earlier_different_scope_and_late_submission_do_not_enter_prospective_subset():
    end = datetime.fromisoformat(UNTIL)
    for value in (opinion("A", -1), opinion("A", panel="revised"), opinion("A", observed=UNTIL)):
        first = controls._first([value, opinion("B")], end)
        found = controls._status(study(), first, {frozenset([value["sha"], "B5"])}, end)
        assert not found["open"] and not found["matched"] and not found["submitted"]


def entry():
    return dict(
        kind="SIGNAL",
        data=base(),
        sha="a" * 64,
        seed="s",
        asOf=(AT - timedelta(minutes=10)).isoformat(),
        inputs=dict(workspace="w", inputs={}, orders={}),
    )


def test_month_uses_the_following_session_and_preserves_missing_screens(monkeypatch):
    item = entry()
    close = dict(kind="CLOSE", data={"from": DAY, "sessions": ["2023-01-05", "2023-01-06"]})

    def load(*args, **kwargs):
        assert kwargs["verify"]
        return study()

    monkeypatch.setattr(records, "load", load)
    monkeypatch.setattr(controls.diagnosis_opinions, "history", lambda _: [])
    result = controls.track(None, [item, close], dict(pairs=[]), AT, verify=True)
    assert result["days"][0]["day"] == "2023-01-05" and result["days"][0]["matched"] == 0
    monkeypatch.setattr(records, "load", lambda *args, **kwargs: None)
    missing = controls.track(None, [item, close], dict(pairs=[]), AT, verify=True)
    assert missing["days"][0]["matched"] is None


def test_peer_supplement_is_not_recreated_after_deadline_and_offline_replay_checks_it(
    tmp_path, monkeypatch
):
    layout = SimpleNamespace(reports=tmp_path)
    item = entry()
    assert records.acquire(layout, {}, item, pytest.fail) is None
    original = study()
    original.pop("sha")
    original["inputs"] = {}
    key = save_receipt(tmp_path, records.GROUP, original).stem
    path = records._path(tmp_path, item)
    path.parent.mkdir()
    path.write_bytes(canonical_json_bytes(dict(sha=key)))
    assert records.load(layout, item)["sha"] == key
    assert records.acquire(layout, {}, item, pytest.fail) == key
    monkeypatch.setattr(records.diagnosis_workbench, "compose", lambda *a: {})
    monkeypatch.setattr(records, "_derive", lambda *a: original)
    assert records.load(layout, item, verify=True)["sha"] == key
    monkeypatch.setattr(records, "_derive", lambda *a: original | dict(checks=[]))
    with pytest.raises(ValueError, match="peer replay"):
        records.load(layout, item, verify=True)
    with pytest.raises(ValueError):
        records.load(layout, item | dict(kind="CLOSE"))
    with pytest.raises(ValueError, match="unrelated"):
        records.load(layout, item | dict(data=base() | dict(panel="other")))
    prev = original | dict(asOf=UNTIL)
    path.write_bytes(
        canonical_json_bytes(dict(sha=save_receipt(tmp_path, records.GROUP, prev).stem))
    )
    with pytest.raises(ValueError, match="unrelated"):
        records.load(layout, item)


def test_anchor_snapshot_is_fixed_independently_of_peer_research(monkeypatch):
    item = entry()
    fixture = dict(workbench=dict(sha="w"))
    layout = SimpleNamespace(reports=None)
    monkeypatch.setattr(records, "load_panel", lambda *args: None)
    monkeypatch.setattr(records.validation_inputs, "_stocks", lambda *args: fixture)
    monkeypatch.setattr(
        peers, "shortlist", lambda *args: [dict(anchor="A", candidates=[dict(symbol="B")])]
    )
    monkeypatch.setattr(records, "_read", lambda _l, _d, k, _t: gate(k))
    got = records._derive(layout, fixture, item, {"inputs": {}}, AT)
    assert got["checks"][0]["status"] == "COMPARABLE" and got["newsWeight"] == 0
    for at in (datetime.fromisoformat(UNTIL), AT - timedelta(minutes=11)):
        with pytest.raises(ValueError, match="clock"):
            records._derive(layout, fixture, item, {"inputs": {}}, at)
    monkeypatch.setattr(records, "_read", lambda _l, _d, k, _t: gate(k, quant="changed"))
    with pytest.raises(ValueError, match="anchor"):
        records._derive(layout, fixture, item, {"inputs": {}}, AT)
    item["inputs"]["inputs"] = {"contexts": ["a"]}
    with pytest.raises(ValueError, match="anchor evidence"):
        records._derive(layout, fixture, item, {"inputs": {}}, AT)
