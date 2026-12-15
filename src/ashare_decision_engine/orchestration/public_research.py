"""One bounded concurrent research run covering a single security and observation date."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict, replace
from datetime import UTC, date, datetime
from typing import Any

from ashare_decision_engine.data.providers import (
    public_activity,
    public_disclosures,
    public_quotes,
    public_rates,
    public_valuation,
)
from ashare_decision_engine.data.quote_review import TIMEOUT_SECONDS, check_scope
from ashare_decision_engine.data.research_review import (
    MULTIPLE_TOLERANCE,
    POLICY,
    reconcile_stock,
    source_groups,
    validate_projection,
)
from ashare_decision_engine.orchestration.quote_race import SOURCE_ERRORS, QuoteAttempt, race_quotes

_ENDPOINTS = {
    **public_quotes.ENDPOINTS,
    **public_valuation.ENDPOINTS,
    **public_rates.ENDPOINTS,
    **public_activity.ENDPOINTS,
    **public_disclosures.ENDPOINTS,
}


def _fetch(provider: str, symbol: str, day: date) -> dict[str, str]:
    if provider in public_quotes.ENDPOINTS:
        return public_quotes.fetch_quote(provider, symbol, day)
    if provider in public_valuation.ENDPOINTS:
        return public_valuation.fetch_valuation(provider, symbol, day)
    if provider in public_activity.ENDPOINTS:
        return public_activity.fetch_activity(provider, symbol, day)
    if provider in public_rates.ENDPOINTS:
        return public_rates.fetch_rates(provider, symbol, day)
    if provider == "cninfo":
        return public_disclosures.fetch_disclosures(symbol, day)
    raise ValueError("invalid stock source")


def _scope(symbol: str, day: date, started: datetime) -> dict[str, Any]:
    check_scope(symbol, day, started)
    code = symbol[-2:].lower() + symbol[:6]
    return {
        "kind": "stock",
        "policy": POLICY,
        "symbol": symbol,
        "trade_date": day.isoformat(),
        "started_at": started.isoformat(),
        "policy_use_authorized": False,
        "sources": {p: _ENDPOINTS[p].format(symbol=code) for p in source_groups(symbol)},
        "cninfo_identity_endpoint": public_disclosures.IDENTITY_URL,
        "basis": "unadjusted",
        "multiple_absolute_tolerance": str(MULTIPLE_TOLERANCE),
        "timeout_seconds": TIMEOUT_SECONDS,
    }


def _validated(attempt: QuoteAttempt, day: date) -> QuoteAttempt:
    if attempt.error is not None:
        code = attempt.error if attempt.error in SOURCE_ERRORS else "FETCH_FAILED"
        return replace(attempt, error=code, values={})
    try:
        validate_projection(attempt.provider, attempt.values, day, attempt.started_at)
    except (ValueError, TypeError, ArithmeticError, KeyError, RecursionError):
        return replace(attempt, error="INVALID_VALUES", values={})
    return attempt


def _record(attempt: QuoteAttempt, endpoint: str) -> dict[str, Any]:
    return {
        **asdict(attempt),
        "endpoint": endpoint,
        "started_at": attempt.started_at.isoformat(),
        "observed_at": attempt.observed_at.isoformat(),
    }


def build_stock(
    symbol: str,
    day: date,
    started_at: datetime,
    decision_time: datetime,
    attempts: list[QuoteAttempt],
) -> dict[str, Any]:
    scope = _scope(symbol, day, started_at)
    sources = scope["sources"]
    if not started_at <= decision_time <= datetime.now(UTC):
        raise ValueError("invalid stock research clock")
    if len(attempts) != len(sources) or {a.provider for a in attempts} != set(sources):
        raise ValueError("incomplete stock source accounting")
    for attempt in attempts:
        if (
            not started_at <= attempt.started_at <= attempt.observed_at <= decision_time
            or type(attempt.elapsed_ms) is not int
            or attempt.elapsed_ms < 0
            or attempt != _validated(attempt, day)
        ):
            raise ValueError("invalid stock evidence")
    observations = {a.provider: a.values for a in attempts if a.error is None}
    return {
        **scope,
        "stage": "FINAL",
        "decision_time": decision_time.isoformat(),
        "attempts": [_record(a, sources[a.provider]) for a in attempts],
        **reconcile_stock(symbol, day, observations),
    }


def research_events(symbol: str, day: date) -> Iterator[dict[str, Any]]:
    yield from stream_review(symbol, day, datetime.now(UTC))


def stream_review(
    symbol: str, day: date, started: datetime, observations: Iterator[QuoteAttempt] | None = None
) -> Iterator[dict[str, Any]]:
    """Shared validation, first valid preview per group, and canonical review."""
    scope = _scope(symbol, day, started)
    yield {**scope, "stage": "STARTED"}
    groups = source_groups(symbol)
    attempts = []
    sent = set()
    if observations is None:
        observations = race_quotes(
            tuple(groups), symbol, day, timeout_seconds=TIMEOUT_SECONDS, fetch=_fetch
        )
    for item in observations:
        attempt = _validated(item, day)
        attempts.append(attempt)
        group = groups[attempt.provider]
        if attempt.error is None and group not in sent:
            sent.add(group)
            yield {
                "stage": "PREVIEW",
                "provisional": True,
                "group": group,
                "policy_use_authorized": False,
                **_record(attempt, scope["sources"][attempt.provider]),
            }
    yield build_stock(symbol, day, started, datetime.now(UTC), attempts)
