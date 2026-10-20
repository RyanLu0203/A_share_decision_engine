"""Versioned PDF-derived text and exact quote replay; original bytes remain authoritative."""

import json
import subprocess
import sys
import threading
from datetime import datetime

from ashare_decision_engine.data.event_evidence import (
    EventEvidencePolicy,
    ExtractionResponse,
    validate_quotes,
)
from ashare_decision_engine.data.event_text import (
    PAGE_SEPARATOR,
    TEXT_PROMPT,
    EventTextDocument,
    ParsedEventExtraction,
)
from ashare_decision_engine.orchestration.contracts import canonical_model_bytes
from ashare_decision_engine.storage.event_evidence import (
    DEFAULT_POLICY,
    _parse_response,
    artifact_reference,
    get_artifact,
    load_event_source,
    load_model,
    put_artifact,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef


def pdf_pages(body: bytes) -> tuple[str, ...]:
    if not body or len(body) > 16_777_216:
        raise ValueError("PDF source outside size budget")
    try:
        with subprocess.Popen(
            [sys.executable, "-I", "-m", "ashare_decision_engine.data.pdf_worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as process:
            stopped = threading.Event()
            over_budget = threading.Event()

            def monitor_memory() -> None:
                while not stopped.wait(0.1):
                    if sys.platform != "darwin":
                        continue
                    try:
                        rss = subprocess.run(["/bin/ps", "-o", "rss=", "-p", str(process.pid)],
                                             capture_output=True, timeout=1, check=False)
                        if rss.returncode == 0 and int(rss.stdout.strip() or b"0") > 768 * 1024:
                            over_budget.set()
                            process.kill()
                            return
                    except (OSError, ValueError, subprocess.TimeoutExpired):
                        over_budget.set()
                        process.kill()
                        return

            watchdog = threading.Thread(target=monitor_memory, daemon=True)
            watchdog.start()
            try:
                # Finish delivering stdin while the RSS watchdog runs separately.
                # Resuming communicate with input=None can strand unwritten bytes
                # after a short timeout while the worker waits for stdin EOF.
                output, _ = process.communicate(input=body, timeout=15)
                if over_budget.is_set():
                    raise ValueError("PDF parser exceeded RSS budget")
                if process.returncode != 0 or len(output) > 1_500_000:
                    raise ValueError("PDF extraction failed; unsupported, encrypted, malformed or resource limited")
            finally:
                stopped.set()
                if process.poll() is None:
                    process.kill()
                    process.communicate()
                watchdog.join(timeout=2)
        pages = json.loads(output)
        if not isinstance(pages, list) or not all(type(page) is str for page in pages):
            raise ValueError("invalid parser output")
        return tuple(pages)
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as error:
        raise ValueError("PDF parser unavailable or timed out") from error


def parse_event_pdf(
    *, layout: LakeLayout, source_reference: ManifestRef, parsed_at: datetime,
    policy: EventEvidencePolicy = DEFAULT_POLICY,
) -> ManifestRef:
    source, body = load_event_source(layout, source_reference, policy=policy)
    if source.metadata.media_type != "application/pdf" or parsed_at < source.retained_at:
        raise ValueError("PDF media or parser knowledge clock is invalid")
    pages = pdf_pages(body)
    document = EventTextDocument(
        source=source_reference, original_sha256=source.metadata.document_sha256,
        parsed_at=parsed_at, pages=pages, text_sha256=sha256_bytes(PAGE_SEPARATOR.join(pages).encode()),
    )
    return put_artifact(layout, "text-document", canonical_model_bytes(document))


def load_event_text(
    layout: LakeLayout, reference: ManifestRef, *, policy: EventEvidencePolicy = DEFAULT_POLICY,
) -> EventTextDocument:
    document = load_model(layout, "text-document", reference, EventTextDocument)
    source, body = load_event_source(layout, document.source, policy=policy)
    if (source.metadata.media_type != "application/pdf"
            or source.metadata.document_sha256 != document.original_sha256
            or document.parsed_at < source.retained_at or pdf_pages(body) != document.pages):
        raise ValueError("derived text differs from original PDF replay")
    return document


def record_parsed_extraction(
    *, layout: LakeLayout, document_reference: ManifestRef, response_bytes: bytes,
    model: str, prompt: str, generated_at: datetime, recorded_at: datetime,
    policy: EventEvidencePolicy = DEFAULT_POLICY,
) -> ManifestRef:
    document = load_event_text(layout, document_reference, policy=policy)
    source, _ = load_event_source(layout, document.source, policy=policy)
    response = _parse_response(response_bytes, policy)
    validate_quotes(response, document.text, source.metadata.symbols)
    for claim in response.claims:
        document.page_for_span(claim.start, claim.end)
    trace = ParsedEventExtraction(
        source=document.source, document=document_reference, model=model, prompt=prompt,
        response=artifact_reference("response", response_bytes),
        generated_at=generated_at, recorded_at=recorded_at,
    )
    if prompt != TEXT_PROMPT or trace.generated_at < document.parsed_at:
        raise ValueError("prompt or parsed-text knowledge clock mismatch")
    put_artifact(layout, "response", response_bytes)
    return put_artifact(layout, "text-extraction", canonical_model_bytes(trace))


def load_parsed_extraction(
    layout: LakeLayout, reference: ManifestRef, *, policy: EventEvidencePolicy,
) -> tuple[ParsedEventExtraction, ExtractionResponse]:
    trace = load_model(layout, "text-extraction", reference, ParsedEventExtraction)
    document = load_event_text(layout, trace.document, policy=policy)
    if trace.source != document.source or trace.generated_at < document.parsed_at:
        raise ValueError("parsed extraction source or clock mismatch")
    source, _ = load_event_source(layout, trace.source, policy=policy)
    response = _parse_response(get_artifact(layout, "response", trace.response), policy)
    validate_quotes(response, document.text, source.metadata.symbols)
    for claim in response.claims:
        document.page_for_span(claim.start, claim.end)
    return trace, response
