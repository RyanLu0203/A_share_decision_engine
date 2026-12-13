"""Offline fixtures for the two independent sovereign rate series."""

import json
from datetime import date, datetime
from functools import partial

import httpx
import pytest

from ashare_decision_engine.data.providers.public_rates import ENDPOINTS, fetch_rates

DAY = date(2025, 1, 2)
CN = {"qxmc": "中债国债收益率曲线", "workTime": "2025-01-02", "oneYear": "0", "tenYear": "2.50"}
US = """<entry><content><m:properties>
    <d:NEW_DATE>2025-01-02T00:00:00</d:NEW_DATE>
    <d:BC_2YEAR>-0.15</d:BC_2YEAR><d:BC_10YEAR>2.17</d:BC_10YEAR>
    <d:BC_30YEAR>3.28</d:BC_30YEAR>
</m:properties></content></entry>"""


def _feed(entries: str) -> str:
    return f"""<feed xmlns="http://www.w3.org/2005/Atom"
        xmlns:d="http://schemas.microsoft.com/ado/2007/08/dataservices"
        xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">
        <title>DailyTreasuryYieldCurveRateData</title>{entries}</feed>"""


def _mock(monkeypatch: pytest.MonkeyPatch, body: str, status: int = 200) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, text=body)

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(reply))
    )
    return requests


def test_chinabond_day_and_units(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _mock(monkeypatch, json.dumps([CN]))
    assert fetch_rates("chinabond", "000001.SZ", DAY) == {"cn_1y_pct": "0", "cn_10y_pct": "2.50"}
    (request,) = requests
    assert request.method == "GET"
    assert str(request.url.copy_with(query=None)) == ENDPOINTS["chinabond"]
    assert dict(request.url.params) == {
        "startDate": "2025-01-02",
        "endDate": "2025-01-02",
        "gjqx": "0",
        "locale": "cn_ZH",
    }


def test_us_treasury_uses_local_observation_date_only(monkeypatch: pytest.MonkeyPatch) -> None:
    other = US.replace("01-02", "01-03").replace("2.17", "1.72")
    requests = _mock(monkeypatch, _feed(other + US))
    assert fetch_rates("us_treasury", "000001.SZ", DAY) == {
        "us_2y_pct": "-0.15",
        "us_10y_pct": "2.17",
    }
    (request,) = requests
    assert request.method == "GET"
    assert str(request.url.copy_with(query=None)) == ENDPOINTS["us_treasury"]
    assert dict(request.url.params) == {
        "data": "daily_treasury_yield_curve",
        "field_tdr_date_value_month": "202501",
    }


@pytest.mark.parametrize(
    "body",
    [
        "[]",
        json.dumps([CN, CN]),
        json.dumps([CN | {"workTime": "2024-12-31"}]),
        json.dumps([CN | {"qxmc": "其他债券曲线"}]),
        json.dumps([CN | {"tenYear": None}]),
        json.dumps([CN | {"oneYear": "NaN"}]),
        json.dumps([CN | {"oneYear": "2.5%"}]),
        json.dumps([CN]).replace('"tenYear":', '"tenYear":"1.23","tenYear":'),
    ],
)
def test_chinabond_rejects_ambiguous_or_bad_data(
    monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    _mock(monkeypatch, body)
    with pytest.raises(ValueError):
        fetch_rates("chinabond", "000001.SZ", DAY)


@pytest.mark.parametrize(
    "body",
    [
        _feed(US.replace("01-02", "01-03")),
        _feed(US + US),
        _feed(US.replace("2.17", "")),
        _feed(US.replace("BC_10YEAR", "BC_2YEAR")),
        _feed(US.replace("<d:BC_2YEAR>", '<d:BC_2YEAR m:null="true">')),
        _feed(US).replace("DailyTreasuryYieldCurveRateData", "DailyTreasuryRealYieldCurveRateData"),
        "<!DOCTYPE feed>" + _feed(US),
        "<broken>",
    ],
)
def test_treasury_rejects_ambiguous_or_bad_data(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    _mock(monkeypatch, body)
    with pytest.raises(ValueError):
        fetch_rates("us_treasury", "000001.SZ", DAY)


def test_rate_source_and_date_checked_before_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _mock(monkeypatch, "[]")
    with pytest.raises(ValueError, match="unknown"):
        fetch_rates("other", "000001.SZ", DAY)
    with pytest.raises(ValueError, match="date"):
        fetch_rates("chinabond", "000001.SZ", datetime(2025, 1, 2))
    assert not requests


def test_oversize_and_network_failures_are_not_missing_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock(monkeypatch, "x" * 524289)
    with pytest.raises(ValueError, match="budget"):
        fetch_rates("chinabond", "000001.SZ", DAY)
    _mock(monkeypatch, "", 503)
    with pytest.raises(httpx.HTTPStatusError):
        fetch_rates("us_treasury", "000001.SZ", DAY)
