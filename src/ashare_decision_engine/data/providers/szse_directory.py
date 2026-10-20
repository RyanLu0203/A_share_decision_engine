"""Replay a closed current SZSE A-share directory, never historical membership.

The native first-page metadata and full XLSX export must agree. The export has
additional issuer columns and native share counts with different units; neither
those amounts nor historical names/risk states are normalized by this profile.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from io import BytesIO
from math import ceil
from typing import Any, Literal
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.security_master import Board

_API = "https://www.szse.cn/api/report/ShowReport"
_XML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_HEADERS = (
    "板块",
    "公司全称",
    "英文名称",
    "注册地址",
    "A股代码",
    "A股简称",
    "A股上市日期",
    "A股总股本",
    "A股流通股本",
    "B股代码",
    "B股 简 称",
    "B股上市日期",
    "B股总股本",
    "B股流通股本",
    "地      区",
    "省    份",
    "城     市",
    "所属行业",
    "公司网址",
    "目前尚未盈利",
    "具有表决权差异安排",
    "具有协议控制架构",
)
_COLS = {
    "bk": "板块",
    "agdm": "A股代码",
    "agjc": "A股简称",
    "agssrq": "A股<br>上市日期",
    "agzgb": "A股总股本<br>（亿股）",  # noqa: RUF001
    "agltgb": "A股流通股本<br>（亿股）",  # noqa: RUF001
    "sshymc": "所属行业",
    "ylbz": "目前尚未盈利",
    "sfjybjqcy": "具有表决权差异安排",
    "gskzjglx": "具有协议控制架构",
}
_IDENTITY_COLUMNS = {
    "bk": "板块",
    "agdm": "A股代码",
    "agjc": "A股简称",
    "agssrq": "A股上市日期",
    "sshymc": "所属行业",
    "ylbz": "目前尚未盈利",
    "sfjybjqcy": "具有表决权差异安排",
    "gskzjglx": "具有协议控制架构",
}


@dataclass(frozen=True)
class DirectoryCapture:
    url: str
    parameters: tuple[tuple[str, str], ...]
    status_code: int
    started_at: datetime
    completed_at: datetime
    body: bytes


@dataclass(frozen=True)
class CurrentDirectoryIdentity:
    symbol: str
    observed_name: str
    observed_board: Board
    observed_list_date: date


@dataclass(frozen=True)
class CurrentDirectoryObservation:
    source_as_of_date: date
    available_at: datetime
    identities: tuple[CurrentDirectoryIdentity, ...]
    metadata_sha256: str
    export_sha256: str
    schema_version: Literal["szse.current-a-share-directory-observation.v1"] = (
        "szse.current-a-share-directory-observation.v1"
    )
    scope: Literal["current_identity_cross_check"] = "current_identity_cross_check"


def replay_current_a_share_directory(
    metadata: DirectoryCapture,
    export: DirectoryCapture,
    *,
    decision_time: datetime,
) -> CurrentDirectoryObservation:
    """Require actual-date, unfiltered metadata and one exact full-sheet export.

    Observation availability is the later real capture completion. No legal lifetime,
    effective name/risk interval, trading-status filter or canonical universe is built.
    """
    cutoff = _aware(decision_time)
    previous: datetime | None = None
    for capture, url, params in (
        (
            metadata,
            _API + "/data",
            {"SHOWTYPE": "JSON", "CATALOGID": "1110", "TABKEY": "tab1", "PAGENO": "1"},
        ),
        (export, _API, {"SHOWTYPE": "xlsx", "CATALOGID": "1110", "TABKEY": "tab1"}),
    ):
        if (
            capture.url != url
            or len(capture.parameters) != len(params)
            or dict(capture.parameters) != params
            or type(capture.status_code) is not int
            or capture.status_code != 200
            or type(capture.body) is not bytes
        ):
            raise ValueError("official directory capture request/status differs")
        began, finished = _aware(capture.started_at), _aware(capture.completed_at)
        if began > finished or finished > cutoff or (previous is not None and began < previous):
            raise ValueError("official directory capture clocks overlap or are unavailable")
        previous = finished
    day = _aware(metadata.completed_at).astimezone(_SHANGHAI).date()
    if any(
        _aware(clock).astimezone(_SHANGHAI).date() != day
        for clock in (
            metadata.started_at,
            export.started_at,
            export.completed_at,
        )
    ):
        raise ValueError("official current directory captures span different local dates")
    first_page, count = _metadata(metadata.body, day)
    rows = _export(export.body)
    if len(rows) != count:
        raise ValueError("official directory metadata/export counts differ")
    identities = []
    seen = set()
    for row in rows:
        code, name, listed, board = row["A股代码"], row["A股简称"], row["A股上市日期"], row["板块"]
        if re.fullmatch(r"[0-9]{6}", code) is None or code in seen:
            raise ValueError("official directory native code is invalid or duplicate")
        seen.add(code)
        if not name.strip() or len(name) > 128 or board not in {"主板", "创业板"}:
            raise ValueError("official directory observed identity/board differs")
        if (
            re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", listed) is None
            or date.fromisoformat(listed) > day
        ):
            raise ValueError("official directory observed listing date differs")
        identities.append(
            CurrentDirectoryIdentity(
                code + ".SZ",
                name,
                Board.MAIN if board == "主板" else Board.CHINEXT,
                date.fromisoformat(listed),
            )
        )
    # Compare only the eight identity columns. JSON share amounts are in rounded
    # 100-million-share units; the export's native share counts stay unqualified.
    for native, row in zip(first_page, rows[:20], strict=True):
        for field, header in _IDENTITY_COLUMNS.items():
            observed = _text(native[field]) if field == "agjc" else native[field]
            if observed != row[header]:
                raise ValueError("official directory metadata/export identity differs")
    assert previous is not None
    return CurrentDirectoryObservation(
        day,
        previous,
        tuple(identities),
        hashlib.sha256(metadata.body).hexdigest(),
        hashlib.sha256(export.body).hexdigest(),
    )


def _metadata(raw: bytes, day: date) -> tuple[list[dict[str, str]], int]:
    if not 0 < len(raw) <= 2_097_152:
        raise ValueError("official directory metadata exceeds budget")
    try:
        tables = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError("official directory metadata is invalid JSON") from None
    if (
        not isinstance(tables, list)
        or len(tables) != 4
        or any(not isinstance(t, dict) or not isinstance(t.get("metadata"), dict) for t in tables)
    ):
        raise ValueError("official directory native tab set differs")
    tabs = {table.get("metadata", {}).get("tabkey"): table for table in tables}
    if set(tabs) != {"tab1", "tab2", "tab3", "tab4"} or any(
        t.get("error") is not None for t in tables
    ):
        raise ValueError("official directory native tab set/errors differ")
    table = tabs["tab1"]
    meta, rows = table["metadata"], table.get("data")
    count = meta.get("recordcount")
    if (
        meta.get("catalogid") != "1110"
        or meta.get("name") != "A股列表"
        or meta.get("cols") != _COLS
        or not isinstance(meta.get("subname"), str)
        or meta["subname"].strip() != day.isoformat()
        or type(count) is not int
        or not 20 < count <= 5000
        or type(meta.get("pagesize")) is not int
        or meta["pagesize"] != 20
        or type(meta.get("pageno")) is not int
        or meta["pageno"] != 1
        or type(meta.get("pagecount")) is not int
        or meta["pagecount"] != ceil(count / 20)
    ):
        raise ValueError("official directory metadata date/count/schema differs")
    conditions = meta.get("conditions")
    if (
        not isinstance(conditions, list)
        or len(conditions) != 4
        or any(not isinstance(item, dict) for item in conditions)
        or {item.get("name"): item.get("defaultValue") for item in conditions}
        != {
            "txtDMorJC": "",
            "selectHylb": "",
            "selectModule": "",
            "txtShengorShi": "",
        }
    ):
        raise ValueError("official directory query is filtered or unclosed")
    if (
        not isinstance(rows, list)
        or len(rows) != 20
        or any(
            not isinstance(row, dict)
            or set(row) != set(_COLS)
            or any(type(value) is not str or len(value) > 2048 for value in row.values())
            for row in rows
        )
    ):
        raise ValueError("official directory first-page projection differs")
    return rows, count


def _export(raw: bytes) -> list[dict[str, str]]:
    if not 0 < len(raw) <= 8_388_608:
        raise ValueError("official directory export exceeds compressed budget")
    try:
        with ZipFile(BytesIO(raw)) as archive:
            members = archive.infolist()
            if (
                len(members) > 32
                or len({i.filename for i in members}) != len(members)
                or sum(i.file_size for i in members) > 16_777_216
                or any(
                    i.flag_bits & 1 or i.filename.startswith("/") or ".." in i.filename.split("/")
                    for i in members
                )
            ):
                raise ValueError("official directory XLSX resource/layout budget differs")
            workbook = _xml(archive.read("xl/workbook.xml"))
            sheets = workbook.findall(f"{{{_XML}}}sheets/{{{_XML}}}sheet")
            if len(sheets) != 1 or sheets[0].get("name") != "A股列表":
                raise ValueError("official directory export sheet differs")
            relation_id = sheets[0].get(f"{{{_REL}}}id")
            relations = _xml(archive.read("xl/_rels/workbook.xml.rels"))
            selected = [
                item
                for item in relations.findall(f"{{{_PACKAGE_REL}}}Relationship")
                if item.get("Id") == relation_id
            ]
            if (
                len(selected) != 1
                or selected[0].get("Target") != "worksheets/sheet1.xml"
                or selected[0].get("Type") != _REL + "/worksheet"
                or selected[0].get("TargetMode") is not None
            ):
                raise ValueError("official directory export worksheet relationship differs")
            sheet = _xml(archive.read("xl/worksheets/sheet1.xml"))
    except (BadZipFile, KeyError, OSError, RuntimeError):
        raise ValueError("official directory export is not the bounded native XLSX") from None
    # The real export declares dimension=A1 despite thousands of rows. Count
    # actual sheetData rows rather than trusting that native display hint.
    native_rows = sheet.findall(f"{{{_XML}}}sheetData/{{{_XML}}}row")
    if not 21 < len(native_rows) <= 5001:
        raise ValueError("official directory export row budget differs")
    values = []
    for index, row in enumerate(native_rows, 1):
        cells = list(row)
        if row.get("r") != str(index) or len(cells) != len(_HEADERS):
            raise ValueError("official directory export row/cell coordinates differ")
        value = []
        for col, cell in enumerate(cells):
            texts = cell.findall(f"{{{_XML}}}is/{{{_XML}}}t")
            if (
                cell.tag != f"{{{_XML}}}c"
                or cell.get("r") != f"{chr(65 + col)}{index}"
                or cell.get("t") != "inlineStr"
                or len(texts) != 1
                or len(list(cell)) != 1
                or len(list(cell[0])) != 1
            ):
                raise ValueError("official directory export cell is not native literal text")
            text = texts[0].text or ""
            if len(text) > 4096:
                raise ValueError("official directory export text exceeds budget")
            value.append(text)
        values.append(value)
    if tuple(values[0]) != _HEADERS:
        raise ValueError("official directory export header differs")
    return [dict(zip(_HEADERS, row, strict=True)) for row in values[1:]]


def _xml(raw: bytes) -> ET.Element:
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("official directory XML declarations are unsupported")
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        raise ValueError("official directory export XML is invalid") from None


def _unique_object(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("official directory metadata has duplicate JSON keys")
        result[key] = value
    return result


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _text(value: str) -> str:
    parser = _Text()
    parser.feed(value)
    return "".join(parser.parts)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("official directory clocks must be timezone aware")
    return value.astimezone(UTC)
