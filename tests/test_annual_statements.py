"""Five vendor projections are tested with offline, multi-page responses."""

import json
from datetime import date

import httpx
import pytest

from ashare_decision_engine.data.providers import annual_statements as annual

_END = date(2025, 12, 31)
_EQUITY = "eastmoney_fy_equity"
_SUMMARY = "eastmoney_check_profit"


@pytest.fixture(autouse=True)
def pages(monkeypatch):
    monkeypatch.setattr(annual, "_PAGE_SIZE", 2)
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


def _row(symbol="000003.SZ", provider=_EQUITY, **changes):
    r = {
        "SECUCODE": symbol,
        "SECURITY_CODE": symbol[:6],
        "SECURITY_TYPE_CODE": "058001001",
        "REPORT_DATE": "2025-12-31 00:00:00",
        "NOTICE_DATE": "2026-03-12 00:00:00",
        "ORG_CODE": "00123456",
    }
    if provider.startswith("eastmoney_check"):
        r.update(DATE_TYPE_CODE="001", REPORT_TYPE_CODE="001")
    else:
        r.update(
            ORG_TYPE="通用", CURRENCY="CNY", REPORT_TYPE="年报", UPDATE_DATE="2026-04-01 00:00:00"
        )
    field = {
        "profit": "PARENT_NETPROFIT",
        "cfo": "NETCASH_OPERATE",
        "equity": "TOTAL_PARENT_EQUITY",
    }[provider.rsplit("_", 1)[1]]
    return {**r, field: -12.25, **changes}


def _page(n, *rows):
    return {
        "code": 0,
        "success": True,
        "result": {"pages": (n + 1) // 2, "count": n, "data": list(rows)},
    }


@pytest.mark.parametrize("provider", annual.REPORTS)
def test_full_report_pages_and_replay(provider, pages):
    requests, replies = pages
    records = [
        _row(s, provider)
        for s in ["000003.SZ", "300001.SZ", "600001.SH", "688002.SH", "920001.BJ", "A12345.SH"]
    ]
    replies.extend(_page(6, *records[i : i + 2]) for i in (0, 2, 4))
    result = annual.fetch_annual(provider, "ignored", _END)
    assert list(result) == ["000003.SZ", "600001.SH"]
    assert not replies and len(requests) == 3
    for page, request in enumerate(requests, start=1):
        p = request.url.params
        assert p["reportName"] == annual.REPORTS[provider]
        assert p["sortColumns"] == "SECUCODE" and p["pageNumber"] == str(page)
        assert "(REPORT_DATE='2025-12-31')" in p["filter"]
        assert "TOTAL_EQUITY" not in p["columns"]
    parsed = annual.parse_annual(provider, _END, result)
    detailed = provider.startswith("eastmoney_fy")
    assert parsed["000003.SZ"] == {
        "period_end": "2025-12-31",
        "disclosed": "2026-03-12",
        "updated": "2026-04-01" if detailed else None,
        "issuer": "00123456",
        "company_type": "通用" if detailed else None,
        "amount": "-12.25",
    }


def test_preserves_unknown_and_exact_cny(pages):
    raw = _page(
        2,
        _row(TOTAL_PARENT_EQUITY=None, NOTICE_DATE=None, UPDATE_DATE=None, ORG_TYPE=None),
        _row("600001.SH", TOTAL_PARENT_EQUITY=9007199254740993),
    )
    pages[1].append(json.dumps(raw).replace("9007199254740993", "9007199254740993.21").encode())
    values = annual.parse_annual(_EQUITY, _END, annual.fetch_annual(_EQUITY, "", _END))
    assert values["600001.SH"]["amount"] == "9007199254740993.21"
    assert values["000003.SZ"]["amount"] is None and values["000003.SZ"]["disclosed"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"REPORT_TYPE": "一季报"},
        {"CURRENCY": "USD"},
        {"SECURITY_CODE": "123456"},
        {"SECURITY_TYPE_CODE": "unknown"},
        {"ORG_CODE": None},
        {"NOTICE_DATE": "2025-02-01 00:00:00"},
        {"REPORT_DATE": "2024-12-31 00:00:00"},
        {"TOTAL_PARENT_EQUITY": True},
        {"TOTAL_PARENT_EQUITY": "100"},
        {"TOTAL_PARENT_EQUITY": 1e80},
        {"ORG_TYPE": "invalid"},
        {"TOTAL_EQUITY": 1},
        {"UPDATE_DATE": "bad"},
    ],
)
def test_invalid_f10(pages, changes):
    pages[1].append(_page(1, _row(**changes)))
    with pytest.raises(ValueError):
        annual.fetch_annual(_EQUITY, "", _END)


def test_summary_period(pages):
    pages[1].append(_page(1, _row(provider=_SUMMARY, DATE_TYPE_CODE="002")))
    with pytest.raises(ValueError):
        annual.fetch_annual(_SUMMARY, "", _END)


@pytest.mark.parametrize(
    "replies",
    [
        [_page(3, _row())],
        [_page(2, _row(), _row())],
        [_page(2, _row("600001.SH"), _row())],
        [_page(3, _row(), _row("600001.SH")), _page(3, _row("600001.SH"))],
        [_page(3, _row(), _row("600001.SH")), _page(4, _row("600002.SH"), _row("600003.SH"))],
        [_page(1, _row("300001.SZ"))],
        [{"success": False}],
        [b'{"code":0,"code":1}'],
    ],
)
def test_no_partial_or_ambiguous_projection(pages, replies):
    pages[1].extend(replies)
    with pytest.raises(ValueError):
        annual.fetch_annual(_EQUITY, "", _END)


def test_replay_strict_and_invalid_scope_rejected_before_request(pages):
    for provider, day in [("invalid", _END), (_EQUITY, date(2025, 6, 30))]:
        with pytest.raises(ValueError):
            annual.fetch_annual(provider, "", day)
    assert pages[0] == []
    pages[1].append(_page(1, _row()))
    raw = annual.fetch_annual(_EQUITY, "", _END)
    for provider, day, observations in [
        (_EQUITY, _END, {}),
        (_EQUITY, date(2024, 12, 31), raw),
        (_SUMMARY, _END, raw),
        (_EQUITY, _END, {"300001.SZ": raw["000003.SZ"]}),
        (_EQUITY, _END, {"000003.SZ": " " + raw["000003.SZ"]}),
        (_EQUITY, _END, {"000003.SZ": raw["000003.SZ"].replace("-12.25", "NaN")}),
    ]:
        with pytest.raises(ValueError):
            annual.parse_annual(provider, day, observations)
