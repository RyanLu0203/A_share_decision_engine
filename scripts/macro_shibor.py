"""Read ChinaMoney's dated one-week Shibor fixings for the V3 study.

Official exports use OOXML with shared strings and an incorrect A1-only
worksheet dimension. The archive does not attest actual release timestamps.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

SHIBOR_URL = "https://www.chinamoney.com.cn/dqs/rest/cm-u-bk-shibor/ShiborHisExcel"
_MAX_RAW = 128 * 1024
_MAX_EXPANDED = 1024 * 1024
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_HEADER = ["日期", "O/N", "1W", "2W", "1M", "3M", "6M", "9M", "1Y"]


def _check_range(start: date, end: date) -> None:
    if not (
        type(start) is date
        and type(end) is date
        and start.year == end.year
        and date(2014, 4, 2) <= start <= end <= date(2024, 3, 29)
    ):
        raise ValueError("expected a single calendar year within the development sample")


def fetch_shibor(start: date, end: date) -> bytes:
    """Fetch one bounded part. Keep raw bytes for hash-pinned offline replay."""
    _check_range(start, end)
    import httpx

    params = {"lang": "cn", "startDate": start.isoformat(), "endDate": end.isoformat()}
    with (
        httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client,
        client.stream(
            "GET", SHIBOR_URL, params=params, headers={"Accept-Encoding": "identity"}
        ) as response,
    ):
        response.raise_for_status()
        if (
            response.status_code != 200
            or response.headers.get("Content-Encoding", "identity") != "identity"
        ):
            raise ValueError("unexpected Shibor response")
        raw = bytearray()
        for chunk in response.iter_raw(chunk_size=16384):
            if len(raw) + len(chunk) > _MAX_RAW:
                raise ValueError("oversized Shibor response")
            raw.extend(chunk)
        return bytes(raw)


def _xml(book: ZipFile, name: str) -> ET.Element:
    raw = book.read(name)
    if b"<!" in raw or b"\x00" in raw:
        raise ValueError("unsupported Shibor XML")
    return ET.fromstring(raw.decode("utf-8-sig"))


def _sheet(raw: bytes) -> tuple[list[str], list[ET.Element]]:
    if not raw or len(raw) > _MAX_RAW:
        raise ValueError("invalid Shibor export size")
    try:
        with ZipFile(BytesIO(raw)) as book:
            parts = book.infolist()
            if (
                len(parts) > 32
                or len({x.filename for x in parts}) != len(parts)
                or sum(x.file_size for x in parts) > _MAX_EXPANDED
                or any(
                    x.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or x.flag_bits & 1
                    for x in parts
                )
            ):
                raise ValueError("unsupported Shibor archive")
            strings = _xml(book, "xl/sharedStrings.xml")
            sheet = _xml(book, "xl/worksheets/sheet1.xml")
    except (BadZipFile, ET.ParseError, KeyError, ZlibError, UnicodeError, EOFError) as err:
        raise ValueError("invalid Shibor workbook") from err
    shared = [item.findtext(_NS + "t") or "" for item in strings.findall(_NS + "si")]
    return shared, sheet.findall(f"{_NS}sheetData/{_NS}row")


def parse_shibor(raw: bytes, start: date, end: date) -> dict[date, float]:
    """Return fixings as annual fractions, without inferring dates or filling missing values."""
    _check_range(start, end)
    shared, rows = _sheet(raw)
    if not 4 <= len(rows) <= (end - start).days + 4:
        raise ValueError("invalid Shibor row count")
    dates: dict[date, float] = {}
    for i, row in enumerate(rows, 1):
        cells = {}
        for cell in row.findall(_NS + "c"):
            ref = cell.get("r", "")
            if (
                not re.fullmatch(f"[A-I]{i}", ref)
                or ref[0] in cells
                or cell.find(_NS + "f") is not None
            ):
                raise ValueError("invalid Shibor cell reference or formula")
            idx = cell.findtext(_NS + "v")
            if idx is None and len(cell) == 0:
                cells[ref[0]] = ""
            elif (
                idx
                and re.fullmatch("[0-9]{1,5}", idx)
                and int(idx) < len(shared)
                and cell.get("t") == "s"
                and len(cell) == 1
            ):
                cells[ref[0]] = shared[int(idx)]
            else:
                raise ValueError("invalid Shibor shared string")
        data = [cells.get(k, "") for k in "ABCDEFGHI"]
        if i == 1:
            if data != _HEADER:
                raise ValueError("unexpected Shibor tenor layout")
        elif i >= len(rows) - 1:
            footer = (
                ["数据来源\uff1a", "中国货币网"]
                if i == len(rows) - 1
                else ["", "www.chinamoney.com.cn"]
            )
            if data != footer + [""] * 7:
                raise ValueError("unexpected Shibor source footer")
        else:
            day = date.fromisoformat(data[0])
            if day.isoformat() != data[0] or not start <= day <= end or day in dates:
                raise ValueError("unexpected or repeated Shibor observation date")
            if not re.fullmatch(r"[0-9]{1,2}\.[0-9]{4}", data[2]):
                raise ValueError("invalid Shibor 1W annual percentage")
            dates[day] = float(Decimal(data[2]) / 100)
    return dict(sorted(dates.items()))
