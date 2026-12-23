"""Small deterministic opening tapes. No providers, real portfolio or model submissions."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from math import isclose

import pytest

from ashare_decision_engine.backtest import validation_accounts as accounts
from ashare_decision_engine.backtest import validation_metrics as metrics
from ashare_decision_engine.backtest import validation_plan as plan
from ashare_decision_engine.backtest import validation_review as review
from ashare_decision_engine.reporting import validation_report

DAY = "2025-01-29"
CODE = "600001.SH"


def day(n):
    return (date.fromisoformat(DAY) + timedelta(days=n)).isoformat()


def snapshot(
    n,
    *,
    reset=False,
    close=1000,
    enter=True,
    exit_=False,
    state="WAIT",
    target=0.5,
    volume=100_000_000,
    sym=CODE,
):
    detail = dict(
        state=state,
        eligible=state in {"WAIT", "WATCH", "PAPER"},
        close=close,
        meanAmount=volume,
        technical=dict(available=True, enter=enter, exit=exit_),
        headlineCount=1,
    )
    return dict(
        day=day(n),
        asOf=day(n) + "T18:00:00+08:00",
        nextSession=day(n + 1),
        formation="2024-12-31",
        reset=reset or n == 0,
        roster=[{"symbol": sym}],
        stocks={sym: detail},
        r6=dict(target=target, level=100, mean=108, volatility=0.21, weak=target != 1),
    )


def coverage(*, negative=False, missing=False, sym=CODE):
    return {
        sym: dict(
            status="MISSING" if missing else "OBSERVED",
            direction=None if missing else -1 if negative else 0,
            pause=negative,
            keys=[],
        )
    }


def bar(*, prior=1000, opening=1000, close=1000, action=None, **kwargs):
    return (
        dict(
            prior=prior,
            open=opening,
            close=close,
            ordinary=True,
            halt=False,
            floor=round(prior * 0.9),
            ceiling=round(prior * 1.1),
            action=action,
            meanAmount=100000000,
        )
        | kwargs
    )


def settle(n, *, news=None, tape=None):
    return {
        "day": day(n + 1),
        "asOf": day(n + 1) + "T19:00:00+08:00",
        "from": day(n),
        "sessions": [day(n + 1)],
        "bars": {day(n + 1): {CODE: bar()} if tape is None else tape},
        "news": coverage() if news is None else news,
    }


def test_opening_prices_never_change_frozen_sizing_and_no_target_reallocation():
    trial = accounts.Trial()
    trial.accept("SIGNAL", snapshot(0))
    before = deepcopy(trial)
    p = review.pending(trial, coverage())
    assert trial == before and not review.review(trial)["months"]
    assert len(p) == 20
    assert [x["illustrative"] for x in p if x["rule"] == "C"] == [0.2, 0.2]
    other = deepcopy(trial)
    trial.accept("CLOSE", settle(0))
    other.accept("CLOSE", settle(0, tape={CODE: bar(opening=1071)}))
    c, r = trial.books["C", 1], trial.books["R6", 1]
    assert c.trades[0]["requested"] == other.books["C", 1].trades[0]["requested"] == 2000
    assert r.trades[0]["filled"] == 1000
    assert c.daily[0]["nav"] == pytest.approx(100000 - 10 - 6.003)
    assert c.daily[0]["nav"] > trial.books["C", 2].daily[0]["nav"]
    assert c.daily[0]["nav"] > other.books["C", 1].daily[0]["nav"]
    assert trial.pending is None and len(trial.history) == 1
    assert trial.books["R6_NEWS", 1].daily == r.daily
    with pytest.raises(ValueError):
        trial.accept("CLOSE", settle(0))


def test_same_opening_for_missing_news_but_no_artificial_zero_news_premium():
    t = accounts.Trial()
    t.accept("SIGNAL", snapshot(0, enter=False))
    t.accept("CLOSE", settle(0, news=coverage(missing=True), tape={CODE: bar(close=890)}))
    assert t.books["C", 1].book.shares[CODE] == 2000
    assert t.books["C_TECH", 1].book.shares[CODE] == 0
    x = review.review(t)["cumulative"]
    assert x["coverage"]["eligible"] == 0 and x["coverage"]["flat"] == 0
    pairs = {(q["rule"], q["vs"]): q for q in x["pairs"]}
    assert pairs["C_TECH", "C"]["both"]
    for key in [("C_NEWS", "C"), ("C_TECH_NEWS", "C_TECH"), ("C_TECH_NEWS", "C")]:
        assert pairs[key]["status"] == "NO_NEWS" and pairs[key]["excess"] is None
    assert pairs["R6_TECH_NEWS", "R6_NEWS"]["both"]


def test_news_defers_only_three_opens_tech_still_required_and_common_veto_wins():
    t = accounts.Trial()
    for n in range(5):
        t.accept("SIGNAL", snapshot(n, enter=n != 3))
        t.accept("CLOSE", settle(n, news=coverage(negative=n == 0, missing=n != 0)))
    early = t.books["C", 1]
    news = t.books["C_NEWS", 1]
    both = t.books["C_TECH_NEWS", 1]
    assert [a.trades[0]["day"] for a in [early, news, both]] == [day(1), day(4), day(5)]
    assert [d["paused"] for d in news.daily] == [[CODE]] * 3 + [[], []]
    t.accept("SIGNAL", snapshot(5, state="VETO"))
    t.accept("CLOSE", settle(5, news=coverage(negative=True)))
    for a in t.books.values():
        assert a.trades[-1]["trigger"] == "COMMON_VETO" and not a.book.shares[CODE]
    window = review.review(t)["cumulative"]
    effect = next(e for e in window["pairs"] if e["rule"] == "C_NEWS")
    assert effect["status"] == "OBSERVED" and effect["excess"] is not None


def test_public_risk_and_technical_stops_pending_sells_and_t_plus_one():
    t = accounts.Trial()
    t.accept("SIGNAL", snapshot(0, state="UNVERIFIED"))
    t.accept("CLOSE", settle(0))
    assert not t.books["C", 1].trades
    t.accept("SIGNAL", snapshot(1))
    t.accept("CLOSE", settle(1))
    assert t.books["C", 1].trades[-1]["trigger"] == "RECHECK"
    t.accept("SIGNAL", snapshot(2, exit_=True, target=0.25))
    t.accept("CLOSE", settle(2, tape={CODE: bar(opening=900)}))
    t.accept("SIGNAL", snapshot(3, target=0.25))
    t.accept("CLOSE", settle(3))
    tech = t.books["C_TECH", 1]
    assert [o["reason"] for o in tech.trades] == ["ok", "price_limit", "ok"]
    assert [o["day"] for o in tech.trades] == [day(2), day(3), day(4)]
    assert not tech.book.shares[CODE]
    assert t.books["C_ENTER", 1].book.shares[CODE] == 2000
    assert t.books["R6", 1].book.shares[CODE] == 400
    assert t.books["R6", 1].trades[-1]["trigger"] == "RISK_CUT"


@pytest.mark.parametrize(
    ("patch", "why"),
    [
        ({"halt": True}, "suspended"),
        ({"ordinary": False}, "status"),
        ({"opening": 1100}, "price_limit"),
    ],
)
def test_opening_obstacles(patch, why):
    t = accounts.Trial()
    t.accept("SIGNAL", snapshot(0))
    t.accept("CLOSE", settle(0, tape={CODE: bar(**patch)}))
    assert {r.trades[0]["reason"] for r in t.books.values()} == {why}
    assert all(r.daily[0]["cash"] == 100000 for r in t.books.values())


def test_sealed_volume_partial_fill_and_corporate_entitlement():
    t = accounts.Trial()
    t.accept("SIGNAL", snapshot(0, volume=550000))
    t.accept("CLOSE", settle(0))
    account = t.books["C", 1]
    assert (account.trades[0]["filled"], account.trades[0]["reason"]) == (500, "partial")
    initial = account.daily[0]["nav"]
    event = dict(record=day(1), ex=day(2), pay=day(4), listing=day(3), cash="0.1", bonus="0.1")
    t.accept("SIGNAL", snapshot(1))
    t.accept("CLOSE", settle(1, tape={CODE: bar(action=event, opening=900, close=900)}))
    assert account.daily[-1]["nav"] == pytest.approx(initial)
    assert account.daily[-1]["claims"] == 50 and account.book.locked[CODE] == 50
    for n in (2, 3):
        t.accept("SIGNAL", snapshot(n, close=900))
        t.accept("CLOSE", settle(n, tape={CODE: bar(opening=900, prior=900, close=900)}))
    assert account.daily[-1]["claims"] == 0 and account.book.locked[CODE] == 0
    assert isclose(account.daily[-1]["nav"], initial)


def test_intervening_holds_and_month_end_are_immutable(tmp_path):
    t = accounts.Trial()
    t.accept("SIGNAL", snapshot(0))
    p = settle(0)
    p["sessions"] = [day(1), day(2), day(3)]
    p["day"] = day(3)
    p["bars"].update({day(2): {CODE: bar(close=940)}, day(3): {CODE: bar(prior=940, close=960)}})
    t.accept("CLOSE", p)
    jan, feb = review.review(t)["months"]
    assert jan["closed"] and jan["firstPartial"] and not jan["complete"]
    assert jan["coverage"]["skipped"] == [day(2)]
    assert feb["coverage"]["skipped"] == [day(3)]
    assert not feb["closed"] and feb["accounts"][0]["initial"] == jan["accounts"][0]["nav"]
    assert feb["accounts"][0]["drawdown"] == 0
    assert len(t.books["C", 1].trades) == 1
    items = [
        dict(seed="a" * 64, kind="SIGNAL", sha="b" * 64),
        dict(kind="CLOSE", data=p, sha="c" * 64),
    ]
    assert validation_report.close_months(tmp_path, items, [jan, feb], save=False) == []
    first = validation_report.close_months(tmp_path, items, [jan, feb])
    assert validation_report.close_months(tmp_path, items, [jan, feb], save=False) == first
    assert len(first) == 1 and first[0]["month"] == "2025-01"
    assert first == validation_report.close_months(tmp_path, items, [jan, feb])
    with pytest.raises(ValueError, match="changed"):
        validation_report.close_months(tmp_path, items, [dict(jan, complete=True), feb])
    assert first == validation_report.close_months(tmp_path, items, [jan])


def test_exits_prior_to_buys_and_missing_active_mark_is_rejected():
    t = accounts.Trial()
    t.accept("SIGNAL", snapshot(0))
    t.accept("CLOSE", settle(0))
    t.accept("SIGNAL", snapshot(1, reset=True, sym="600002.SH"))
    with pytest.raises(ValueError, match="uncovered"):
        t.accept("CLOSE", settle(1, tape={}, news=coverage(sym="600002.SH")))
    t.accept(
        "CLOSE", settle(1, tape={CODE: bar(), "600002.SH": bar()}, news=coverage(sym="600002.SH"))
    )
    assert [o["side"] for o in t.books["C", 1].trades][-2:] == ["SELL", "BUY"]
    assert t.books["C", 1].book.shares[CODE] == 0


def test_renewed_closes_do_not_resurrect_a_missing_signal():
    t = accounts.Trial()
    t.accept("SIGNAL", snapshot(0))
    t.accept("CLOSE", settle(0))
    t.accept("CLOSE", settle(1, news={}))
    assert t.history[-1]["signal"] is None
    with pytest.raises(ValueError, match="prior close"):
        t.accept("CLOSE", settle(2, news={}, tape={CODE: bar(prior=1100)}))


def test_month_carry_in_and_daily_peak_instead_of_monthly_minima():
    rows = [
        dict(
            day=day(i),
            nav=v,
            cash=0,
            traded=0,
            slip=0,
            fees=0,
            names=1,
            blocked_orders=0,
            fills=0,
            stale=0,
        )
        for i, v in enumerate([80, 100, 120, 90, 95], 1)
    ]
    a, b = metrics.monthly(rows, 100)
    assert a["net"] == 0 and a["drawdown"] == pytest.approx(-0.2)
    assert b["initial"] == 100 and b["drawdown"] == b["inception_dd"] == -0.25
    assert b["net"] == pytest.approx(-0.05)
    with pytest.raises(ValueError):
        metrics.contrast(a, b)
    with pytest.raises(ValueError):
        metrics.monthly(rows[::-1], 100)
    with pytest.raises(ValueError):
        accounts.Ledger("OTHER", 1)
    assert len(plan.ARMS) == 10


def test_monthly_drawdown_dates_fees_and_unexposed_days():
    t = accounts.Trial()
    t.accept("SIGNAL", snapshot(0, enter=False))
    t.accept("CLOSE", settle(0, tape={CODE: bar(close=920)}))
    t.accept("SIGNAL", snapshot(1, close=920, enter=False))
    t.accept("CLOSE", settle(1, tape={CODE: bar(prior=920, close=1090)}))
    month = review.review(t)["months"][0]
    a = next(a for a in month["accounts"] if a["rule"] == "C" and a["cost"] == 1)
    p = next(p for p in month["pairs"] if p["rule"] == "C_TECH" and p["cost"] == 1)
    assert a["worst"]["peak"] is None
    assert a["worst"]["trough"] == day(1) and a["worst"]["recovered"] == day(2)
    assert p["best"]["day"] == day(1) and p["worst"]["day"] == day(2)
    assert p["best"]["contribution"] + p["worst"]["contribution"] == pytest.approx(p["excess"])
    assert p["costEffect"] == a["costShare"]
    assert p["beforeCosts"] + p["costEffect"] == pytest.approx(p["excess"])
    assert p["less_exposure"] == pytest.approx(a["exposure"])
    assert not p["both"] and p["relief"] > 0 and p["excess"] < 0


def test_event_horizons_survive_rolling_window_and_revised_performance_is_not_cherry_picked():
    case = dict(
        opinion="analysis",
        symbol=CODE,
        receipt="real",
        events={"positive": 1},
        observed=day(0),
        day=day(0),
    )

    def event(x):
        return case | dict(
            outcomes=[
                dict(sessions=3, status="OBSERVED", change=x)
                if x is not None
                else dict(sessions=3, status="PENDING")
            ]
        )

    rows = [
        [event(None)],
        [event(0.02)],
        [event(0.4)],
        [dict(case, outcomes=[dict(sessions=3, status="OUTSIDE_WINDOW")])],
    ]
    assert validation_report.merge_examples(rows) == [event(0.02)]
    with pytest.raises(ValueError, match="identity"):
        validation_report.merge_examples([[event(0.02)], [event(0.2) | dict(receipt="another")]])
