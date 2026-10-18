"""One back-factor fact per actual native quote; no invented sessions/returns."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata, ProviderResult
from ashare_decision_engine.data.market_data import (
    AdjustmentFactorRecord,
    validate_adjustment_factors,
)
from ashare_decision_engine.data.normalizers.common import NormalizedBatch, validate_source_batch
from ashare_decision_engine.data.providers.baostock_factors import (
    SOURCE_SCHEMA,
    factor_result,
    selected_events,
)
from ashare_decision_engine.data.providers.baostock_observed import (
    DAILY_FIELDS,
    SHANGHAI,
    source_clock,
)
from ashare_decision_engine.data.security_master import Exchange

NORMALIZER = "baostock.sdk17.observed-back-factor.primary-in-scope.v1"


def normalize_back_factors(result: ProviderResult) -> NormalizedBatch[AdjustmentFactorRecord]:
    fingerprint = validate_source_batch(
        result,
        provider="baostock",
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        columns=frozenset(DAILY_FIELDS),
        source_schema_version=SOURCE_SCHEMA,
    )
    payload = result.model_dump(mode="json")["request"]["options"]
    if factor_result(payload) != result:
        raise ValueError("public factor primary quotes differ from exact source replay")
    records = []
    for quote, event in zip(result.rows, selected_events(payload), strict=True):
        day = date.fromisoformat(quote["date"])
        records.append(
            AdjustmentFactorRecord(
                symbol="000001.SZ",
                exchange=Exchange.SZSE,
                trade_date=day,
                adjustment_factor=Decimal(event["backAdjustFactor"]),
                pit=PITMetadata(
                    event_time=datetime.combine(day, time(), tzinfo=SHANGHAI),
                    available_at=result.observed_at,
                    observed_at=result.observed_at,
                    ingested_at=source_clock(payload["normalized_at"]),
                    provider="baostock",
                    source_record_id=f"sz.000001/{day}/back-factor-event/{event['dividOperateDate']}",
                    ingestion_run_id=result.request_id,
                ),
            )
        )
    canonical = tuple(records)
    validate_adjustment_factors(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(
        result, schema_fingerprint=fingerprint, records=canonical
    )
