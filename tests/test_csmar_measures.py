from __future__ import annotations

import copy
import hashlib
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.csmar_contract import MANUAL_SHA256
from ashare_decision_engine.data.csmar_trading_sources import DAILY_FIELDS
from ashare_decision_engine.data.normalizers import csmar_measures as normalizers
from ashare_decision_engine.data.providers import csmar_measures as provider
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import csmar_measures as storage
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import ADJUSTMENT_FACTOR_SPEC
from ashare_decision_engine.storage.market_normalization import derive_primary_market_normalization
from ashare_decision_engine.storage.partitioned_manifest import BatchScope, PartitionKey
from ashare_decision_engine.storage.state_connection import PostgresStateConnection
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database
from test_csmar_coverage import encode, month_rows
from test_csmar_trading_sources import probe
from test_postgres_state import pg as pg

START, END = date(2025, 1, 2), date(2025, 1, 3)


def payload():
    now = datetime.now(UTC).isoformat()
    daily = [{"Stkcd": "000001", "Trddt": str(day), "Trdsta": 1, "Filling": "0",
              "Opnprc": close, "Hiprc": close+1, "Loprc": close-1, "Clsprc": close,
              "Dnshrtrd": 100, "Dnvaltrd": close*100, "PreClosePrice": close,
              "LimitDown": close-2, "LimitUp": close+2, "LimitStatus": 0}
             for day, close in ((START, 11), (END, 12))]
    factors = [{"TradingDate": str(day), "Symbol": "000001", "FwardFactor": 0.5,
                "BwardFactor": 2, "CumulateFwardFactor": 0.5, "CumulateBwardFactor": factor}
               for day, factor in ((date(2025, 1, 1), 2), (END, 3))]
    measures = [{"TradingDate": str(day), "Symbol": "000001", "Filling": "0", "StateCode": "0",
                 "ClosePrice": close*factor, "TotalShare": 1000, "CirculatedShare": 500, "TurnoverRate1": 0.2,
                 "MarketValue": close*1000, "CirculatedMarketValue": close*500}
                for day, close, factor in ((START, 11, 2), (END, 12, 3))]
    def other(table, fields, rows, first):
        dictionary = [{"field": f, "fieldType": "Datetime" if f == "TradingDate" else
                       "Nvarchar" if f in {"Symbol", "Filling", "StateCode"} else "decimal"}
                      for f in fields]
        meanings = {"FwardFactor": "复权当日的昨收盘价（交易所）/复权前一交易日收盘价",  # noqa: RUF001
                    "BwardFactor": "复权前一交易日收盘价/复权当日的昨收盘价（交易所）",  # noqa: RUF001
                    "CumulateBwardFactor": "发行至今的所有后复权因子相乘",
                    "ClosePrice": "收盘价*后累计复权因子 人民币元", "MarketValue": "发行总股数与收盘价的乘积 人民币元",
                    "CirculatedMarketValue": "流通股数与收盘价的乘积 人民币元"}
        for row in dictionary:
            row["fieldExplain"] = meanings.get(row["field"])
        return {"format": "csmar.source-candidate-probe.v1", "request": {
            "table": table, "columns": list(fields), "condition": "Symbol='000001'",
            "startTime": str(first), "endTime": str(END)}, "count": len(rows),
            "response": {"fieldQueryVos": dictionary, "previewDatas": rows},
            "capture_started_at": now, "capture_completed_at": now}
    return {"profile": provider.PROFILE, "manual_sha256": MANUAL_SHA256,
            "daily_probe": probe("TRDNEW_Dalyr", DAILY_FIELDS, daily, START, END),
            "factor_probe": other("TRD_AdjustFactor", provider.FACTOR_FIELDS, factors, provider.HISTORY_START),
            "measure_probe": other("TRD_BwardQuotation", provider.MEASURE_FIELDS, measures, START),
            "calendar_hex": encode(month_rows()).hex(), "calendar_observed_at": now,
            "observed_at": datetime.now(UTC).isoformat()}


def result(value=None, dataset=DatasetName.ADJUSTMENT_FACTOR):
    return provider.observed_result(payload() if value is None else value, dataset=dataset,
                                    symbol="000001.SZ", start=START, end=END)


def test_sparse_anchor_changes_on_effective_date_without_future_factor_leakage():
    source = result()
    factors = normalizers.normalize_adjustment_factors(source).records
    assert [row.adjustment_factor for row in factors] == [Decimal(2), Decimal(3)]
    assert all(row.pit.available_at == source.observed_at for row in factors)
    assert not factors[0].pit.is_available_by(datetime(2025, 1, 2, 9, tzinfo=UTC))
    assert factors[0].pit.event_time.astimezone(ZoneInfo("Asia/Shanghai")).time() == time()
    bars = normalizers.normalize_daily_bars(result(dataset=DatasetName.DAILY_BAR)).records
    assert [row.close for row in bars] == [Decimal(11), Decimal(12)]
    indicators = normalizers.normalize_daily_indicators(result(dataset=DatasetName.DAILY_INDICATOR)).records
    assert indicators[0].turnover_rate_pct == Decimal(20)
    assert indicators[0].total_market_cap_cny == Decimal(11000)
    assert indicators[0].free_float_shares is None and indicators[0].pe_ttm is None


@pytest.mark.parametrize("change", ["anchor", "future_anchor", "price", "shares", "cap", "volume", "count",
                                    "dictionary", "currency", "precision", "missing_day", "duplicate", "fill", "clock", "manual"])
def test_source_gaps_and_conflicts_fail_closed(change):
    value = payload()
    factors = value["factor_probe"]["response"]["previewDatas"]
    rows = value["measure_probe"]["response"]["previewDatas"]
    if change == "anchor":
        factors.pop(0)
        value["factor_probe"]["count"] -= 1
    elif change == "future_anchor":
        factors[0]["TradingDate"] = "2025-01-03"
    elif change == "price":
        rows[0]["ClosePrice"] = 33
    elif change == "shares":
        rows[0]["TotalShare"] = 1000.5
    elif change == "cap":
        rows[0]["MarketValue"] = 11000.01
    elif change == "volume":
        value["daily_probe"]["response"]["previewDatas"][0]["Dnshrtrd"] = 100.5
    elif change == "count":
        value["factor_probe"]["count"] += 1
    elif change == "dictionary":
        value["factor_probe"]["response"]["fieldQueryVos"][0]["fieldType"] = None
    elif change == "currency":
        value["measure_probe"]["response"]["fieldQueryVos"][-1]["fieldExplain"] = "流通股数与收盘价的乘积"
    elif change == "precision":
        factors[0]["CumulateBwardFactor"] = "2.0000001"
    elif change == "missing_day":
        rows.pop()
        value["measure_probe"]["count"] -= 1
    elif change == "duplicate":
        factors.append(copy.deepcopy(factors[0]))
        value["factor_probe"]["count"] += 1
    elif change == "fill":
        value["daily_probe"]["response"]["previewDatas"][0]["Filling"] = "1"
    elif change == "clock":
        value["factor_probe"]["capture_completed_at"] = "2099-01-01T00:00:00+00:00"
    else:
        value["manual_sha256"] = "a"*64
    with pytest.raises(ValueError):
        result(value)


def test_current_day_requires_actual_after_close_capture_and_other_symbols_are_closed():
    local = ZoneInfo("Asia/Shanghai")
    provider._scope("000001.SZ", START, END, datetime(2025, 1, 3, 15, 30, tzinfo=local))
    for symbol, clock in (("000001.SZ", time(15, 29)), ("000002.SZ", time(16))):
        with pytest.raises(ValueError):
            provider._scope(symbol, START, END, datetime.combine(END, clock, local))


def test_later_history_cannot_replace_an_earlier_effective_factor():
    value = payload()
    history = value["factor_probe"]
    history["request"]["endTime"] = "2025-01-04"
    history["response"]["previewDatas"].append({**history["response"]["previewDatas"][-1],
                                                "TradingDate": "2025-01-04", "CumulateBwardFactor": 99})
    history["count"] += 1
    factors = normalizers.normalize_adjustment_factors(result(value)).records
    assert [row.adjustment_factor for row in factors] == [Decimal(2), Decimal(3)]


def test_undocumented_vendor_turnover_is_never_used_as_a_unit_definition():
    value = payload()
    value["measure_probe"]["response"]["previewDatas"][0]["TurnoverRate1"] = None
    indicators = normalizers.normalize_daily_indicators(result(value, DatasetName.DAILY_INDICATOR)).records
    assert indicators[0].turnover_rate_pct == Decimal(20)


def test_projection_forgery_fails_and_bronze_replays_all_daily_factor_rows(tmp_path):
    original = result()
    forged = original.model_copy(update={"rows": ({**original.rows[0], "BackwardFactor": "1"}, original.rows[1])})
    with pytest.raises(ValueError, match="projection differs"):
        normalizers.normalize_adjustment_factors(forged)
    layout = LakeLayout(root=tmp_path/"data", artifacts_root=tmp_path/"artifacts", state_db=tmp_path/"locator")
    bronze = publish_bronze_result(layout=layout, result=original)
    replay = derive_primary_market_normalization(spec=ADJUSTMENT_FACTOR_SPEC, normalizer_version=normalizers.FACTOR_VERSION,
        primary_run_id=original.request_id, source_runs=(bronze.source_lineage,),
        bronze_results=(load_bronze_result(layout.root, bronze.reference),), expected_universe=None,
        scope=BatchScope(start_date=START, end_date=END, symbols=("000001.SZ",), full_expected_universe=False,
                        expected_universe_snapshot=None, affected_partitions=(PartitionKey(year=2025, month=1),)))
    assert replay.table.num_rows == replay.observed_rows == 2


def test_capture_rejects_oversized_count_before_downloading_or_using_calendar():
    class Client:
        def _call(self, endpoint, request):
            assert endpoint.endswith("getDataCount")
            return 32
    with pytest.raises(ValueError, match="count"):
        provider.capture(Client(), None, symbol="000001.SZ", start=START, end=END)


def test_capture_exact_protocol_and_zero_count_need_no_query_retry():
    value = payload()
    calls = []
    by_table = {value[name]["request"]["table"]: value[name] for name in ("daily_probe", "factor_probe", "measure_probe")}
    class Client:
        def _call(self, endpoint, request):
            calls.append((endpoint, request))
            source = by_table[request["table"]]
            assert request == source["request"]
            return source["count"] if endpoint.endswith("getDataCount") else source["response"]
    class Calendar:
        def _get(self, url, params):
            assert url == provider.MONTH_URL and params == {"month": "2025-01"}
            return bytes.fromhex(value["calendar_hex"])
    captured = provider.capture(Client(), Calendar(), symbol="000001.SZ", start=START, end=END)
    assert len(calls) == 6
    assert len(normalizers.normalize_daily_bars(result(captured, DatasetName.DAILY_BAR)).records) == 2
    class Empty:
        def _call(self, endpoint, request):
            assert endpoint.endswith("getDataCount")
            return 0
    with pytest.raises(ValueError) as error:
        provider.capture(Empty(), None, symbol="000001.SZ", start=START, end=END)
    assert error.value.code == "CSMAR_SOURCE_NOT_READY"


def test_postgresql_capture_replays_bytes_and_detects_tamper(db):
    value = payload()
    digest = storage._capture(db, value)
    assert storage._capture(db, value) == digest
    db.execute("UPDATE csmar.market_measures_capture SET source_bytes=%s WHERE capture_sha256=%s", (b"{}", digest))
    with pytest.raises(ValueError, match="replay mismatch"):
        storage._capture(db, value)


def test_real_pg_p2_publication_replays_historical_receipt_after_head_advances(db, pg, tmp_path, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    (tmp_path/"configs").mkdir()
    (tmp_path/"configs/default.yaml").write_bytes((repo/"configs/default.yaml").read_bytes())
    folder = tmp_path/".local/csmar/contract-evidence"
    folder.mkdir(parents=True, mode=0o700)
    for parent in (folder, folder.parent):
        parent.chmod(0o700)
    manual = b"%PDF-synthetic-unit-dictionary"
    digest = hashlib.sha256(manual).hexdigest()
    (folder/f"manual-{digest}.pdf").write_bytes(manual)
    (folder/f"manual-{digest}.pdf").chmod(0o600)
    monkeypatch.setattr(storage, "MANUAL_SHA256", digest)
    monkeypatch.setattr(storage, "connect_state_database", lambda _: PostgresStateConnection(pg.root, schema=pg.schema))
    first_value = payload()
    first = storage.publish_measures(db, tmp_path, first_value)
    assert first == storage.publish_measures(db, tmp_path, first_value)
    assert set(first["datasets"]) == {"adjustment_factor", "daily_indicator"}
    assert all(item["accepted_rows"] == 2 for item in first["datasets"].values())
    second = storage.publish_measures(db, tmp_path, payload())
    assert second["capture_sha256"] != first["capture_sha256"]
    assert first == storage.publish_measures(db, tmp_path, first_value)
    assert not first["actionable"] and not first["p3_complete"]
    saved = db.execute("SELECT source_bytes FROM csmar.market_measures_capture WHERE capture_sha256=%s", (first["capture_sha256"],)).fetchone()[0]
    assert bytes(saved) == canonical_bytes(first_value)
