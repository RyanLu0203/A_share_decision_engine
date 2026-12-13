"""Offline public quote adapter tests. Both optional SDK modules are synthetic."""

from __future__ import annotations

import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ashare_decision_engine.data.providers.baostock import BAOSTOCK_DAILY_FIELDS
from ashare_decision_engine.data.providers.common import ProviderError
from ashare_decision_engine.data.providers.public_quotes import ENDPOINTS, fetch_quote

DAY = date(2025, 1, 2)
BAO = {
    "date": DAY.isoformat(),
    "code": "sz.000001",
    "open": "10.5000",
    "high": "12.0000",
    "low": "9.0000",
    "close": "11.0000",
    "preclose": "10.0000",
    "volume": "12300",
    "amount": "134999.1234",
    "adjustflag": "3",
    "tradestatus": "1",
}
EAST = {
    "日期": DAY,
    "股票代码": "600001",
    "开盘": 10.5,
    "最高": 12,
    "最低": 9.0,
    "收盘": 11.0,
    "成交量": 123,
    "成交额": 134999.1234,
    "涨跌幅": 10.0,
}


@pytest.fixture(autouse=True)
def sdk(monkeypatch):
    bao = SimpleNamespace(
        login=Mock(return_value=SimpleNamespace(error_code="0")),
        logout=Mock(),
        query_history_k_data_plus=Mock(return_value=[BAO]),
    )
    ak = SimpleNamespace(stock_zh_a_hist=Mock(return_value=[EAST]))
    monkeypatch.setitem(sys.modules, "baostock", bao)
    monkeypatch.setitem(sys.modules, "akshare", ak)
    return bao, ak


def test_baostock_uses_anonymous_session_and_native_shares(sdk):
    bao, ak = sdk
    result = fetch_quote("baostock", "000001.SZ", DAY)
    assert result == {
        "open_cny": "10.5000",
        "high_cny": "12.0000",
        "low_cny": "9.0000",
        "close_cny": "11.0000",
        "volume_shares": "12300",
        "amount_cny": "134999.1234",
    }
    bao.login.assert_called_once_with()
    bao.query_history_k_data_plus.assert_called_once_with(
        code="sz.000001",
        fields=BAOSTOCK_DAILY_FIELDS,
        frequency="d",
        adjustflag="3",
        start_date="2025-01-02",
        end_date="2025-01-02",
    )
    bao.logout.assert_called_once_with()
    ak.stock_zh_a_hist.assert_not_called()


def test_eastmoney_requests_exact_day_and_converts_lots_only(sdk):
    bao, ak = sdk
    frame = SimpleNamespace(columns=list(EAST), to_dict=Mock(return_value=[EAST]))
    ak.stock_zh_a_hist.return_value = frame
    result = fetch_quote("eastmoney", "600001.SH", DAY)
    assert result == {
        "open_cny": "10.5",
        "high_cny": "12",
        "low_cny": "9.0",
        "close_cny": "11.0",
        "volume_shares": "12300",
        "amount_cny": "134999.1234",
    }
    ak.stock_zh_a_hist.assert_called_once_with(
        symbol="600001",
        period="daily",
        start_date="20250102",
        end_date="20250102",
        adjust="",
    )
    frame.to_dict.assert_called_once_with(orient="records")
    bao.login.assert_not_called()


def test_eastmoney_sdk_renamed_method_and_decimal_strings(sdk):
    _, ak = sdk
    del ak.stock_zh_a_hist
    ak.stock_zh_a_hist_em = Mock(
        return_value=[
            {
                **EAST,
                "日期": DAY.isoformat(),
                "股票代码": "000001",
                "成交量": "1.23e2",
                "成交额": "1.34999123456789E+5",
            }
        ]
    )
    result = fetch_quote("eastmoney", "000001.SZ", DAY)
    assert result["volume_shares"] == "12300"
    assert result["amount_cny"] == "134999.123456789"
    assert ak.stock_zh_a_hist_em.call_args.kwargs["symbol"] == "000001"


def test_unavailable_amount_is_omitted_never_imputed(sdk):
    bao, ak = sdk
    bao.query_history_k_data_plus.return_value = [{**BAO, "amount": ""}]
    ak.stock_zh_a_hist.return_value = [{k: v for k, v in EAST.items() if k != "成交额"}]
    assert "amount_cny" not in fetch_quote("baostock", "000001.SZ", DAY)
    assert "amount_cny" not in fetch_quote("eastmoney", "600001.SH", DAY)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [BAO, BAO],
        [{**BAO, "code": "sh.000001"}],
        [{**BAO, "date": "2025-01-01"}],
        [{**BAO, "adjustflag": "2"}],
        [{**BAO, "tradestatus": "0"}],
        [{**BAO, "volume": "0"}],
        [{**BAO, "high": "9"}],
        [{**BAO, "amount": "secret-row"}],
    ],
)
def test_baostock_rejects_empty_duplicated_adjusted_or_invalid_quotes(sdk, rows):
    bao, _ = sdk
    bao.query_history_k_data_plus.return_value = rows
    with pytest.raises((ValueError, ProviderError)) as error:
        fetch_quote("baostock", "000001.SZ", DAY)
    assert "secret-row" not in str(error.value)
    bao.logout.assert_called_once_with()


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [EAST, EAST],
        [{**EAST, "日期": "2025-01-01"}],
        [{**EAST, "股票代码": "600002"}],
        [{**EAST, "交易状态": "停牌"}],
        [{**EAST, "复权": "qfq"}],
        [{**EAST, "开盘": None}],
        [{**EAST, "收盘": 13}],
        [{**EAST, "成交量": 0}],
        [{**EAST, "成交量": 1.5}],
        [{**EAST, "成交额": 0}],
        [{**EAST, "成交量": True}],
        [{**EAST, "最低": float("nan")}],
        [{**EAST, "最高": float("inf")}],
    ],
)
def test_eastmoney_rejects_missing_wrong_session_or_invalid_quotes(sdk, rows):
    _, ak = sdk
    ak.stock_zh_a_hist.return_value = rows
    with pytest.raises(ValueError):
        fetch_quote("eastmoney", "600001.SH", DAY)


def test_no_retry_or_upstream_error_text(sdk):
    bao, ak = sdk
    ak.stock_zh_a_hist_em = Mock()
    ak.stock_zh_a_hist.side_effect = RuntimeError("secret-row")
    bao.query_history_k_data_plus.side_effect = RuntimeError("secret-row")
    for provider in ("baostock", "eastmoney"):
        with pytest.raises((ProviderError, ValueError)) as error:
            fetch_quote(provider, "600001.SH", DAY)
        assert "secret-row" not in str(error.value)
    ak.stock_zh_a_hist_em.assert_not_called()
    bao.logout.assert_called_once_with()


@pytest.mark.parametrize(
    "provider,symbol,day",
    [
        ("invalid", "000001.SZ", DAY),
        ("baostock", "000001.SH", DAY),
        ("eastmoney", "600001.SZ", DAY),
        ("eastmoney", "920001.BJ", DAY),
        ("baostock", "200001.SZ", DAY),
        ("baostock", "510300.SH", DAY),
        ("eastmoney", "600001.SH", date.max),
    ],
)
def test_unsupported_scope_precedes_sdk_calls(sdk, provider, symbol, day):
    bao, ak = sdk
    with pytest.raises(ValueError):
        fetch_quote(provider, symbol, day)
    assert {"baostock", "eastmoney"} <= ENDPOINTS.keys()
    bao.login.assert_not_called()
    ak.stock_zh_a_hist.assert_not_called()
