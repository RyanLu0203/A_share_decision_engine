from __future__ import annotations

import io
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.event_evidence import EventEvidenceRequest
from ashare_decision_engine.data.event_text import TEXT_PROMPT, EventTextDocument
from ashare_decision_engine.orchestration.contracts import canonical_model_bytes
from ashare_decision_engine.orchestration.event_evidence import (
    replay_event_evidence,
    run_event_evidence,
)
from ashare_decision_engine.storage.decision_snapshot import write_decision_input_snapshot
from ashare_decision_engine.storage.event_evidence import put_artifact
from ashare_decision_engine.storage.event_text import (
    load_event_text,
    load_parsed_extraction,
    parse_event_pdf,
    pdf_pages,
    record_parsed_extraction,
)
from ashare_decision_engine.storage.manifest import sha256_bytes
from test_decision_snapshot_storage import _build_snapshot, _layout, _publish_real_input_closure
from test_event_evidence import CUTOFF, POLICY, RETAINED, _doc, _retain


def pdf_fixture(*, encrypted: bool = False, blank: bool = False, padding: int = 0) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=200)
    if not blank:
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 20 100 Td (Research investment planned.) Tj ET")
        page[NameObject("/Contents")] = stream
    if encrypted:
        writer.encrypt("fixture-password")
    if padding:
        writer.add_metadata({"/FixturePadding": "x" * padding})
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def test_pdf_provenance_quotes_and_p3_replay(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    body = pdf_fixture()
    sources, universe = _publish_real_input_closure(layout, announcement_records=(_doc(body, "application/pdf"),))
    p3 = write_decision_input_snapshot(layout, _build_snapshot(layout, sources, universe))
    source = _retain(layout, body=body, media="application/pdf")
    parsed = parse_event_pdf(layout=layout, source_reference=source, parsed_at=RETAINED)
    document = load_event_text(layout, parsed)
    assert document.text == "Research investment planned."
    assert document.page_for_span(0, 8) == 1
    response = json.dumps({"claims": [{"symbol": "600000.SH", "event_type": "capex", "polarity": "uncertain", "confidence": "low", "start": 0, "end": 8, "quote": "Research"}]}).encode()
    trace = record_parsed_extraction(layout=layout, document_reference=parsed, response_bytes=response,
        model="fixture.v1", prompt=TEXT_PROMPT, generated_at=RETAINED, recorded_at=RETAINED)
    assert load_parsed_extraction(layout, trace, policy=POLICY)[1].claims[0].quote == "Research"
    settings = load_settings(Path(__file__).resolve().parents[1] / "configs/default.yaml")
    request = EventEvidenceRequest(decision_time=CUTOFF, decision_snapshot=p3.reference,
                                   sources=(source,), extractions=(trace,), code_version="git.pdf-test")
    bundle = run_event_evidence(request, layout=layout, settings=settings)
    assert replay_event_evidence(bundle, layout=layout, settings=settings).cards[0].status == "QUOTED_RESEARCH"
    with pytest.raises(ValueError, match="clock"):
        record_parsed_extraction(layout=layout, document_reference=parsed, response_bytes=response,
            model="fixture", prompt=TEXT_PROMPT, generated_at=RETAINED-timedelta(seconds=1), recorded_at=RETAINED)
    altered = EventTextDocument.model_validate({**document.model_dump(mode="python"),
        "pages": ("forged",), "text_sha256": sha256_bytes(b"forged")})
    forged = put_artifact(layout, "text-document", canonical_model_bytes(altered))
    with pytest.raises(ValueError, match="PDF replay"):
        load_event_text(layout, forged)


@pytest.mark.parametrize("body", [pdf_fixture(encrypted=True), pdf_fixture(blank=True), b"%PDF-broken"])
def test_unsupported_pdf_fails_closed(tmp_path: Path, body: bytes) -> None:
    layout = _layout(tmp_path)
    source = _retain(layout, body=body, media="application/pdf")
    with pytest.raises(ValueError):
        parse_event_pdf(layout=layout, source_reference=source, parsed_at=RETAINED)


def test_cross_page_span_is_not_a_quote(tmp_path: Path) -> None:
    source = _retain(_layout(tmp_path))
    document = EventTextDocument(source=source, original_sha256="a" * 64, parsed_at=RETAINED,
        pages=("first", "second"), text_sha256=sha256_bytes(b"first\n\f\nsecond"))
    assert document.page_for_span(8, 14) == 2
    with pytest.raises(ValueError, match="crosses pages"):
        document.page_for_span(0, 14)


def test_large_pdf_survives_worker_startup_before_stdin_is_read(monkeypatch) -> None:
    from ashare_decision_engine.storage import event_text

    original_popen = subprocess.Popen

    def delayed_worker(args, **kwargs):
        if args[-1] != "ashare_decision_engine.data.pdf_worker":
            return original_popen(args, **kwargs)
        return original_popen([sys.executable, "-I", "-c",
            "import runpy,time;time.sleep(0.3);"
            "runpy.run_module('ashare_decision_engine.data.pdf_worker',run_name='__main__')"], **kwargs)

    monkeypatch.setattr(event_text.subprocess, "Popen", delayed_worker)
    body = pdf_fixture(padding=2_000_000)
    assert len(body) > 2_000_000
    assert pdf_pages(body) == ("Research investment planned.",)


@pytest.mark.parametrize("rss_result", [b"786433", b"invalid", OSError(), subprocess.TimeoutExpired("ps", 1)])
def test_rss_watchdog_rejects_and_reaps_worker(monkeypatch, rss_result) -> None:
    from types import SimpleNamespace

    from ashare_decision_engine.storage import event_text

    original_popen = subprocess.Popen
    processes = []

    def slow_worker(args, **kwargs):
        process = original_popen([sys.executable, "-I", "-c", "import time;time.sleep(30)"], **kwargs)
        processes.append(process)
        return process

    def rss(*args, **kwargs):
        if isinstance(rss_result, Exception):
            raise rss_result
        return SimpleNamespace(returncode=0, stdout=rss_result)

    monkeypatch.setattr(event_text.subprocess, "Popen", slow_worker)
    monkeypatch.setattr(event_text.subprocess, "run", rss)
    monkeypatch.setattr(event_text.sys, "platform", "darwin")
    with pytest.raises(ValueError, match="RSS budget"):
        pdf_pages(pdf_fixture())
    assert len(processes) == 1 and processes[0].poll() is not None


def test_wall_clock_timeout_reaps_worker(monkeypatch) -> None:
    from ashare_decision_engine.storage import event_text

    original_popen = subprocess.Popen
    processes = []

    def slow_worker(args, **kwargs):
        process = original_popen([sys.executable, "-I", "-c", "import time;time.sleep(30)"], **kwargs)
        communicate = process.communicate

        def bounded_communicate(input=None, timeout=None):
            if input is not None:
                assert timeout == 15
                timeout = 0.2
            return communicate(input=input, timeout=timeout)

        process.communicate = bounded_communicate
        processes.append(process)
        return process

    monkeypatch.setattr(event_text.subprocess, "Popen", slow_worker)
    monkeypatch.setattr(event_text.sys, "platform", "linux")
    with pytest.raises(ValueError, match="timed out"):
        pdf_pages(pdf_fixture())
    assert len(processes) == 1 and processes[0].poll() is not None
