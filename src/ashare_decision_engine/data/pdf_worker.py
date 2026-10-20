"""Bounded PDF text extraction worker. No URLs, subprocesses or document scripts run."""

import io
import json
import resource
import sys


def main() -> None:
    # Apply limits before importing or decompressing untrusted document structures.
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    # Darwin rejects RLIMIT_AS/DATA changes; the parent enforces an RSS watchdog there.
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
    from pypdf import PdfReader, __version__

    if __version__ != "6.19.0":
        raise ValueError("parser version mismatch")
    body = sys.stdin.buffer.read(16_777_217)
    if len(body) > 16_777_216 or not body.startswith(b"%PDF-"):
        raise ValueError("invalid or oversized PDF")
    reader = PdfReader(io.BytesIO(body), strict=True)
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 100:
        raise ValueError("encrypted PDF or page count outside limits")
    pages = []
    for page in reader.pages:
        contents = page.get_contents()
        if contents is not None and len(contents.get_data()) > 8_388_608:
            raise ValueError("oversized decompressed page")
        text = page.extract_text(extraction_mode="plain")
        pages.append(text)
        if sum(map(len, pages)) > 250_000:
            raise ValueError("oversized text")
    sys.stdout.write(json.dumps(pages, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Do not leak document content through parser exceptions.
        sys.exit(2)
