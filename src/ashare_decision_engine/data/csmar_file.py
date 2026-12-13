"""Stream bounded TRD_Dalyr CSV parts, preserving the original rows for replay."""

from __future__ import annotations

import csv
from codecs import BOM_UTF8
from collections.abc import Iterator
from dataclasses import dataclass
from typing import BinaryIO

from ashare_decision_engine.data.providers.csmar import FIELDS

PROFILE = "csmar.TRD_Dalyr.file.v1"
MAX_PART_ROWS = 25_000
MAX_PART_BYTES = 8_388_608
MAX_FILE_BYTES = 2_147_483_648

_PREFIXES = {
    "1": ("60",),
    "4": ("00",),
    "16": ("30",),
    "32": ("688", "689"),
    "2": ("900",),
    "8": ("200", "201"),
}
_B_MARKETS = frozenset({"2", "8"})


@dataclass(frozen=True)
class CsvPart:
    """Both payloads start with the exact file header. Counts exclude the header."""

    raw: bytes
    selected: bytes | None
    row_count: int
    excluded_count: int


def _lines(handle: BinaryIO) -> Iterator[bytes]:
    remaining = MAX_FILE_BYTES
    while line := handle.readline(min(remaining, MAX_PART_BYTES) + 1):
        remaining -= len(line)
        if remaining < 0:
            raise ValueError("CSV exceeds file byte budget")
        if len(line) > MAX_PART_BYTES:
            raise ValueError("CSV line exceeds part byte budget")
        if line in (b"\n", b"\r\n") or b"\r" in line.removesuffix(b"\r\n"):
            raise ValueError("blank line or bare CR in CSV")
        yield line


def _fields(line: bytes) -> list[str]:
    try:
        # The one-element iterator cannot continue a quoted field on the next line.
        return next(csv.reader((line.decode("utf-8"),), strict=True))
    except (UnicodeDecodeError, csv.Error):
        raise ValueError("invalid UTF-8 or malformed single-line CSV record") from None


def _part(raw: list[bytes], selected: list[bytes]) -> CsvPart:
    payload = b"".join(raw)
    excluded = len(raw) - len(selected)
    a_rows = None if len(selected) == 1 else (payload if not excluded else b"".join(selected))
    return CsvPart(payload, a_rows, len(raw) - 1, excluded)


def csv_parts(handle: BinaryIO) -> Iterator[CsvPart]:
    """Separate evidenced B shares. The observation publisher validates A-share values."""
    lines = _lines(handle)
    header = next(lines, b"")
    if not header.endswith(b"\n"):
        raise ValueError("missing or unterminated CSV header")
    columns = _fields(header.removeprefix(BOM_UTF8))
    if len(columns) != len(set(columns)) or not {*FIELDS, "Markettype"} <= set(columns):
        raise ValueError("CSV required columns missing or duplicated")
    code_index, market_index = columns.index("Stkcd"), columns.index("Markettype")
    raw, selected, size = [header], [header], len(header)
    for line in lines:
        if len(header) + len(line) > MAX_PART_BYTES:
            raise ValueError("CSV header and one row exceed part byte budget")
        if len(raw) - 1 == MAX_PART_ROWS or size + len(line) > MAX_PART_BYTES:
            yield _part(raw, selected)
            raw, selected, size = [header], [header], len(header)
        row = _fields(line)
        if len(row) != len(columns):
            raise ValueError("ragged CSV row")
        code, market = row[code_index], row[market_index]
        if not (len(code) == 6 and code.isascii() and code.isdigit()):
            raise ValueError("CSMAR Stkcd must contain six ASCII digits")
        if not code.startswith(_PREFIXES.get(market, ())):
            raise ValueError("unsupported or conflicting CSMAR Stkcd and Markettype")
        raw.append(line)
        size += len(line)
        if market not in _B_MARKETS:
            selected.append(line)
    if len(raw) == 1:
        raise ValueError("CSV has no data rows")
    yield _part(raw, selected)
