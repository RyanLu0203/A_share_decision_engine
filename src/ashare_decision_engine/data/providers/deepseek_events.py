"""Explicit, bounded DeepSeek extraction; no automatic calls or policy authority."""

import json
from datetime import UTC, datetime
from typing import Literal

import httpx
from pydantic import field_validator, model_validator

from ashare_decision_engine.data.event_evidence import (
    EXTRACTION_PROMPT,
    EvidenceModel,
    Identifier,
    utc,
)
from ashare_decision_engine.data.event_text import TEXT_PROMPT, ParsedEventExtraction
from ashare_decision_engine.orchestration.contracts import canonical_model_bytes
from ashare_decision_engine.storage._decision_snapshot_io import strict_json_object
from ashare_decision_engine.storage.event_evidence import (
    DEFAULT_POLICY,
    get_artifact,
    load_event_extraction,
    load_event_source,
    load_model,
    put_artifact,
    record_event_extraction,
    source_text,
)
from ashare_decision_engine.storage.event_text import load_event_text, record_parsed_extraction
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

ENDPOINT = "https://api.deepseek.com/chat/completions"


class InvocationReceipt(EvidenceModel):
    schema_version: Literal["deepseek-event-invocation.v1"] = "deepseek-event-invocation.v1"
    source: ManifestRef
    document: ManifestRef | None
    request: ManifestRef
    response: ManifestRef
    extraction: ManifestRef
    requested_model: Identifier
    returned_model: Identifier
    response_id: Identifier
    started_at: datetime
    completed_at: datetime
    evidence: Literal["LOCAL_TRANSPORT_RECEIPT_NOT_PROVIDER_SIGNATURE"] = "LOCAL_TRANSPORT_RECEIPT_NOT_PROVIDER_SIGNATURE"

    _clocks = field_validator("started_at", "completed_at")(utc)

    @model_validator(mode="after")
    def chronological(self) -> "InvocationReceipt":
        if self.started_at > self.completed_at:
            raise ValueError("invocation completion predates start")
        return self


def _request(layout: LakeLayout, source: ManifestRef, document: ManifestRef | None, model: str) -> bytes:
    retained, body = load_event_source(layout, source, policy=DEFAULT_POLICY)
    text = source_text(retained, body)
    prompt = EXTRACTION_PROMPT
    if document is not None:
        parsed = load_event_text(layout, document)
        if parsed.source != source:
            raise ValueError("parsed document belongs to another source")
        text, prompt = parsed.text, TEXT_PROMPT
    if text is None or len(text) > 32_000:
        raise ValueError("unsupported text or single-call input limit exceeded; no silent truncation")
    return json.dumps({"model": model, "stream": False, "max_tokens": 4096,
        "thinking": {"type": "disabled"}, "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content":
            json.dumps({"symbols": retained.metadata.symbols, "text": text}, ensure_ascii=False)}]},
        sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def _response(payload: bytes) -> tuple[str, str, bytes]:
    raw = strict_json_object(payload)
    try:
        choices = raw["choices"]
        if not isinstance(choices, list) or len(choices) != 1:
            raise ValueError("expected one completion")
        choice = choices[0]
        if choice["finish_reason"] != "stop":
            raise ValueError("incomplete extraction")
        content = choice["message"]["content"]
        model, identity = raw["model"], raw["id"]
        if not all(isinstance(value, str) and value for value in (content, model, identity)):
            raise ValueError("invalid completion metadata")
        assert isinstance(content, str) and isinstance(model, str) and isinstance(identity, str)
        return model, identity, content.encode()
    except (KeyError, TypeError, IndexError) as error:
        raise ValueError("invalid DeepSeek response envelope") from error


def invoke_deepseek(
    *, layout: LakeLayout, source: ManifestRef, api_key: str,
    allow_paid_call: bool, allow_source_transmission: bool,
    model: Literal["deepseek-flash", "deepseek-v4-pro"] = "deepseek-flash",
    document: ManifestRef | None = None, transport: httpx.BaseTransport | None = None,
) -> ManifestRef:
    if allow_paid_call is not True or allow_source_transmission is not True:
        raise ValueError("explicit payment and source-transmission authorization required")
    if not api_key or api_key != api_key.strip() or any(c.isspace() for c in api_key):
        raise ValueError("DeepSeek credential is unavailable or invalid")
    if model not in {"deepseek-flash", "deepseek-v4-pro"}:
        raise ValueError("unsupported requested model")
    payload = _request(layout, source, document, model)
    started = datetime.now(UTC)
    retained, _ = load_event_source(layout, source, policy=DEFAULT_POLICY)
    if retained.retained_at > started or (document is not None and load_event_text(layout, document).parsed_at > started):
        raise ValueError("source knowledge clocks are in the future")
    try:
        with (
            httpx.Client(timeout=60, follow_redirects=False, trust_env=False, transport=transport) as client,
            client.stream("POST", ENDPOINT, content=payload,
                headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"}) as response,
        ):
            if response.status_code != 200:
                raise ValueError("DeepSeek request failed; no response body logged")
            chunks = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                chunks.extend(chunk)
                if len(chunks) > 1_048_576:
                    raise ValueError("DeepSeek response limit exceeded")
    except httpx.HTTPError:
        raise ValueError("DeepSeek transport failed; credentials and payload withheld") from None
    completed = datetime.now(UTC)
    envelope = bytes(chunks)
    returned, identity, content = _response(envelope)
    request_ref = put_artifact(layout, "model-request", payload)
    response_ref = put_artifact(layout, "model-response", envelope)
    if document is None:
        extraction = record_event_extraction(layout=layout, source_reference=source,
            response_bytes=content, model=returned, prompt=EXTRACTION_PROMPT,
            generated_at=completed, recorded_at=datetime.now(UTC))
    else:
        extraction = record_parsed_extraction(layout=layout, document_reference=document,
            response_bytes=content, model=returned, prompt=TEXT_PROMPT,
            generated_at=completed, recorded_at=datetime.now(UTC))
    receipt = InvocationReceipt(source=source, document=document, request=request_ref, response=response_ref,
        extraction=extraction, requested_model=model, returned_model=returned, response_id=identity,
        started_at=started, completed_at=completed)
    return put_artifact(layout, "invocation", canonical_model_bytes(receipt))


def replay_invocation(layout: LakeLayout, reference: ManifestRef) -> InvocationReceipt:
    receipt = load_model(layout, "invocation", reference, InvocationReceipt)
    if get_artifact(layout, "model-request", receipt.request) != _request(layout, receipt.source, receipt.document, receipt.requested_model):
        raise ValueError("invocation request does not reconstruct")
    model, identity, content = _response(get_artifact(layout, "model-response", receipt.response))
    trace, _ = load_event_extraction(layout, receipt.extraction, policy=DEFAULT_POLICY)
    retained, _ = load_event_source(layout, receipt.source, policy=DEFAULT_POLICY)
    if retained.retained_at > receipt.started_at:
        raise ValueError("invocation starts before source retention")
    if receipt.document is not None:
        if not isinstance(trace, ParsedEventExtraction) or trace.document != receipt.document:
            raise ValueError("invocation parsed-text identity mismatch")
        if load_event_text(layout, receipt.document).parsed_at > receipt.started_at:
            raise ValueError("invocation starts before parsing")
    elif isinstance(trace, ParsedEventExtraction):
        raise ValueError("invocation omitted parsed text")
    if (model != receipt.returned_model or identity != receipt.response_id or trace.model != model
            or trace.source != receipt.source or trace.generated_at != receipt.completed_at
            or receipt.started_at > receipt.completed_at
            or get_artifact(layout, "response", trace.response) != content):
        raise ValueError("invocation response or clock differs from validated extraction")
    return receipt
