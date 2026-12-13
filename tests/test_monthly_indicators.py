"""Offline daily_basic requests and credential-free replay with synthetic observations."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal, localcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from ashare_decision_engine.data.providers import monthly_indicators as indicators

_PROVIDER = "tushare_basic"
_DAY = date(2025, 5, 12)
_COLUMNS = "ts_code,trade_date,close,turnover_rate,pe_ttm,pb,ps_ttm,total_mv"
_ROW = ["600000.SH", "20250512", 10.5, 2.5, None, 1.3, 2.05, 12345.6789]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> Mock:
    # Do not inspect or patch the real process environment, even for negative cases.
    getenv = Mock(return_value="synthetic-only")
    monkeypatch.setattr(indicators, "os", SimpleNamespace(getenv=getenv))
    monkeypatch.setattr(indicators, "parent_process", lambda: object())
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda *_: pytest.fail("unexpected real transport")
    )
    return getenv


def _mock_http(
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
    *,
    status: int = 200,
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    real_client = httpx.Client

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if isinstance(payload, Exception):
            raise payload
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return httpx.Response(status, content=raw, headers={"Location": "https://invalid.test"})

    def offline_client(**kwargs: Any) -> httpx.Client:
        assert kwargs["verify"] is True
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        assert 0 < kwargs["timeout"] <= 15
        return real_client(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline_client)
    return requests


def _response(*rows: list[object], **extra: object) -> dict[str, object]:
    return {"code": 0, "data": {"fields": _COLUMNS.split(","), "items": rows, **extra}}


def test_exact_day_https_market_projection_and_replay(
    monkeypatch: pytest.MonkeyPatch, _isolate: Mock
) -> None:
    second = ["000001.SZ", "20250512", 10, 0, 11, -1, None, 150]
    requests = _mock_http(monkeypatch, _response(_ROW, second))
    assert indicators.ENDPOINTS == {_PROVIDER: "https://api.tushare.pro"}
    monkeypatch.setitem(indicators.ENDPOINTS, _PROVIDER, "https://invalid.test")
    with localcontext() as context:
        context.prec = 4
        values = indicators.fetch_indicators(_PROVIDER, "ignored", _DAY)
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert request.url == httpx.URL("https://api.tushare.pro")
    assert "authorization" not in request.headers
    assert json.loads(request.content) == {
        "api_name": "daily_basic",
        "token": "synthetic-only",
        "params": {"trade_date": "20250512"},
        "fields": _COLUMNS,
    }
    assert list(values) == ["000001.SZ", "600000.SH"]
    fields = {
        "close_cny": "10.5",
        "turnover_pct": "2.5",
        "pb": "1.3",
        "ps_ttm": "2.05",
        "total_market_cap_cny": "123456789",
    }
    assert values["600000.SH"] == json.dumps(fields, sort_keys=True, separators=(",", ":"))
    assert indicators.parse_indicators(values) == {
        "600000.SH": fields,
        "000001.SZ": {
            "close_cny": "10",
            "turnover_pct": "0",
            "pe_ttm": "11",
            "pb": "-1",
            "total_market_cap_cny": "1500000",
        },
    }
    _isolate.assert_called_once_with("TUSHARE_TOKEN")


def test_match_columns_by_name_and_preserve_decimal_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = [*_ROW[:2], None, "", 1e-7, None, None, "123456789012.3456"]
    payload = _response(values[::-1], fields=_COLUMNS.split(",")[::-1])
    _mock_http(monkeypatch, payload)
    receipt = indicators.fetch_indicators(_PROVIDER, "", _DAY)
    fields = indicators.parse_indicators(receipt)["600000.SH"]
    assert fields == {"pe_ttm": "0.0000001", "total_market_cap_cny": "1234567890123456"}


def test_excluded_markets_and_instruments_do_not_enter_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    excluded = [
        "920001.BJ",
        "430001.BJ",
        "900901.SH",
        "200001.SZ",
        "689009.SH",
        "001101.SZ",
        "309800.SZ",
        "510300.SH",
    ]
    rows = [[code, *_ROW[1:]] for code in excluded]
    _mock_http(monkeypatch, _response(*rows, _ROW))
    assert list(indicators.fetch_indicators(_PROVIDER, "", _DAY)) == ["600000.SH"]


@pytest.mark.parametrize(
    "payload",
    [
        _response(),
        _response(_ROW, _ROW),
        _response(_ROW, ["920001.BJ", "20250509", *_ROW[2:]]),
        _response(["920001.BJ", *_ROW[1:]]),
        _response(["600000.sh", *_ROW[1:]]),
        _response(["600000.SZ", *_ROW[1:]]),
        _response(["600000.SH", "20250509", *_ROW[2:]]),
        _response(_ROW[:-1]),
        _response(_ROW, fields=[*_COLUMNS.split(",")[:-1], "turnover_rate"]),
        _response(_ROW, fields=_COLUMNS.replace("turnover_rate", "turnover_rate_f").split(",")),
        _response(_ROW, has_more=True),
        _response([*_ROW[:2], None, None, None, None, "", None]),
        _response([*_ROW[:2], 0, *_ROW[3:]]),
        _response([*_ROW[:3], -1, *_ROW[4:]]),
        _response([*_ROW[:4], True, *_ROW[5:]]),
        _response([*_ROW[:4], "NaN", *_ROW[5:]]),
        _response([*_ROW[:-1], "Infinity"]),
        _response([*_ROW[:-1], "1e99999999"]),
        _response([*_ROW[:-1], -2]),
        {"code": False, "data": _response(_ROW)["data"]},
        {"code": 2002, "msg": "synthetic-only"},
        {"code": 0, "data": None},
        b'{"code":0,"code":0}',
        b"not json",
        httpx.ReadTimeout("synthetic-only"),
    ],
)
def test_unavailable_observation_is_never_published(
    monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    _mock_http(monkeypatch, payload)
    with pytest.raises(ValueError, match=r"^daily_basic observation unavailable$"):
        indicators.fetch_indicators(_PROVIDER, "", _DAY)


def test_documented_cap_before_exchange_filtering(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [[f"{920000 + i}.BJ", *_ROW[1:]] for i in range(5999)]
    _mock_http(monkeypatch, _response(_ROW, *rows))
    with pytest.raises(ValueError):
        indicators.fetch_indicators(_PROVIDER, "", _DAY)


def test_oversized_response_is_not_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = json.dumps(_response(_ROW)).encode().ljust(4_194_305)
    _mock_http(monkeypatch, raw)
    with pytest.raises(ValueError):
        indicators.fetch_indicators(_PROVIDER, "", _DAY)


@pytest.mark.parametrize("status", [301, 307, 403, 503])
def test_no_redirects_or_retry(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    requests = _mock_http(monkeypatch, _response(_ROW), status=status)
    with pytest.raises(ValueError):
        indicators.fetch_indicators(_PROVIDER, "", _DAY)
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("provider", "day"),
    [("tushare", _DAY), (_PROVIDER, date.max), (_PROVIDER, datetime(2025, 5, 12))],
)
def test_invalid_request_never_reads_environment(_isolate: Mock, provider: str, day: date) -> None:
    with pytest.raises(ValueError):
        indicators.fetch_indicators(provider, "", day)
    _isolate.assert_not_called()


def test_main_process_never_reads_environment(
    monkeypatch: pytest.MonkeyPatch, _isolate: Mock
) -> None:
    monkeypatch.setattr(indicators, "parent_process", lambda: None)
    with pytest.raises(ValueError):
        indicators.fetch_indicators(_PROVIDER, "", _DAY)
    _isolate.assert_not_called()


@pytest.mark.parametrize("token", [None, "", " ", " synthetic-only"])
def test_missing_credential_does_not_send(
    monkeypatch: pytest.MonkeyPatch, _isolate: Mock, token: str | None
) -> None:
    _isolate.return_value = token
    requests = _mock_http(monkeypatch, _response(_ROW))
    with pytest.raises(ValueError):
        indicators.fetch_indicators(_PROVIDER, "", _DAY)
    assert requests == []


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"600000.SH": "[]"},
        {"600000.SH": "{}"},
        {"600000.SH": '{"pb":"1","pb":"2"}'},
        {"600000.SH": '{"pb":1}'},
        {"600000.SH": '{"pb":null}'},
        {"600000.SH": '{"pb":"Infinity"}'},
        {"600000.SH": '{"pb":"2e0"}'},
        {"600000.SH": '{"pb_mrq":"1"}'},
        {"600000.SH": '{"close_cny":"0"}'},
        {"600000.SH": '{"turnover_pct":"-0.01"}'},
        {"600000.SH": '{"total_market_cap_cny":"-5"}'},
        {"920010.BJ": '{"pb":"1"}'},
        {"600000.SZ": '{"pb":"1"}'},
        {"600000.sh": '{"pb":"1"}'},
        {"600000.SH ": '{"pb":"1"}'},
        {"689009.SH": '{"pb":"1"}'},
    ],
)
def test_replay_rejects_bad_codes_fields_and_values(values: dict[str, str], _isolate: Mock) -> None:
    with pytest.raises(ValueError):
        indicators.parse_indicators(values)
    _isolate.assert_not_called()


def test_replay_known_ranges_without_transport(_isolate: Mock) -> None:
    codes = [
        "000001.SZ",
        "001200.SZ",
        "002001.SZ",
        "300001.SZ",
        "302132.SZ",
        "605001.SH",
        "688001.SH",
    ]
    fields = indicators.parse_indicators(dict.fromkeys(codes, '{"pe_ttm":"-2"}'))
    assert all(Decimal(row["pe_ttm"]) == -2 for row in fields.values())
    _isolate.assert_not_called()
