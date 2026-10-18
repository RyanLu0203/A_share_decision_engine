"""Pure replay of observed CSMAR projections into P2 canonical records."""

from __future__ import annotations

from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata, ProviderResult
from ashare_decision_engine.data.csmar_trading_sources import DAILY_FIELDS, _number
from ashare_decision_engine.data.market_data import (
    DailyBarRecord,
    IntradaySuspensionWindow,
    SuspensionRecord,
    SuspensionState,
    validate_daily_bars,
    validate_suspensions,
)
from ashare_decision_engine.data.normalizers.common import NormalizedBatch, validate_source_batch
from ashare_decision_engine.data.providers.csmar_trading import (
    DAILY_SCHEMA,
    SUSPENSION_FIELDS,
    SUSPENSION_SCHEMA,
    project_sources,
)
from ashare_decision_engine.data.security_master import Exchange

CSMAR_DAILY_OBSERVED_V1 = "csmar.trdnew_dalyr.observed-primary.v1"
CSMAR_SUSPENSION_OBSERVED_V1 = "csmar.tsr_stkstat.observed-primary.v1"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _verify(result: ProviderResult, dataset: DatasetName, columns: tuple[str, ...], schema: str) -> str:
    nullable = frozenset({"LimitDown", "LimitUp", "LimitStatus"}) if dataset is DatasetName.DAILY_BAR else frozenset({"StartTime", "EndTime"})
    fingerprint = validate_source_batch(result, provider="csmar", dataset=dataset,
                                        columns=frozenset(columns), source_schema_version=schema,
                                        nullable_columns=nullable, allow_empty=dataset is DatasetName.SUSPENSION)
    request = result.request
    if (request.start_date is None or request.end_date is None or len(request.symbols) != 1
        or request.as_of is not None):
        raise ValueError("CSMAR projection requires exact dates and one symbol")
    payload = result.model_dump(mode="json")["request"]["options"]
    expected = project_sources(payload, dataset=dataset, symbol=request.symbols[0],
                               start=request.start_date, end=request.end_date)
    actual = tuple(result.model_dump(mode="json")["rows"])
    if actual != expected or result.observed_at != datetime.fromisoformat(payload["closure_observed_at"]):
        raise ValueError("CSMAR projection differs from exact source replay")
    return fingerprint


def _pit(result: ProviderResult, row: Any, *, clock: time) -> PITMetadata:
    day = datetime.fromisoformat(row["Trddt"]).date()
    event = datetime.combine(day, clock, tzinfo=SHANGHAI)
    if event > result.observed_at:
        raise ValueError("CSMAR observation precedes event")
    identity = row.get("EventId", row["Trddt"])
    return PITMetadata(event_time=event, available_at=result.observed_at, observed_at=result.observed_at,
                       ingested_at=result.observed_at, provider="csmar",
                       source_record_id=f"{row['Stkcd']}/{identity}/{row.get('State', 'quote')}/{day}",
                       ingestion_run_id=result.request_id)


def normalize_csmar_daily_bars(result: ProviderResult) -> NormalizedBatch[DailyBarRecord]:
    fingerprint = _verify(result, DatasetName.DAILY_BAR, DAILY_FIELDS, DAILY_SCHEMA)
    records = []
    for row in result.rows:
        volume = _number(row["Dnshrtrd"])
        if volume != volume.to_integral_value():
            raise ValueError("CSMAR volume contains fractional shares")
        records.append(DailyBarRecord(
            symbol=result.request.symbols[0], exchange=Exchange.SZSE,
            trade_date=datetime.fromisoformat(row["Trddt"]).date(),
            open=_number(row["Opnprc"]), high=_number(row["Hiprc"]), low=_number(row["Loprc"]),
            close=_number(row["Clsprc"]), pre_close=_number(row["PreClosePrice"]),
            volume_shares=int(volume), amount_cny=_number(row["Dnvaltrd"]), pit=_pit(result, row, clock=time(15)),
        ))
    canonical = tuple(records)
    validate_daily_bars(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(result, schema_fingerprint=fingerprint, records=canonical)


def normalize_csmar_suspensions(result: ProviderResult) -> NormalizedBatch[SuspensionRecord]:
    fingerprint = _verify(result, DatasetName.SUSPENSION, SUSPENSION_FIELDS, SUSPENSION_SCHEMA)
    records = []
    for row in result.rows:
        state = SuspensionState(row["State"])
        intraday = state is SuspensionState.INTRADAY_SUSPENSION
        window = IntradaySuspensionWindow(start_time=time.fromisoformat(row["StartTime"]),
                                          end_time=time.fromisoformat(row["EndTime"])) if intraday else None
        records.append(SuspensionRecord(
            symbol=result.request.symbols[0], exchange=Exchange.SZSE,
            trade_date=datetime.fromisoformat(row["Trddt"]).date(), state=state,
            intraday_window=window, suspension_reason=row["Reason"],
            pit=_pit(result, row, clock=window.start_time if window else time()),
        ))
    canonical = tuple(records)
    validate_suspensions(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(result, schema_fingerprint=fingerprint, records=canonical)
