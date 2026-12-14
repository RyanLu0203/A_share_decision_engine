"""Bounded, single-market financing pages. Tests never contact any provider."""

import json
from datetime import date
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return import_module("flow_eastmoney")


def _row(**changes: object) -> dict[str, object]:
    return {
        "DIM_DATE": "2014-04-02 00:00:00",
        "SCDM": "007",
        "RZYE": 123456789000,
        "RZMRE": 20,
        "RZCHE": 30,
        "RZJME": -10,
        **changes,
    }


def _raw(*rows: dict[str, object], **changes: object) -> bytes:
    page = {"pages": 1, "count": len(rows), "data": rows, **changes}
    return json.dumps({"success": True, "message": "ok", "code": 0, "result": page}).encode()


@pytest.mark.parametrize(
    ("year", "market", "start", "end"),
    [
        (2014, "007", "2014-04-02", "2014-12-31"),
        (2020, "001", "2020-01-01", "2020-12-31"),
        (2024, "001", "2024-01-01", "2024-03-28"),
    ],
)
def test_download_is_pinned_to_one_bounded_market(
    adapter: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    year: int,
    market: str,
    start: str,
    end: str,
) -> None:
    url = adapter.url_for(year, market)
    parsed = urlsplit(url)
    assert parsed.netloc == "datacenter-web.eastmoney.com"
    params = parse_qs(parsed.query)
    assert params["reportName"] == ["RPTA_WEB_RZRQ_LSSH"]
    assert params["filter"] == [f"(SCDM={market})(DIM_DATE>='{start}')(DIM_DATE<='{end}')"]
    assert params["columns"] == ["DIM_DATE,SCDM,RZYE,RZMRE,RZCHE,RZJME"]

    def fetch(provider: str, request: str) -> bytes:
        assert (provider, request) == ("eastmoney_margin", url)
        return b"unchanged"

    monkeypatch.setattr(adapter, "fetch_exchange", fetch)
    assert adapter.fetch_year(year, market) == b"unchanged"


def test_cny_and_net_sign(adapter: ModuleType) -> None:
    raw = _raw(_row(), _row(DIM_DATE="2014-04-03 00:00:00", RZMRE=50, RZJME=20))
    assert adapter.parse_year(2014, "007", raw) == {
        date(2014, 4, 2): (123456789000, 20, 30),
        date(2014, 4, 3): (123456789000, 50, 30),
    }
    raw = _raw(_row(SCDM="001", DIM_DATE="2024-03-28 00:00:00"))
    assert adapter.parse_year(2024, "001", raw) == {date(2024, 3, 28): (123456789000, 20, 30)}


@pytest.mark.parametrize(
    ("year", "market"), [(2013, "007"), (2025, "001"), (2014.0, "007"), (2014, "001)(SCDM=007")]
)
def test_out_of_scope_requests_rejected(adapter: ModuleType, year: Any, market: str) -> None:
    with pytest.raises(ValueError):
        adapter.url_for(year, market)
    with pytest.raises(ValueError):
        adapter.parse_year(year, market, _raw(_row()))


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        pytest.param(b"[" * 2000, id="excessive-nesting"),
        pytest.param(b"x" * 65537, id="oversized-page"),
        b'{"code":0,"code":0}',
        _raw(),
        _raw(_row(), pages=2),
        _raw(_row(), count=True),
        _raw(_row(), count=2),
        _raw(_row()).replace(b"true", b"false"),
        _raw(_row(SCDM="001")),
        _raw(_row(DIM_DATE="2014-04-01 00:00:00")),
        _raw(_row(DIM_DATE="2014-04-02 09:00:00")),
        _raw(_row(DIM_DATE="2014-04-05 00:00:00")),
        _raw(_row(), _row()),
        _raw(_row(DIM_DATE="2014-04-03 00:00:00"), _row()),
        _raw(_row(RZYE=-1)),
        _raw(_row(RZMRE=20.0)),
        _raw(_row(RZCHE="30")),
        _raw(_row(RZJME=None)),
        _raw(_row(RZJME=10)),
        _raw(_row(RZJME=True, RZMRE=31)),
    ],
)
def test_rejects_inconsistent_source_evidence(adapter: ModuleType, raw: bytes) -> None:
    with pytest.raises(ValueError):
        adapter.parse_year(2014, "007", raw)


def test_excludes_last_session_without_next_disclosure_date(adapter: ModuleType) -> None:
    with pytest.raises(ValueError, match="out-of-scope"):
        adapter.parse_year(2024, "007", _raw(_row(DIM_DATE="2024-03-29 00:00:00")))
