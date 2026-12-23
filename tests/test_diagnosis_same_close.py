"""Same-close fallback must never hide revised prices, new documents, or a field conflict."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from ashare_decision_engine.data.providers.diagnosis_history import SOURCE
from ashare_decision_engine.orchestration import diagnosis_context as intake
from ashare_decision_engine.orchestration import diagnosis_daily as daily
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.orchestration import diagnosis_recheck as late
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_diagnosis_research import END, OBS, SYM, real
from test_public_research import layout as layout
from test_public_research import obs


def context(layout, monkeypatch, data, *, loss=None, revision=None):
    def race(providers, *a, **kw):
        for name in providers:
            if name == SOURCE:
                if loss:
                    yield obs(name, error=loss)
                else:
                    yield obs(
                        name,
                        {
                            "observations": json.dumps([["2020-01-02", 1]]),
                            "extra": json.dumps([[END, 11, 13, 10, 12, 11, 100, 1150]]),
                        },
                    )
            elif name in OBS:
                vals = deepcopy(OBS[name])
                extra = {}
                if name.endswith("_day"):
                    shares = 101 if revision == "volume" and name == "sina_day" else 100
                    if revision == "ohlc" and name == "tencent_day":
                        vals[-1][1] += 1
                    extra = {
                        "extra": json.dumps(
                            [[END, shares, 1150 if name == "tencent_day" else None, False]]
                        )
                    }
                yield obs(name, {"observations": json.dumps(vals), **extra})
            elif name == "sina_news":
                yield obs(name, {"observations": json.dumps([["fresh" if loss else "old"]])})
            else:
                yield obs(name, error="TIMEOUT")

    monkeypatch.setattr(intake, "race_quotes", race)
    return list(intake.collect_context(layout, data, SYM))[-1]["receipt"]


def panel(layout, stamp, days):
    return save_receipt(
        layout.reports, market.PANELS, dict(days=days, tag=stamp, policy_use_authorized=False)
    ).stem


def test_native_history_and_fresh_news_replay_separately(layout, monkeypatch):
    layout.reports.mkdir(parents=True)
    data = real()
    c = data["center"]
    c["panel"] = panel(layout, 1, [END])
    orig = context(layout, monkeypatch, data)
    c["panel"] = panel(layout, 2, [END])
    latest = context(layout, monkeypatch, data, loss="TIMEOUT")
    digest = intake.recover_history(layout, data, SYM, orig, latest)
    receipt = intake.load_context(layout, data, SYM, digest)
    assert receipt["observations"]["sina_news"] == [["fresh"]]
    assert receipt["extra"][SOURCE][-1][-1] == 1150
    attempts = [a for a in receipt["attempts"] if a["provider"] == SOURCE]
    assert attempts[0]["error"] == "TIMEOUT" and attempts[1]["recoveredFrom"] == orig
    assert intake.recover_history(layout, data, SYM, digest, latest) == digest
    proof = read_report(layout.reports, intake.GROUP, digest)
    for invalid in (
        dict(symbol="002000.SZ"),
        dict(day="2025-01-03"),
        dict(actionable=True),
        dict(history=latest),
        dict(updated=orig),
    ):
        bad = save_receipt(layout.reports, intake.GROUP, proof | invalid)
        with pytest.raises(ValueError):
            intake.load_context(layout, data, SYM, bad.stem)
    c["panel"] = panel(layout, 3, ["2025-01-02", END])
    different = context(layout, monkeypatch, data, loss="TIMEOUT")
    with pytest.raises(ValueError, match="different market sessions"):
        intake.recover_history(layout, data, SYM, orig, different)


@pytest.mark.parametrize(
    ("loss", "revision"),
    [(None, None), ("INVALID_RESPONSE", None), ("TIMEOUT", "ohlc"), ("TIMEOUT", "volume")],
)
def test_revision_or_a_success_blocks_fallback(layout, monkeypatch, loss, revision):
    layout.reports.mkdir(parents=True)
    data = real()
    orig = context(layout, monkeypatch, data)
    latest = context(layout, monkeypatch, data, loss=loss, revision=revision)
    assert intake.recover_history(layout, data, SYM, orig, latest) is None


def reviews():
    before = dict(
        symbol=SYM,
        trade_date=END,
        days=[str(i) for i in range(20)],
        disclosures=[],
        flow={},
        status="PARTIAL",
        bars={str(i): {} for i in range(20)},
        sha="previous",
        conflicts={},
        withheld=[],
        fields=dict(
            close_cny=dict(value="11.000", support=["a", "b"]), pe_ttm=dict(value="14.123456")
        ),
        margin={END: dict(values={}, error="NO_RECORD")},
        attempts=[dict(provider="baostock", error=None)],
    )
    latest = deepcopy(before)
    latest.update(sha="failed", bars={}, attempts=[dict(provider="baostock", error="TIMEOUT")])
    latest["fields"]["pe_ttm"]["value"] = "14.1234562"
    return before, latest


@pytest.mark.parametrize(
    "failure",
    [
        dict(disclosures=["new"]),
        dict(conflicts={"close": 1}),
        dict(days=["new"]),
        dict(fields=dict(close_cny=dict(value="10", support=["a", "b"]))),
        dict(flow={"new": 1}),
        dict(attempts=[dict(provider="baostock", error="INVALID_VALUES")]),
        dict(attempts=[dict(provider="baostock", error=None)]),
        dict(barConflicts={"2025-01-21": ["low"]}),
        dict(margin={END: dict(values={"new": "3"}, error=None)}),
        dict(fields={}),
        dict(bars={"day": {}}),
    ],
)
def test_partial_reviews_never_hide_changes(failure):
    old, new = reviews()
    assert late.keep_detail(old, new)
    assert not late.keep_detail(old, new | failure)


def test_restore_only_missing_components_and_preserve_attempts(layout, monkeypatch):
    before, after = reviews()
    base = dict(
        through=END,
        market=dict(days=[END]),
        details={SYM: before},
        research={SYM: dict(sha="good", prices=dict(coverage=250))},
    )
    fresh = {
        "center": base
        | dict(details={SYM: after}, research={SYM: dict(sha="timeout", prices=dict(coverage=0))})
    }
    monkeypatch.setattr(
        daily, "inputs", lambda d: dict(reviews=["failed", "other"], contexts=["timeout"])
    )
    monkeypatch.setattr(daily, "recover_history", lambda *a: "linked")
    monkeypatch.setattr(daily, "compose", lambda *a, **kw: kw)
    run = {}
    events = []
    assert daily._preserve_close(layout, base, fresh, run, events.append) == dict(
        reviews=["other", "previous"], contexts=["linked"]
    )
    assert run["recoveredSameDay"] == dict(
        reviews={"failed": "previous"}, contexts={"timeout": "linked"}
    )
    assert [r["attempt"] for r in events] == ["failed", "timeout"]
    assert (
        daily._preserve_close(layout, base | dict(through="2025-01-20"), fresh, {}, events.append)
        is fresh
    )
