"""Single-request, zero-weight AI evidence. Deduplicate across clients and restarts."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from ashare_decision_engine.data.providers import deepseek_headlines as provider
from ashare_decision_engine.features import event_research as events
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration.diagnosis_sentiment import call_once, structured_request
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes

GROUP = "diagnosis-agent-events"
_CLAIMS = "diagnosis-agent-submissions"
LIMIT = 3600


def request_body(news: Row, facts: Row) -> bytes:
    return structured_request(events.PROMPT, events.public_input(news, facts), LIMIT)


def replay(layout: LakeLayout, news: Row, facts: Row, sha: str) -> Row:
    row = read_report(layout.reports, GROUP, sha)
    started = datetime.fromisoformat(row["started"])
    completed = datetime.fromisoformat(row["completed"])
    if (
        row["version"] != events.VERSION
        or row["error"] is not None
        or row["symbol"] != news["symbol"]
        or row["fingerprint"] != news["fingerprint"]
        or row["endpoint"] != provider.ENDPOINT
        or row["requested"] != provider.MODEL
        or row["request"] != sha256_bytes(request_body(news, facts))
        or not datetime.fromisoformat(news["cutoff"]) <= started <= completed <= datetime.now(UTC)
        or any(row.get(k) is not False for k in PERMISSIONS)
    ):
        raise ValueError("assistant evidence from a different clock, stock or request")
    result = events.checked(news, facts, canonical_json_bytes(row["result"]).decode())
    if result != row["result"]:
        raise ValueError("invalid event replay")
    return {**row, "sha": sha, "groups": events.interpret(news, result), "weight": 0}


def cached(layout: LakeLayout, news: Row, facts: Row) -> Row | None:
    request = sha256_bytes(request_body(news, facts))
    for path in sorted((layout.reports / GROUP).glob("*.json")):
        item = read_report(layout.reports, GROUP, path.stem)
        if item["request"] != request or item["fingerprint"] != news["fingerprint"]:
            continue
        if not item["error"]:
            return replay(layout, news, facts, path.stem)
        if item["error"] not in {"CREDENTIAL", "PENDING"}:
            return {**item, "sha": path.stem}
    return None


def prior_submission(layout: LakeLayout, news: Row, facts: Row) -> Row | None:
    """Read only the status of this exact request. Never acquire credentials in preview."""
    existing = cached(layout, news, facts)
    if existing:
        return {
            "sha": existing["sha"],
            "error": existing["error"],
            "validation": existing.get("validation"),
            "usage": existing.get("usage"),
        }
    # A crash after the atomic claim is not permission to submit a second time.
    key = sha256_bytes(request_body(news, facts))
    if (layout.reports / _CLAIMS / f"{key}.json").exists():
        return {"error": "PENDING"}
    return None


def study(
    layout: LakeLayout,
    news: Row,
    facts: Row,
    *,
    repo: Path | None,
    allow_paid_call: bool,
    allow_source_transmission: bool,
) -> Row:
    if allow_paid_call is not True or allow_source_transmission is not True:
        raise ValueError("explicit event payment and transmission required")
    payload = request_body(news, facts)
    if len(payload) > 16000 or datetime.fromisoformat(news["cutoff"]) > datetime.now(UTC):
        raise ValueError("invalid public event scope")
    existing = cached(layout, news, facts)
    if existing:
        return existing

    def claim() -> bool:
        # Claim after credential access but before transmission. Even a process crash or
        # transport timeout must never turn a browser refresh into another billed request.
        key = sha256_bytes(payload)
        return publish_immutable_bytes(
            root=layout.root,
            target=layout.reports / _CLAIMS / f"{key}.json",
            payload=canonical_json_bytes(
                {"request": key, "version": events.VERSION, **PERMISSIONS}
            ),
        )

    record = call_once(
        layout,
        news,
        repo=repo,
        allow_paid_call=allow_paid_call,
        allow_source_transmission=allow_source_transmission,
        group=GROUP,
        version=events.VERSION,
        payload=payload,
        claim=claim,
        validate=lambda content: events.checked(news, facts, content),
    )
    return record if record["error"] else replay(layout, news, facts, record["sha"])
