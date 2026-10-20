"""Bounded two-page financial-table reader, separate from the P10 PDF profile."""

import io
import json
import resource
import sys


def main() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
    from pypdf import PdfReader, __version__

    if __version__ != "6.19.0" or len(sys.argv) != 2:
        raise ValueError("financial parser version or selection differs")
    first = int(sys.argv[1])
    body = sys.stdin.buffer.read(4_194_305)
    if not body.startswith(b"%PDF-") or len(body) > 4_194_304:
        raise ValueError("financial document outside budget")
    reader = PdfReader(io.BytesIO(body), strict=True)
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 300 or not 0 <= first < len(reader.pages) - 1:
        raise ValueError("financial page selection outside budget")
    pages = []
    for page in reader.pages[first:first + 2]:
        contents = page.get_contents()
        if contents is None or len(contents.get_data()) > 8_388_608:
            raise ValueError("financial page content outside budget")
        pages.append(page.extract_text(extraction_mode="layout"))
        if sum(map(len, pages)) > 40_000:
            raise ValueError("financial page text outside budget")
    sys.stdout.write(json.dumps(pages, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(2)
