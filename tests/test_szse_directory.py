"""Small synthetic native exports; no network or real market payloads in fixtures."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from ashare_decision_engine.data.providers import szse_directory as source
from ashare_decision_engine.data.security_master import Board

CLOCK = datetime(2026, 10, 19, 9, tzinfo=UTC)
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def native_fixture():
    rows = []
    for index in range(21):
        row = dict.fromkeys(source._HEADERS, "")
        row.update(
            {
                "板块": "主板" if index % 2 == 0 else "创业板",
                "公司全称": "合成测试股份有限公司",
                "A股代码": f"{index + 1:06d}",
                "A股简称": "*ST合成" if index == 0 else f"合成{index}",
                "A股上市日期": "2010-01-04",
                "A股总股本": "123,456",
                "A股流通股本": "12,345",
                "所属行业": "C 制造业",
                "目前尚未盈利": "否",
                "具有表决权差异安排": "否",
                "具有协议控制架构": "否",
            }
        )
        rows.append(row)
    native = [
        {
            field: f"<a><u>{row[header]}</u></a>" if field == "agjc" else row[header]
            for field, header in source._IDENTITY_COLUMNS.items()
        }
        | {"agzgb": "0.00", "agltgb": "0.00"}
        for row in rows[:20]
    ]
    tables = [
        {
            "error": None,
            "data": native,
            "metadata": {
                "tabkey": "tab1",
                "catalogid": "1110",
                "name": "A股列表",
                "cols": source._COLS,
                "subname": "2026-10-19 ",
                "recordcount": 21,
                "pageno": 1,
                "pagesize": 20,
                "pagecount": 2,
                "conditions": [
                    {"name": name, "defaultValue": ""}
                    for name in ["txtDMorJC", "selectHylb", "selectModule", "txtShengorShi"]
                ],
            },
        }
    ] + [{"error": None, "data": [], "metadata": {"tabkey": f"tab{i}"}} for i in (2, 3, 4)]
    return tables, rows


def export_files(rows):
    sheet = ET.Element(f"{{{NS}}}worksheet")
    ET.SubElement(sheet, f"{{{NS}}}dimension", {"ref": "A1"})
    data = ET.SubElement(sheet, f"{{{NS}}}sheetData")
    for i, values in enumerate([list(source._HEADERS), *[list(row.values()) for row in rows]], 1):
        row = ET.SubElement(data, f"{{{NS}}}row", {"r": str(i)})
        for j, value in enumerate(values):
            cell = ET.SubElement(row, f"{{{NS}}}c", {"r": f"{chr(65 + j)}{i}", "t": "inlineStr"})
            inline = ET.SubElement(cell, f"{{{NS}}}is")
            ET.SubElement(inline, f"{{{NS}}}t").text = value
    workbook = ET.Element(f"{{{NS}}}workbook")
    sheets = ET.SubElement(workbook, f"{{{NS}}}sheets")
    ET.SubElement(sheets, f"{{{NS}}}sheet", {"name": "A股列表", f"{{{REL}}}id": "rId3"})
    relations = ET.Element(f"{{{PKG}}}Relationships")
    ET.SubElement(
        relations,
        f"{{{PKG}}}Relationship",
        {"Id": "rId3", "Type": REL + "/worksheet", "Target": "worksheets/sheet1.xml"},
    )
    return {
        "xl/workbook.xml": ET.tostring(workbook, encoding="utf-8"),
        "xl/_rels/workbook.xml.rels": ET.tostring(relations),
        "xl/worksheets/sheet1.xml": ET.tostring(sheet),
    }


def packed(files):
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for name, raw in files.items():
            archive.writestr(name, raw)
    return output.getvalue()


def captures(tables=None, rows=None, files=None):
    default_tables, default_rows = native_fixture()
    return (
        source.DirectoryCapture(
            "https://www.szse.cn/api/report/ShowReport/data",
            tuple(
                {"SHOWTYPE": "JSON", "CATALOGID": "1110", "TABKEY": "tab1", "PAGENO": "1"}.items()
            ),
            200,
            CLOCK,
            CLOCK + timedelta(seconds=1),
            json.dumps(tables or default_tables, ensure_ascii=False).encode(),
        ),
        source.DirectoryCapture(
            "https://www.szse.cn/api/report/ShowReport",
            tuple({"SHOWTYPE": "xlsx", "CATALOGID": "1110", "TABKEY": "tab1"}.items()),
            200,
            CLOCK + timedelta(seconds=2),
            CLOCK + timedelta(seconds=3),
            packed(files or export_files(rows or default_rows)),
        ),
    )


def replay(pair=None, **kwargs):
    return source.replay_current_a_share_directory(
        *(pair or captures()),
        decision_time=kwargs.get("decision_time", CLOCK + timedelta(seconds=4)),
    )


def test_native_population_keeps_boards_warning_names_and_leading_zeroes_without_history():
    result = replay()
    assert len(result.identities) == 21
    assert result.identities[0].symbol == "000001.SZ"
    assert result.identities[0].observed_name == "*ST合成"
    assert result.identities[0].observed_board is Board.MAIN
    assert result.identities[1].observed_board is Board.CHINEXT
    assert result.scope == "current_identity_cross_check"
    assert not any(
        hasattr(result.identities[0], field)
        for field in ["effective_from", "risk_warning_status", "lot_size"]
    )
    with pytest.raises(FrozenInstanceError):
        result.identities[0].observed_name = "changed"  # type: ignore[misc]


def test_real_capture_availability_and_source_hashes_are_not_backdated():
    pair = captures()
    result = replay(pair)
    assert result.available_at == CLOCK + timedelta(seconds=3)
    assert result.source_as_of_date.isoformat() == "2026-10-19"
    assert len(result.metadata_sha256) == len(result.export_sha256) == 64
    with pytest.raises(ValueError, match="unavailable"):
        replay(pair, decision_time=datetime(2026, 10, 19, 7, tzinfo=UTC))


@pytest.mark.parametrize(
    "mutation",
    [
        "filter",
        "stale",
        "count",
        "boolean_count",
        "pages",
        "columns",
        "missing_row",
        "tab_error",
        "duplicate_tab",
        "first_page_name",
        "first_page_board",
        "condition_duplicate",
    ],
)
def test_metadata_must_be_current_unfiltered_and_match_full_export(mutation):
    tables, rows = native_fixture()
    meta = tables[0]["metadata"]
    if mutation == "filter":
        meta["conditions"][0]["defaultValue"] = "000001"
    elif mutation == "stale":
        meta["subname"] = "2026-10-16"
    elif mutation == "count":
        meta["recordcount"] = 22
    elif mutation == "boolean_count":
        meta["recordcount"] = True
    elif mutation == "pages":
        meta["pagecount"] = 1
    elif mutation == "columns":
        meta["cols"] = {**meta["cols"], "agssrq": "changed"}
    elif mutation == "missing_row":
        tables[0]["data"].pop()
    elif mutation == "tab_error":
        tables[1]["error"] = "unavailable"
    elif mutation == "duplicate_tab":
        tables[1]["metadata"]["tabkey"] = "tab1"
    elif mutation == "first_page_name":
        tables[0]["data"][0]["agjc"] = "changed"
    elif mutation == "first_page_board":
        tables[0]["data"][0]["bk"] = "创业板"
    else:
        meta["conditions"][1] = meta["conditions"][0]
    with pytest.raises(ValueError):
        replay(captures(tables, rows))


@pytest.mark.parametrize(
    "mutation",
    [
        "duplicate_code",
        "numeric_code",
        "future_listing",
        "invalid_date",
        "unknown_board",
        "blank_name",
    ],
)
def test_all_export_identities_are_checked_beyond_first_page(mutation):
    tables, rows = native_fixture()
    if mutation == "duplicate_code":
        rows[-1]["A股代码"] = rows[0]["A股代码"]
    elif mutation == "numeric_code":
        rows[-1]["A股代码"] = "21"
    elif mutation == "future_listing":
        rows[-1]["A股上市日期"] = "2026-10-20"
    elif mutation == "invalid_date":
        rows[-1]["A股上市日期"] = "2026-99-99"
    elif mutation == "unknown_board":
        rows[-1]["板块"] = "unknown"
    else:
        rows[-1]["A股简称"] = " "
    with pytest.raises(ValueError):
        replay(captures(tables, rows))


@pytest.mark.parametrize(
    "mutation",
    [
        "header",
        "row_number",
        "cell_number",
        "formula",
        "numeric_cell",
        "missing_cell",
        "sheet_name",
        "external_sheet",
        "doctype",
        "inflation",
    ],
)
def test_native_xlsx_layout_and_resource_guards_fail_closed(mutation):
    _, rows = native_fixture()
    files = export_files(rows)
    sheet = ET.fromstring(files["xl/worksheets/sheet1.xml"])
    native_rows = sheet.findall(f"{{{NS}}}sheetData/{{{NS}}}row")
    if mutation == "header":
        native_rows[0][0][0][0].text = "changed"
    elif mutation == "row_number":
        native_rows[-1].set("r", "999")
    elif mutation == "cell_number":
        native_rows[-1][0].set("r", "V999")
    elif mutation == "formula":
        ET.SubElement(native_rows[-1][0], f"{{{NS}}}f").text = "1+1"
    elif mutation == "numeric_cell":
        native_rows[-1][0].set("t", "n")
    elif mutation == "missing_cell":
        native_rows[-1].remove(native_rows[-1][-1])
    elif mutation == "sheet_name":
        files["xl/workbook.xml"] = files["xl/workbook.xml"].replace(
            "A股列表".encode(), b"different"
        )
    elif mutation == "external_sheet":
        files["xl/_rels/workbook.xml.rels"] = files["xl/_rels/workbook.xml.rels"].replace(
            b'Target="', b'TargetMode="External" Target="'
        )
    elif mutation == "doctype":
        files["xl/workbook.xml"] = b"<!DOCTYPE ignored>" + files["xl/workbook.xml"]
    else:
        files["unused"] = b"x" * 16_777_216
    files["xl/worksheets/sheet1.xml"] = ET.tostring(sheet)
    with pytest.raises(ValueError):
        replay(captures(files=files))


@pytest.mark.parametrize(
    "mutation",
    [
        "naive",
        "reversed",
        "overlap",
        "different_day",
        "request",
        "duplicate_parameter",
        "url",
        "boolean_status",
    ],
)
def test_request_and_capture_clock_guards(mutation):
    first, second = captures()
    if mutation == "naive":
        first = replace(first, started_at=CLOCK.replace(tzinfo=None))
    elif mutation == "reversed":
        first = replace(first, started_at=CLOCK + timedelta(seconds=2))
    elif mutation == "overlap":
        second = replace(second, started_at=CLOCK)
    elif mutation == "different_day":
        second = replace(
            second,
            started_at=CLOCK + timedelta(days=1),
            completed_at=CLOCK + timedelta(days=1, seconds=1),
        )
    elif mutation == "request":
        first = replace(first, parameters=(*first.parameters, ("txtDMorJC", "000001")))
    elif mutation == "duplicate_parameter":
        first = replace(first, parameters=(*first.parameters, first.parameters[0]))
    elif mutation == "url":
        second = replace(second, url="https://example.invalid/export")
    else:
        first = replace(first, status_code=True)
    with pytest.raises(ValueError):
        replay((first, second), decision_time=CLOCK + timedelta(days=2))


def test_invalid_zip_duplicate_json_keys_and_budgets_fail_closed():
    first, second = captures()
    for changed in [replace(second, body=b"not-an-export"), replace(second, body=b"x" * 8_388_609)]:
        with pytest.raises(ValueError):
            replay((first, changed))
    duplicate = first.body.replace(b'"recordcount": 21', b'"recordcount": 21, "recordcount": 21')
    assert duplicate != first.body
    with pytest.raises(ValueError, match="duplicate JSON"):
        replay((replace(first, body=duplicate), second))
    with pytest.raises(ValueError, match="metadata exceeds"):
        replay((replace(first, body=b"x" * 2_097_153), second))
