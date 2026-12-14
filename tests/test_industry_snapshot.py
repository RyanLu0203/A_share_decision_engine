"""Offline, dated industry snapshots with explicit unknown observations."""

import json
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ashare_decision_engine.data.providers.industry_snapshot import fetch_industry, parse_industry

DAY = date(2025, 12, 31)
REQUESTED = DAY.isoformat()
OBSERVED = "2025-12-29"
SOURCE = "baostock_industry"
LABEL = "证监会行业分类"


class Cursor:
    fields = ("updateDate", "code", "code_name", "industry", "industryClassification")
    error_code = "0"
    final_code = "0"
    date = REQUESTED

    def __init__(self, rows):
        self.rows = iter(rows)

    def next(self):
        self.row = next(self.rows, None)
        if self.row is None:
            self.error_code = self.final_code
            return False
        return True

    def get_row_data(self):
        return self.row


def _row(ticker="sh.600519", label="C15食品", day=OBSERVED, classification=LABEL):
    return [day, ticker, "discard current name", label, classification]


@pytest.fixture
def sdk(monkeypatch):
    module = SimpleNamespace(
        login=Mock(return_value=SimpleNamespace(error_code="0")),
        logout=Mock(),
        query_stock_industry=Mock(return_value=Cursor([_row()])),
    )
    monkeypatch.setitem(sys.modules, "baostock", module)
    return module


def _record(code="C15", name="食品", day=OBSERVED):
    return json.dumps(
        {"code": code, "name": name, "update_date": day},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def test_main_board_only_without_date_or_name_lookahead(sdk):
    rows = [_row(), _row("sz.000001", "J66银行"), _row("sh.600001", "")]
    rows.extend(
        _row(t)
        for t in ["sz.300001", "sh.688001", "bj.920001", "sz.001101", "sz.200001", "sh.900001"]
    )
    sdk.query_stock_industry.return_value = Cursor(rows)
    values = fetch_industry(SOURCE, "ignored", DAY)
    assert values == {
        "600519.SH": _record(),
        "000001.SZ": _record("J66", "银行"),
        "600001.SH": _record(None, None),
    }
    assert parse_industry(SOURCE, DAY, values)["600519.SH"]["update_date"] == OBSERVED
    sdk.query_stock_industry.assert_called_once_with(date=REQUESTED)
    sdk.logout.assert_called_once_with()


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [_row(), _row()],
        [_row(classification="其他")],
        [_row(ticker="bad")],
        [_row(label="C15")],
        [_row(label="A0行业")],
        [_row(day="2026-01-01")],
        [_row(), _row("sz.000001", day="2025-12-28")],
        [_row(), _row("sz.000001", "C15其他")],
        [_row("sz.300001")],
    ],
)
def test_reject_inconsistent_or_empty_snapshots(sdk, rows):
    sdk.query_stock_industry.return_value = Cursor(rows)
    with pytest.raises(ValueError, match="unavailable"):
        fetch_industry(SOURCE, "", DAY)
    sdk.logout.assert_called_once_with()


@pytest.mark.parametrize("fault", ["different_day", "final_error", "full_page", "header"])
def test_late_error_or_pagination_loss_is_not_a_completed_snapshot(sdk, fault):
    cur = sdk.query_stock_industry.return_value
    if fault == "different_day":
        cur.date = OBSERVED
    elif fault == "final_error":
        cur.final_code = "1"
    elif fault == "full_page":
        cur.data = [_row()]
        cur.per_page_count = "1"
    else:
        cur.fields = ["unexpected", *cur.fields[1:]]
    with pytest.raises(ValueError, match="unavailable"):
        fetch_industry(SOURCE, "", DAY)
    sdk.logout.assert_called_once_with()


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"600519.SH": _record(None)},
        {"600519.SH": _record(name=None)},
        {"600519.SH": _record(name=" 含空格")},
        {"000001.SZ": _record(day="20251228")},
        {"600519.SH": '{"code":"C15","code":"C15","name":"食品","update_date":"2025-12-29"}'},
        {"600519.SH": "[]"},
        {"688001.SH": _record()},
        {"600519.SH": _record(), "000001.SZ": _record(day="2025-12-28")},
    ],
)
def test_replay_rejects_bad_or_noncanonical_rows(values):
    with pytest.raises(ValueError):
        parse_industry(SOURCE, DAY, values)


def test_wrong_provider_future_and_login_failure(sdk):
    with pytest.raises(ValueError):
        fetch_industry("other", "", DAY)
    with pytest.raises(ValueError):
        fetch_industry(SOURCE, "", date.max)
    with pytest.raises(ValueError):
        parse_industry("other", DAY, {"000001.SZ": _record()})
    sdk.login.assert_not_called()
    sdk.login.return_value.error_code = "1"
    with pytest.raises(ValueError, match="unavailable"):
        fetch_industry(SOURCE, "", DAY)
    sdk.query_stock_industry.assert_not_called()
