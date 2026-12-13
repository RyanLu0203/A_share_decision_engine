"""Fast provisional quote followed by an independently ranked, auditable EOD review."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

from ashare_decision_engine.data.providers.public_quotes import ENDPOINTS
from ashare_decision_engine.data.quote_review import (
    LEGACY_POLICY,
    LEGACY_PRIORITY,
    POLICY,
    PRIORITY,
    TIMEOUT_SECONDS,
    check_scope,
    review_quotes,
    validate_quote,
)
from ashare_decision_engine.orchestration.quote_race import SOURCE_ERRORS, QuoteAttempt, race_quotes


def _attempt(attempt: QuoteAttempt) -> QuoteAttempt:
    if attempt.provider not in PRIORITY:
        raise ValueError("unexpected quote source")
    if attempt.error is not None:
        if attempt.error not in SOURCE_ERRORS:
            return replace(attempt, error="FETCH_FAILED", values={})
        return replace(attempt, values={})
    try:
        validate_quote(attempt.provider, attempt.values)
    except (ValueError, ArithmeticError, TypeError):
        return replace(attempt, error="INVALID_VALUES", values={})
    return attempt


def _scope(symbol: str, day: date, started_at: datetime, policy: str = POLICY) -> dict[str, Any]:
    check_scope(symbol, day, started_at)
    if policy not in (LEGACY_POLICY, POLICY):
        raise ValueError("unrecognized quote policy")
    providers = LEGACY_PRIORITY if policy == LEGACY_POLICY else PRIORITY
    return {
        "policy": policy,
        "symbol": symbol,
        "trade_date": day.isoformat(),
        "started_at": started_at.isoformat(),
        "basis": "unadjusted",
        "sources": {p: ENDPOINTS[p] for p in providers},
        "timeout_seconds": TIMEOUT_SECONDS,
        "policy_use_authorized": False,
    }


def _evidence(attempt: QuoteAttempt, symbol: str) -> dict[str, Any]:
    return {
        "provider": attempt.provider,
        "endpoint": ENDPOINTS[attempt.provider].format(symbol=symbol[-2:].lower() + symbol[:6]),
        "started_at": attempt.started_at.isoformat(),
        "observed_at": attempt.observed_at.isoformat(),
        "elapsed_ms": attempt.elapsed_ms,
        "values": attempt.values,
        "error": attempt.error,
    }


def build_review(
    symbol: str,
    day: date,
    started_at: datetime,
    decision_time: datetime,
    attempts: list[QuoteAttempt],
    *,
    policy: str = POLICY,
) -> dict[str, Any]:
    """Use only observations actually available by this run's evaluation clock."""
    scope = _scope(symbol, day, started_at, policy)
    sources = scope["sources"]
    if len(attempts) != len(sources) or {a.provider for a in attempts} != set(sources):
        raise ValueError("incomplete source accounting")
    if decision_time > datetime.now(UTC):
        raise ValueError("future review clock")
    for attempt in attempts:
        if (
            not started_at <= attempt.started_at <= attempt.observed_at <= decision_time
            or type(attempt.elapsed_ms) is not int
            or attempt.elapsed_ms < 0
            or attempt != _attempt(attempt)
        ):
            raise ValueError("invalid quote evidence")
    quotes = {a.provider: a.values for a in attempts if a.error is None}
    preview = next(iter(quotes), None)
    result = review_quotes(quotes)
    fields = result["fields"]
    previous = quotes[preview] if preview else {}
    return {
        **scope,
        "stage": "FINAL",
        "decision_time": decision_time.isoformat(),
        "attempts": [_evidence(a, symbol) for a in attempts],
        "preview_provider": preview,
        "filled": sorted(fields.keys() - previous.keys()),
        "replaced": sorted(k for k in previous if k in fields and fields[k]["provider"] != preview),
        "withheld": sorted(previous.keys() - fields.keys()),
        **result,
    }


def quote_events(symbol: str, day: date) -> Iterator[dict[str, Any]]:
    """Report the source plan, the first valid response, and the full review in sequence."""
    started_at = datetime.now(UTC)
    scope = _scope(symbol, day, started_at)
    yield {**scope, "stage": "STARTED"}
    attempts = []
    preview_sent = False
    for result in race_quotes(PRIORITY, symbol, day, timeout_seconds=TIMEOUT_SECONDS):
        attempt = _attempt(result)
        attempts.append(attempt)
        if not preview_sent and attempt.error is None:
            preview_sent = True
            yield {**scope, "stage": "PREVIEW", "provisional": True, **_evidence(attempt, symbol)}
    yield build_review(symbol, day, started_at, datetime.now(UTC), attempts)
