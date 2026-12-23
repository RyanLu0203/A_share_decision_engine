"""Offline process-isolation and streaming tests for quote acquisition."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Generator
from datetime import UTC, date
from multiprocessing import active_children, get_start_method
from pathlib import Path

import pytest

from ashare_decision_engine.orchestration.quote_race import QuoteAttempt, race_quotes

_DAY = date(2025, 5, 12)
_SECRET = "FAKE_SDK_SECRET"


def _synthetic(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    # A filesystem handshake proves concurrent execution without a wall-clock speed assertion.
    root = Path(symbol)
    if provider == "slow":
        (root / "started").write_text(str(os.getpid()))
        while not (root / "release").exists():
            time.sleep(0.01)
    elif provider == "fast":
        while not (root / "started").exists():
            time.sleep(0.01)
    elif provider == "raise":
        print(_SECRET, flush=True)
        print(_SECRET, file=sys.stderr, flush=True)
        os.write(1, _SECRET.encode())
        os.write(2, _SECRET.encode())
        raise RuntimeError(_SECRET)
    elif provider == "absent":
        from ashare_decision_engine.data.providers.common import NoObservationError

        raise NoObservationError(_SECRET)
    elif provider == "missing":
        raise ModuleNotFoundError(_SECRET)
    elif provider == "invalid":
        return {}
    elif provider == "crash":
        os._exit(37)
    return {
        "symbol": symbol,
        "date": trade_date.isoformat(),
        "pid": str(os.getpid()),
        "method": str(get_start_method()),
    }


def test_streams_first_success_while_other_provider_is_blocked(tmp_path: Path) -> None:
    attempts = race_quotes(("slow", "fast"), str(tmp_path), _DAY, fetch=_synthetic)
    first = next(attempts)
    assert first.provider == "fast"
    assert first.error is None
    assert first.values["symbol"] == str(tmp_path)
    assert first.values["date"] == _DAY.isoformat()
    assert first.values["method"] == "spawn"
    assert int(first.values["pid"]) != os.getpid()
    (tmp_path / "release").touch()
    (second,) = attempts
    assert second.provider == "slow"
    assert second.error is None
    assert second.values["pid"] != first.values["pid"]
    assert second.started_at <= first.observed_at <= second.observed_at
    for attempt in (first, second):
        assert attempt.started_at.tzinfo is UTC
        assert attempt.observed_at.tzinfo is UTC
        assert attempt.elapsed_ms >= 0


def test_failures_are_isolated_and_sanitized(capfd: pytest.CaptureFixture[str]) -> None:
    attempts = list(
        race_quotes(
            ("ok", "raise", "missing", "invalid", "crash", "absent"),
            "000001.SZ",
            _DAY,
            fetch=_synthetic,
        )
    )
    assert len(attempts) == 6
    assert {a.provider: a.error for a in attempts} == {
        "ok": None,
        "raise": "FETCH_FAILED",
        "missing": "MISSING_DEPENDENCY",
        "absent": "NO_RECORD",
        "invalid": "INVALID_RESPONSE",
        "crash": "WORKER_EXIT",
    }
    assert all(not a.values for a in attempts if a.error)
    out, err = capfd.readouterr()
    assert _SECRET not in out + err + repr(attempts)


def test_start_failure_returns_attempt() -> None:
    def unpicklable(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
        raise AssertionError("must not launch")

    (attempt,) = race_quotes(("bad-start",), "000001.SZ", _DAY, fetch=unpicklable)
    assert attempt.error == "START_FAILED"
    assert attempt.values == {}


def test_deadline_survives_suspended_consumer(tmp_path: Path) -> None:
    attempts = race_quotes(
        ("fast", "slow"), str(tmp_path), _DAY, timeout_seconds=2.0, fetch=_synthetic
    )
    assert next(attempts).provider == "fast"
    slow_pid = int((tmp_path / "started").read_text())
    # Do not request the second result until its process has actually exited.
    stop = time.monotonic() + 5
    while slow_pid in {p.pid for p in active_children()} and time.monotonic() < stop:
        time.sleep(0.02)
    assert slow_pid not in {p.pid for p in active_children()}
    (timeout,) = attempts
    assert timeout.provider == "slow"
    assert timeout.error == "TIMEOUT"
    assert timeout.elapsed_ms >= 2000
    assert timeout.values == {}


def test_close_reaps_pending_worker(tmp_path: Path) -> None:
    attempts = race_quotes(("fast", "slow"), str(tmp_path), _DAY, fetch=_synthetic)
    first = next(attempts)
    assert first.provider == "fast"
    slow_pid = int((tmp_path / "started").read_text())
    assert isinstance(attempts, Generator)
    attempts.close()
    assert slow_pid not in {p.pid for p in active_children()}
    assert list(attempts) == []


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("nan"), float("inf")])
def test_invalid_deadline_rejected_before_launch(timeout: float) -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        list(race_quotes(("ok",), "000001.SZ", _DAY, timeout_seconds=timeout, fetch=_synthetic))


def test_empty_race_is_empty() -> None:
    attempts: list[QuoteAttempt] = list(race_quotes((), "000001.SZ", _DAY))
    assert not attempts
