"""Network-free tests for annual quality statement acquisition and receipt replay."""

import json
from datetime import date

import httpx
import pytest

from ashare_decision_engine.data.providers import annual_statements as annual
from ashare_decision_engine.data.providers import quality_statements as quality

_DAY = date(2025, 12, 31)
_CASH = "quality_cash"
_CODE = "000003.SZ"


@pytest.fixture(autouse=True)
def pages(monkeypatch):
    requests, replies = [], []
    client = httpx.Client

    def respond(request):
        requests.append(request)
        response = replies.pop(0)
        if isinstance(response, bytes):
            return httpx.Response(200, content=response)
        return httpx.Response(200, json=response)

    def offline(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline)
    return requests, replies


def _row(symbol=_CODE, metrics=None, **changes):
    return {
        "SECUCODE": symbol,
        "SECURITY_CODE": symbol[:6],
        "SECURITY_TYPE_CODE": "058001001",
        "REPORT_DATE": "2025-12-31 00:00:00",
        "NOTICE_DATE": "2026-03-12 00:00:00",
        "UPDATE_DATE": "2026-04-01 00:00:00",
        "ORG_CODE": "00123456",
        "ORG_TYPE": "通用",
        "CURRENCY": "CNY",
        "REPORT_TYPE": "年报",
        **(metrics if metrics is not None else {"NETCASH_OPERATE": -12.25}),
        **changes,
    }


def _page(n, *rows, pages=1):
    return {
        "code": 0,
        "success": True,
        "result": {"pages": pages, "count": n, "data": list(rows)},
    }


@pytest.mark.parametrize(
    ("provider", "report", "fields", "expected"),
    [
        (
            "quality_balance",
            "GBALANCE",
            {
                "TOTAL_ASSETS": 120,
                "TOTAL_LIABILITIES": 20,
                "TOTAL_PARENT_EQUITY": 93,
                "TOTAL_EQUITY": 100,
            },
            {"assets": "120", "liabilities": "20", "equity": "93", "total_equity": "100"},
        ),
        (
            "quality_income",
            "GINCOME",
            {"NETPROFIT": 0, "PARENT_NETPROFIT": -1.25, "OPERATE_INCOME": 21, "OPERATE_COST": None},
            {"net_profit": "0", "profit": "-1.25", "revenue": "21", "cost": None},
        ),
        (_CASH, "GCASHFLOW", {"NETCASH_OPERATE": -12.25}, {"cfo": "-12.25"}),
        (
            "quality_indicators",
            "MAINFINADATA",
            {"ROIC": 12.123456789012},
            {"roic_pct": "12.123456789012"},
        ),
        ("quality_indicators", "MAINFINADATA", {"ROIC": None}, {"roic_pct": None}),
    ],
)
def test_quality_columns_units_and_replay(provider, report, fields, expected, pages):
    requests, replies = pages
    records = [
        _row(symbol, fields)
        for symbol in [_CODE, "300001.SZ", "600001.SH", "688002.SH", "920001.BJ", "A12345.SH"]
    ]
    replies.append(_page(len(records), *records))
    values = quality.fetch_quality(provider, "ignored", _DAY)
    assert list(values) == [_CODE, "600001.SH"]
    assert not replies and len(requests) == 1
    request = requests[0]
    assert str(request.url).split("?")[0] == quality.ENDPOINTS[provider]
    params = request.url.params
    assert params["reportName"] == "RPT_F10_FINANCE_" + report
    assert params["pageSize"] == ("50" if report == "MAINFINADATA" else "500")
    assert set(params["columns"].split(",")) == records[0].keys()
    assert params["sortColumns"] == "SECUCODE" and params["sortTypes"] == "1"
    assert "(REPORT_DATE='2025-12-31')" in params["filter"]
    item = {
        "period_end": "2025-12-31",
        "issuer": "00123456",
        "company_type": "通用",
        "disclosed": "2026-03-12",
        "updated": "2026-04-01",
        **expected,
    }
    assert values[_CODE] == json.dumps(
        item, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    assert quality.parse_quality(provider, _DAY, values)[_CODE] == item


def test_pages_preserve_exact_cny_and_nulls(monkeypatch, pages):
    monkeypatch.setattr(annual, "_PAGE_SIZE", 1)
    requests, replies = pages
    first = _page(2, _row(NETCASH_OPERATE=9007199254740993), pages=2)
    replies.append(json.dumps(first).replace("9007199254740993", "9007199254740993.21").encode())
    replies.append(
        _page(
            2, _row("600001.SH", NETCASH_OPERATE=None, UPDATE_DATE=None, NOTICE_DATE=None), pages=2
        )
    )
    values = quality.parse_quality(_CASH, _DAY, quality.fetch_quality(_CASH, "", _DAY))
    assert [r.url.params["pageNumber"] for r in requests] == ["1", "2"]
    assert values[_CODE]["cfo"] == "9007199254740993.21"
    assert all(values["600001.SH"][k] is None for k in ("cfo", "updated", "disclosed"))


@pytest.mark.parametrize(
    "changes",
    [
        {"REPORT_TYPE": "一季报"},
        {"CURRENCY": "USD"},
        {"ORG_CODE": None},
        {"ORG_TYPE": "invalid"},
        {"SECURITY_CODE": "000004"},
        {"SECURITY_TYPE_CODE": "unknown"},
        {"REPORT_DATE": "2024-12-31 00:00:00"},
        {"NOTICE_DATE": "2025-12-31 00:00:00"},
        {"UPDATE_DATE": "2026-02-29 00:00:00"},
        {"UPDATE_DATE": "2026-03-01 00:00:00"},
        {"NOTICE_DATE": "2026-03-12 12:00:00"},
        {"NETCASH_OPERATE": True},
        {"NETCASH_OPERATE": "1"},
        {"NETCASH_OPERATE": 1e80},
        {"NETCASH_OPERATE": 1e-13},
        {"UNEXPECTED": 10},
    ],
)
def test_reject_invalid_provider_data(changes, pages):
    pages[1].append(_page(1, _row(**changes)))
    with pytest.raises(ValueError):
        quality.fetch_quality(_CASH, "", _DAY)


@pytest.mark.parametrize(
    "replies",
    [
        [_page(2, _row())],
        [_page(1, _row("300001.SZ"))],
        [_page(1, _row(metrics={}))],
        [_page(2, _row(), _row())],
        [_page(2, _row("600001.SH"), _row())],
        [_page(3, _row(), _row("600001.SH"), pages=2), _page(3, _row("600001.SH"), pages=2)],
        [_page(3, _row(), _row("600001.SH"), pages=2), _page(3, _row("000004.SZ"), pages=2)],
        [
            _page(3, _row(), _row("600001.SH"), pages=2),
            _page(4, _row("600002.SH"), _row("600003.SH"), pages=2),
        ],
        [{"success": False, "code": 9701}],
        [b'{"code":0,"code":1}'],
    ],
)
def test_no_partial_or_ambiguous_projection(replies, pages, monkeypatch):
    monkeypatch.setattr(annual, "_PAGE_SIZE", 2)
    pages[1].extend(replies)
    with pytest.raises(ValueError):
        quality.fetch_quality(_CASH, "", _DAY)


def test_invalid_scope_and_corrupted_receipts(pages):
    for provider, day in [("invalid", _DAY), (_CASH, date(2025, 6, 30))]:
        with pytest.raises(ValueError):
            quality.fetch_quality(provider, "", day)
    assert not pages[0]
    pages[1].append(_page(1, _row()))
    raw = quality.fetch_quality(_CASH, "", _DAY)
    item = raw[_CODE]
    for provider, day, values in [
        (_CASH, _DAY, {}),
        (_CASH, date(2024, 12, 31), raw),
        ("quality_income", _DAY, raw),
        (_CASH, _DAY, {"300001.SZ": item}),
        (_CASH, _DAY, {_CODE: " " + item}),
        (_CASH, _DAY, {_CODE: item.replace("-12.25", "NaN")}),
        (_CASH, _DAY, {_CODE: item.replace("2026-04-01", "20260401")}),
        (_CASH, _DAY, {_CODE: '{"cfo":null,' + item[1:]}),
    ]:
        with pytest.raises(ValueError):
            quality.parse_quality(provider, day, values)
