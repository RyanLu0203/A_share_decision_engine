"""Offline file-profile checks using synthetic CSV records."""

from __future__ import annotations

from codecs import BOM_UTF8
from datetime import date
from io import BytesIO

import pytest

from ashare_decision_engine.data import csmar_file
from ashare_decision_engine.data.csmar import csv_rows, observations
from ashare_decision_engine.data.csmar_file import CsvPart, csv_parts

HEADER = b"Stkcd,Trddt,Opnprc,Hiprc,Loprc,Clsprc,Dnshrtrd,Dnvaltrd,Markettype\n"


def _row(code: str, market: str) -> bytes:
    return f"{code},2025-01-02,10,12,9,11,100,1100,{market}\n".encode()


def test_preserves_original_bytes_and_reordered_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(csmar_file, "MAX_PART_ROWS", 2)
    header = BOM_UTF8 + b'"Markettype",note,' + HEADER.removesuffix(b",Markettype\n") + b"\r\n"
    a = '"4","示例, ""上海""","000001",2025-01-02,10,12,9,11,100,1100\r\n'.encode()
    b = b"2,,900001,2025-01-02,10,12,9,11,100,1100\n"
    last = b"16,,300001,2025-01-02,10,12,9,11,100,1100"
    source = header + a + b + b + b + last
    parts = list(csv_parts(BytesIO(source)))
    assert parts == [
        CsvPart(header + a + b, header + a, 2, 1),
        CsvPart(header + b + b, None, 2, 2),
        CsvPart(header + last, header + last, 1, 0),
    ]
    assert header + b"".join(p.raw.removeprefix(header) for p in parts) == source
    assert parts[0].selected is not None
    _, rows = csv_rows(parts[0].selected)
    assert rows[0]["note"] == '示例, "上海"'


def test_only_attested_b_shares_are_excluded() -> None:
    codes = [("600001", "1"), ("000001", "4"), ("300001", "16"), ("688001", "32"), ("689001", "32")]
    selected = HEADER + b"".join(_row(code, market) for code, market in codes)
    source = selected + _row("900001", "2") + _row("200001", "8") + _row("201001", "8")
    (part,) = csv_parts(BytesIO(source))
    assert part == CsvPart(source, selected, 8, 3)
    _, rows = csv_rows(selected)
    mapped = observations(rows, observed_date=date(2025, 1, 2))
    assert {row["symbol"] for row in mapped} == {
        "600001.SH",
        "000001.SZ",
        "300001.SZ",
        "688001.SH",
        "689001.SH",
    }


@pytest.mark.parametrize(
    ("code", "market"),
    [
        ("1", "4"),
        ("0000001", "4"),
        ("00\uFF11\uFF12\uFF13\uFF14", "4"),
        ("00A001", "4"),
        ("000001", "1"),
        ("600001", "2"),
        ("300001", "4"),
        ("688001", "1"),
        ("689001", "16"),
        ("687001", "32"),
        ("900001", "8"),
        ("200001", "4"),
        ("201001", "4"),
        ("900001", "1"),
        ("920001", "64"),
        ("600001", "01"),
        ("000001", ""),
    ],
)
def test_unknown_market_or_inconsistent_symbol_fails(code: str, market: str) -> None:
    with pytest.raises(ValueError, match="Stkcd"):
        list(csv_parts(BytesIO(HEADER + _row(code, market))))


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        HEADER.rstrip(),
        HEADER,
        HEADER.replace(b",Markettype", b"") + _row("600001", "1"),
        HEADER.replace(b"Dnvaltrd", b"other") + _row("600001", "1"),
        HEADER.replace(b"\n", b",Stkcd\n") + _row("600001", "1"),
        HEADER + b"\n",
        HEADER + b"\r\n",
        HEADER + _row("600001", "1") + b"\n",
        HEADER + b"900001,2\n",
        HEADER + _row("900001", "2").replace(b"\n", b",extra\n"),
        HEADER + _row("600001", "1").replace(b"2025", b"20\r25"),
        HEADER + _row("900001", "2").replace(b"\n", b"\r"),
        HEADER + _row("600001", "1").replace(b"2025", b"\xff"),
        HEADER + _row("600001", "1").replace(b"2025-01-02", b'"2025\n-01-02"'),
        HEADER + _row("600001", "1").replace(b"2025", b'"2025'),
        HEADER + _row("600001", "1").replace(b"2025", b'"2025"bad'),
    ],
)
def test_malformed_file_fails(payload: bytes) -> None:
    with pytest.raises(ValueError):
        list(csv_parts(BytesIO(payload)))


def test_limits_include_each_part_header_but_file_counts_it_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _row("000001", "4")
    source = HEADER + row * 3
    monkeypatch.setattr(csmar_file, "MAX_PART_BYTES", len(HEADER + row * 2))
    monkeypatch.setattr(csmar_file, "MAX_FILE_BYTES", len(source))
    assert list(csv_parts(BytesIO(source))) == [
        CsvPart(HEADER + row * 2, HEADER + row * 2, 2, 0),
        CsvPart(HEADER + row, HEADER + row, 1, 0),
    ]
    monkeypatch.setattr(csmar_file, "MAX_FILE_BYTES", len(source) - 1)
    with pytest.raises(ValueError, match="file byte budget"):
        list(csv_parts(BytesIO(source)))


def test_single_row_must_fit_with_header(monkeypatch: pytest.MonkeyPatch) -> None:
    source = HEADER + _row("200001", "8")
    monkeypatch.setattr(csmar_file, "MAX_PART_BYTES", len(source))
    assert list(csv_parts(BytesIO(source))) == [CsvPart(source, None, 1, 1)]
    monkeypatch.setattr(csmar_file, "MAX_PART_BYTES", len(source) - 1)
    with pytest.raises(ValueError, match="part byte budget"):
        list(csv_parts(BytesIO(source)))


def test_line_read_is_bounded_even_without_newlines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(csmar_file, "MAX_PART_BYTES", 100)
    stream = BytesIO(b"x" * 1000)
    with pytest.raises(ValueError, match="part byte budget"):
        list(csv_parts(stream))
    assert stream.tell() == 101
