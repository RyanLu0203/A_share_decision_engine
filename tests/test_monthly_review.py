"""Offline two-stage month observation, validation, and deterministic replay."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import pytest

from ashare_decision_engine.data.providers import (
    monthly_indicators,
    monthly_valuation,
    public_universe,
)
from ashare_decision_engine.orchestration import monthly_review as review
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt

_MONTH = "2024-02"
# The first instant of March in Shanghai is still February in UTC.
_START = datetime(2024, 2, 29, 16, tzinfo=UTC)
_DECISION = _START + timedelta(seconds=12)
_CAL = {f"2024-02-{day:02d}": "1" if day in (1, 2, 27) else "0" for day in range(1, 30)}
_BAO, _SZ = "baostock_calendar", "szse_calendar"
_MARKET, _EM, _TS = "baostock_market", "eastmoney_basic", "tushare_basic"
_FLAGS = {
    "is_open": "1",
    "600001.SH": "1",
    "000001.SZ": "1",
    "605001.SH": "0",
    "300001.SZ": "0",
    "302001.SZ": "1",
    "688001.SH": "1",
    "688002.SH": "0",
    "689009.SH": "1",
    "001101.SZ": "1",
    "309801.SZ": "1",
}
_TRADING = ["000001.SZ", "302001.SZ", "600001.SH", "688001.SH"]
_COMMON = {"close_cny": "10", "pe_ttm": "12", "ps_ttm": "1", "total_market_cap_cny": "123400000"}
_EAST = {**_COMMON, "pb_mrq": "2.5"}
_TUSHARE = {**_COMMON, "pb": "2.6", "turnover_pct": "1.23"}


def _values(fields: dict[str, str]) -> dict[str, str]:
    return dict.fromkeys(_TRADING, json.dumps(fields, sort_keys=True, separators=(",", ":")))


def _run(with_tushare: bool = False) -> list[QuoteAttempt]:
    data = {_SZ: _CAL, _BAO: _CAL, _EM: _values(_EAST), _MARKET: _FLAGS}
    if with_tushare:
        data[_TS] = _values(_TUSHARE)
    attempts = []
    for index, (provider, values) in enumerate(data.items()):
        start = _START + timedelta(seconds=0 if index < 2 else 3)
        elapsed = (index + 1) * 1000
        attempts.append(
            QuoteAttempt(
                provider,
                start,
                start + timedelta(milliseconds=elapsed),
                elapsed,
                values.copy(),
                None,
            )
        )
    return attempts


def _build(attempts: list[QuoteAttempt], with_tushare: bool = False) -> dict[str, Any]:
    return review.build_month(_MONTH, with_tushare, _START, _DECISION, attempts)


def _failed(attempt: QuoteAttempt) -> QuoteAttempt:
    return replace(attempt, values={}, error="TIMEOUT")


def test_synthetic_complete_replay_and_board_membership() -> None:
    attempts = _run()
    result = _build(attempts)
    assert result["kind"] == "month" and result["policy"] == "public-month.v1"
    assert result["policy_use_authorized"] is False
    assert result["month"] == _MONTH and result["with_tushare"] is False
    assert result["stage"] == "FINAL" and result["status"] == "COMPLETE"
    assert result["started_at"] == _START.isoformat()
    assert result["decision_time"] == _DECISION.isoformat()
    assert result["trading_days"] == ["2024-02-01", "2024-02-02", "2024-02-27"]
    assert result["trade_date"] == "2024-02-27"
    assert result["main_board"] == ["000001.SZ", "600001.SH"]
    assert result["coverage"] == {
        "main": {"trading": 2, "suspended": 1},
        "chiNext": {"trading": 1, "suspended": 1},
        "star": {"trading": 1, "suspended": 1},
    }
    assert result["excluded_non_stocks"] == ["001101.SZ", "309801.SZ", "689009.SH"]
    assert result["indicator_status"] == "COMPLETE"
    assert set(result["indicators"]) == set(_TRADING)
    assert result["missing_indicators"] == result["extra_indicators"] == []
    assert [a["provider"] for a in result["attempts"]] == [_SZ, _BAO, _EM, _MARKET]
    assert [a["endpoint"] for a in result["attempts"]] == [
        result["sources"][a.provider] for a in attempts
    ]
    assert result["attempts"][-1]["values"] == _FLAGS
    assert result == _build(attempts)


def test_reversed_completion_order_preserves_independent_values() -> None:
    attempts = _run(True)
    forward = _build(attempts, True)
    reverse = _build([*reversed(attempts[:2]), *reversed(attempts[2:])], True)
    assert forward["status"] == reverse["status"] == "COMPLETE"
    assert forward["indicators"] == reverse["indicators"]
    assert forward["main_board"] == reverse["main_board"]
    assert forward["attempts"] != reverse["attempts"]


def test_calendar_gate_checks_early_dates_even_when_last_session_matches() -> None:
    attempts = _run()
    attempts[1].values.update({"2024-02-02": "0", "2024-02-04": "1"})
    result = _build(attempts[:2])
    assert result["status"] == "CONFLICT"
    assert result["calendar_conflicts"] == ["2024-02-02", "2024-02-04"]
    assert result["trade_date"] is None and result["main_board"] == []
    assert not result["coverage"]
    with pytest.raises(ValueError):
        _build(attempts)


def test_closed_market_after_calendar_agreement_is_conflict() -> None:
    attempts = _run()
    attempts[3] = replace(attempts[3], values={"is_open": "0"})
    result = _build(attempts)
    assert result["status"] == "CONFLICT"
    assert result["calendar_conflicts"] == ["2024-02-27"]
    assert not result["coverage"] and not result["main_board"]


def test_unavailable_calendar_and_no_open_day_do_not_fall_back() -> None:
    attempts = _run()
    unavailable = _build([attempts[0], _failed(attempts[1])])
    assert unavailable["status"] == "UNAVAILABLE"
    assert unavailable["trade_date"] is None
    assert unavailable["attempts"][1]["error"] == "TIMEOUT"
    closed = _build([replace(a, values=dict.fromkeys(_CAL, "0")) for a in attempts[:2]])
    assert closed["status"] == "UNAVAILABLE"
    assert closed["trade_date"] is None


@pytest.mark.parametrize("index", [2, 3, 4])
def test_requested_market_source_failure_degrades_but_preserves_evidence(index: int) -> None:
    attempts = _run(True)
    attempts[index] = _failed(attempts[index])
    result = _build(attempts, True)
    assert result["status"] == "PARTIAL"
    assert result["attempts"][index]["error"] == "TIMEOUT"
    assert result["trade_date"] == "2024-02-27"
    assert bool(result["main_board"]) == (index != 3)


def test_all_market_sources_failed() -> None:
    attempts = _run()
    result = _build([*attempts[:2], *map(_failed, attempts[2:])])
    assert result["status"] == "UNAVAILABLE"
    assert result["trade_date"] == "2024-02-27"
    assert not result["indicators"]


def test_indicator_conflict_is_not_silently_resolved() -> None:
    attempts = _run(True)
    attempts[4] = replace(attempts[4], values=_values({**_TUSHARE, "close_cny": "25"}))
    result = _build(attempts, True)
    assert result["status"] == result["indicator_status"] == "CONFLICT"


def test_extra_and_missing_indicators_do_not_change_trading_membership() -> None:
    attempts = _run()
    # One suspended security has a valuation and one trading security lacks one.
    attempts[2].values["605001.SH"] = attempts[2].values.pop("000001.SZ")
    result = _build(attempts)
    assert result["status"] == "PARTIAL"
    assert result["main_board"] == ["000001.SZ", "600001.SH"]
    assert result["missing_indicators"] == ["000001.SZ"]
    assert result["extra_indicators"] == ["605001.SH"]
    assert "605001.SH" not in result["indicators"]
    assert "605001.SH" in result["attempts"][2]["values"]


def test_no_membership_inferred_from_valuation_only() -> None:
    attempts = _run()
    attempts[3] = _failed(attempts[3])
    result = _build(attempts)
    assert not result["indicator_coverage_checked"]
    assert not result["indicators"] and not result["main_board"]
    assert result["attempts"][2]["values"] == _values(_EAST)


@pytest.mark.parametrize(
    "month", ["2024-2", "2024-00", "2024-13", "2024-03", "2024-04", "2024-02-01", "2024-02 "]
)
def test_invalid_or_unfinished_month(month: str) -> None:
    with pytest.raises(ValueError):
        review.build_month(month, False, _START, _DECISION, _run())


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (_START - timedelta(microseconds=1), _DECISION),
        (_START.replace(tzinfo=None), _DECISION),
        (_START, _DECISION.replace(tzinfo=None)),
        (_START, _START),
        (_DECISION, _START),
        (_START, datetime.max.replace(tzinfo=UTC)),
    ],
)
def test_invalid_review_clocks(start: datetime, end: datetime) -> None:
    with pytest.raises(ValueError):
        review.build_month(_MONTH, False, start, end, _run())


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (0, {"values": {key: flag for key, flag in _CAL.items() if key != "2024-02-29"}}),
        (0, {"values": {**_CAL, "2024-03-01": "0"}}),
        (1, {"values": {**_CAL, "2024-02-01": "2"}}),
        (1, {"provider": _SZ}),
        (0, {"started_at": _START - timedelta(microseconds=1)}),
        (0, {"observed_at": _START.replace(tzinfo=None)}),
        (2, {"started_at": _START}),  # second phase before last calendar response
        (2, {"observed_at": _DECISION + timedelta(microseconds=1)}),
        (2, {"elapsed_ms": -1}),
        (2, {"elapsed_ms": False}),
        (2, {"provider": _TS}),
        (2, {"values": {"000001.SZ": '{"pb_mrq":"10"}'}}),
        (2, {"error": "TIMEOUT"}),
        (2, {"error": "upstream text", "values": {}}),
        (3, {"provider": _EM}),
        (3, {"values": {}}),
        (3, {"values": {"is_open": "1"}}),
        (3, {"values": {**_FLAGS, "is_open": "0"}}),
        (3, {"values": {**_FLAGS, "000001.SZ": "2"}}),
        (3, {"values": {**_FLAGS, "600001.SZ": "1"}}),
        (3, {"values": {**_FLAGS, "920001.BJ": "1"}}),
        (3, {"values": {**_FLAGS, "510300.SH": "1"}}),
    ],
)
def test_replay_rejects_invalid_evidence(index: int, changes: dict[str, Any]) -> None:
    attempts = _run()
    attempts[index] = replace(attempts[index], **changes)
    with pytest.raises(ValueError):
        _build(attempts)


@pytest.mark.parametrize("indices", [[], [1], [0, 1], [0, 2, 1, 3], [0, 1, 2, 2, 3], [0, 1, 3]])
def test_replay_rejects_missing_duplicate_or_interleaved_phases(indices: list[int]) -> None:
    attempts = _run()
    with pytest.raises(ValueError):
        _build([attempts[i] for i in indices])


def _mock_race(
    monkeypatch: pytest.MonkeyPatch, attempts: list[QuoteAttempt]
) -> list[tuple[str, ...]]:
    calls = []

    def race(
        providers: tuple[str, ...], symbol: str, trade_date: date, **kwargs: Any
    ) -> Iterator[QuoteAttempt]:
        calls.append(providers)
        assert symbol == ""
        if len(calls) == 1:
            assert providers == (_BAO, _SZ)
            assert kwargs["fetch"] is public_universe.fetch_calendar
            assert trade_date == date(2024, 2, 1)
            phase = attempts[:2]
        else:
            assert len(calls) == 2
            assert kwargs["fetch"] is review._fetch_market
            assert kwargs["timeout_seconds"] == 45
            assert trade_date == date(2024, 2, 27)
            phase = attempts[2:]
        for a in phase:
            now = datetime.now(UTC)
            yield replace(a, started_at=now, observed_at=now, elapsed_ms=0)

    monkeypatch.setattr(review, "race_quotes", race)
    return calls


@pytest.mark.parametrize("with_tushare", [False, True])
def test_streams_previews_before_finishing_both_stages(
    monkeypatch: pytest.MonkeyPatch, with_tushare: bool
) -> None:
    calls = _mock_race(monkeypatch, _run(with_tushare))
    stream = review.monthly_events(_MONTH, with_tushare=with_tushare)
    plan = next(stream)
    assert plan["stage"] == "STARTED" and not calls
    assert (_TS in plan["sources"]) == with_tushare
    preview = next(stream)
    assert preview["provider"] == _SZ and preview["phase"] == "calendar"
    assert preview["provisional"] is True and len(calls) == 1
    events = list(stream)
    assert calls[1] == ((_MARKET, _EM, _TS) if with_tushare else (_MARKET, _EM))
    assert events[0]["provider"] == _EM and events[0]["indicator_count"] == len(_TRADING)
    assert events[1]["provider"] == _MARKET and events[1]["main_board_count"] == 2
    assert all("values" not in event and event["stage"] == "PREVIEW" for event in events[:-1])
    assert events[-1]["stage"] == "FINAL" and events[-1]["status"] == "COMPLETE"


def test_invalid_calendar_never_reaches_market(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = _run()
    attempts[0].values.pop("2024-02-01")
    calls = _mock_race(monkeypatch, attempts)
    events = list(review.monthly_events(_MONTH))
    assert len(calls) == 1 and events[1]["provider"] == _BAO
    assert events[-1]["status"] == "UNAVAILABLE"
    assert events[-1]["attempts"][0]["error"] == "INVALID_VALUES"


def test_market_errors_are_sanitized_before_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = _run(True)
    attempts[3] = replace(attempts[3], error="private upstream text")
    attempts[4] = replace(attempts[4], values={"000001.SZ": '{"pb":"NaN"}'})
    _mock_race(monkeypatch, attempts)
    events = list(review.monthly_events(_MONTH, with_tushare=True))
    final = events[-1]
    assert "private upstream text" not in json.dumps(events)
    assert [a["error"] for a in final["attempts"][-2:]] == ["FETCH_FAILED", "INVALID_VALUES"]
    assert all(not a["values"] for a in final["attempts"][-2:])


def test_worker_dispatch_no_cross_source_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    day = date(2024, 2, 27)
    for provider, module, name in [
        (_EM, monthly_valuation, "fetch_monthly_valuation"),
        (_MARKET, public_universe, "fetch_universe"),
        (_TS, monthly_indicators, "fetch_indicators"),
    ]:
        worker = Mock(return_value={"mock": provider})
        monkeypatch.setattr(module, name, worker)
        assert review._fetch_market(provider, "", day) == {"mock": provider}
        worker.assert_called_once_with(provider, "", day)
    with pytest.raises(ValueError):
        review._fetch_market("unknown", "", day)
