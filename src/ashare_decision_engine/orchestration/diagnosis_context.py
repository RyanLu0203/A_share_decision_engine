"""Acquire independently dated chart and headline sources with explicit gaps."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from time import monotonic
from typing import TYPE_CHECKING

from ashare_decision_engine.data.providers import diagnosis_context as sources
from ashare_decision_engine.data.providers.diagnosis_history import SOURCE
from ashare_decision_engine.data.quote_review import check_scope
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt, race_quotes
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes

if TYPE_CHECKING:
    from ashare_decision_engine.storage.layout import LakeLayout

GROUP = "diagnosis-context"
VERSION = "stock-context.v1"
DEADLINE = 12.0


def _bind(data: Row, symbol: str) -> Row:
    center = data["center"]
    if data["sample"] or symbol not in center["rows"]:
        raise ValueError("real in-scope stock required")
    day = center["market"]["day"]
    check_scope(symbol, date.fromisoformat(day), datetime.now(UTC))
    return dict(version=VERSION, day=day, symbol=symbol, panel=center["panel"])


def _race(symbol: str, day: date) -> Iterator[tuple[QuoteAttempt, Row | None]]:
    """One bounded retry if the SDK collided with another concurrent data request."""
    failed: Row | None = None
    stop = monotonic() + DEADLINE
    for attempt in race_quotes(
        tuple(sources.EXPANDED), symbol, day, timeout_seconds=DEADLINE, fetch=sources.fetch
    ):
        if attempt.provider == SOURCE and attempt.error == "FETCH_FAILED":
            failed = dict(
                started=attempt.started_at.isoformat(),
                observed=attempt.observed_at.isoformat(),
                ms=attempt.elapsed_ms,
                error=attempt.error,
            )
            original = attempt
            continue
        yield attempt, None
    if failed is not None:
        remaining = stop - monotonic()
        if remaining > 3:
            retry = next(
                race_quotes((SOURCE,), symbol, day, timeout_seconds=remaining, fetch=sources.fetch)
            )
            if retry.provider != SOURCE:
                raise ValueError("unexpected retry provider")
            yield retry, failed
        else:
            yield original, None


def collect_context(layout: LakeLayout, data: Row, symbol: str) -> Iterator[Row]:
    """First successful source per family is provisional. Persist every attempt before FINAL."""
    scope = _bind(data, symbol)
    attempts: list[Row] = []
    observed: dict[str, list[object]] = {}
    extra: Row = {}
    first: dict[str, str] = {}
    for a, failed in _race(symbol, date.fromisoformat(scope["day"])):
        name = a.provider
        row: Row = dict(
            provider=name,
            endpoint=sources.EXPANDED[name],
            started=a.started_at.isoformat(),
            observed=a.observed_at.isoformat(),
            ms=a.elapsed_ms,
            error=a.error,
            count=0,
        )
        if failed:
            row["previous"] = failed
        attempts.append(row)
        if a.error:
            continue
        try:
            values = json.loads(a.values["observations"])
            if not isinstance(values, list):
                raise ValueError("invalid public context")
            if "extra" in a.values:
                activity = json.loads(a.values["extra"])
                if not isinstance(activity, list):
                    raise ValueError("invalid extra")
                sources.validate_extra(name, values, activity, date.fromisoformat(scope["day"]))
                row["extraSha"] = sha256_bytes(canonical_json_bytes(activity))
                extra[name] = activity
            elif name == SOURCE:
                raise ValueError("missing history")
            row.update(sha=sha256_bytes(canonical_json_bytes(values)), count=len(values))
        except (KeyError, ValueError, TypeError, IndexError, ArithmeticError):
            extra.pop(name, None)
            row.pop("extraSha", None)
            row["error"] = "INVALID_RESPONSE"
            continue
        observed[name] = values
        kind = name.split("_")[-1]
        if values and kind not in first:
            first[kind] = name
            yield dict(
                stage="PREVIEW",
                symbol=symbol,
                kind=kind,
                provider=name,
                count=len(values),
                last=None if kind == "news" else values[-1],
            )
    receipt = dict(
        **scope,
        attempts=attempts,
        observations=observed,
        previews=first,
        observed=datetime.now(UTC).isoformat(),
        timeoutSeconds=DEADLINE,
        **PERMISSIONS,
    )
    if any(a["provider"] == SOURCE for a in attempts):
        receipt.update(version="stock-context.v2", extra=extra)
    digest = save_receipt(layout.reports, GROUP, receipt).stem
    yield dict(stage="FINAL", symbol=symbol, receipt=digest, attempts=attempts)


def load_context(layout: LakeLayout, data: Row, symbol: str, digest: str) -> Row:
    scope = _bind(data, symbol)
    receipt = read_report(layout.reports, GROUP, digest)
    attempts = receipt["attempts"]
    observations = receipt["observations"]
    endpoints = sources.ENDPOINTS
    if "extra" in receipt:
        scope["version"] = "stock-context.v2"
        endpoints = sources.EXPANDED
    extra = receipt.get("extra", {})
    if (
        any(receipt.get(k) != v for k, v in scope.items())
        or any(receipt.get(k) is not False for k in PERMISSIONS)
        or sorted(a["provider"] for a in attempts) != sorted(endpoints)
        or set(extra) != {a["provider"] for a in attempts if "extraSha" in a and not a["error"]}
        or (SOURCE in observations and SOURCE not in extra)
        or set(observations) != {a["provider"] for a in attempts if not a["error"]}
    ):
        raise ValueError("inconsistent chart context")
    for a in attempts:
        name = a["provider"]
        if a["endpoint"] != endpoints[name] or not datetime.fromisoformat(
            a["started"]
        ) <= datetime.fromisoformat(a["observed"]) <= datetime.fromisoformat(
            receipt["observed"]
        ) <= datetime.now(UTC):
            raise ValueError("chart provider mismatch")
        if (prior := a.get("previous")) and (
            name != SOURCE
            or prior["error"] != "FETCH_FAILED"
            or not datetime.fromisoformat(prior["started"])
            <= datetime.fromisoformat(prior["observed"])
            <= datetime.fromisoformat(a["started"])
        ):
            raise ValueError("invalid retry evidence")
        if not a["error"]:
            values = observations[name]
            if name in extra:
                if sha256_bytes(canonical_json_bytes(extra[name])) != a["extraSha"]:
                    raise ValueError("historical observations differ")
                sources.validate_extra(name, values, extra[name], date.fromisoformat(scope["day"]))
            if len(values) != a["count"] or sha256_bytes(canonical_json_bytes(values)) != a["sha"]:
                raise ValueError("chart observations differ")
    return {**receipt, "sha": digest}
