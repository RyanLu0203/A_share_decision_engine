"""Four directly observed nullable indicators; no inferred shares or capital."""

from __future__ import annotations

from datetime import date, datetime, time

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata, ProviderResult
from ashare_decision_engine.data.market_data import DailyIndicatorRecord, validate_daily_indicators
from ashare_decision_engine.data.normalizers.common import NormalizedBatch, validate_source_batch
from ashare_decision_engine.data.providers.baostock_indicators import (
    SOURCE_SCHEMA,
    indicator_result,
    native_number,
)
from ashare_decision_engine.data.providers.baostock_observed import (
    DAILY_FIELDS,
    SHANGHAI,
    source_clock,
)
from ashare_decision_engine.data.security_master import Exchange

NORMALIZER = "baostock.sdk17.observed-native-indicator.primary-in-scope.v1"


def normalize_daily_indicators(result: ProviderResult) -> NormalizedBatch[DailyIndicatorRecord]:
    fingerprint = validate_source_batch(
        result,
        provider="baostock",
        dataset=DatasetName.DAILY_INDICATOR,
        columns=frozenset(DAILY_FIELDS),
        source_schema_version=SOURCE_SCHEMA,
    )
    payload = result.model_dump(mode="json")["request"]["options"]
    if indicator_result(payload) != result:
        raise ValueError("public indicator primary quotes differ from exact source replay")
    records = []
    for row in result.rows:
        day = date.fromisoformat(row["date"])
        records.append(
            DailyIndicatorRecord(
                symbol="000001.SZ",
                exchange=Exchange.SZSE,
                trade_date=day,
                turnover_rate_pct=native_number(row["turn"], nonnegative=True),
                pe_ttm=native_number(row["peTTM"]),
                pb=native_number(row["pbMRQ"]),
                ps_ttm=native_number(row["psTTM"]),
                pit=PITMetadata(
                    event_time=datetime.combine(day, time(15), tzinfo=SHANGHAI),
                    available_at=result.observed_at,
                    observed_at=result.observed_at,
                    ingested_at=source_clock(payload["normalized_at"]),
                    provider="baostock",
                    source_record_id=f"sz.000001/{day}/native-daily-indicator",
                    ingestion_run_id=result.request_id,
                ),
            )
        )
    canonical = tuple(records)
    validate_daily_indicators(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(
        result, schema_fingerprint=fingerprint, records=canonical
    )
