"""Cash conservation, no look-ahead, order expiry and immutable journal replays."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from ashare_decision_engine.data.providers import paper_prices as feeds
from ashare_decision_engine.features import diagnosis_confirmation
from ashare_decision_engine.features import paper_account as book
from ashare_decision_engine.interfaces import diagnosis_service
from ashare_decision_engine.orchestration import (
    diagnosis_market as dm,
)
from ashare_decision_engine.orchestration import (
    paper_quotes as quotes,
)
from ashare_decision_engine.reporting import diagnosis_center, paper_ledger
from test_public_research import layout as layout

SYM = "002236.SZ"
DAY = "2025-05-06"
BUNDLE = "1" * 64
SEED = "2" * 64


def at(day):
    return day + "T16:00:00+08:00"


INITIAL = dict(kind="CREATE", cash=10_000_000, day=DAY, bundle=BUNDLE, at=at(DAY))
ORDER = dict(
    kind="BUY",
    symbol=SYM,
    qty=100,
    name="测试",
    industry="制造",
    day=DAY,
    at=at(DAY),
    bundle=BUNDLE,
    prior=1000,
    liquidity=50_0000_0000,
    opinion="f" * 64,
    state="PAPER",
    note="测试",
)
BAR = dict(
    prior=1000,
    open=1000,
    close=1001,
    halt=False,
    ordinary=True,
    floor=900,
    ceiling=1100,
    liquidity=5_000_000_000,
)


def new():
    return book.step(None, INITIAL)[0]


def close(state, day="2025-05-07", bars=None):
    return book.step(
        state,
        dict(
            kind="CLOSE",
            at=at(day),
            day=day,
            previous=state["day"],
            bars={SYM: BAR} if bars is None else bars,
        ),
    )


def held(qty=100):
    return close(book.step(new(), {**ORDER, "qty": qty})[0])[0]


def test_buy_sell_cost_basis_cents_and_conservation():
    first = held(200)
    assert first["positions"][SYM]["basis"] == 200000 + 500 + 2 + 100
    sale = {**ORDER, "kind": "SELL", "day": first["day"], "at": at(first["day"]), "prior": 1001}
    s, _ = book.step(first, sale)
    final, out = close(s, "2025-05-08", {SYM: {**BAR, "prior": 1001, "open": 1050, "close": 1040}})
    fill = out["fills"][0]
    assert fill["cost"] == dict(commission=500, stamp=53, slip=53, transfer=1, total=607)
    assert final["realized"] == 105000 - 607 - 100301
    assert final["positions"][SYM]["basis"] == 100301
    assert out["mark"]["nav"] == 10000000 + final["realized"] + 104000 - 100301
    assert first["positions"][SYM]["qty"] == 200
    assert all(final[k] is False for k in book.PERMISSIONS)


@pytest.mark.parametrize(
    "change",
    [
        {"qty": 0},
        {"qty": True},
        {"qty": 10},
        {"qty": 2000},
        {"qty": 10000},
        {"state": "VETO"},
        {"state": "WAIT"},
        {"kind": "SELL"},
        {"opinion": None},
        {"liquidity": 10_000},
        {"at": DAY + "T09:15:00+08:00"},
        {"at": "2025-06-06T17:00:00+08:00"},
        {"day": "2025-05-07"},
    ],
)
def test_reject_ineligible_orders(change):
    with pytest.raises(book.Refused):
        book.step(new(), {**ORDER, **change})


@pytest.mark.parametrize(
    "change,why",
    [
        (dict(open=1100), "涨跌停"),
        (dict(halt=True), "停牌"),
        (dict(ordinary=False), "另核"),
        (dict(action={"ex": True}), "除权"),
    ],
)
def test_next_auction_only(change, why):
    s, _ = book.step(new(), ORDER)
    after, out = close(s, bars={SYM: {**BAR, **change}})
    assert not after["pending"] and not after["positions"] and out["mark"]["cash"] == s["initial"]
    assert why in out["fills"][0]["reason"]


def test_no_opening_price_lookahead_t1_or_duplicate():
    s, _ = book.step(new(), ORDER)
    with pytest.raises(book.Refused):
        book.step(s, ORDER)
    with pytest.raises(book.Refused):
        close(s, bars={SYM: {**BAR, "prior": 1010}})
    with pytest.raises(book.Refused):
        close(s, bars={})
    with pytest.raises(book.Refused):
        close(s, DAY)
    a, out = close(s)
    _, out2 = close(s, bars={SYM: {**BAR, "close": 940}})
    assert out2["fills"] == out["fills"]
    a["positions"][SYM]["lastBuy"] = "2025-05-08"
    sale = {**ORDER, "kind": "SELL", "at": at(a["day"]), "day": a["day"], "prior": 1001}
    with pytest.raises(book.Refused, match="当日买入"):
        close(book.step(a, sale)[0], "2025-05-08", {SYM: {**BAR, "prior": 1001}})
    s, _ = book.step(s, {**ORDER, "kind": "CANCEL"})
    assert not s["pending"]
    late, _ = book.step(new(), {**ORDER, "at": "2025-05-08T08:00:00+08:00"})
    with pytest.raises(book.Refused, match="截止"):
        close(late)


def test_competing_buys_rechecked_in_submission_order():
    s, _ = book.step(new(), {**ORDER, "qty": 1600})
    second = "600000.SH"
    s, _ = book.step(s, {**ORDER, "qty": 1600, "symbol": second})
    a, out = close(s, bars={SYM: BAR, second: BAR})
    assert list(a["positions"]) == [SYM]
    assert "行业" in out["fills"][1]["reason"]


def test_tax_gross_not_spendable_until_cash_arrives():
    state = held()
    d = "2025-05-08"
    act = dict(record=state["day"], pay="2025-05-09", cash="0.306", bonus="0.1", listing=d)
    b = {**BAR, "prior": 1001, "action": act, "close": 882}
    post, r = close(state, d, {SYM: b})
    assert post["positions"][SYM]["qty"] == 110
    assert r["mark"]["receivable"] == 3060 and post["cash"] == state["cash"]
    post2, r2 = close(post, "2025-05-09", {SYM: {**BAR, "prior": 882, "close": 882}})
    assert post2["cash"] - post["cash"] == 3060 and not post2["due"]
    assert r2["mark"]["nav"] == r["mark"]["nav"]
    for bad in [dict(bonus=".001"), dict(listing="2025-05-09"), dict(record=d)]:
        with pytest.raises(book.Refused):
            close(state, d, {SYM: {**b, "action": {**act, **bad}}})


def test_journal_roundtrip_atomic_conflict_damaged_tail(tmp_path):
    a = paper_ledger.read(tmp_path, SEED)
    other = paper_ledger.read(tmp_path, SEED)
    a.append(INITIAL, a.tip)
    with pytest.raises(book.Refused):
        other.append({**INITIAL, "cash": 1111111}, other.tip)
    with pytest.raises(book.Refused):
        a.append(ORDER, paper_ledger.GENESIS)
    a.append(ORDER, a.tip)
    a.append(
        dict(
            kind="CLOSE",
            day="2025-05-07",
            previous=DAY,
            bars={SYM: BAR},
            bundle=BUNDLE,
            at=at("2025-05-07"),
        ),
        a.tip,
    )
    review = paper_ledger.read(tmp_path, SEED).review()
    assert (
        review["tip"] == a.tip
        and review["months"][0]["fills"] == 1
        and review["months"][0]["fees"] == 551
    )
    p = sorted(a.directory.glob("*.json"))[-1]
    obj = json.loads(p.read_text())
    obj["state"]["cash"] += 1
    p.write_text(json.dumps(obj))
    with pytest.raises(book.Refused, match="校验"):
        paper_ledger.read(tmp_path, SEED)


def raw_market():
    today = "2025-05-07"
    panel = dm.Panel(BUNDLE, today, [DAY, today], [], at(today), {today: {SYM: ["9.65"]}}, {}, {})
    a = dict(cash="0.306", bonus="0", record=DAY, notice="2025-04-30", ex=today)
    values = dict(
        symbol=SYM,
        feeds={
            feeds.NATIVE: dict(
                quotes={
                    DAY: dict(ohlc=["10"] * 4, amount=1),
                    today: dict(
                        ohlc=["9.7", "9.8", "9.4", "9.65"],
                        pre="9.69",
                        amount="9650",
                        shares=1000,
                        halt=False,
                        risk=False,
                    ),
                },
                actions={today: dict(**a, pay=today, listing="")},
            ),
            feeds.ACTIONS: dict(actions={today: a}),
            "sina_day": dict(
                quotes={today: [9.7, 9.8, 9.4, 9.65]}, activity={today: [1000, None, False]}
            ),
            "tencent_day": dict(
                quotes={today: [9.7, 9.8, 9.4, 9.65]}, activity={today: [1000, 9650, True]}
            ),
        },
    )
    return panel, values


def test_price_reference_and_disagreements():
    panel, data = raw_market()
    b = quotes.bar(panel, data, DAY, panel.day)
    assert b["open"] == 970 and b["close"] == 965 and not b["ordinary"]
    for source in ("sina_day", "tencent_day", feeds.ACTIONS, feeds.NATIVE):
        item = deepcopy(data)
        del item["feeds"][source]
        with pytest.raises(book.Refused):
            quotes.bar(panel, item, DAY, panel.day)
    data["feeds"][feeds.ACTIONS]["actions"][panel.day]["cash"] = "0.31"
    with pytest.raises(book.Refused, match="交叉验证"):
        quotes.bar(panel, data, DAY, panel.day)
    panel.prices[panel.day][SYM][0] = "9.5"
    with pytest.raises(book.Refused, match="跨源"):
        quotes.bar(panel, data, DAY, panel.day)


def test_completed_turnover_only_exact_and_aligned():
    days = [f"2025-05-{k:02}" for k in range(1, 21)]
    c = dict(market=dict(days=days), rows={SYM: dict(last20=[10.0] * 20)})
    detail = dict(status="PARTIAL", symbol=SYM, days=days, trade_date=days[-1], bars={})
    ctx = dict(
        symbol=SYM,
        day=days[-1],
        sha=SEED,
        candles=dict(day=dict(bars=[[d, 10, 10, 10, 10] for d in days])),
        prices=dict(
            asOf=days[-1],
            amount20=dict(median=10, provisional=False),
            trades={d: dict(provisional=False, amount=10, source="baostock") for d in days},
        ),
    )
    d, log = diagnosis_confirmation.complete(c, SYM, detail, ctx)
    assert len(log["added"]) == len(d["bars"]) == 20 and detail["bars"] == {}
    ctx["prices"]["amount20"]["provisional"] = True
    assert diagnosis_confirmation.complete(c, SYM, detail, ctx)[1]["status"] == "PROVISIONAL"
    ctx["prices"]["amount20"]["provisional"] = False
    ctx["prices"]["trades"][days[0]]["source"] = "tencent_rounded"
    assert diagnosis_confirmation.complete(c, SYM, detail, ctx)[1]["status"] == "DISPUTED"
    detail["barConflicts"] = {days[2]: ["amount"]}
    assert diagnosis_confirmation.complete(c, SYM, detail, ctx)[0] == detail


def test_service_only_local_uses_no_client_prices_or_execution(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    data = diagnosis_center.compose(layout, sample=True)
    data.update(sample=False, workbench=dict(seed=SEED))
    data["center"].update(through=dm.last_cutoff(datetime.now(UTC)).isoformat(), observed=at(DAY))
    monkeypatch.setattr(diagnosis_service, "render", lambda *_args, **_kwargs: b"local")
    monkeypatch.setattr(diagnosis_service, "token_urlsafe", lambda _: "test-session")
    url = "http://127.0.0.1:8768"
    path = "/local/paper"
    with TestClient(
        diagnosis_service.create_center(layout, BUNDLE, data, port=8768, network=True), base_url=url
    ) as api:
        h = {"X-Research-Session": "test-session", "Origin": url}
        command = dict(kind="CREATE", cash=1000000, tip=paper_ledger.GENESIS)
        assert api.post(path, json=command).status_code == 403
        assert (
            api.post(path, json=command, headers={**h, "Origin": "http://example.com"}).status_code
            == 403
        )
        assert api.post(path, json={**command, "price": 1}, headers=h).status_code == 409
        assert (
            api.post(path, json={"kind": "NOTE", "note": "a" * 6000}, headers=h).status_code == 413
        )
        r = api.post(path, json=command, headers=h)
        assert r.status_code == 200 and r.json()["execution_authorized"] is False
        assert api.post(path, json=command, headers=h).status_code == 409
        sym = next(iter(data["center"]["rows"]))
        watch = dict(kind="WATCH", tip=r.json()["tip"], symbol=sym, note="复核经营现金流")
        viewed = api.post(path, json=watch, headers=h).json()
        assert viewed["state"]["watch"][sym]["note"] == watch["note"]
        assert api.post(path, json=dict(kind="VIEW"), headers=h).json()["tip"] == viewed["tip"]
        assert (
            api.post(
                path,
                json=dict(
                    kind="BUY", symbol=sym, qty=100, opinion="b" * 64, note="", tip=viewed["tip"]
                ),
                headers=h,
            ).status_code
            == 409
        )
        mark = api.post(path, json=dict(kind="SETTLE", tip=viewed["tip"]), headers=h)
        assert mark.json()["settlement"]["status"] == "CURRENT"
