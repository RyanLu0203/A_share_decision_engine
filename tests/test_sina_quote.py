"""Synthetic Sina responses only. These tests never call a public host."""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest

from ashare_decision_engine.data.providers import sina_quote as sina

DAY = date(2025, 1, 2)
ROW = {
    "day": "2025-01-02",
    "open": "10.020",
    "high": "10.090",
    "low": "9.980",
    "close": "10.060",
    "volume": "1001",
}


def _payload(*rows, key="sz000001"):
    return f"var _k_{key}=({json.dumps(rows)});".encode()


@pytest.fixture(autouse=True)
def upstream(monkeypatch):
    client = httpx.Client
    calls = []
    responses = []

    def handle(request):
        calls.append(request)
        return responses.pop(0)

    def offline(**kwargs):
        assert kwargs == {"timeout": 6, "follow_redirects": False, "trust_env": False}
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline)
    return calls, responses


@pytest.mark.parametrize(("symbol", "key"), [("000001.SZ", "sz000001"), ("600000.SH", "sh600000")])
def test_exact_unadjusted_bar_from_window(upstream, symbol, key):
    calls, responses = upstream
    body = _payload(
        {**ROW, "day": "2024-12-31", "close": "10.00"},
        ROW,
        {**ROW, "day": "2025-01-03", "volume": "0"},
        key=key,
    )
    responses.append(
        httpx.Response(200, content=b"/*<script>location.href='//sina.com';</script>*/\n" + body)
    )
    assert sina.fetch_sina(symbol, DAY) == {
        "open_cny": "10.020",
        "high_cny": "10.090",
        "low_cny": "9.980",
        "close_cny": "10.060",
    }
    (request,) = calls
    assert request.method == "GET"
    assert str(request.url).split("?")[0] == (
        f"https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_k_{key}=/CN_MarketDataService.getKLineData"
    )
    assert dict(request.url.params) == {
        "symbol": key,
        "scale": "240",
        "ma": "no",
        "datalen": "1023",
    }


@pytest.mark.parametrize(
    "payload",
    [
        _payload(),
        _payload(ROW, ROW),
        _payload({**ROW, "day": "2025-01-03"}),
        _payload(ROW, {**ROW, "day": "2024-12-31"}),
        _payload({**ROW, "day": "20250102"}),
        _payload({**ROW, "day": "2025-01-02 15:00:00"}),
        _payload(ROW, key="sh600000"),
        _payload({**ROW, "symbol": "sh600000"}),
        _payload({**ROW, "adjust": "qfq"}),
        _payload({**ROW, "volume": "0"}),
        _payload({**ROW, "volume": float("nan")}),
        _payload({**ROW, "amount": "Infinity"}),
        _payload({**ROW, "open": -1}),
        _payload({**ROW, "close": "100.00"}),
        _payload({**ROW, "low": None}),
        _payload({**ROW, "high": "NaN"}),
        _payload({**ROW, "open": True}),
        _payload({"qfqday": [ROW]}),
        _payload(ROW).replace(b'"open":', b'"open":"1","open":'),
        _payload(ROW) + b"alert(1)",
        b"var _k_sz000001=(bad);",
        b"plain text",
    ],
)
def test_incomplete_wrong_or_ambiguous_response_fails(upstream, payload):
    calls, responses = upstream
    responses.append(httpx.Response(200, content=payload))
    with pytest.raises(ValueError):
        sina.fetch_sina("000001.SZ", DAY)
    assert len(calls) == 1


@pytest.mark.parametrize("status", [302, 429, 502])
def test_http_failures_do_not_retry_or_follow_redirects(upstream, status):
    calls, responses = upstream
    responses.append(httpx.Response(status, headers={"Location": "https://example.org/other"}))
    with pytest.raises(ValueError, match="unavailable"):
        sina.fetch_sina("000001.SZ", DAY)
    assert len(calls) == 1


@pytest.mark.parametrize("budget", ["bytes", "time"])
def test_response_limits(upstream, monkeypatch, budget):
    _, responses = upstream
    responses.append(httpx.Response(200, content=_payload(ROW)))
    if budget == "bytes":
        monkeypatch.setattr(sina, "_MAX_BYTES", 16)
    else:
        ticks = iter([0, 7])
        monkeypatch.setattr(sina, "monotonic", lambda: next(ticks))
    with pytest.raises(ValueError, match="budget"):
        sina.fetch_sina("000001.SZ", DAY)


@pytest.mark.parametrize(
    ("symbol", "day"),
    [
        ("000001.SH", DAY),
        ("600000.SZ", DAY),
        ("920001.BJ", DAY),
        ("000001.SZ/other", DAY),
        ("000001.SZ", date.max),
    ],
)
def test_bad_request_never_reaches_transport(upstream, symbol, day):
    calls, _ = upstream
    with pytest.raises(ValueError):
        sina.fetch_sina(symbol, day)
    assert not calls
