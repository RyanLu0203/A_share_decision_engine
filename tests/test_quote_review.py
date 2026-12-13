"""Offline checks for public quote selection and the unadjusted Tencent projection."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import localcontext
from itertools import permutations
from typing import Any

import httpx
import pytest

from ashare_decision_engine.data.providers.tencent_quote import TENCENT_URL, fetch_tencent
from ashare_decision_engine.data.quote_review import (
    FIELDS,
    PRICE_FIELDS,
    check_scope,
    review_quotes,
    validate_quote,
)

_DAY = date(2025, 5, 12)
_CUTOFF = datetime(2025, 5, 12, 7, 30, tzinfo=UTC)
_PRICES = {"open_cny": "10", "high_cny": "11", "low_cny": "9", "close_cny": "10.50"}
_FULL = {**_PRICES, "volume_shares": "100000", "amount_cny": "1000000"}


def test_final_review_is_independent_of_completion_order() -> None:
    quotes = {
        "tencent": _PRICES,
        "eastmoney": dict(_FULL, close_cny="10.5", amount_cny="1000001"),
        "baostock": _FULL,
    }
    expected = review_quotes(quotes)
    for arrival in permutations(quotes):
        assert review_quotes({name: quotes[name] for name in arrival}) == expected
    assert expected["status"] == "RECONCILED"
    assert expected["ranked_sources"] == ["baostock", "eastmoney", "tencent"]
    assert expected["fields"]["close_cny"] == {
        "value": "10.50",
        "provider": "baostock",
        "support": ["baostock", "eastmoney", "tencent"],
    }
    assert expected["fields"]["amount_cny"] == {
        "value": "1000000",
        "provider": "baostock",
        "support": ["baostock", "eastmoney"],
    }


def test_coverage_before_priority_and_no_invented_trading_totals() -> None:
    absent = review_quotes({})
    assert absent["status"] == "UNAVAILABLE"
    assert absent["missing"] == list(FIELDS)
    assert not absent["fields"]
    partial = review_quotes({"tencent": _PRICES})
    assert partial["status"] == "PARTIAL"
    assert partial["missing"] == ["volume_shares", "amount_cny"]
    quotes = {
        "baostock": dict(_PRICES, volume_shares="100000"),
        "eastmoney": _FULL,
        "tencent": _PRICES,
    }
    result = review_quotes(quotes)
    assert result["status"] == "DEGRADED"
    assert result["ranked_sources"] == ["eastmoney", "baostock", "tencent"]
    assert result["fields"]["amount_cny"]["support"] == ["eastmoney"]
    assert result["fields"]["close_cny"]["provider"] == "eastmoney"


@pytest.mark.parametrize("field", PRICE_FIELDS)
def test_any_price_disagreement_withholds_the_whole_bar(field: str) -> None:
    other = dict(_PRICES)
    other[field] = {
        "open_cny": "10.01",
        "high_cny": "11.01",
        "low_cny": "8.99",
        "close_cny": "10.500001",
    }[field]
    result = review_quotes({"tencent": other, "baostock": _FULL, "eastmoney": _FULL})
    assert result["status"] == "CONFLICT"
    assert result["conflicts"] == {
        field: {"baostock": _PRICES[field], "eastmoney": _PRICES[field], "tencent": other[field]}
    }
    assert set(result["fields"]) == {"volume_shares", "amount_cny"}


@pytest.mark.parametrize(
    ("field", "volume", "amount", "at_limit", "over_limit"),
    [
        ("volume_shares", "200000", "2000000", "200100", "200101"),
        ("volume_shares", "10000", "100000", "10010", "10011"),
        ("amount_cny", "200000", "2000000", "2001000", "2001000.01"),
        ("amount_cny", "10000", "100000", "100100", "100100.01"),
    ],
)
def test_absolute_and_relative_tolerances_must_both_hold(
    field: str, volume: str, amount: str, at_limit: str, over_limit: str
) -> None:
    primary = dict(_PRICES, volume_shares=volume, amount_cny=amount)
    other = {**primary, field: at_limit}
    result = review_quotes({"baostock": primary, "eastmoney": other})
    assert result["status"] == "RECONCILED"
    assert result["fields"][field]["value"] == primary[field]
    other[field] = over_limit
    result = review_quotes({"baostock": primary, "eastmoney": other})
    assert result["status"] == "CONFLICT"
    assert set(result["conflicts"]) == {field}
    assert field not in result["fields"]
    assert set(PRICE_FIELDS) <= result["fields"].keys()


def test_caller_decimal_context_cannot_hide_a_conflict() -> None:
    quotes = {"baostock": _FULL, "eastmoney": dict(_FULL, amount_cny="1001000.01")}
    expected = review_quotes(quotes)
    assert expected["status"] == "CONFLICT"
    with localcontext() as ctx:
        ctx.prec = 4
        assert review_quotes(quotes) == expected
        # Average price 11.0110001 exceeds the maximum 11 * 1.001.
        with pytest.raises(ValueError, match="volume and value"):
            validate_quote("baostock", dict(_FULL, amount_cny="1101100.01"))


@pytest.mark.parametrize(
    "value", ["", "0", "-1", " 10", "1e1", "NaN", "Inf", "10.0000000000001", "9" * 19]
)
def test_invalid_price_before_preview(value: str) -> None:
    with pytest.raises(ValueError):
        validate_quote("baostock", dict(_FULL, open_cny=value))


@pytest.mark.parametrize(
    ("provider", "quote"),
    [
        ("other", _PRICES),
        ("tencent", _FULL),
        ("baostock", {"close_cny": "10"}),
        ("eastmoney", dict(_FULL, adjusted="0")),
        ("eastmoney", dict(_FULL, high_cny="10")),
        ("baostock", dict(_FULL, volume_shares="100000.1")),
        ("baostock", dict(_PRICES, amount_cny="1000000")),
        ("eastmoney", dict(_FULL, volume_shares="1000")),
    ],
)
def test_incomplete_or_inconsistent_observations_block_review(
    provider: str, quote: dict[str, str]
) -> None:
    with pytest.raises(ValueError):
        review_quotes({provider: quote})


def test_earliest_eod_decision_time_uses_shanghai_cutoff() -> None:
    for symbol in ("000001.SZ", "300001.SZ", "600000.SH", "688001.SH"):
        check_scope(symbol, _DAY, _CUTOFF)
    check_scope("000001.SZ", _DAY, datetime.fromisoformat("2025-05-12T15:30:00+08:00"))
    for clock in (_CUTOFF.replace(tzinfo=None), _CUTOFF - timedelta(microseconds=1)):
        with pytest.raises(ValueError):
            check_scope("000001.SZ", _DAY, clock)
    with pytest.raises(ValueError):
        check_scope("000001.SZ", _DAY + timedelta(days=1), _CUTOFF)
    for symbol in ("000001.SH", "600000.SZ", "000001", "920001.BJ", "000001.sz"):
        with pytest.raises(ValueError):
            check_scope(symbol, _DAY, _CUTOFF)


def _mock_tencent(monkeypatch: pytest.MonkeyPatch, payload: bytes, status: int = 200) -> None:
    real_client = httpx.Client

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url).split("?")[0] == TENCENT_URL
        assert dict(request.url.params) == {"param": "sz000001,day,2025-05-12,2025-05-12,1,"}
        return httpx.Response(status, content=payload)

    def offline_client(**kwargs: Any) -> httpx.Client:
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        assert 0 < kwargs["timeout"] <= 15
        return real_client(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline_client)


_ROW = ["2025-05-12", "10", "10.50", "11", "9", "9876"]


def _response(series: dict[str, object], *, code: object = 0, symbol: str = "sz000001") -> bytes:
    return json.dumps({"code": code, "data": {symbol: series}}).encode()


def test_tencent_uses_only_unadjusted_ohlc_and_omits_unknown_volume_units(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adjusted = ["2025-05-12", "30", "31", "32", "29", "100"]
    _mock_tencent(
        monkeypatch,
        _response({"day": [[*_ROW, "extra"]], "qfqday": [adjusted], "hfqday": [adjusted]}),
    )
    assert fetch_tencent("000001.SZ", _DAY) == _PRICES


@pytest.mark.parametrize(
    "payload",
    [
        b"not-json",
        _response({"day": [_ROW]}).ljust(524289),
        _response({"day": [_ROW]}, code=False),
        _response({"day": [_ROW]}, code=1),
        _response({"day": [_ROW]}, code="0"),
        _response({"day": [_ROW]}, symbol="sz000002"),
        _response({"qfqday": [_ROW]}),
        _response({"hfqday": [_ROW]}),
        _response({"day": []}),
        _response({"day": [_ROW, _ROW]}),
        _response({"day": [_ROW[:5]]}),
        _response({"day": [["2025-05-09", *_ROW[1:]]]}),
    ],
    ids=[
        "json",
        "size",
        "bool",
        "nonzero",
        "string",
        "symbol",
        "qfq",
        "hfq",
        "empty",
        "duplicate",
        "truncated",
        "date",
    ],
)
def test_tencent_rejects_wrong_scope_or_payload(
    monkeypatch: pytest.MonkeyPatch, payload: bytes
) -> None:
    _mock_tencent(monkeypatch, payload)
    with pytest.raises((ValueError, KeyError)):
        fetch_tencent("000001.SZ", _DAY)


@pytest.mark.parametrize("volume", ["0", "-1", "NaN", "Infinity", "1_2", "+2", " 1 "])
def test_tencent_requires_evidence_of_actual_trade(
    monkeypatch: pytest.MonkeyPatch, volume: str
) -> None:
    _mock_tencent(monkeypatch, _response({"day": [[*_ROW[:5], volume]]}))
    with pytest.raises(ValueError):
        fetch_tencent("000001.SZ", _DAY)


@pytest.mark.parametrize("status", [302, 503])
def test_tencent_does_not_promote_http_errors(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _mock_tencent(monkeypatch, _response({"day": [_ROW]}), status=status)
    with pytest.raises(httpx.HTTPStatusError):
        fetch_tencent("000001.SZ", _DAY)
