"""Offline public activity fixtures. No downloaded exchange or broker payloads."""

from __future__ import annotations

from datetime import date, datetime

import httpx
import pytest

from ashare_decision_engine.data.providers import public_activity as activity

DAY = date(2025, 1, 2)
SH = "600000.SH"
SZ = "000001.SZ"
FLOW = "2025-01-02,-1.25,3,-1.75,-2.5,1.25"


@pytest.fixture(autouse=True)
def upstream(monkeypatch):
    real_client = httpx.Client
    requests = []
    responses = []

    def handle(request):
        requests.append(request)
        reply = responses.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    def offline(**kwargs):
        assert kwargs == {"timeout": 6, "follow_redirects": False, "trust_env": False}
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline)
    return requests, responses


def _read(upstream, provider, symbol, payload):
    requests, responses = upstream
    responses.append(payload)
    values = activity.fetch_activity(provider, symbol, DAY)
    (request,) = requests
    assert request.method == "GET"
    assert str(request.url).split("?")[0] == activity.ENDPOINTS[provider]
    assert request.headers["Referer"] == activity.DOCUMENTATION[provider]
    return dict(request.url.params), values


def _szse():
    return [
        {
            "error": None,
            "metadata": {
                "catalogid": "1837_xxpl",
                "tabkey": "tab2",
                "subname": "2025-01-02",
                "conditions": [
                    {"name": "txtDate", "defaultValue": "2025-01-02"},
                    {"name": "txtZqdm", "defaultValue": "000001"},
                ],
                "cols": {
                    "jrrzmr": "融资买入额<br>(亿元)",
                    "jrrzye": "融资余额<br>(亿元)",
                    "jrrjmc": "融券卖出量<br>(万股/万份)",
                },
                "recordcount": 1,
                "pageno": 1,
                "pagecount": 1,
            },
            "data": [{"zqdm": "000001", "jrrzmr": "1.23", "jrrzye": "5.40", "jrrjmc": "0.02"}],
        }
    ]


def _sse():
    row = {
        "opDate": "20250102",
        "stockCode": "600000",
        "rzmre": 1250,
        "rzye": 9007199254740993,
        "rqmcl": 0,
        "rzche": 100,
    }
    return {
        "actionErrors": [],
        "fieldErrors": {},
        "tabType": "mxtype",
        "detailsDate": "20250102",
        "stockCode": "600000",
        "pageHelp": {"pageCount": 1, "pageNo": 1, "total": 1, "data": [row]},
        "result": [row],
    }


def _eastmoney(symbol=SZ):
    return {
        "rc": 0,
        "data": {
            "code": symbol[:6],
            "market": 1 if symbol == SH else 0,
            "klines": ["2024-12-31,0,0,0,0,0", FLOW, "2025-01-03,10,-10,0,4,6"],
        },
    }


def test_szse_reported_hundred_millions_and_ten_thousand_shares(upstream):
    params, values = _read(upstream, "szse_margin", SZ, _szse())
    assert params == {
        "SHOWTYPE": "JSON",
        "CATALOGID": "1837_xxpl",
        "TABKEY": "tab2",
        "txtDate": "2025-01-02",
        "txtZqdm": "000001",
        "tab2PAGENO": "1",
    }
    assert values == {
        "financing_buy_cny": "123000000.00",
        "financing_balance_cny": "540000000.00",
        "short_sale_shares": "200.00",
    }


def test_sse_reports_cny_and_shares_as_is_with_repayment(upstream):
    params, values = _read(upstream, "sse_margin", SH, _sse())
    assert params == {
        "isPagination": "true",
        "tabType": "mxtype",
        "detailsDate": "20250102",
        "stockCode": "600000",
        "pageHelp.pageSize": "5",
        "pageHelp.pageNo": "1",
    }
    assert values == {
        "financing_buy_cny": "1250",
        "financing_balance_cny": "9007199254740993",
        "short_sale_shares": "0",
        "financing_repaid_cny": "100",
    }


@pytest.mark.parametrize(("symbol", "secid"), [(SZ, "0.000001"), (SH, "1.600000")])
def test_flow_keeps_signed_amounts_in_native_field_order_for_exact_day(upstream, symbol, secid):
    params, values = _read(upstream, "eastmoney_flow", symbol, _eastmoney(symbol))
    assert params == {
        "secid": secid,
        "klt": "101",
        "lmt": "120",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56",
    }
    assert values == {
        "main_net_cny": "-1.25",
        "small_net_cny": "3",
        "medium_net_cny": "-1.75",
        "large_net_cny": "-2.5",
        "xl_net_cny": "1.25",
    }


@pytest.mark.parametrize(
    ("provider", "symbol", "day"),
    [
        ("sse_margin", SZ, DAY),
        ("szse_margin", SH, DAY),
        ("eastmoney_flow", "000001.SH", DAY),
        ("eastmoney_flow", "600000.SZ", DAY),
        ("eastmoney_flow", "920001.BJ", DAY),
        ("eastmoney_flow", "000001.SZ ", DAY),
        ("eastmoney_flow", SH, datetime(2025, 1, 2)),
        ("eastmoney_flow", SH, date.max),
        ("unknown", SH, DAY),
    ],
)
def test_invalid_scope_before_network(upstream, provider, symbol, day):
    with pytest.raises(ValueError):
        activity.fetch_activity(provider, symbol, day)
    assert not upstream[0]


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        (("error",), "failed"),
        (("metadata", "catalogid"), "other"),
        (("metadata", "tabkey"), "tab1"),
        (("metadata", "subname"), "2025-01-03"),
        (("metadata", "conditions", 0, "defaultValue"), "2025-01-03"),
        (("metadata", "conditions", 1, "defaultValue"), "000002"),
        (
            ("metadata", "conditions"),
            [*_szse()[0]["metadata"]["conditions"], {"name": "txtZqdm", "defaultValue": "000001"}],
        ),
        (("metadata", "cols", "jrrzmr"), "融资买入额<br>(万元)"),
        (("metadata", "cols", "jrrzye"), "融资余额<br>(元)"),
        (("metadata", "cols", "jrrjmc"), "融券卖出量<br>(股)"),
        (("metadata", "recordcount"), True),
        (("metadata", "pageno"), 2),
        (("metadata", "pagecount"), 2),
        (("data",), []),
        (("data",), _szse()[0]["data"] * 2),
        (("data", 0, "zqdm"), "000002"),
        (("data", 0, "jrrzye"), "-0.01"),
        (("data", 0, "jrrzmr"), "--"),
        (("data", 0, "jrrjmc"), "0.00001"),
    ],
)
def test_szse_rejects_ambiguous_identity_units_and_incomplete_report(upstream, path, bad):
    payload = _szse()
    target = payload[0]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = bad
    with pytest.raises(ValueError):
        _read(upstream, "szse_margin", SZ, payload)


@pytest.mark.parametrize(
    ("section", "field", "bad"),
    [
        ("root", "actionErrors", ["error"]),
        ("root", "fieldErrors", {"stockCode": "invalid"}),
        ("root", "detailsDate", "20250103"),
        ("root", "stockCode", "600001"),
        ("root", "tabType", "summary"),
        ("root", "result", _sse()["result"] * 2),
        ("root", "result", []),
        ("page", "pageNo", 2),
        ("page", "total", 2),
        ("page", "data", []),
        ("row", "opDate", "20250103"),
        ("row", "stockCode", "600001"),
        ("row", "rqmcl", 0.5),
        ("row", "rzche", -1),
        ("row", "rzye", None),
        ("row", "rzmre", "NaN"),
    ],
)
def test_sse_rejects_error_partial_page_wrong_scope_and_invalid_values(
    upstream, section, field, bad
):
    payload = _sse()
    sections = {"root": payload, "page": payload["pageHelp"], "row": payload["result"][0]}
    sections[section][field] = bad
    with pytest.raises(ValueError):
        _read(upstream, "sse_margin", SH, payload)


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("rc", False),
        ("rc", 1),
        ("market", 1),
        ("market", False),
        ("code", "000002"),
        ("klines", []),
        ("klines", [None]),
        ("klines", [FLOW] * 121),
        ("klines", [FLOW, FLOW]),
        ("klines", [FLOW.replace("01-02", "01-03")]),
        ("klines", [FLOW, "2025-02-30,1,1,1,1,1"]),
        ("klines", [FLOW + ",0"]),
        ("klines", [FLOW.rsplit(",", 1)[0]]),
        ("klines", [FLOW.replace("-1.25", "Infinity")]),
        ("klines", [FLOW.replace("-1.25", "-")]),
    ],
)
def test_flow_rejects_wrong_or_ambiguous_instrument_date_and_data(upstream, key, bad):
    payload = _eastmoney()
    target = payload if key == "rc" else payload["data"]
    target[key] = bad
    with pytest.raises(ValueError):
        _read(upstream, "eastmoney_flow", SZ, payload)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b'{"data":null,"data":[],"rc":0}'),
        httpx.Response(200, content=b" " * 524289),
        httpx.Response(200, content=b"<html>error</html>"),
        httpx.Response(200, json={"data": None, "rc": 0}),
        httpx.Response(200, json={}),
        httpx.Response(302, headers={"Location": "https://example.org/"}),
        httpx.Response(503),
        httpx.RemoteProtocolError("private diagnostic"),
    ],
)
def test_upstream_failures_never_leak_or_retry(upstream, response):
    with pytest.raises(ValueError) as failure:
        _read(upstream, "eastmoney_flow", SZ, response)
    assert "private diagnostic" not in str(failure.value)
    assert len(upstream[0]) == 1


@pytest.mark.parametrize("venue", ["sse", "szse"])
@pytest.mark.parametrize("corrupt", [None, "date", "pages", "code", "errors"])
def test_only_exact_empty_exchange_page_is_no_record(upstream, venue, corrupt):
    from ashare_decision_engine.data.providers.common import NoObservationError

    if venue == "sse":
        payload = _sse()
        payload["result"] = []
        payload["pageHelp"].update(data=[], total=0, pageCount=0)
        if corrupt == "date":
            payload["detailsDate"] = "20250101"
        if corrupt == "pages":
            payload["pageHelp"]["total"] = False
        if corrupt == "code":
            payload["stockCode"] = "601000"
        if corrupt == "errors":
            payload["fieldErrors"] = {"error": "unknown"}
    else:
        payload = _szse()
        table = payload[0]
        table["data"] = []
        meta = table["metadata"]
        meta.update(pagecount=0, recordcount=0, subname="")
        if corrupt == "date":
            meta["conditions"][0]["defaultValue"] = "2025-01-01"
        if corrupt == "pages":
            meta["pagecount"] = 1
        if corrupt == "code":
            meta["conditions"][1]["defaultValue"] = "001234"
        if corrupt == "errors":
            table["error"] = "invalid"
    with pytest.raises(ValueError) as exc:
        _read(upstream, venue + "_margin", SH if venue == "sse" else SZ, payload)
    assert isinstance(exc.value, NoObservationError) is (corrupt is None)
