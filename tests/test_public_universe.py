"""Synthetic, offline tests for exchange calendars and dated BaoStock scope."""

from __future__ import annotations

import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from ashare_decision_engine.data.providers import public_universe as public

DAY = date(2025, 1, 2)
ISO = DAY.isoformat()
LEAP = date(2024, 2, 15)
DAYS = {f"2024-02-{i:02d}": "1" if i == 15 else "0" for i in range(1, 30)}


class Cursor:
    def __init__(self, fields, rows):
        self.fields = fields
        self.rows = rows
        self.index = -1
        self.error_code = "0"
        self.final_code = "0"
        self.day = ISO

    def next(self):
        self.index += 1
        if self.index < len(self.rows):
            return True
        self.error_code = self.final_code
        return False

    def get_row_data(self):
        return self.rows[self.index]


@pytest.fixture
def bs(monkeypatch):
    calendar = Cursor(["calendar_date", "is_trading_day"], [[ISO, "1"]])
    stocks = Cursor(["code", "tradeStatus", "code_name"], [["sh.600000", "1", "sample"]])
    sdk = SimpleNamespace(
        login=Mock(return_value=SimpleNamespace(error_code="0")),
        logout=Mock(),
        query_trade_dates=Mock(return_value=calendar),
        query_all_stock=Mock(return_value=stocks),
    )
    monkeypatch.setitem(sys.modules, "baostock", sdk)
    return sdk


def test_market_exact_scope_and_status(bs):
    stocks = bs.query_all_stock.return_value
    stocks.rows.extend(
        [code, "0", "not returned"]
        for code in (
            "sz.000001",
            "sz.300001",
            "sh.688001",
            "sh.689001",
            "sh.000001",
            "sz.399001",
            "sh.510001",
            "sz.150001",
            "sh.900001",
            "sz.200001",
            "bj.920001",
        )
    )
    assert public.fetch_universe("baostock_market", "ignored", DAY) == {
        "is_open": "1",
        "600000.SH": "1",
        "000001.SZ": "0",
        "300001.SZ": "0",
        "688001.SH": "0",
        "689001.SH": "0",
    }
    bs.login.assert_called_once_with()
    bs.query_trade_dates.assert_called_once_with(start_date=ISO, end_date=ISO)
    bs.query_all_stock.assert_called_once_with(day=ISO)
    bs.logout.assert_called_once_with()


def test_closed_market_skips_stock_query(bs):
    bs.query_trade_dates.return_value.rows = [[ISO, "0"]]
    assert public.fetch_universe("baostock_market", "", DAY) == {"is_open": "0"}
    bs.query_all_stock.assert_not_called()
    bs.logout.assert_called_once_with()


@pytest.mark.parametrize(
    "rows", [[], [[ISO, "1"], [ISO, "1"]], [[ISO, "2"]], [["2025-01-03", "1"]]]
)
def test_invalid_market_calendar_rejected_before_stock_query(bs, rows):
    bs.query_trade_dates.return_value.rows = rows
    with pytest.raises(ValueError):
        public.fetch_universe("baostock_market", "", DAY)
    bs.query_all_stock.assert_not_called()
    bs.logout.assert_called_once_with()


@pytest.mark.parametrize(
    "attributes",
    [
        {"day": None},
        {"day": "2025-01-03"},
        {"fields": ["code", "tradestatus", "code_name"]},
        {"fields": ["code", "code", "code_name"]},
        {"rows": []},
        {"rows": [["sz.399001", "0", "excluded"]]},
        {"rows": [["sh.600000", "1"]]},
        {"rows": [["sh.600000", "1", "sample"]] * 2},
        {"rows": [["sh.600000", "2", "sample"]]},
        {"rows": [["sh.600000", 1, "sample"]]},
        {"rows": [["sz.000001 ", "1", "sample"]]},
        {"error_code": "1"},
        {"final_code": "1"},
    ],
)
def test_bad_stock_observation_is_not_an_open_day_success(bs, attributes):
    vars(bs.query_all_stock.return_value).update(attributes)
    with pytest.raises(ValueError):
        public.fetch_universe("baostock_market", "", DAY)
    bs.logout.assert_called_once_with()


def test_unavailable_baostock(bs):
    bs.login.return_value.error_code = "42"
    with pytest.raises(ValueError):
        public.fetch_universe("baostock_market", "", DAY)
    bs.query_trade_dates.assert_not_called()
    bs.login.return_value.error_code = "0"
    bs.query_trade_dates.side_effect = RuntimeError("secret detail")
    with pytest.raises(ValueError) as exc:
        public.fetch_calendar("baostock_calendar", "", DAY)
    assert "secret detail" not in str(exc.value)
    bs.logout.assert_called_once_with()


def test_baostock_calendar_full_month(bs):
    bs.query_trade_dates.return_value.rows = list(reversed(DAYS.items()))
    result = public.fetch_calendar("baostock_calendar", "", LEAP)
    assert list(result.items()) == list(DAYS.items())
    bs.query_trade_dates.assert_called_once_with(start_date="2024-02-01", end_date="2024-02-29")
    bs.query_all_stock.assert_not_called()
    bs.logout.assert_called_once_with()


@pytest.mark.parametrize("defect", ["missing", "duplicate", "wrong_month", "bad_flag", "schema"])
def test_baostock_calendar_requires_all_dates(bs, defect):
    calendar = bs.query_trade_dates.return_value
    calendar.rows = list(DAYS.items())
    if defect == "missing":
        calendar.rows.pop()
    if defect == "duplicate":
        calendar.rows[0] = calendar.rows[1]
    if defect == "wrong_month":
        calendar.rows[0] = (ISO, "0")
    if defect == "bad_flag":
        calendar.rows[0] = ("2024-02-01", False)
    if defect == "schema":
        calendar.fields = ["date", "is_trading_day"]
    with pytest.raises(ValueError):
        public.fetch_calendar("baostock_calendar", "", LEAP)
    bs.query_all_stock.assert_not_called()


@pytest.fixture
def szse(monkeypatch):
    client = httpx.Client
    responses = []

    def handle(request):
        assert request.method == "GET"
        assert str(request.url) == public.CALENDAR_ENDPOINTS["szse_calendar"] + "?month=2024-02"
        return responses.pop(0)

    def offline(**kwargs):
        assert kwargs == {"timeout": 6, "trust_env": False, "follow_redirects": False}
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline)
    return responses


def _rows():
    return [{"jyrq": day, "jybz": status, "zrxh": 5} for day, status in DAYS.items()]


def test_szse_calendar_only_no_securities(szse):
    szse.extend(httpx.Response(200, json={"data": _rows()}) for _ in range(3))
    assert public.fetch_calendar("szse_calendar", "ignored", LEAP) == DAYS
    assert public.fetch_universe("szse_calendar", "ignored", LEAP) == {"is_open": "1"}
    assert public.fetch_universe("szse_calendar", "", LEAP.replace(day=1)) == {"is_open": "0"}
    assert not szse


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"Location": "https://example.org/"}),
        httpx.Response(200, content=b" " * (public._MAX_BYTES + 1)),
        httpx.Response(200, content=b'{"data":0,"data":[]}'),
        httpx.Response(200, json={"data": [None]}),
        httpx.Response(200, json={"data": _rows()[1:]}),
        httpx.Response(200, json={"data": _rows()[1:] + _rows()[-1:]}),
        httpx.Response(200, json={"data": [*_rows()[:-1], {"jyrq": ISO, "jybz": "1"}]}),
        httpx.Response(200, json={"data": [*_rows()[:-1], {"jyrq": "2024-02-29", "jybz": True}]}),
    ],
)
def test_szse_never_infers_missing_status_even_for_other_day(szse, response):
    szse.append(response)
    with pytest.raises(ValueError):
        public.fetch_universe("szse_calendar", "", LEAP)


def test_scope_and_provider_isolation(bs):
    with pytest.raises(ValueError):
        public.fetch_universe("baostock_market", "", date.max)
    with pytest.raises(ValueError):
        public.fetch_universe("baostock_calendar", "", DAY)
    with pytest.raises(ValueError):
        public.fetch_calendar("baostock_market", "", DAY)
    with pytest.raises(ValueError):
        public.fetch_calendar("baostock_calendar", "", ISO)
    bs.login.assert_not_called()
