"""Offline fixtures for exact-session public valuation evidence."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from ashare_decision_engine.data.providers.public_valuation import ENDPOINTS, fetch_valuation

_DAY = date(2025, 5, 12)
_BAO = "baostock_valuation"
_EM = "eastmoney_valuation"
_BAO_ROW: dict[str, object] = {
    "date": "2025-05-12",
    "code": "sz.000001",
    "adjustflag": "3",
    "tradestatus": "1",
    "volume": "500",
    "peTTM": "-5.123456",
    "pbMRQ": "1.01",
    "psTTM": "3E-2",
    "turn": "2.5",
}
_EM_ROW: dict[str, object] = {
    "SECUCODE": "600000.SH",
    "SECURITY_CODE": "600000",
    "TRADE_DATE": "2025-05-12 00:00:00",
    "CLOSE_PRICE": 12,
    "PE_TTM": -5.12345678,
    "PE_LAR": 7,
    "PB_MRQ": 1.01,
    "PS_TTM": 0.03,
    "TOTAL_MARKET_CAP": 12000000.12,
    "NOTLIMITED_MARKETCAP_A": 6000000,
}


def _mock_bao(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, object]], login: str = "0"
) -> tuple[Mock, Mock]:
    cursor = SimpleNamespace(
        fields=list(_BAO_ROW),
        error_code="0",
        next=Mock(side_effect=[True] * len(rows) + [False]),
        get_row_data=Mock(side_effect=[list(row.values()) for row in rows]),
    )
    query, logout = Mock(return_value=cursor), Mock()
    module = SimpleNamespace(
        login=Mock(return_value=SimpleNamespace(error_code=login)),
        query_history_k_data_plus=query,
        logout=logout,
    )
    monkeypatch.setitem(sys.modules, "baostock", module)
    return query, logout


def test_bao_unadjusted_only_and_percent_not_fraction(monkeypatch: pytest.MonkeyPatch) -> None:
    query, logout = _mock_bao(monkeypatch, [_BAO_ROW])
    assert fetch_valuation(_BAO, "000001.SZ", _DAY) == {
        "pe_ttm": "-5.123456",
        "pb_mrq": "1.01",
        "ps_ttm": "0.03",
        "turnover_pct": "2.5",
    }
    query.assert_called_once_with(
        code="sz.000001",
        fields="date,code,adjustflag,tradestatus,volume,peTTM,pbMRQ,psTTM,turn",
        start_date="2025-05-12",
        end_date="2025-05-12",
        frequency="d",
        adjustflag="3",
    )
    logout.assert_called_once_with()


def test_bao_nulls_are_not_zeroes(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {**_BAO_ROW, "code": "sh.600000", "peTTM": "", "pbMRQ": None, "turn": ""}
    _mock_bao(monkeypatch, [row])
    assert fetch_valuation(_BAO, "600000.SH", _DAY) == {"ps_ttm": "0.03"}


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [_BAO_ROW, _BAO_ROW],
        [{**_BAO_ROW, "code": "sh.000001"}],
        [{**_BAO_ROW, "date": "2025-05-09"}],
        [{**_BAO_ROW, "adjustflag": "2"}],
        [{**_BAO_ROW, "tradestatus": "0"}],
        [{**_BAO_ROW, "volume": "0"}],
        [{**_BAO_ROW, "volume": "3.5"}],
        [{**_BAO_ROW, "turn": "-1"}],
        [{**_BAO_ROW, "turn": "NaN"}],
        [{**_BAO_ROW, "psTTM": "Infinity"}],
        [{**_BAO_ROW, "peTTM": "", "pbMRQ": "", "psTTM": "", "turn": None}],
    ],
)
def test_bao_bad_observations(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, object]]
) -> None:
    _, logout = _mock_bao(monkeypatch, rows)
    with pytest.raises(ValueError):
        fetch_valuation(_BAO, "000001.SZ", _DAY)
    logout.assert_called_once_with()


def test_bao_failed_session_never_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    query, _ = _mock_bao(monkeypatch, [_BAO_ROW], login="1")
    with pytest.raises(ValueError):
        fetch_valuation(_BAO, "000001.SZ", _DAY)
    query.assert_not_called()


def test_bao_failed_query_closes_session(monkeypatch: pytest.MonkeyPatch) -> None:
    query, logout = _mock_bao(monkeypatch, [])
    query.side_effect = RuntimeError("private upstream text")
    with pytest.raises(ValueError, match=r"^BaoStock valuation unavailable$"):
        fetch_valuation(_BAO, "000001.SZ", _DAY)
    logout.assert_called_once_with()


def _mock_em(monkeypatch: pytest.MonkeyPatch, result: object, **extra: object) -> None:
    real_client = httpx.Client
    payload = {"code": 0, "success": True, "result": result, **extra}

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url).split("?")[0] == ENDPOINTS[_EM]
        assert request.url.params["reportName"] == "RPT_VALUEANALYSIS_DET"
        assert (
            request.url.params["filter"] == """(SECURITY_CODE="600000")(TRADE_DATE='2025-05-12')"""
        )
        assert request.url.params["pageSize"] == "2"
        return httpx.Response(200, content=json.dumps(payload).encode())

    def offline_client(**kwargs: Any) -> httpx.Client:
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        assert 0 < kwargs["timeout"] <= 15
        return real_client(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline_client)


def test_em_uses_ttm_mrq_and_total_cap_without_assuming_trade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_em(monkeypatch, {"count": 1, "data": [_EM_ROW]})
    assert fetch_valuation(_EM, "600000.SH", _DAY) == {
        "pe_ttm": "-5.12345678",
        "pb_mrq": "1.01",
        "ps_ttm": "0.03",
        "total_market_cap_cny": "12000000.12",
    }


def test_em_nulls_never_fall_back_to_static_or_float(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {**_EM_ROW, "PE_TTM": None, "TOTAL_MARKET_CAP": "", "PB_MRQ": None}
    _mock_em(monkeypatch, {"count": 1, "data": [row]})
    assert fetch_valuation(_EM, "600000.SH", _DAY) == {"ps_ttm": "0.03"}


@pytest.mark.parametrize(
    "patch",
    [
        {"SECUCODE": "600000.SZ"},
        {"SECURITY_CODE": "600001"},
        {"TRADE_DATE": "2025-05-09 00:00:00"},
        {"TRADE_DATE": "2025-05-12 09:30:00"},
        {"CLOSE_PRICE": 0},
        {"TOTAL_MARKET_CAP": -1},
        {"TOTAL_MARKET_CAP": float("inf")},
        {"PE_TTM": float("nan")},
        {"PB_MRQ": True},
        {"PS_TTM": "1,231"},
        {"PE_TTM": None, "PB_MRQ": None, "PS_TTM": None, "TOTAL_MARKET_CAP": None},
    ],
)
def test_em_bad_observation(monkeypatch: pytest.MonkeyPatch, patch: dict[str, object]) -> None:
    _mock_em(monkeypatch, {"count": 1, "data": [{**_EM_ROW, **patch}]})
    with pytest.raises(ValueError):
        fetch_valuation(_EM, "600000.SH", _DAY)


@pytest.mark.parametrize(
    "result",
    [
        None,
        {},
        {"count": 1, "data": []},
        {"count": True, "data": [_EM_ROW]},
        {"count": 1, "data": [_EM_ROW, _EM_ROW]},
        {"count": 2, "data": [_EM_ROW]},
    ],
)
def test_em_unexpected_result(monkeypatch: pytest.MonkeyPatch, result: object) -> None:
    _mock_em(monkeypatch, result)
    with pytest.raises(ValueError):
        fetch_valuation(_EM, "600000.SH", _DAY)


@pytest.mark.parametrize("extra", [{"code": 1}, {"code": False}, {"success": False}])
def test_em_error_response(monkeypatch: pytest.MonkeyPatch, extra: dict[str, object]) -> None:
    _mock_em(monkeypatch, {"count": 1, "data": [_EM_ROW]}, **extra)
    with pytest.raises(ValueError):
        fetch_valuation(_EM, "600000.SH", _DAY)


@pytest.mark.parametrize(
    ("provider", "symbol", "day"),
    [
        ("eastmoney", "000001.SZ", _DAY),
        (_EM, "000001.SH", _DAY),
        (_BAO, "600000.SZ", _DAY),
        (_BAO, "900001.BJ", _DAY),
        (_EM, "000001.SZ ", _DAY),
        (_EM, "600000.SH", date.max),
        (_BAO, "000001.SZ", datetime(2025, 5, 12)),
    ],
)
def test_reject_bad_scope_before_loading_clients(
    monkeypatch: pytest.MonkeyPatch, provider: str, symbol: str, day: date
) -> None:
    monkeypatch.setitem(sys.modules, "httpx", None)
    monkeypatch.setitem(sys.modules, "baostock", None)
    with pytest.raises(ValueError):
        fetch_valuation(provider, symbol, day)
