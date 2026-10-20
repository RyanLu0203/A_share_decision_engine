"""Pure normalizers for accepted Tushare reference-data projections."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata, ProviderResult
from ashare_decision_engine.data.normalizers.common import (
    NormalizationError,
    NormalizedBatch,
    parse_binary_flag,
    parse_compact_date,
    parse_nonempty_text,
    require_aware_utc,
    validate_source_batch,
)
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
)

TUSHARE_TRADE_CAL_COLUMNS = frozenset({"exchange", "cal_date", "is_open", "pretrade_date"})

_TUSHARE_SYMBOL = re.compile(r"^(?P<code>\d{6})\.(?P<suffix>SH|SZ|BJ)$")
_EXCHANGE_BY_PROVIDER_VALUE = {
    "SSE": Exchange.SSE,
    "SZSE": Exchange.SZSE,
}
_SYMBOL_SUFFIX_BY_EXCHANGE = {
    Exchange.SSE: "SH",
    Exchange.SZSE: "SZ",
    Exchange.BSE: "BJ",
}
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_TUSHARE_TRADE_CAL_SOURCE_SCHEMA_VERSION = "tushare.trade_cal.source.v1"


def normalize_tushare_symbol(provider_symbol: object, exchange: Exchange) -> str:
    """Validate a Tushare ``dddddd.SZ/SH/BJ`` symbol against explicit exchange."""

    if not isinstance(provider_symbol, str):
        raise NormalizationError("Tushare symbol must be a string")
    if not isinstance(exchange, Exchange):
        raise NormalizationError("Tushare exchange must be an explicit Exchange")
    match = _TUSHARE_SYMBOL.fullmatch(provider_symbol)
    if match is None:
        raise NormalizationError(
            "Tushare symbol must use exact dddddd.SH, dddddd.SZ, or dddddd.BJ form"
        )
    if match.group("suffix") != _SYMBOL_SUFFIX_BY_EXCHANGE[exchange]:
        raise NormalizationError("Tushare symbol suffix conflicts with explicit exchange")
    return provider_symbol


def normalize_tushare_trade_calendar(
    result: ProviderResult,
    *,
    ingested_at: datetime | None = None,
    available_at: datetime | None = None,
    rule_version: str = "cn-cash-standard-hours.v1",
) -> NormalizedBatch[TradingSessionRecord]:
    """Normalize ``trade_cal`` rows without trusting provider-supplied links.

    Tushare determines only the natural date, exchange, and open/closed flag.
    Standard wall-clock hours come from the explicit rule version. Previous and
    next open sessions are derived uniformly from the complete accepted batch.
    Calendar availability defaults conservatively to when this system observed
    the batch; callers may pass an earlier aware timestamp only with evidence.
    """

    fingerprint = validate_source_batch(
        result,
        provider="tushare",
        dataset=DatasetName.TRADING_CALENDAR,
        source_schema_version=_TUSHARE_TRADE_CAL_SOURCE_SCHEMA_VERSION,
        columns=TUSHARE_TRADE_CAL_COLUMNS,
    )
    normalized_ingested_at = require_aware_utc(
        result.observed_at if ingested_at is None else ingested_at,
        field_name="ingested_at",
    )
    normalized_available_at = require_aware_utc(
        result.observed_at if available_at is None else available_at,
        field_name="available_at",
    )
    normalized_rule_version = parse_nonempty_text(
        rule_version,
        field_name="rule_version",
    )

    records: list[TradingSessionRecord] = []
    for index, row in enumerate(result.rows):
        exchange = _parse_tushare_exchange(row["exchange"], row_index=index)
        session_date = parse_compact_date(
            row["cal_date"],
            field_name=f"rows[{index}].cal_date",
        )
        previous_source_date = parse_compact_date(
            row["pretrade_date"],
            field_name=f"rows[{index}].pretrade_date",
        )
        if previous_source_date >= session_date:
            raise NormalizationError(f"rows[{index}].pretrade_date must be earlier than cal_date")
        is_open = parse_binary_flag(
            row["is_open"],
            field_name=f"rows[{index}].is_open",
        )
        event_time = datetime.combine(session_date, time(), tzinfo=_SHANGHAI).astimezone(UTC)
        records.append(
            TradingSessionRecord(
                exchange=exchange,
                session_date=session_date,
                is_open=is_open,
                open_time=time(9, 30) if is_open else None,
                close_time=time(15) if is_open else None,
                rule_version=normalized_rule_version,
                pit=PITMetadata(
                    event_time=event_time,
                    available_at=normalized_available_at,
                    observed_at=result.observed_at,
                    ingested_at=normalized_ingested_at,
                    provider="tushare",
                    source_record_id=f"{exchange.value}/{session_date.isoformat()}",
                    ingestion_run_id=result.request_id,
                ),
            )
        )

    derived = derive_open_session_links(records)
    return NormalizedBatch.from_provider_result(
        result,
        schema_fingerprint=fingerprint,
        records=derived,
    )


def _parse_tushare_exchange(value: object, *, row_index: int) -> Exchange:
    if not isinstance(value, str) or value not in _EXCHANGE_BY_PROVIDER_VALUE:
        raise NormalizationError(
            f"rows[{row_index}].exchange is not an accepted Tushare calendar exchange"
        )
    return _EXCHANGE_BY_PROVIDER_VALUE[value]


__all__ = [
    "TUSHARE_TRADE_CAL_COLUMNS",
    "normalize_tushare_symbol",
    "normalize_tushare_trade_calendar",
]
