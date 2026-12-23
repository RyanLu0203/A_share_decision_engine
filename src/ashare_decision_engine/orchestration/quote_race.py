"""Stream independently timed quote observations without making source selection decisions."""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from multiprocessing import get_context
from multiprocessing.connection import Connection
from threading import Event
from time import monotonic

type QuoteFetcher = Callable[[str, str, date], dict[str, str]]


SOURCE_ERRORS = frozenset(
    {
        "START_FAILED",
        "NO_RECORD",
        "FETCH_FAILED",
        "MISSING_DEPENDENCY",
        "INVALID_RESPONSE",
        "WORKER_EXIT",
        "TIMEOUT",
        "INVALID_VALUES",
    }
)


@dataclass(frozen=True, slots=True)
class QuoteAttempt:
    provider: str
    started_at: datetime
    observed_at: datetime
    elapsed_ms: int
    values: dict[str, str]
    error: str | None


def _worker(
    sender: Connection,
    provider: str,
    symbol: str,
    trade_date: date,
    fetch: QuoteFetcher | None,
) -> None:
    # Isolate native SDK writes too. Only this child changes its output descriptors.
    with sender, open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        try:
            if fetch is None:
                from ashare_decision_engine.data.providers.public_quotes import fetch_quote

                fetch = fetch_quote
            values = fetch(provider, symbol, trade_date)
            if (
                type(values) is not dict
                or not values
                or any(type(k) is not str or type(v) is not str for k, v in values.items())
            ):
                sender.send(({}, "INVALID_RESPONSE"))
            else:
                sender.send((values, None))
        except ValueError as exc:
            from ashare_decision_engine.data.providers.common import NoObservationError

            sender.send(
                ({}, "NO_RECORD" if isinstance(exc, NoObservationError) else "FETCH_FAILED")
            )
        except ImportError:
            sender.send(({}, "MISSING_DEPENDENCY"))
        except Exception:
            # Never forward an SDK traceback, request URL or credential-bearing message.
            sender.send(({}, "FETCH_FAILED"))


def _observe(
    provider: str,
    symbol: str,
    trade_date: date,
    timeout_seconds: float,
    fetch: QuoteFetcher | None,
    cancelled: Event,
) -> QuoteAttempt:
    started = datetime.now(UTC)
    start = monotonic()

    def result(error: str | None, values: dict[str, str] | None = None) -> QuoteAttempt:
        return QuoteAttempt(
            provider,
            started,
            datetime.now(UTC),
            int((monotonic() - start) * 1000),
            values or {},
            error,
        )

    ctx = get_context("spawn")
    try:
        reader, sender = ctx.Pipe(duplex=False)
    except OSError:
        return result("START_FAILED")
    with closing(reader), closing(sender):
        process = ctx.Process(
            target=_worker, args=(sender, provider, symbol, trade_date, fetch), daemon=True
        )
        try:
            try:
                process.start()
            except Exception:
                return result("START_FAILED")
            # Only the worker owns the write end. Its exit without a message signals EOF.
            sender.close()
            while not cancelled.is_set():
                remaining = start + timeout_seconds - monotonic()
                if remaining <= 0:
                    return result("TIMEOUT")
                if reader.poll(min(0.05, remaining)):
                    values, error = reader.recv()
                    if monotonic() - start > timeout_seconds:
                        return result("TIMEOUT")
                    return result(error, values)
            return result("CANCELLED")
        except (EOFError, OSError):
            return result("WORKER_EXIT")
        finally:
            if process.pid is not None:
                if process.is_alive():
                    with suppress(ProcessLookupError):
                        process.kill()
                process.join()
            process.close()


def race_quotes(
    providers: tuple[str, ...],
    symbol: str,
    trade_date: date,
    *,
    timeout_seconds: float = 15.0,
    fetch: QuoteFetcher | None = None,
) -> Iterator[QuoteAttempt]:
    """Launch all sources and yield each attempt on completion, including failures.

    Each supervisor enforces the deadline even while the caller handles another result.
    An injected fetcher must be importable in a spawned process. Close the iterator when
    stopping early so pending workers are reaped immediately.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be finite and positive")
    if not providers:
        return

    cancelled = Event()
    with ThreadPoolExecutor(max_workers=len(providers), thread_name_prefix="quote") as supervisors:
        try:
            attempts = [
                supervisors.submit(
                    _observe, p, symbol, trade_date, timeout_seconds, fetch, cancelled
                )
                for p in providers
            ]
            for attempt in as_completed(attempts):
                yield attempt.result()
        finally:
            cancelled.set()
