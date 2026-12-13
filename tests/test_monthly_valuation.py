"""Offline multi-page snapshots for Eastmoney's dated valuation cross-section."""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

import httpx
import pytest

from ashare_decision_engine.data.providers import monthly_valuation as monthly

_PROVIDER = "eastmoney_basic"
_DAY = date(2025, 2, 28)
_COLUMNS = "SECUCODE,SECURITY_CODE,TRADE_DATE,CLOSE_PRICE,PE_TTM,PB_MRQ,PS_TTM,TOTAL_MARKET_CAP"
_Exchange = tuple[list[httpx.Request], list[object]]


@pytest.fixture(autouse=True)
def exchange(monkeypatch: pytest.MonkeyPatch) -> _Exchange:
    """Two records per page, with no connection to a real provider."""
    monkeypatch.setattr(monthly, "_PAGE_SIZE", 2)
    requests: list[httpx.Request] = []
    replies: list[object] = []
    client = httpx.Client

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert replies, "unexpected extra page request"
        reply = replies.pop(0)
        if isinstance(reply, httpx.Response):
            return reply
        raw = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        return httpx.Response(200, content=raw)

    def offline(**kwargs: Any) -> httpx.Client:
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        assert 0 < kwargs["timeout"] <= 15
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline)
    return requests, replies


def _row(code: str, **updates: object) -> dict[str, Any]:
    return {
        "SECUCODE": code,
        "SECURITY_CODE": code[:6],
        "TRADE_DATE": "2025-02-28 00:00:00",
        "CLOSE_PRICE": "12.30",
        "PE_TTM": -3.75,
        "PB_MRQ": "1.10",
        "PS_TTM": "2.5E-2",
        "TOTAL_MARKET_CAP": 9007199254740993,
        **updates,
    }


def _page(count: int, *rows: object) -> dict[str, Any]:
    return {
        "success": True,
        "code": 0,
        "result": {"count": count, "pages": (count + 1) // 2, "data": list(rows)},
    }


def test_ordered_pages_count_excluded_instruments_but_emit_supported_sh_sz_only(
    exchange: _Exchange,
) -> None:
    requests, replies = exchange
    replies.extend(
        [
            _page(5, _row("000001.SZ"), _row("200001.SZ")),
            _page(5, _row("600000.SH", PE_TTM=None, PS_TTM=""), _row("688001.SH")),
            _page(5, _row("920001.BJ")),
        ]
    )
    values = monthly.fetch_monthly_valuation(_PROVIDER, "ignored", _DAY)
    assert not replies and len(requests) == 3
    for page_no, request in enumerate(requests, start=1):
        assert request.method == "GET"
        assert (
            str(request.url).split("?")[0] == "https://datacenter-web.eastmoney.com/api/data/v1/get"
        )
        assert dict(request.url.params) == {
            "reportName": "RPT_VALUEANALYSIS_DET",
            "columns": _COLUMNS,
            "filter": "(TRADE_DATE='2025-02-28')",
            "pageSize": "2",
            "pageNumber": str(page_no),
            "sortColumns": "SECUCODE",
            "sortTypes": "1",
            "source": "WEB",
            "client": "WEB",
        }
    assert list(values) == ["000001.SZ", "600000.SH", "688001.SH"]
    common = {
        "close_cny": "12.30",
        "pb_mrq": "1.10",
        "total_market_cap_cny": "9007199254740993",
    }
    complete = {**common, "pe_ttm": "-3.75", "ps_ttm": "0.025"}
    assert values["000001.SZ"] == json.dumps(complete, sort_keys=True, separators=(",", ":"))
    assert monthly.parse_monthly_valuation(values) == {
        "000001.SZ": complete,
        "600000.SH": common,
        "688001.SH": complete,
    }
    assert len(requests) == 3  # Replay does not fetch the provider again.


def test_full_final_page_does_not_trigger_an_extra_request(exchange: _Exchange) -> None:
    exchange[1].extend(
        [
            _page(4, _row("000001.SZ"), _row("300001.SZ")),
            _page(4, _row("600000.SH"), _row("688001.SH")),
        ]
    )
    assert len(monthly.fetch_monthly_valuation(_PROVIDER, "", _DAY)) == 4
    assert len(exchange[0]) == 2


@pytest.mark.parametrize(
    "last",
    [
        _page(3),  # Missing last record.
        _page(3, _row("600000.SH"), _row("688001.SH")),  # Unexpected additional row.
        _page(4, _row("600000.SH"), _row("688001.SH")),  # New valid count, same page count.
        _page(3, _row("300001.SZ")),  # Duplicate across pages.
        _page(3, _row("000002.SZ")),  # Unique but out of order.
        _page(3, _row("600000.SH", TRADE_DATE="2025-02-27 00:00:00")),
        _page(3, _row("600000.SH", TRADE_DATE="2025-02-28 15:00:00")),
        _page(3, _row("600000.SH", TRADE_DATE="2025-03-03 00:00:00")),
        _page(3, _row("920001.BJ", TRADE_DATE="2025-02-27 00:00:00")),
        _page(3, _row("600000.SH", SECURITY_CODE="600001")),
        _page(3, _row("600000.SH", SECUCODE=None)),
        _page(3, _row("600000.SH", EXTRA="unexpected")),
        _page(3, {k: v for k, v in _row("600000.SH").items() if k != "PB_MRQ"}),
        _page(3, None),
        {"success": False, "code": 0, "result": None},
    ],
)
def test_bad_second_page_invalidates_whole_observation(exchange: _Exchange, last: object) -> None:
    exchange[1].extend([_page(3, _row("000001.SZ"), _row("300001.SZ")), last])
    with pytest.raises(ValueError):
        monthly.fetch_monthly_valuation(_PROVIDER, "", _DAY)
    assert len(exchange[0]) == 2


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("count", 0),
        ("count", True),
        ("count", "3"),
        ("count", 7),
        ("pages", 1),
        ("pages", 3),
        ("pages", True),
        ("pages", "2"),
        ("data", None),
        ("data", [_row("000001.SZ")]),
    ],
)
def test_inconsistent_or_over_budget_pagination_stops_immediately(
    exchange: _Exchange, key: str, bad: object
) -> None:
    # True compares equal to 1, so the rest of that envelope must be valid for 1.
    page = (
        _page(1, _row("000001.SZ"))
        if bad is True
        else _page(3, _row("000001.SZ"), _row("300001.SZ"))
    )
    page["result"][key] = bad
    if key == "count" and bad == 7:
        page["result"]["pages"] = 4
    exchange[1].append(page)
    with pytest.raises(ValueError):
        monthly.fetch_monthly_valuation(_PROVIDER, "", _DAY)
    assert len(exchange[0]) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {**_page(1, _row("000001.SZ")), "success": 1},
        {**_page(1, _row("000001.SZ")), "code": False},
        {**_page(1, _row("000001.SZ")), "code": 1},
        _page(2, _row("000001.SZ"), _row("000001.SZ")),
        _page(1, _row("920001.BJ")),
        _page(1, _row("600000.SH", CLOSE_PRICE=None)),
        _page(1, _row("600000.SH", CLOSE_PRICE=0)),
        _page(1, _row("600000.SH", TOTAL_MARKET_CAP=-1)),
        _page(1, _row("600000.SH", PE_TTM="NaN")),
        _page(1, _row("600000.SH", PB_MRQ="9" * 19)),
        _page(1, _row("600000.SH", PS_TTM="0.0000000000001")),
        json.dumps(_page(1, _row("600000.SH")))
        .replace('"code": 0', '"code": 1, "code": 0')
        .encode(),
    ],
)
def test_ambiguous_or_invalid_provider_response(exchange: _Exchange, payload: object) -> None:
    exchange[1].append(payload)
    with pytest.raises(ValueError):
        monthly.fetch_monthly_valuation(_PROVIDER, "", _DAY)


def test_size_limit_applies_to_otherwise_valid_json(exchange: _Exchange) -> None:
    raw = json.dumps(_page(1, _row("600000.SH"))).encode()
    exchange[1].extend([raw.ljust(2_097_152), raw.ljust(2_097_153)])
    assert "600000.SH" in monthly.fetch_monthly_valuation(_PROVIDER, "", _DAY)
    with pytest.raises(ValueError):
        monthly.fetch_monthly_valuation(_PROVIDER, "", _DAY)


def test_failed_second_page_never_yields_first_page_only(exchange: _Exchange) -> None:
    exchange[1].extend(
        [
            _page(3, _row("000001.SZ"), _row("300001.SZ")),
            httpx.Response(503),
        ]
    )
    with pytest.raises(httpx.HTTPStatusError):
        monthly.fetch_monthly_valuation(_PROVIDER, "", _DAY)
    assert len(exchange[0]) == 2


@pytest.mark.parametrize(
    ("provider", "day"),
    [
        ("eastmoney_valuation", _DAY),
        (_PROVIDER, datetime(2025, 2, 28)),
        (_PROVIDER, date.max),
    ],
)
def test_out_of_scope_calls_never_reach_network(
    exchange: _Exchange, provider: str, day: date
) -> None:
    with pytest.raises(ValueError):
        monthly.fetch_monthly_valuation(provider, "", day)
    assert not exchange[0]


@pytest.mark.parametrize(
    "values",
    [
        {},
        {f"60000{i}.SH": '{"close_cny":"1"}' for i in range(7)},
        {"200001.SZ": '{"close_cny":"1"}'},
        {"600000.SH": '{"close_cny":"1","close_cny":"2"}'},
        {"600000.SH": '{"close_cny":"1","unknown":"2"}'},
        {"600000.SH": '{"close_cny":"1","total_market_cap_cny":"0"}'},
        {"600000.SH": '{"close_cny":"-1"}'},
        {"600000.SH": '{"pe_ttm":"1"}'},
        {"600000.SH": '{"close_cny":1}'},
        {"600000.SH": '{"close_cny":"1e1"}'},
        {"600000.SH": '{"close_cny":"1"}' + " " * 1024},
        {"600000.SH": "[]"},
    ],
)
def test_replay_revalidates_scope_and_values_without_fetch(
    exchange: _Exchange, values: dict[str, str]
) -> None:
    with pytest.raises(ValueError):
        monthly.parse_monthly_valuation(values)
    assert not exchange[0]
