"""Dated receipts for the order-size proxy. No live requests or fabricated cash."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from ashare_decision_engine.data.providers import order_history as feed
from ashare_decision_engine.orchestration import diagnosis_orders as orders
from ashare_decision_engine.orchestration import diagnosis_recheck as late
from ashare_decision_engine.reporting.diagnosis_dossier import bind_for_replay
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_public_research import layout as layout

SYM = "002236.SZ"
DAYS = ["2025-01-" + d for d in ("02", "03", "06", "07", "08")]


def packet():
    rows = [day + ",10,-15,4,2,8,1,-2,1,0.2,0.8,14.31,1,0,0" for day in DAYS]
    return dict(rc=0, data=dict(market=0, code=SYM[:6], klines=rows))


def center():
    detail = dict(
        days=DAYS,
        symbol=SYM,
        flow={},
        fields={"close_cny": {"support": ["a", "b"]}},
        disclosures=[],
        bars={d: dict(close_cny="14.31", amount_cny="1000") for d in DAYS},
    )
    return dict(
        sources=[],
        details={SYM: detail},
        reports={SYM: dict(activity=dict(marginChange=0))},
        research={SYM: dict(prices=dict(amount20={"median": 1000}, coverage=61))},
        market=dict(days=DAYS),
        rows={SYM: dict(last20=[14.31] * 5)},
    )


def test_whole_window_identity_cache_retry_and_replay(layout, monkeypatch):
    root = layout.reports
    root.mkdir(parents=True)
    c = center()
    notes = []
    assert late.missing(c, late_only=True) == {SYM + "/orders"}
    assert not orders.resolve(root, c, False, notes.append)
    packets = [None, packet()]

    def request(provider, params, *, referer):
        assert provider == feed.LABEL and params["secid"] == "0.002236"
        assert params["fields2"] == feed.COLUMNS and referer == feed.page(SYM)
        if not (p := packets.pop(0)):
            raise ValueError("offline")
        return p

    monkeypatch.setattr(feed.source, "_get", request)
    first = orders.resolve(root, c, True, notes.append)[SYM]
    assert notes[-1]["source"]["error"]
    assert orders.resolve(root, c, False, notes.append)[SYM] == first
    second = orders.resolve(root, c, True, notes.append)[SYM]
    assert first != second and not notes[-1]["reused"]
    assert orders.resolve(root, c, True, notes.append)[SYM] == second and notes[-1]["reused"]
    result = orders.load(root, SYM, DAYS, second)
    detail = c["details"][SYM]
    projected, log = orders.apply(c, SYM, detail, result)
    assert not detail["flow"] and log["status"] == "CONFIRMED"
    assert projected["flow"][DAYS[0]]["main_net_cny"] == "10"
    assert orders.apply(c, SYM, projected, result)[1]["status"] == "MATCH"
    prior = dict(dossier={"enterprise": None}, symbol=SYM, confirmation={"orders": log})
    assert bind_for_replay(root, {"center": c}, prior)["workbench"]["orders"][SYM] == result
    with pytest.raises(ValueError):
        orders.load(root, "000001.SZ", DAYS, second)
    with pytest.raises(ValueError):
        orders.apply(c, SYM, detail, {**result, "days": DAYS[::-1]})
    # No accidental mutation at any read or rendering boundary.
    assert c == center()


@pytest.mark.parametrize(
    "case",
    ["day", "scope", "venue", "ambiguous", "shape", "subtotal", "net", "zero", "nan", "short"],
)
def test_invalid_and_cross_instrument_tables_are_never_used(case):
    raw = packet()
    table = raw["data"]
    rows = table["klines"]
    if case == "day":
        rows[0] = rows[0].replace(DAYS[0], "2025-01-01")
    elif case == "scope":
        table["code"] = "000001"
    elif case == "venue":
        table["market"] = False
    elif case == "ambiguous":
        rows.append(rows[-1])
    elif case == "shape":
        rows[0] += ",0"
    elif case == "subtotal":
        rows[0] = rows[0].replace("2,8,", "2,11,")
    elif case == "net":
        rows[1] = rows[1].replace("-15", "-17")
    elif case == "zero":
        rows[0] = rows[0].replace("14.31", "0")
    elif case == "nan":
        rows[0] = rows[0].replace("14.31", "nan")
    elif case == "short":
        rows.pop()
    with pytest.raises(ValueError):
        feed.from_response(json.dumps(raw).encode(), SYM, DAYS)


@pytest.mark.parametrize("case", ["price", "bar", "turnover", "other", "incomplete"])
def test_no_mixing_of_rounded_prices_missing_bars_and_partial_windows(case, layout):
    root = layout.reports
    root.mkdir(parents=True)
    key = orders.capture(root, SYM, DAYS, response=json.dumps(packet()).encode())
    item = orders.load(root, SYM, DAYS, key)
    assert item["origin"] == "RECHECKED_RESPONSE"
    c = center()
    detail = c["details"][SYM]
    day = DAYS[-1]
    if case == "price":
        c["rows"][SYM]["last20"][-1] = 14.32
    if case == "bar":
        detail["bars"][day]["close_cny"] = "14.32"
    if case == "turnover":
        detail["bars"][day]["amount_cny"] = "12"
    if case == "other":
        detail["flow"][day] = dict(main_net_cny="5")
    if case == "incomplete":
        del detail["bars"][day]
    original = deepcopy(detail)
    returned, log = orders.apply(c, SYM, detail, item)
    assert returned == original and log["status"] == (
        "INCOMPLETE" if case == "incomplete" else "DISPUTED"
    )
    bad = read_report(root, orders.GROUP, key)
    bad["packet"]["data"]["code"] = "002237"
    with pytest.raises(ValueError):
        orders.load(root, SYM, DAYS, save_receipt(root, orders.GROUP, bad).stem)


def test_direct_search_receipt_reuses_archive_and_preserves_stream_protocol(layout, monkeypatch):
    from ashare_decision_engine.interfaces import diagnosis_service as service

    root = layout.reports
    root.mkdir(parents=True)
    c = center()
    data = {"center": c, "workbench": {"orders": {}}}
    key = orders.capture(root, SYM, DAYS, response=json.dumps(packet()).encode())
    cache = service.ReviewCache(layout, "a" * 64, data)
    monkeypatch.setattr(
        service,
        "detail_events",
        lambda *a: iter([dict(stage="FINAL", detail={**c["details"][SYM], "status": "PARTIAL"})]),
    )
    monkeypatch.setattr(service, "save_review", lambda *a: dict(detail=a[-1]))
    messages = list(cache.get(SYM, True))
    assert [json.loads(line)["stage"] for line in messages] == ["FINAL"]
    assert data["workbench"]["orders"][SYM]["sha"] == key
    cache._orders(SYM, c["details"][SYM])
    assert not c["details"][SYM]["flow"]


@pytest.mark.parametrize(
    "prefix,suffix,valid",
    [
        ("ashareTable(", ");", True),
        ("wrong(", ");", False),
        ("ashareTable(", ");extra();", False),
        ("", "", False),
        ("ashareTable(", ",2);", False),
    ],
)
def test_bounded_public_callback_accepts_one_json_object_only(monkeypatch, prefix, suffix, valid):
    import httpx

    client = httpx.Client

    def answer(request):
        assert request.url.params["cb"] == "ashareTable"
        assert request.url.params["fields2"] == feed.COLUMNS
        assert request.headers["referer"] == feed.page(SYM)
        return httpx.Response(200, content=(prefix + json.dumps(packet()) + suffix).encode())

    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(answer), **kw)
    )
    if valid:
        assert feed.fetch(SYM, DAYS) == packet()
    else:
        with pytest.raises(ValueError):
            feed.fetch(SYM, DAYS)
