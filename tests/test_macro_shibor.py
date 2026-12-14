"""Only synthetic OOXML data and an in-process HTTP transport."""

from datetime import date
from io import BytesIO
from pathlib import Path
from runpy import run_path
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pytest

module = run_path(str(Path(__file__).resolve().parents[1] / "scripts/macro_shibor.py"))
fetch, parse = module["fetch_shibor"], module["parse_shibor"]
START, END = date(2014, 4, 2), date(2014, 4, 4)
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def workbook(*, change=("", ""), pad=0):
    fields = [
        ["日期", "O/N", "1W", "2W", "1M", "3M", "6M", "9M", "1Y"],
        ["2014-04-04", "1.0000", "2.4500"],
        ["2014-04-02", "1.0000", "3.1234"],
        ["数据来源\uff1a", "中国货币网"],
        ["", "www.chinamoney.com.cn"],
    ]
    items = []
    rows = []
    for i, row in enumerate(fields, 1):
        cells = []
        for col, val in zip("ABCDEFGHI", row, strict=False):
            if val:
                cells.append(f'<c t="s" r="{col}{i}"><v>{len(items)}</v></c>')
                items.append(f"<si><t>{val}</t></si>")
        rows.append(f'<row r="{i}">{"".join(cells)}</row>')
    sst = f'<sst xmlns="{NS}">{"".join(items)}</sst>'
    sheet = f'<worksheet xmlns="{NS}"><dimension ref="A1"/><sheetData>{"".join(rows)}</sheetData></worksheet>'
    raw = BytesIO()
    with ZipFile(raw, "w", ZIP_DEFLATED) as book:
        book.writestr("xl/sharedStrings.xml", sst.replace(*change))
        book.writestr("xl/worksheets/sheet1.xml", sheet.replace(*change))
        if pad:
            book.writestr("pad", b"x" * pad)
    return raw.getvalue()


def test_official_dimension_does_not_truncate_and_holes_are_not_backfilled():
    assert list(parse(workbook(), START, END).items()) == [(START, 0.031234), (END, 0.0245)]


@pytest.mark.parametrize(
    "change",
    [
        ("1W", "1M"),
        ("2014-04-04", "2014-04-02"),
        ("2014-04-02", "2014-04-01"),
        ("2.4500", "2.4500%"),
        ("2.4500", "NaN"),
        ("2.4500", ""),
        ("2.4500", "-2.4500"),
        ("中国货币网", "unknown"),
        ("<sst", "<!DOCTYPE sst><sst"),
        ('r="C2"', 'r="A2"'),
        ("<v>11</v>", "<f>1+1</f><v>11</v>"),
        ("<v>11</v>", "<v>-1</v>"),
        ("<v>11</v>", "<v>999</v>"),
    ],
)
def test_rejects_wrong_tenor_or_corrupted_workbook(change):
    with pytest.raises(ValueError):
        parse(workbook(change=change), START, END)


@pytest.mark.parametrize(
    "raw",
    [b"", b"not a workbook", b"x" * (129 * 1024), workbook(pad=1024**2)],
    # Keep large bytes and time-dependent ZIP headers out of xdist collection IDs.
    ids=["empty", "invalid-workbook", "oversized-export", "oversized-expansion"],
)
def test_export_and_expansion_limits(raw):
    with pytest.raises(ValueError):
        parse(raw, START, END)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (END, START),
        (date(2014, 4, 1), END),
        (START, date(2015, 1, 2)),
        (date(2024, 3, 1), date(2024, 4, 1)),
    ],
)
def test_invalid_range_fails_before_http_or_parsing(start, end):
    with pytest.raises(ValueError, match="development"):
        fetch(start, end)
    with pytest.raises(ValueError, match="development"):
        parse(b"", start, end)


def test_download_is_pinned_and_bounded(monkeypatch):
    raw = workbook()
    received = []
    replies = [(200, raw), (302, b""), (200, b"x" * (129 * 1024))]

    def handler(request):
        received.append(request.url)
        status, body = replies.pop(0)
        return httpx.Response(
            status, headers={"Location": "https://not-used.invalid/"}, stream=httpx.ByteStream(body)
        )

    client = httpx.Client

    def offline(**kwargs):
        assert kwargs["timeout"] > 0 and not kwargs["follow_redirects"] and not kwargs["trust_env"]
        return client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", offline)
    assert fetch(START, END) == raw
    with pytest.raises(httpx.HTTPStatusError):
        fetch(START, END)
    with pytest.raises(ValueError, match="oversized"):
        fetch(START, END)
    assert (
        list(map(str, received))
        == [module["SHIBOR_URL"] + "?lang=cn&startDate=2014-04-02&endDate=2014-04-04"] * 3
    )
