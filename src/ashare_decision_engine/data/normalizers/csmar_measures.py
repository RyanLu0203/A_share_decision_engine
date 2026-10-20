"""Canonical observed CSMAR measures with exact source-closure replay."""

from __future__ import annotations

from datetime import datetime, time
from typing import Any

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata, ProviderResult
from ashare_decision_engine.data.csmar_trading_sources import _number
from ashare_decision_engine.data.market_data import (
    AdjustmentFactorRecord,
    DailyBarRecord,
    DailyIndicatorRecord,
    validate_adjustment_factors,
    validate_daily_bars,
    validate_daily_indicators,
)
from ashare_decision_engine.data.normalizers.common import NormalizedBatch, validate_source_batch
from ashare_decision_engine.data.providers.csmar_measures import COLUMNS, SCHEMAS, SHANGHAI, project
from ashare_decision_engine.data.security_master import Exchange

FACTOR_VERSION = "csmar.measures.anchored-backward-factor.v1"
INDICATOR_VERSION = "csmar.measures.capitalization-derived-turnover.v1"


def _verify(result: ProviderResult, dataset: DatasetName) -> str:
    fingerprint = validate_source_batch(result, provider="csmar", dataset=dataset,
        source_schema_version=SCHEMAS[dataset], columns=frozenset(COLUMNS[dataset]),
        nullable_columns=frozenset({"LimitDown", "LimitUp", "LimitStatus"}) if dataset is DatasetName.DAILY_BAR else frozenset())
    request = result.request
    if (request.start_date is None or request.end_date is None or len(request.symbols) != 1
        or request.as_of is not None):
        raise ValueError("CSMAR measures require exact scope")
    payload = result.model_dump(mode="json")["request"]["options"]
    expected = project(payload, dataset=dataset, symbol=request.symbols[0], start=request.start_date, end=request.end_date)
    if (tuple(result.model_dump(mode="json")["rows"]) != expected
        or result.observed_at != datetime.fromisoformat(payload["observed_at"])):
        raise ValueError("CSMAR measures projection differs from source replay")
    return fingerprint


def _pit(result: ProviderResult, row: Any, clock: time) -> PITMetadata:
    day = datetime.fromisoformat(row.get("TradingDate", row.get("Trddt"))).date()
    return PITMetadata(event_time=datetime.combine(day, clock, tzinfo=SHANGHAI),
        available_at=result.observed_at, observed_at=result.observed_at, ingested_at=result.observed_at,
        provider="csmar", source_record_id=f"{result.request.symbols[0]}/{day}/{result.dataset.value}",
        ingestion_run_id=result.request_id)


def normalize_daily_bars(result: ProviderResult) -> NormalizedBatch[DailyBarRecord]:
    fingerprint = _verify(result, DatasetName.DAILY_BAR)
    records = tuple(DailyBarRecord(symbol=result.request.symbols[0], exchange=Exchange.SZSE,
        trade_date=datetime.fromisoformat(row["Trddt"]).date(),
        open=_number(row["Opnprc"]), high=_number(row["Hiprc"]), low=_number(row["Loprc"]),
        close=_number(row["Clsprc"]), pre_close=_number(row["PreClosePrice"]),
        volume_shares=int(_number(row["Dnshrtrd"])), amount_cny=_number(row["Dnvaltrd"]),
        pit=_pit(result, row, time(15))) for row in result.rows)
    validate_daily_bars(records).raise_for_errors()
    return NormalizedBatch.from_provider_result(result, schema_fingerprint=fingerprint, records=records)


def normalize_adjustment_factors(result: ProviderResult) -> NormalizedBatch[AdjustmentFactorRecord]:
    fingerprint = _verify(result, DatasetName.ADJUSTMENT_FACTOR)
    records = tuple(AdjustmentFactorRecord(symbol=result.request.symbols[0], exchange=Exchange.SZSE,
        trade_date=datetime.fromisoformat(row["TradingDate"]).date(), adjustment_factor=_number(row["BackwardFactor"]),
        pit=_pit(result, row, time())) for row in result.rows)
    validate_adjustment_factors(records).raise_for_errors()
    return NormalizedBatch.from_provider_result(result, schema_fingerprint=fingerprint, records=records)


def normalize_daily_indicators(result: ProviderResult) -> NormalizedBatch[DailyIndicatorRecord]:
    fingerprint = _verify(result, DatasetName.DAILY_INDICATOR)
    records = tuple(DailyIndicatorRecord(symbol=result.request.symbols[0], exchange=Exchange.SZSE,
        trade_date=datetime.fromisoformat(row["TradingDate"]).date(),
        turnover_rate_pct=_number(row["TurnoverPct"]), total_shares=row["TotalShares"],
        circulating_shares=row["CirculatingShares"], total_market_cap_cny=_number(row["TotalMarketCapCny"]),
        circulating_market_cap_cny=_number(row["CirculatingMarketCapCny"]),
        pit=_pit(result, row, time(15))) for row in result.rows)
    validate_daily_indicators(records).raise_for_errors()
    return NormalizedBatch.from_provider_result(result, schema_fingerprint=fingerprint, records=records)
