"""Acquire independently dated chart and headline sources with explicit gaps."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from ashare_decision_engine.data.providers import diagnosis_context as sources
from ashare_decision_engine.data.quote_review import check_scope
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration.quote_race import race_quotes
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


def collect_context(layout: LakeLayout, data: Row, symbol: str) -> Iterator[Row]:
    """First successful source per family is provisional. Persist every attempt before FINAL."""
    scope = _bind(data, symbol)
    attempts: list[Row] = []
    observed: dict[str, list[object]] = {}
    first: dict[str, str] = {}
    for a in race_quotes(
        tuple(sources.ENDPOINTS),
        symbol,
        date.fromisoformat(scope["day"]),
        timeout_seconds=DEADLINE,
        fetch=sources.fetch,
    ):
        name = a.provider
        row: Row = dict(
            provider=name,
            endpoint=sources.ENDPOINTS[name],
            started=a.started_at.isoformat(),
            observed=a.observed_at.isoformat(),
            ms=a.elapsed_ms,
            error=a.error,
            count=0,
        )
        attempts.append(row)
        if a.error:
            continue
        try:
            values = json.loads(a.values["observations"])
            if not isinstance(values, list):
                raise ValueError("invalid public context")
            row.update(sha=sha256_bytes(canonical_json_bytes(values)), count=len(values))
        except (KeyError, ValueError, TypeError):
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
    digest = save_receipt(layout.reports, GROUP, receipt).stem
    yield dict(stage="FINAL", symbol=symbol, receipt=digest, attempts=attempts)


def load_context(layout: LakeLayout, data: Row, symbol: str, digest: str) -> Row:
    scope = _bind(data, symbol)
    receipt = read_report(layout.reports, GROUP, digest)
    attempts = receipt["attempts"]
    observations = receipt["observations"]
    if (
        any(receipt.get(k) != v for k, v in scope.items())
        or any(receipt.get(k) is not False for k in PERMISSIONS)
        or sorted(a["provider"] for a in attempts) != sorted(sources.ENDPOINTS)
        or set(observations) != {a["provider"] for a in attempts if not a["error"]}
    ):
        raise ValueError("inconsistent chart context")
    for a in attempts:
        name = a["provider"]
        if a["endpoint"] != sources.ENDPOINTS[name]:
            raise ValueError("chart provider mismatch")
        if not a["error"]:
            values = observations[name]
            if len(values) != a["count"] or sha256_bytes(canonical_json_bytes(values)) != a["sha"]:
                raise ValueError("chart observations differ")
    return {**receipt, "sha": digest}
