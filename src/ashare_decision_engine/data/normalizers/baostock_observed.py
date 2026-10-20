"""Source-bound public OHLCV normalization; no factor or risk inference."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata, ProviderResult
from ashare_decision_engine.data.market_data import DailyBarRecord, validate_daily_bars
from ashare_decision_engine.data.normalizers.common import NormalizedBatch, validate_source_batch
from ashare_decision_engine.data.providers.baostock_observed import (
    DAILY_FIELDS,
    SHANGHAI,
    SOURCE_SCHEMA,
    observed_result,
    source_clock,
)
from ashare_decision_engine.data.security_master import Exchange

NORMALIZER = "baostock.sdk17.observed-unadjusted.primary-in-scope.v1"


def _number(value: str) -> Decimal:
    if len(value) > 64:
        raise ValueError("public source number exceeds domain")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid public source number") from None
    if not number.is_finite() or abs(number) >= Decimal("1e18"):
        raise ValueError("invalid public source numeric domain")
    return number


def normalize_observed_bars(result: ProviderResult) -> NormalizedBatch[DailyBarRecord]:
    fingerprint = validate_source_batch(
        result,
        provider="baostock",
        dataset=DatasetName.DAILY_BAR,
        columns=frozenset(DAILY_FIELDS),
        source_schema_version=SOURCE_SCHEMA,
    )
    payload = result.model_dump(mode="json")["request"]["options"]
    if observed_result(payload) != result:
        raise ValueError("public quote projection differs from exact source replay")
    records = []
    for row in result.rows:
        day = date.fromisoformat(row["date"])
        volume, amount = _number(row["volume"]), _number(row["amount"])
        low, high = _number(row["low"]), _number(row["high"])
        if (
            volume <= 0
            or volume != volume.to_integral_value()
            or not low * volume <= amount <= high * volume
        ):
            raise ValueError("public unadjusted turnover/share units differ")
        event = datetime.combine(day, time(15), tzinfo=SHANGHAI)
        if event > result.observed_at:
            raise ValueError("public quote observation precedes close")
        pit = PITMetadata(
            event_time=event,
            available_at=result.observed_at,
            observed_at=result.observed_at,
            ingested_at=source_clock(payload["normalized_at"]),
            provider="baostock",
            source_record_id=f"sz.000001/{day}/observed-unadjusted",
            ingestion_run_id=result.request_id,
        )
        records.append(
            DailyBarRecord(
                symbol="000001.SZ",
                exchange=Exchange.SZSE,
                trade_date=day,
                open=_number(row["open"]),
                high=high,
                low=low,
                close=_number(row["close"]),
                pre_close=_number(row["preclose"]),
                volume_shares=int(volume),
                amount_cny=amount,
                pit=pit,
            )
        )
    canonical = tuple(records)
    validate_daily_bars(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(
        result, schema_fingerprint=fingerprint, records=canonical
    )
