"""Synthetic market totals, exchange scope and HTTP isolation for V4."""

import json
from datetime import date
from importlib import import_module
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from ashare_decision_engine.data.providers.public_activity import DOCUMENTATION


@pytest.fixture
def exchanges(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return import_module("flow_sse"), import_module("flow_szse")


def _sse():
    rows = [
        {
            "stockCode": None,
            "opDate": day,
            "rzye": 123_456,
            "rzmre": 700,
            "rzche": 605,
            "rqylje": 10_000,
            "rzrqjyzl": 133_456,
        }
        for day in ("20240328", "20240326")
    ]
    return {
        "beginDate": "20240101",
        "endDate": "20240328",
        "stockCode": "",
        "tabType": "",
        "actionErrors": [],
        "fieldErrors": {},
        "result": rows,
        "pageHelp": {"data": rows, "pageNo": 1, "pageCount": 1, "total": 2},
    }


def _szse():
    return [
        {
            "error": None,
            "metadata": {
                "catalogid": "1837_xxpl",
                "name": "融资融券交易总量",
                "tabkey": "tab1",
                "subname": "2024-01-02",
                "cols": {"jrrzye": "融资余额<br>(亿元)", "jrrzmr": "融资买入额<br>(亿元)"},
                "conditions": [
                    {"name": "txtDate", "defaultValue": "2024-01-02"},
                    {"name": "txtZqdm", "defaultValue": ""},
                ],
            },
            "data": [{"jrrzye": "1,234.56", "jrrzmr": "90.01"}],
        }
    ]


def test_market_totals_and_units_no_imputation(exchanges):
    sse, szse = exchanges
    assert sse.parse_year(2024, json.dumps(_sse()).encode()) == {
        date(2024, 3, 28): (123_456, 700, 605),
        date(2024, 3, 26): (123_456, 700, 605),
    }
    assert szse.parse_year(2024, json.dumps(_szse()).encode()) == {
        date(2024, 1, 2): (123_456_000_000, 9_001_000_000)
    }


def test_public_queries_are_clipped_to_development_and_known_sessions(exchanges):
    sse, szse = exchanges
    samples = [
        "0402",
        "0105",
        "0104",
        "0103",
        "0102",
        "0102",
        "0102",
        "0104",
        "0104",
        "0103",
        "0102",
    ]
    for year, mmdd in enumerate(samples, 2014):
        sh = parse_qs(urlsplit(sse.url_for(year)).query, keep_blank_values=True)
        assert sh["beginDate"] == [max(f"{year}0101", "20140402")]
        assert sh["endDate"] == [min(f"{year}1231", "20240328")]
        assert sh["stockCode"] == sh["tabType"] == [""]
        sz = parse_qs(urlsplit(szse.url_for(year)).query)
        assert sz["TABKEY"] == ["tab1"]
        assert sz["txtDate"] == [f"{year}-{mmdd[:2]}-{mmdd[2:]}"]


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        (("beginDate",), "20240102"),
        (("endDate",), "20240329"),
        (("fieldErrors",), {"error": 1}),
        (("tabType",), "mxtype"),
        (("stockCode",), "600000"),
        (("pageHelp", "total"), 3),
        (("pageHelp", "pageCount"), 2),
        (("pageHelp", "pageNo"), True),
        (("pageHelp", "data"), []),
        (("result", 0, "opDate"), "20240326"),
        (("result", 0, "opDate"), "20240329"),
        (("result", 0, "opDate"), "20240323"),
        (("result", 0, "opDate"), "2024-03-28"),
        (("result", 0, "stockCode"), "600000"),
        (("result", 0, "rzmre"), False),
        (("result", 0, "rzche"), -1),
        (("result", 0, "rzye"), 123456.0),
        (("result", 0, "rzrqjyzl"), 133_457),
    ],
)
def test_sse_rejects_wrong_scope_or_unverified_values(exchanges, path, bad):
    data = _sse()
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = bad
    with pytest.raises(ValueError):
        exchanges[0].parse_year(2024, json.dumps(data).encode())


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        (("error",), "failed"),
        (("metadata", "catalogid"), "1838"),
        (("metadata", "tabkey"), "tab2"),
        (("metadata", "subname"), "2024-01-03"),
        (("metadata", "conditions", 1, "defaultValue"), "000001"),
        (("metadata", "cols", "jrrzye"), "融资余额<br>(元)"),
        (("metadata", "cols", "jrrzmr"), "融资买入额<br>(万元)"),
        (("data",), []),
        (("data", 0, "jrrzye"), "12,34.56"),
        (("data", 0, "jrrzye"), "-5.00"),
        (("data", 0, "jrrzmr"), "NaN"),
        (("data", 0, "jrrzmr"), 90.01),
    ],
)
def test_szse_rejects_wrong_units_scope_or_value(exchanges, path, bad):
    data = _szse()
    target = data[0]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = bad
    with pytest.raises(ValueError):
        exchanges[1].parse_year(2024, json.dumps(data).encode())


def test_rejects_non_sample_year_and_invalid_payload(exchanges):
    for exchange in exchanges:
        for year in [2013, 2025, 2020.0]:
            with pytest.raises(ValueError, match="development"):
                exchange.fetch_year(year)
            with pytest.raises(ValueError, match="development"):
                exchange.parse_year(year, b"{}")
        for raw in [b"", b"[]", b"x" * 524289, b'{"a":1,"a":2}', b"not json", b"[null]"]:
            with pytest.raises(ValueError):
                exchange.parse_year(2024, raw)


def test_bounded_http_no_redirects(exchanges, monkeypatch):
    sse, szse = exchanges
    replies = [(200, b"first"), (200, b"second"), (302, b""), (206, b"part"), (200, b"x" * 524289)]
    requests = []

    def handler(request):
        requests.append((str(request.url), request.headers["Referer"]))
        status, body = replies.pop(0)
        return httpx.Response(status, stream=httpx.ByteStream(body))

    client = httpx.Client

    def offline(**kwargs):
        assert kwargs["timeout"] > 0 and not kwargs["follow_redirects"] and not kwargs["trust_env"]
        return client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline)
    with pytest.raises(ValueError, match="endpoint"):
        sse.fetch_exchange("sse_margin", szse.url_for(2023))
    assert sse.fetch_year(2023) == b"first"
    assert szse.fetch_year(2023) == b"second"
    assert requests == [
        (sse.url_for(2023), DOCUMENTATION["sse_margin"]),
        (szse.url_for(2023), DOCUMENTATION["szse_margin"]),
    ]
    with pytest.raises(httpx.HTTPStatusError):
        szse.fetch_year(2023)
    with pytest.raises(ValueError, match="unexpected"):
        sse.fetch_year(2023)
    with pytest.raises(ValueError, match="oversized"):
        sse.fetch_year(2023)
