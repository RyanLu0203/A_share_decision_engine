"""Research output tests use simulated receipts, never live providers."""

import csv
from io import StringIO
from typing import Any

import pytest

from ashare_decision_engine.reporting.public_research import render_month_csv, render_research

SHA = "a" * 64
STAMP = "2025-02-07T08:30:00+00:00"
COMMON = {
    "policy": "simulation.v1",
    "started_at": STAMP,
    "decision_time": STAMP,
    "status": "CONFLICT",
    "attempts": [],
}


def _stock() -> dict[str, Any]:
    return {
        **COMMON,
        "kind": "stock",
        "symbol": "000001.SZ",
        "trade_date": "2025-01-02",
        "quote_status": "DEGRADED",
        "fields": {
            "close_cny": {
                "value": "10.00",
                "provider": "baostock",
                "support": ["baostock", "sina"],
            },
            "amount_cny": {"value": "1000", "provider": "baostock", "support": ["baostock"]},
        },
        "missing": ["volume_shares"],
        "conflicts": {"pe_ttm": {"baostock_valuation": "11", "eastmoney_valuation": "12"}},
        "filled": ["amount_cny"],
        "replaced": ["close_cny"],
        "withheld": ["pe_ttm"],
        "previews": {"quotes": "sina"},
        "disclosures": [
            {
                "day": "2024-12-27",
                "id": "12345678",
                "title": "测试*公告",
                "url": "https://static.cninfo.com.cn/finalpage/2024-12-27/12345678.PDF",
            }
        ],
    }


def _month() -> dict[str, Any]:
    return {
        **COMMON,
        "kind": "month",
        "month": "2025-01",
        "trade_date": "2025-01-27",
        "calendar_conflicts": [],
        "coverage": {
            "main": {"trading": 2, "suspended": 1},
            "chiNext": {"trading": 1, "suspended": 0},
            "star": {"trading": 1, "suspended": 0},
        },
        "main_board": ["000001.SZ", "600000.SH"],
        "with_tushare": True,
        "indicators": {
            "000001.SZ": {
                "close_cny": "10.50",
                "pb_mrq": "1.0100",
                "pb": "1.011",
                "pe_ttm": "-4.25",
            },
            "300001.SZ": {"close_cny": "10"},
        },
        "indicator_sources": {
            "000001.SZ": {
                "close_cny": "eastmoney_basic",
                "pb_mrq": "eastmoney_basic",
                "pb": "tushare_basic",
                "pe_ttm": "eastmoney_basic",
            },
            "300001.SZ": {"close_cny": "eastmoney_basic"},
        },
        "indicator_conflicts": {
            "000001.SZ": {"close_cny": {"eastmoney_basic": "10.50", "tushare_basic": "10.40"}}
        },
        "indicator_coverage": {
            "eastmoney_basic": {"rows": 2, "missing": 2, "extra": 0},
            "tushare_basic": {"rows": 1, "missing": 3, "extra": 0},
        },
        "missing_indicators": ["600000.SH", "688001.SH"],
        "indicator_missing_fields": {"pb_mrq": 3, "close_cny": 2},
        "extra_indicators": [],
    }


def test_stock_reports_conflict_changes_disclosure_and_public_sources() -> None:
    report = _stock()
    endpoint = (
        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml"
    )
    failed = {
        "provider": "us_treasury",
        "endpoint": endpoint,
        "observed_at": STAMP,
        "elapsed_ms": 260,
        "error": "TIMEOUT",
        "values": {},
    }
    report["attempts"] = [
        failed,
        failed
        | {
            "provider": "cninfo",
            "endpoint": "https://invalid.example/?secret",
            "error": "secret",
            "values": {"private": "secret"},
        },
    ]
    output = render_research(report, SHA)
    for expected in [
        "2025-02-07 16:30:00",
        "未获 P2",
        "改用优先来源",
        "补全",
        "已隔离",
        "缺失",
        "东方财富估值为 12",
        "BaoStock 估值为 11",
        "测试\\*公告",
        "12345678.PDF",
        "2024-12-27 至 2025-01-02",
        endpoint,
        "260 ms",
        "超时",
        f"replay-research {SHA}",
    ]:
        assert expected in output
    assert "secret" not in output and "invalid.example" not in output
    assert output.index(endpoint) < output.index("地址未核验")


def test_missing_disclosures_are_distinct_from_empty() -> None:
    report = _stock() | {"trade_date": "2025-02-07", "disclosures": None}
    output = render_research(report, SHA)
    assert "无法判断是否有公告" in output and "已排除当日公告" in output
    assert "未返回公告" in render_research(report | {"disclosures": []}, SHA)


def test_disclosure_link_and_receipt_digest_are_bounded() -> None:
    report = _stock()
    with pytest.raises(ValueError):
        render_research(report, "../fake")
    report["disclosures"][0]["url"] = "https://invalid.example/"
    with pytest.raises(ValueError):
        render_research(report, SHA)


def test_month_coverage_and_csv_use_distinct_populations() -> None:
    report = _month()
    text = render_research(report, SHA)
    assert "市净率 MRQ 3 只" in text and "收盘价 2 只" in text
    for expected in ["沪深主板 | 2 | 1", "创业板", "科创板", "缺少 2 只", "1 项指标", SHA + ".csv"]:
        assert expected in text
    csv_text = render_month_csv(report)
    first, second = csv.DictReader(StringIO(csv_text))
    assert first["symbol"] == "000001.SZ" and second["symbol"] == "600000.SH"
    assert first["universe_provider"] == "baostock_market"
    assert first["close_cny"] == first["close_cny_provider"] == ""
    assert first["pb_mrq"] == "1.0100" and first["pb_mrq_provider"] == "eastmoney_basic"
    assert first["pb"] == "1.011" and first["pb_provider"] == "tushare_basic"
    assert first["pe_ttm"] == "-4.25"
    assert second["pb_mrq"] == second["pb_mrq_provider"] == ""
    assert "300001.SZ" not in csv_text


def test_default_month_has_public_fields_without_tushare() -> None:
    report = _month() | {"with_tushare": False, "indicator_conflicts": {}}
    del report["indicators"]["000001.SZ"]["pb"]
    del report["indicator_sources"]["000001.SZ"]["pb"]
    del report["indicator_coverage"]["tushare_basic"]
    first = next(csv.DictReader(StringIO(render_month_csv(report))))
    assert first["close_cny"] == "10.50" and first["close_cny_provider"] == "eastmoney_basic"
    assert first["pb"] == first["pb_provider"] == ""
    assert "未启用 Tushare" in render_research(report, SHA)


def test_failed_calendar_has_no_download_or_fake_counts() -> None:
    report = _month() | {
        "calendar_conflicts": ["2025-01-27"],
        "trade_date": None,
        "coverage": {},
        "main_board": [],
    }
    text = render_research(report, SHA)
    assert "2025-01-27" in text and "未能确认月末交易日" in text and "股票数量未知" in text
    assert ".csv" not in text
    assert len(render_month_csv(report).splitlines()) == 1


def test_csv_rejects_unknown_provenance_and_formula_text() -> None:
    with pytest.raises(ValueError):
        render_month_csv(_month() | {"with_tushare": False})
    report = _month()
    report["indicators"]["000001.SZ"]["pb"] = "=SUM(2,2)"
    with pytest.raises(ValueError):
        render_month_csv(report)
