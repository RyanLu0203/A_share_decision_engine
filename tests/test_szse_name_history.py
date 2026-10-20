"""Synthetic name changes, without licensed payloads, network calls or risk inference."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.providers import szse_name_history as source
from ashare_decision_engine.data.providers.szse_directory import DirectoryCapture
from ashare_decision_engine.data.security_names import SecurityNameHistoryObservation

CLOCK = datetime(2026, 10, 19, 8, tzinfo=UTC)
LISTED = date(2025, 1, 2)


def native() -> list[dict[str, Any]]:
    return [
        {"metadata": {"tabkey": "tab1"}, "data": [], "error": None},
        {
            "error": None,
            "data": [
                {
                    "zqdm": "001000",
                    "zqjc": "测试股份",
                    "bgrq": "2025-01-10",
                    "bgqzqjc": "C测试股份",
                    "bghzqjc": "测试股份",
                },
                {
                    "zqdm": "001000",
                    "zqjc": "测试股份",
                    "bgrq": "2025-01-03",
                    "bgqzqjc": "N测试股份",
                    "bghzqjc": "C测试股份",
                },
            ],
            "metadata": {
                "catalogid": "SSGSGMXX",
                "tabkey": "tab2",
                "name": "简称变更",
                "cols": {
                    "bghzqjc": "变更后简称",
                    "bgqzqjc": "变更前简称",
                    "bgrq": "变更日期",
                    "zqdm": "证券代码",
                    "zqjc": "证券简称",
                },
                "subname": "2026-10-19",
                "recordcount": 2,
                "pagecount": 1,
                "pagesize": 20,
                "pageno": 1,
                "notes": None,
                "header": "",
                "footer": "",
                "conditions": [
                    {"name": k, "defaultValue": v}
                    for k, v in {"txtZqdm": "001000", "txtKsrq": "", "txtZzrq": ""}.items()
                ],
            },
        },
    ]


def capture(tables=None) -> DirectoryCapture:
    return DirectoryCapture(
        "https://www.szse.cn/api/report/ShowReport/data",
        tuple(
            {
                "CATALOGID": "SSGSGMXX",
                "PAGENO": "1",
                "SHOWTYPE": "JSON",
                "TABKEY": "tab2",
                "txtZqdm": "001000",
            }.items()
        ),
        200,
        CLOCK,
        CLOCK + timedelta(seconds=1),
        json.dumps(native() if tables is None else tables, ensure_ascii=False).encode(),
    )


def replay(value=None, **kwargs):
    return source.replay_short_name_history(
        capture() if value is None else value,
        **{
            "symbol": "001000.SZ",
            "listing_anchor_date": LISTED,
            "decision_time": CLOCK + timedelta(seconds=2),
            **kwargs,
        },
    )


def test_half_open_name_lookup_preserves_prefixes_and_actual_availability():
    value = capture()
    result = replay(value)
    assert result.source_sha256 == hashlib.sha256(value.body).hexdigest()
    assert result.available_at == value.completed_at
    assert result.scope == "dated_name_evidence_only"
    assert result.security_master_eligible is result.risk_warning_history_inferred is False
    for day, expected in [
        (date(2025, 1, 2), "N测试股份"),
        (date(2025, 1, 3), "C测试股份"),
        (date(2025, 1, 9), "C测试股份"),
        (date(2025, 1, 10), "测试股份"),
        (date(2026, 10, 19), "测试股份"),
    ]:
        assert result.name_at(session_date=day, decision_time=result.available_at) == expected
    assert replay(value) == result
    assert SecurityNameHistoryObservation.model_validate_json(result.model_dump_json()) == result
    with pytest.raises(ValidationError):
        result.symbol = "000001.SZ"
    with pytest.raises(ValidationError):
        result.intervals[0].name = "其他"


@pytest.mark.parametrize(
    "field,value",
    [
        ("recordcount", True),
        ("recordcount", 3),
        ("pagecount", 2),
        ("pageno", 2),
        ("pagesize", 10),
        ("catalogid", "other"),
        ("name", "全称变更"),
        ("subname", "2026-10-20"),
        ("notes", "仅最近一年"),
        ("footer", "仅部分数据"),
    ],
)
def test_rejects_incomplete_or_qualified_native_populations(field, value):
    tables = native()
    tables[1]["metadata"][field] = value
    with pytest.raises(ValueError):
        replay(capture(tables))


@pytest.mark.parametrize(
    "case",
    [
        "missing_row",
        "zero_events",
        "wrong_header",
        "symbol_filter",
        "date_filter",
        "duplicate_condition",
        "broken_chain",
        "duplicate_date",
        "before_listing",
        "future_change",
        "wrong_current_name",
        "html_name",
        "empty_name",
        "same_name",
        "wrong_row_symbol",
        "extra_column",
        "table_error",
        "other_table",
        "spaces",
    ],
)
def test_rejects_scope_drift_or_dated_chain_corruption(case):
    tables = native()
    table = tables[1]
    row = table["data"][0]
    if case == "missing_row":
        table["data"].pop()
    elif case == "zero_events":
        table["data"] = []
        table["metadata"]["recordcount"] = 0
    elif case == "wrong_header":
        table["metadata"]["cols"]["bgrq"] = "公告日期"
    elif case == "symbol_filter":
        table["metadata"]["conditions"][0]["defaultValue"] = "000001"
    elif case == "date_filter":
        table["metadata"]["conditions"][1]["defaultValue"] = "2025-01-01"
    elif case == "duplicate_condition":
        table["metadata"]["conditions"][2] = table["metadata"]["conditions"][1]
    elif case == "broken_chain":
        row["bgqzqjc"] = "断链"
    elif case == "duplicate_date":
        row["bgrq"] = "2025-01-03"
    elif case == "before_listing":
        table["data"][1]["bgrq"] = "2025-01-01"
    elif case == "future_change":
        row["bgrq"] = "2026-10-20"
    elif case == "wrong_current_name":
        row["zqjc"] = "其他名称"
    elif case == "html_name":
        row["bghzqjc"] = "<b>测试股份</b>"
    elif case == "empty_name":
        row["bghzqjc"] = ""
    elif case == "same_name":
        row["bgqzqjc"] = row["bghzqjc"]
    elif case == "wrong_row_symbol":
        row["zqdm"] = "000001"
    elif case == "extra_column":
        row["extra"] = ""
    elif case == "table_error":
        table["error"] = "unavailable"
    elif case == "other_table":
        tables[0]["metadata"]["tabkey"] = "tab3"
    elif case == "spaces":
        row["bghzqjc"] = " 测试股份"
    with pytest.raises(ValueError):
        replay(capture(tables))


def test_risk_prefixes_are_preserved_without_classification_or_normal_default():
    tables = native()
    tables[1]["data"][0]["bghzqjc"] = "*ST测试"
    for row in tables[1]["data"]:
        row["zqjc"] = "*ST测试"
    result = replay(capture(tables))
    assert (
        result.name_at(session_date=date(2026, 10, 19), decision_time=CLOCK + timedelta(seconds=2))
        == "*ST测试"
    )
    assert result.risk_warning_history_inferred is False
    assert "risk_warning_status" not in result.model_dump()


@pytest.mark.parametrize(
    "case",
    [
        "http",
        "url",
        "request",
        "duplicate_request",
        "naive",
        "future",
        "reversed",
        "cross_day",
        "bytes",
        "duplicate_json",
        "nan",
    ],
)
def test_rejects_unavailable_or_different_capture(case):
    value = capture()
    if case == "http":
        value = replace(value, status_code=403)
    elif case == "url":
        value = replace(value, url="https://other.test")
    elif case == "request":
        value = replace(value, parameters=(("txtZqdm", "001000"),))
    elif case == "duplicate_request":
        value = replace(value, parameters=(*value.parameters, value.parameters[0]))
    elif case == "naive":
        value = replace(value, started_at=CLOCK.replace(tzinfo=None))
    elif case == "future":
        value = replace(value, completed_at=CLOCK + timedelta(days=1))
    elif case == "reversed":
        value = replace(value, completed_at=CLOCK - timedelta(seconds=1))
    elif case == "cross_day":
        value = replace(value, started_at=CLOCK - timedelta(days=1))
    elif case == "bytes":
        value = replace(value, body=b"x" * 1_048_577)
    elif case == "duplicate_json":
        value = replace(
            value,
            body=value.body.replace(b'"recordcount": 2', b'"recordcount": 2, "recordcount": 2'),
        )
    elif case == "nan":
        value = replace(value, body=value.body.replace(b'"recordcount": 2', b'"recordcount": NaN'))
    with pytest.raises(ValueError):
        replay(value)


@pytest.mark.parametrize(
    "case", ["before_listing", "after_observation", "unavailable", "naive", "datetime_date"]
)
def test_lookup_cannot_backdate_availability_or_extrapolate_current_name(case):
    result = replay()
    day: Any = date(2025, 1, 3)
    cutoff = result.available_at
    if case == "before_listing":
        day = LISTED - timedelta(days=1)
    elif case == "after_observation":
        day = result.observed_through + timedelta(days=1)
    elif case == "unavailable":
        cutoff -= timedelta(microseconds=1)
    elif case == "naive":
        cutoff = cutoff.replace(tzinfo=None)
    elif case == "datetime_date":
        day = CLOCK
    with pytest.raises(ValueError):
        result.name_at(session_date=day, decision_time=cutoff)


def test_durable_contract_rejects_spliced_gapped_or_future_intervals():
    original = replay().model_dump()
    variants = []
    for case in (
        "gap",
        "early_open_end",
        "reversed_interval",
        "naive_clock",
        "future_scope",
        "promoted",
    ):
        changed = deepcopy(original)
        if case == "gap":
            changed["intervals"][1]["effective_from"] += timedelta(days=1)
        elif case == "early_open_end":
            changed["intervals"][0]["effective_to"] = None
        elif case == "reversed_interval":
            changed["intervals"][0]["effective_to"] = LISTED
        elif case == "naive_clock":
            changed["available_at"] = CLOCK.replace(tzinfo=None)
        elif case == "future_scope":
            changed["observed_through"] = date(2026, 10, 20)
        elif case == "promoted":
            changed["security_master_eligible"] = True
        variants.append(changed)
    for changed in variants:
        with pytest.raises(ValueError):
            SecurityNameHistoryObservation.model_validate(changed)


def test_anchor_symbol_types_and_single_source_event():
    for overrides in [{"symbol": "001000.SH"}, {"listing_anchor_date": CLOCK}]:
        with pytest.raises(ValueError):
            replay(**overrides)
    tables = native()
    tables[1]["data"] = tables[1]["data"][1:]
    tables[1]["data"][0]["zqjc"] = "C测试股份"
    tables[1]["metadata"]["recordcount"] = 1
    assert len(replay(capture(tables)).intervals) == 2
