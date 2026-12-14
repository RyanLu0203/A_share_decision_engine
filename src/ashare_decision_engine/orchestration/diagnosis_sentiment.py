"""Consent-bounded interpretation of pinned public titles only. No decision permissions."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ashare_decision_engine.data.providers import deepseek_headlines as provider
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.features.headline_sentiment import (
    PROMPT,
    VERSION,
    classify,
    prompt_input,
)
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes

if TYPE_CHECKING:
    from ashare_decision_engine.storage.layout import LakeLayout

GROUP = "diagnosis-sentiment"


def request_body(news: Row) -> bytes:
    return canonical_json_bytes(
        dict(
            model=provider.MODEL,
            stream=False,
            max_tokens=provider.LIMIT,
            thinking={"type": "disabled"},
            temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": PROMPT},
                {"role": "user", "content": canonical_json_bytes(prompt_input(news)).decode()},
            ],
        )
    )


def analyze(
    layout: LakeLayout,
    news: Row,
    *,
    repo: Path | None,
    allow_paid_call: bool,
    allow_source_transmission: bool,
) -> Row:
    if allow_paid_call is not True or allow_source_transmission is not True:
        raise ValueError("explicit payment and transmission required")
    payload = request_body(news)
    meta = dict(
        version=VERSION,
        symbol=news["symbol"],
        fingerprint=news["fingerprint"],
        endpoint=provider.ENDPOINT,
        requested=provider.MODEL,
        request=sha256_bytes(payload),
        started=datetime.now(UTC).isoformat(),
        **PERMISSIONS,
    )
    stage = "CREDENTIAL"
    try:
        secret = provider.credential(repo)
        stage = "TRANSPORT"
        response = provider.complete(
            payload, api_key=secret, allow_paid_call=True, allow_source_transmission=True
        )
        stage = "VALIDATION"
        result = classify(news, response["content"])
    except (TypeError, ValueError, RuntimeError, OSError, RecursionError) as exc:
        failure = (
            str(exc)
            if stage == "TRANSPORT"
            and str(exc) in {"HTTP_400", "HTTP_401", "HTTP_402", "HTTP_429", "HTTP_503"}
            else stage
        )
        obj = dict(**meta, completed=datetime.now(UTC).isoformat(), error=failure)
        return {**obj, "sha": save_receipt(layout.reports, GROUP, obj).stem}
    obj = dict(
        **meta,
        completed=datetime.now(UTC).isoformat(),
        model=response["model"],
        usage=response["usage"],
        result=result,
        error=None,
    )
    return {**obj, "sha": save_receipt(layout.reports, GROUP, obj).stem}


def replay_sentiment(layout: LakeLayout, news: Row, sha: str) -> Row:
    obj = read_report(layout.reports, GROUP, sha)
    if (
        obj["version"] != VERSION
        or obj["symbol"] != news["symbol"]
        or obj["error"]
        or obj["fingerprint"] != news["fingerprint"]
        or obj["endpoint"] != provider.ENDPOINT
        or obj["request"] != sha256_bytes(request_body(news))
        or any(obj.get(k) is not False for k in PERMISSIONS)
    ):
        raise ValueError("sentiment source or request mismatch")
    raw = canonical_json_bytes({"items": obj["result"]["items"]}).decode()
    if obj["result"] != classify(news, raw):
        raise ValueError("sentiment does not replay")
    return {**obj, "sha": sha}
