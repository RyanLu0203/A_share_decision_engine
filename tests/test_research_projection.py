"""Public Silver projection tests using synthetic, replayable receipts only."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.quote_review import (
    LEGACY_POLICY,
    LEGACY_PRIORITY,
    POLICY,
    PRIORITY,
)
from ashare_decision_engine.data.research_review import source_groups
from ashare_decision_engine.orchestration.monthly_review import build_month
from ashare_decision_engine.orchestration.public_research import build_stock
from ashare_decision_engine.orchestration.quote_intake import build_review
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.research_projection import SCHEMAS, project

_START = datetime(2025, 3, 1, tzinfo=UTC)
_END = _START + timedelta(minutes=2)
_DAY = date(2025, 2, 28)
_SYMBOL = "600001.SH"
_BAR = {"open_cny": "10", "close_cny": "10", "high_cny": "11", "low_cny": "9"}
_DAYS = {f"2025-02-{n:02d}": str(int(n in (6, 20, 28))) for n in range(1, 29)}
_SOURCE = {
    "pe_ttm": "-2.812345678901",
    "close_cny": "10",
    "pb_mrq": "1.3",
    "total_market_cap_cny": "999999999999999999.012345678912",
    "ps_ttm": "1",
}
_CLOCK = _START + timedelta(seconds=1)


def _attempt(name: str, fields: dict[str, str] | None, *, market: bool = False) -> QuoteAttempt:
    start = _START + timedelta(seconds=5 if market else 0)
    return QuoteAttempt(
        name, start, start + timedelta(seconds=1), 1000, fields or {}, None if fields else "TIMEOUT"
    )


def _project(report: dict[str, Any]) -> dict[str, pa.Table]:
    return project(report, sha256_bytes(canonical_json_bytes(report)))


def _month(*, market: bool = True) -> dict[str, Any]:
    stocks = {"is_open": "1", _SYMBOL: "1", "688001.SH": "0", "300001.SZ": "1", "689009.SH": "1"}
    other = {"close_cny": "10.01", "pb": "1.30", "ps_ttm": "1.00001", "turnover_pct": "0"}
    east = dict.fromkeys([_SYMBOL, "688001.SH", "605009.SH"], json.dumps(_SOURCE))
    observations = [
        _attempt("szse_calendar", _DAYS),
        _attempt("baostock_calendar", _DAYS),
        _attempt("eastmoney_basic", east, market=True),
        _attempt("baostock_market", stocks if market else None, market=True),
        _attempt("tushare_basic", {_SYMBOL: json.dumps(other)}, market=True),
    ]
    return build_month("2025-02", True, _START, _END, observations)


@pytest.mark.parametrize("policy", [POLICY, LEGACY_POLICY])
def test_both_quote_policies_preserve_source_evidence_and_real_clocks(policy: str) -> None:
    names = LEGACY_PRIORITY if policy == LEGACY_POLICY else PRIORITY
    rows = [_attempt(provider, _BAR if provider != "eastmoney" else None) for provider in names]
    report = build_review(_SYMBOL, _DAY, _START, _END, rows, policy=policy)
    tables = _project(report)
    assert tables.keys() == SCHEMAS.keys()
    assert tables["calendar"].num_rows == tables["disclosures"].num_rows == 0
    assert tables["attempts"]["provider"].to_pylist() == list(names)
    for item in tables["metrics"].to_pylist():
        assert item["kind"] == "quote" and item["symbol"] == _SYMBOL
        assert item["observed_at"] == _CLOCK and item["available_at"] == _END
        assert item["available_at"].date() > item["trade_date"] == _DAY
        assert item["provider"] == "baostock" and item["unit"] == "CNY"
        assert item["support"] == [source for source in names if source != "eastmoney"]
        assert not item["single_source"] and item["policy"] == policy
        assert item["receipt_sha256"] == sha256_bytes(canonical_json_bytes(report))
        assert item["policy_use_authorized"] is False
    issues = tables["quality"].to_pylist()
    assert {(r["provider"], r["detail"]) for r in issues if r["issue"] == "SOURCE_ERROR"} == {
        ("eastmoney", "TIMEOUT")
    }
    assert {r["field"] for r in issues if r["issue"] == "MISSING_FIELD"} == {
        "amount_cny",
        "volume_shares",
    }


def test_price_conflict_isolates_ohlc_together_without_losing_explanation() -> None:
    observations = [
        _attempt(name, _BAR | {"open_cny": "10.01"} if name == "sina" else _BAR)
        for name in PRIORITY
    ]
    report = build_review(_SYMBOL, _DAY, _START, _END, observations)
    tables = _project(report)
    assert not tables["metrics"].num_rows
    quality = tables["quality"].to_pylist()
    assert {r["field"] for r in quality if r["issue"] == "WITHHELD"} == {
        "low_cny",
        "high_cny",
        "close_cny",
    }
    (conflict,) = [r for r in quality if r["issue"] == "CONFLICT"]
    assert conflict["field"] == "open_cny" and json.loads(conflict["detail"])["sina"] == "10.01"


def test_stock_rates_activity_and_disclosures_are_separate_observations() -> None:
    announcement = {
        "id": "123456",
        "title": "report",
        "day": "2025-02-26",
        "url": "https://static.cninfo.com.cn/finalpage/2025-02-26/123456.PDF",
    }
    inputs = {
        "cninfo": {"disclosures": canonical_json_bytes([announcement]).decode()},
        "baostock_valuation": {"turnover_pct": "0.301"},
        "sse_margin": {
            "financing_buy_cny": "3",
            "financing_balance_cny": "12",
            "short_sale_shares": "0",
            "financing_repaid_cny": "1",
        },
        "chinabond": {"cn_1y_pct": "1", "cn_10y_pct": "-0.2"},
        "eastmoney_flow": dict.fromkeys(
            ("main_net_cny", "small_net_cny", "medium_net_cny", "large_net_cny", "xl_net_cny"),
            "-10",
        ),
    }
    attempts = [_attempt(p, inputs.get(p)) for p in source_groups(_SYMBOL)]
    tables = _project(build_stock(_SYMBOL, _DAY, _START, _END, attempts))
    (disclosure,) = tables["disclosures"].to_pylist()
    assert disclosure["published_date"] == date(2025, 2, 26)
    assert disclosure["announcement_id"] == "123456" and disclosure["url"] == announcement["url"]
    assert disclosure["observed_at"] == _CLOCK and disclosure["available_at"] == _END
    assert disclosure["provider"] == "cninfo"
    values = {item["field"]: item for item in tables["metrics"].to_pylist()}
    assert values["turnover_pct"]["unit"] == "percent"
    assert (
        values["short_sale_shares"]["unit"] == "shares"
        and values["short_sale_shares"]["value"] == 0
    )
    assert (
        values["cn_10y_pct"]["value"] == Decimal("-0.2")
        and values["cn_10y_pct"]["category"] == "rates"
    )
    assert values["main_net_cny"]["category"] == "order_flow"
    assert values["main_net_cny"]["single_source"] is True


def test_month_per_symbol_scope_conflict_and_gap_lineage() -> None:
    tables = _project(_month())
    membership = {
        item["symbol"]: (item["board"], item["is_trading"])
        for item in tables["universe"].to_pylist()
    }
    assert membership == {
        _SYMBOL: ("main", True),
        "688001.SH": ("star", False),
        "300001.SZ": ("chiNext", True),
    }
    assert len(tables["calendar"]) == 56 and all(tables["calendar"]["confirmed"].to_pylist())
    assert set(tables["metrics"]["symbol"].to_pylist()) == {_SYMBOL}
    data = {r["field"]: r for r in tables["metrics"].to_pylist()}
    assert "close_cny" not in data
    assert data["pe_ttm"]["value"] == Decimal(_SOURCE["pe_ttm"])
    assert data["total_market_cap_cny"]["value"] == Decimal(_SOURCE["total_market_cap_cny"])
    assert data["ps_ttm"]["support"] == ["eastmoney_basic", "tushare_basic"]
    assert data["ps_ttm"]["provider"] == "eastmoney_basic" and not data["ps_ttm"]["single_source"]
    assert (
        data["pb"]["provider"] == "tushare_basic"
        and data["pb_mrq"]["provider"] == "eastmoney_basic"
    )
    assert data["pb"]["unit"] == "multiple" and data["turnover_pct"]["value"] == 0
    issues = tables["quality"].to_pylist()
    assert {q["symbol"] for q in issues if q["issue"] == "EXTRA_INDICATOR"} == {
        "605009.SH",
        "688001.SH",
    }
    assert {q["symbol"] for q in issues if q["issue"] == "EXCLUDED_SECURITY"} == {"689009.SH"}
    assert {q["issue"] for q in issues if q["symbol"] == "300001.SZ"} == {
        "MISSING_INDICATOR",
        "MISSING_FIELD",
        "SOURCE_GAP",
    }
    (conflict,) = [q for q in issues if q["issue"] == "CONFLICT"]
    assert json.loads(conflict["detail"]) == {"eastmoney_basic": "10", "tushare_basic": "10.01"}


def test_month_failed_universe_never_infers_membership_from_prices() -> None:
    tables = _project(_month(market=False))
    assert tables["attempts"].num_rows == 5
    assert tables["metrics"].num_rows == tables["universe"].num_rows == 0
    assert "MARKET_UNAVAILABLE" in tables["quality"]["issue"].to_pylist()


@pytest.mark.parametrize("second", [None, _DAYS | {"2025-02-06": "0"}])
def test_month_failed_calendar_has_no_synthetic_trade_date(second: dict[str, str] | None) -> None:
    attempts = [_attempt("baostock_calendar", _DAYS), _attempt("szse_calendar", second)]
    report = build_month("2025-02", False, _START, _END, attempts)
    tables = _project(report)
    assert not any(tables["calendar"]["confirmed"].to_pylist())
    assert set(tables["calendar"]["month"].to_pylist()) == {"2025-02"}
    assert set(tables["calendar"]["trade_date"].to_pylist()) == {None}
    issue = "CALENDAR_UNCONFIRMED" if second is None else "CALENDAR_CONFLICT"
    assert issue in tables["quality"]["issue"].to_pylist()


def test_all_tables_are_deterministic_and_losslessly_roundtrip_parquet() -> None:
    report = _month()
    original = _project(report)
    replayed = _project(json.loads(canonical_json_bytes(report)))
    for name, table in original.items():
        assert table.schema.equals(SCHEMAS[name], check_metadata=True)
        assert table.equals(replayed[name], check_metadata=True)
        sink = pa.BufferOutputStream()
        pq.write_table(table, sink, compression="zstd")
        restored = pq.ParquetFile(pa.BufferReader(sink.getvalue())).read()
        assert table.equals(restored, check_metadata=True)
    assert original["metrics"].schema.field("value").type == pa.decimal128(38, 12)


def test_projection_rejects_misbound_or_unfinished_receipts() -> None:
    value = _month()
    with pytest.raises(ValueError):
        project(value, "0" * 64)
    for change in (
        {"stage": "PREVIEW"},
        {"policy_use_authorized": True},
        {"policy": "unreviewed"},
        {"decision_time": _START.isoformat()},
        {"decision_time": "2025-03-01T01:00:00"},
    ):
        with pytest.raises(ValueError):
            _project(value | change)
    value["indicator_sources"][_SYMBOL]["pb"] = "nonexistent"
    with pytest.raises(ValueError):
        _project(value)
