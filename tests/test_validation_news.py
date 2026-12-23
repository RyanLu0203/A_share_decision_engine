"""News selection is first-seen, non-retroactive and independent from security signals."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest

from ashare_decision_engine.features import validation_events as events
from ashare_decision_engine.reporting import validation_news as news
from test_validation_accounts import CODE, day, snapshot

AT = datetime.fromisoformat("2025-01-30T18:00:00+08:00")
START = "2025-01-29T18:00:00+08:00"


def facts():
    signal = snapshot(0) | dict(panel="P", newsSince="2025-01-27")
    record = dict(
        symbol=CODE,
        sha="opinion",
        observed=START,
        day=day(0),
        month="2024-12-31",
        panel="P",
        eventReceipt="event",
        eventLabels=["负向"],
        result=dict(state="WAIT", newsWeight=0),
    )
    event = dict(
        references=[1], source="公告索引", label="负向", novelty="新增披露", importance="可能重大"
    )
    model = dict(symbol=CODE, completed=START, model="test", sha="event", groups=[event], weight=0)
    articles = [dict(title="业绩预告修正", url="https://example.org/1", time="2025-01-28")]
    return signal, record, model, articles


def test_first_same_session_model_beats_later_more_favorable_analysis():
    s, r, _, _ = facts()
    second = r | dict(observed="2025-01-30T09:14:59+08:00", sha="early")
    late = r | dict(observed="2025-01-30T09:15:00+08:00")
    bad = [
        r | patch
        for patch in (
            dict(symbol="X"),
            dict(day=day(1)),
            dict(panel="another"),
            dict(month="2024-11-29"),
            dict(eventReceipt=None),
            dict(observed="2025-01-29T15:29:00+08:00"),
        )
    ]
    assert events.candidates([*bad, late], s, day(1), AT) == {}
    assert events.candidates([late, second], s, day(1), AT) == {CODE: "early"}
    assert events.candidates([second, late, r, r], s, day(1), AT) == {CODE: r["sha"]}
    assert not events.candidates(
        [r], s, day(1), datetime.fromisoformat("2025-01-29T17:30:00+08:00")
    )


@pytest.mark.parametrize(
    ("field", "new", "status"),
    [
        ("novelty", "背景", "INELIGIBLE"),
        ("importance", "一般线索", "OBSERVED"),
        ("novelty", "进展", "OBSERVED"),
        ("label", "正向", "OBSERVED"),
        ("label", "中性", "OBSERVED"),
        ("label", "不确定", "INELIGIBLE"),
        ("source", "来源待核", "OBSERVED"),
    ],
)
def test_a_pause_requires_all_materiality_source_and_direction_predicates(field, new, status):
    args = facts()
    args[2]["groups"][0][field] = new
    if field == "label":
        args[1]["eventLabels"] = [new]
    result = events.evaluate(*args, set())
    assert not result["pause"] and result["status"] == status


def test_repeated_articles_cross_provider_old_headlines_future_and_promotions():
    s, r, m, articles = facts()
    row = events.evaluate(s, r, m, articles, set())
    assert row["direction"] == -1 and row["pause"]
    previous = set(row["keys"])
    assert events.evaluate(s, r, m, articles, previous)["status"] == "REPEATED"
    m["sha"] = r["eventReceipt"] = "new"
    other = [articles[0] | dict(title=" 业绩 预告修正\uff01", url="https://example.org/2")]
    duplicate = events.evaluate(s, r, m, other, previous)
    assert not duplicate["pause"] and duplicate["events"][0]["status"] == "REPEATED"
    for stamp in ("2024-11-01", "2025-01-26"):
        assert (
            events.evaluate(s, r, m, [other[0] | dict(time=stamp)], set())["status"] == "INELIGIBLE"
        )
    with pytest.raises(ValueError, match="future"):
        events.evaluate(s, r, m, [other[0] | dict(time=day(1))], set())
    assert (
        events.evaluate(s, r, m | dict(completed="2025-01-29T14:59:00+08:00"), articles, set())[
            "status"
        ]
        == "STALE"
    )
    for k, v in (("weight", 0.2), ("symbol", "ABC"), ("completed", "2025-01-30T08:00:00+08:00")):
        with pytest.raises(ValueError):
            events.evaluate(s, r, m | {k: v}, articles, set())
    bad = deepcopy(r)
    bad["result"]["state"] = "VETO"
    assert not events.evaluate(s, bad, m, articles, set())["pause"]


def test_no_data_is_not_assumed_neutral_and_unissued_opinions_rejected(monkeypatch):
    s, r, m, articles = facts()
    assert not news.eligible(None, None, day(1), AT)
    assert news.evidence(None, None, day(1), AT, {}, set()) == {}
    assert news.evidence(None, s, day(1), AT, {}, set())[CODE]["direction"] is None
    s["stocks"][CODE]["headlineCount"] = 0
    assert news.evidence(None, s, day(1), AT, {}, set())[CODE]["status"] == "NO_HEADLINES"
    with pytest.raises(ValueError):
        news.evidence(None, None, day(1), AT, {CODE: r["sha"]}, set())
    monkeypatch.setattr(news, "_verified", lambda *a: (r, m, dict(items=articles)))
    assert news.evidence(None, s, day(1), AT, {CODE: r["sha"]}, set())[CODE]["pause"]
    with pytest.raises(ValueError):
        news.evidence(None, s, day(1), AT, {CODE: "different"}, set())
    with pytest.raises(ValueError):
        news.evidence(None, s, day(1), AT, {"000001.SZ": r["sha"]}, set())


def test_forward_observation_matures_only_after_a_complete_window():
    panel = SimpleNamespace(
        days=[day(i) for i in range(6)],
        prices={day(i): {CODE: [100, 1]} for i in range(6)},
        observed=AT.isoformat(),
    )
    results = news._outcomes(CODE, START, panel)
    assert [r["sessions"] for r in results] == [3, 5, 10, 20]
    assert results[0]["start"] == day(1) and results[0]["end"] == day(4)
    assert results[0]["change"] == pytest.approx(1.01**3 - 1)
    assert results[1]["status"] == "PENDING"
    panel.prices[day(3)] = {}
    assert news._outcomes(CODE, START, panel)[0]["status"] == "INCOMPLETE"
    assert news._outcomes(CODE, "2024-12-31T23:30:00+08:00", panel)[0]["status"] == "OUTSIDE_WINDOW"


def test_historical_pair_set_stays_fixed_after_signal_day_and_first_outcome_survives():
    def pair(when, left, right, status="PENDING", d=0):
        return dict(
            date=when,
            higher={"opinion": left},
            lower={"opinion": right},
            outcomes={str(h): dict(status=status, differenceBps=d) for h in (3, 5, 10, 20)},
        )

    def audit(n, pairs):
        return dict(lastSession=day(n), asOf=day(n), pairs=pairs)

    rows = [
        audit(0, [pair(day(0), "a", "z")]),
        audit(1, [pair(day(0), "a", "b"), pair(day(0), "d", "c")]),
        audit(3, [pair(day(0), "a", "z", "OBSERVED", 75), pair(day(2), "e", "f")]),
        audit(
            30,
            [
                pair(day(0), "a", "b", "OBSERVED", 30),
                pair(day(0), "d", "c", "OBSERVED", 10),
                pair(day(2), "e", "f", "OBSERVED", -30),
            ],
        ),
        audit(
            80, [pair(day(0), "a", "b", "OUTSIDE_WINDOW"), pair(day(0), "d", "c", "OBSERVED", 90)]
        ),
    ]
    assert not news.paired_history(rows[:1])["pairs"]
    summary = news.paired_history(rows)
    assert len(summary["pairs"]) == 3
    for r in summary["horizons"]:
        assert r["meanDailyDifferenceBps"] == -5
        assert r["signalDates"] == 2 and r["observed"] == 3 and not r["outsideWindow"]
    with pytest.raises(ValueError, match="unordered"):
        news.paired_history(rows[::-1])


def test_case_market_reference_cannot_replace_the_first_series_or_mature_pending_data():
    from ashare_decision_engine.reporting.validation_report import market_context

    def tape(n, value):
        return dict(
            kind="SIGNAL",
            asOf=day(n),
            inputs=dict(index=str(n)),
            data=dict(
                day=day(n), r6=dict(tail=[[day(k), value if k == 4 else 100] for k in range(n + 1)])
            ),
        )

    observed = dict(sessions=3, status="OBSERVED", start=day(1), end=day(4), change=-0.01)
    pending = dict(sessions=5, status="PENDING")
    # Equal endpoints with an inconsistent trading-day count cannot be compared.
    cases = [dict(outcomes=[observed, dict(observed, sessions=5), pending])]
    result = market_context(cases, [tape(3, 50), dict(kind="CLOSE"), tape(4, 95), tape(5, 105)])
    a, b, c = result[0]["outcomes"]
    assert a["market"]["index"] == "4" and a["market"]["series"] == "H00906"
    assert a["market"]["change"] == pytest.approx(-0.05) and a["market"][
        "difference"
    ] == pytest.approx(0.04)
    assert "market" not in b and c == pending and "market" not in observed
    with pytest.raises(ValueError, match="mark"):
        market_context(cases, [tape(4, 0)])
    row = tape(4, 95)
    row["data"]["r6"]["tail"].reverse()
    with pytest.raises(ValueError, match="misdated"):
        market_context(cases, [row])
