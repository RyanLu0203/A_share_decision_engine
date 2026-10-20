"""Resource-bounded complete reader for the separate short cash-notice profile."""

import io
import json
import resource
import sys


def main() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (6, 6))
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    from pypdf import PdfReader, __version__

    if __version__ != "6.19.0":
        raise ValueError("cash-action parser version differs")
    body = sys.stdin.buffer.read(1_048_577)
    if not body.startswith(b"%PDF-") or len(body) > 1_048_576:
        raise ValueError("cash-action document exceeds byte budget")
    reader = PdfReader(io.BytesIO(body), strict=True)
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 8:
        raise ValueError("cash-action document exceeds page budget")
    texts = []
    for page in reader.pages:
        contents = page.get_contents()
        if contents is None or len(contents.get_data()) > 2_097_152:
            raise ValueError("cash-action page content exceeds budget")
        texts.append(page.extract_text(extraction_mode="layout"))
        if sum(map(len, texts)) > 60_000:
            raise ValueError("cash-action extracted text exceeds budget")
    sys.stdout.write(json.dumps(texts, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(2)
