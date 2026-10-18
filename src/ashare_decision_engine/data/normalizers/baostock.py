"""Pure normalizers for accepted BaoStock reference and daily projections."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Final
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import (
    DatasetName,
    PITMetadata,
    ProviderResult,
    SourceHeaderEvidence,
)
from ashare_decision_engine.data.market_data import DailyBarRecord, validate_daily_bars
from ashare_decision_engine.data.normalizers.common import (
    CurrentSecurityIdentityObservation,
    NormalizationError,
    NormalizedBatch,
    parse_binary_flag,
    parse_iso_date,
    parse_nonempty_text,
    parse_optional_iso_date,
    require_aware_utc,
    require_unique,
    validate_source_batch,
)
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
)

BAOSTOCK_TRADE_DATES_COLUMNS = frozenset({"calendar_date", "is_trading_day"})
BAOSTOCK_STOCK_BASIC_COLUMNS = frozenset(
    {"code", "code_name", "ipoDate", "outDate", "type", "status"}
)
BAOSTOCK_DAILY_COLUMNS = frozenset(
    {
        "date",
        "code",
        "open",
        "high",
        "low",
        "close",
        "preclose",
        "volume",
        "amount",
        "adjustflag",
        "tradestatus",
    }
)
BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION: Final[str] = (
    "baostock.query_history_k_data_plus.daily.unadjusted.source.v1"
)
BAOSTOCK_DAILY_CROSS_CHECK_ALL_IN_SCOPE_V1: Final[str] = (
    "baostock.query_history_k_data_plus.daily.unadjusted.cross-check-all-in-scope.v1"
)

_BAOSTOCK_SYMBOL = re.compile(r"^(?P<prefix>sh|sz)\.(?P<code>\d{6})$")
_CANONICAL_DAILY_SYMBOL = re.compile(r"^(?P<code>\d{6})\.(?P<suffix>SH|SZ)$")
_BAOSTOCK_UNSIGNED_DECIMAL = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_BAOSTOCK_UNSIGNED_INTEGER = re.compile(r"^[0-9]+$")
_EXCHANGE_BY_PREFIX = {"sh": Exchange.SSE, "sz": Exchange.SZSE}
_SUFFIX_BY_EXCHANGE = {Exchange.SSE: "SH", Exchange.SZSE: "SZ"}
_PREFIX_BY_SUFFIX = {"SH": "sh", "SZ": "sz"}
_CALENDAR_EXCHANGES = frozenset({Exchange.SSE})
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_BAOSTOCK_TRADE_DATES_SOURCE_SCHEMA_VERSION = "baostock.query_trade_dates.source.v1"
_BAOSTOCK_STOCK_BASIC_SOURCE_SCHEMA_VERSION = "baostock.query_stock_basic.current.source.v1"
_BAOSTOCK_DAILY_FREQUENCY = "d"
_BAOSTOCK_UNADJUSTED_FLAG = "3"


def normalize_baostock_symbol(provider_symbol: object) -> tuple[str, Exchange]:
    """Map exact ``sh.600000``/``sz.000001`` identifiers without heuristics."""

    if not isinstance(provider_symbol, str):
        raise NormalizationError("BaoStock symbol must be a string")
    match = _BAOSTOCK_SYMBOL.fullmatch(provider_symbol)
    if match is None:
        raise NormalizationError("BaoStock symbol must use exact sh.dddddd or sz.dddddd form")
    exchange = _EXCHANGE_BY_PREFIX[match.group("prefix")]
    return f"{match.group('code')}.{_SUFFIX_BY_EXCHANGE[exchange]}", exchange


def normalize_baostock_daily_bars(
    result: ProviderResult,
    *,
    ingested_at: datetime | None = None,
) -> NormalizedBatch[DailyBarRecord]:
    """Normalize one exact unadjusted BaoStock daily-history projection.

    The accepted source contract is deliberately narrow: an explicitly
    enumerated, sorted unique SSE/SZSE symbol set, bounded ISO dates, daily frequency and
    ``adjustflag='3'``. BaoStock documents ``volume`` directly in shares and
    ``amount`` directly in CNY, so neither field is rescaled. The provider
    supplies no earlier trustworthy availability timestamp; the conservative
    PIT policy therefore pins ``available_at`` to this landing observation.
    """

    fingerprint = _validate_daily_source_batch(result)
    provider_symbols, start_date, end_date = _validate_daily_request_scope(result)
    normalized_observed_at = require_aware_utc(
        result.observed_at,
        field_name="observed_at",
    )
    normalized_ingested_at = require_aware_utc(
        normalized_observed_at if ingested_at is None else ingested_at,
        field_name="ingested_at",
    )

    records: list[DailyBarRecord] = []
    for index, row in enumerate(result.rows):
        row_symbol = _require_exact_string(
            row["code"],
            field_name=f"rows[{index}].code",
        )
        if row_symbol not in provider_symbols:
            raise NormalizationError(f"rows[{index}].code falls outside the requested symbol scope")
        symbol, exchange = normalize_baostock_symbol(row_symbol)
        trade_date = parse_iso_date(
            row["date"],
            field_name=f"rows[{index}].date",
        )
        if not start_date <= trade_date <= end_date:
            raise NormalizationError(f"rows[{index}].date falls outside the requested date scope")
        _require_exact_marker(
            row["adjustflag"],
            expected=_BAOSTOCK_UNADJUSTED_FLAG,
            field_name=f"rows[{index}].adjustflag",
        )
        _require_exact_marker(
            row["tradestatus"],
            expected="1",
            field_name=f"rows[{index}].tradestatus",
        )

        event_time = datetime.combine(
            trade_date,
            time(15),
            tzinfo=_SHANGHAI,
        ).astimezone(UTC)
        if normalized_observed_at < event_time:
            raise NormalizationError(f"rows[{index}] was observed before its Shanghai close event")

        records.append(
            DailyBarRecord(
                symbol=symbol,
                exchange=exchange,
                trade_date=trade_date,
                open=_parse_baostock_decimal(
                    row["open"],
                    field_name=f"rows[{index}].open",
                ),
                high=_parse_baostock_decimal(
                    row["high"],
                    field_name=f"rows[{index}].high",
                ),
                low=_parse_baostock_decimal(
                    row["low"],
                    field_name=f"rows[{index}].low",
                ),
                close=_parse_baostock_decimal(
                    row["close"],
                    field_name=f"rows[{index}].close",
                ),
                pre_close=_parse_baostock_decimal(
                    row["preclose"],
                    field_name=f"rows[{index}].preclose",
                ),
                volume_shares=_parse_baostock_volume_shares(
                    row["volume"],
                    field_name=f"rows[{index}].volume",
                ),
                amount_cny=_parse_baostock_decimal(
                    row["amount"],
                    field_name=f"rows[{index}].amount",
                ),
                pit=PITMetadata(
                    event_time=event_time,
                    available_at=normalized_observed_at,
                    observed_at=normalized_observed_at,
                    ingested_at=normalized_ingested_at,
                    provider="baostock",
                    source_record_id=f"{symbol}/{trade_date.isoformat()}",
                    ingestion_run_id=result.request_id,
                ),
            )
        )

    canonical = tuple(sorted(records, key=lambda record: (record.trade_date, record.symbol)))
    if canonical:
        validate_daily_bars(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(
        result,
        schema_fingerprint=fingerprint,
        records=canonical,
    )


def normalize_baostock_trade_dates(
    result: ProviderResult,
    *,
    exchange: Exchange,
    ingested_at: datetime | None = None,
    available_at: datetime | None = None,
    rule_version: str = "cn-cash-standard-hours.v1",
) -> NormalizedBatch[TradingSessionRecord]:
    """Normalize ``query_trade_dates`` for one caller-selected exchange.

    BaoStock's calendar rows carry no exchange. The caller must therefore bind
    the batch to an explicit exchange; the normalizer never infers one.
    BaoStock determines only open/closed state, while session links are derived
    from the complete accepted batch.
    """

    if not isinstance(exchange, Exchange):
        raise NormalizationError("BaoStock calendar exchange must be explicit")
    if exchange not in _CALENDAR_EXCHANGES:
        raise NormalizationError("BaoStock calendar is accepted only for SSE")
    fingerprint = validate_source_batch(
        result,
        provider="baostock",
        dataset=DatasetName.TRADING_CALENDAR,
        source_schema_version=_BAOSTOCK_TRADE_DATES_SOURCE_SCHEMA_VERSION,
        columns=BAOSTOCK_TRADE_DATES_COLUMNS,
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
        session_date = parse_iso_date(
            row["calendar_date"],
            field_name=f"rows[{index}].calendar_date",
        )
        is_open = parse_binary_flag(
            row["is_trading_day"],
            field_name=f"rows[{index}].is_trading_day",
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
                    provider="baostock",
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


def normalize_baostock_current_identities(
    result: ProviderResult,
    *,
    ingested_at: datetime | None = None,
) -> NormalizedBatch[CurrentSecurityIdentityObservation]:
    """Normalize current ``query_stock_basic`` output for identity cross-checks.

    Provider-reported listing dates/status are retained as observations only.
    This function does not emit effective intervals and its output is explicitly
    ineligible for historical-universe construction.
    """

    fingerprint = validate_source_batch(
        result,
        provider="baostock",
        dataset=DatasetName.SECURITY_MASTER,
        source_schema_version=_BAOSTOCK_STOCK_BASIC_SOURCE_SCHEMA_VERSION,
        columns=BAOSTOCK_STOCK_BASIC_COLUMNS,
    )
    normalized_ingested_at = require_aware_utc(
        result.observed_at if ingested_at is None else ingested_at,
        field_name="ingested_at",
    )
    source_symbols = tuple(
        _require_source_symbol(row["code"], index) for index, row in enumerate(result.rows)
    )
    require_unique(source_symbols, field_name="BaoStock source symbols")

    observations: list[CurrentSecurityIdentityObservation] = []
    for index, row in enumerate(result.rows):
        provider_symbol = source_symbols[index]
        symbol, exchange = normalize_baostock_symbol(provider_symbol)
        _require_stock_type(row["type"], row_index=index)
        list_date = parse_iso_date(
            row["ipoDate"],
            field_name=f"rows[{index}].ipoDate",
        )
        delist_date = parse_optional_iso_date(
            row["outDate"],
            field_name=f"rows[{index}].outDate",
        )
        reported_is_listed = parse_binary_flag(
            row["status"],
            field_name=f"rows[{index}].status",
        )
        observations.append(
            CurrentSecurityIdentityObservation(
                symbol=symbol,
                provider_symbol=provider_symbol,
                exchange=exchange,
                observed_name=parse_nonempty_text(
                    row["code_name"],
                    field_name=f"rows[{index}].code_name",
                ),
                provider_reported_list_date=list_date,
                provider_reported_delist_date=delist_date,
                provider_reported_is_listed=reported_is_listed,
                provider="baostock",
                observed_at=result.observed_at,
                ingested_at=normalized_ingested_at,
                request_id=result.request_id,
            )
        )

    return NormalizedBatch.from_provider_result(
        result,
        schema_fingerprint=fingerprint,
        records=tuple(sorted(observations, key=lambda item: item.symbol)),
    )


def _require_source_symbol(value: object, row_index: int) -> str:
    if not isinstance(value, str):
        raise NormalizationError(f"rows[{row_index}].code must be a string")
    return value


def _validate_daily_request_scope(
    result: ProviderResult,
) -> tuple[frozenset[str], date, date]:
    request = result.request
    if request.start_date is None or request.end_date is None:
        raise NormalizationError("BaoStock daily request requires bounded start_date and end_date")
    if request.as_of is not None:
        raise NormalizationError("BaoStock daily request must not contain as_of")
    if set(request.options) != {"frequency", "adjustflag"}:
        raise NormalizationError(
            "BaoStock daily request options must be exactly frequency and adjustflag"
        )
    if (
        request.options["frequency"] != _BAOSTOCK_DAILY_FREQUENCY
        or request.options["adjustflag"] != _BAOSTOCK_UNADJUSTED_FLAG
    ):
        raise NormalizationError("BaoStock daily request must use frequency='d' and adjustflag='3'")
    if not request.symbols:
        raise NormalizationError("BaoStock daily request requires non-empty SSE/SZSE symbols")
    if request.symbols != tuple(sorted(set(request.symbols))):
        raise NormalizationError("BaoStock daily request symbols must be sorted and unique")
    provider_symbols: set[str] = set()
    for symbol in request.symbols:
        match = _CANONICAL_DAILY_SYMBOL.fullmatch(symbol)
        if match is None:
            raise NormalizationError(
                "BaoStock daily request symbols must use exact dddddd.SH or dddddd.SZ form"
            )
        provider_symbols.add(f"{_PREFIX_BY_SUFFIX[match.group('suffix')]}.{match.group('code')}")
    return frozenset(provider_symbols), request.start_date, request.end_date


def _validate_daily_source_batch(result: ProviderResult) -> str:
    """Validate daily source shape, narrowly admitting an attested empty projection.

    The shared validator intentionally rejects empty non-suspension datasets.
    BaoStock reconciliation nevertheless needs to preserve a fully declared
    zero-row secondary response as evidence. A structural witness lets the
    shared validator recheck provider, dataset, request lineage, version and
    exact columns without weakening that shared policy. The witness is never
    normalized or returned.
    """

    validation_result = result
    if (
        not result.rows
        and result.source_header_evidence is SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
    ):
        validation_result = result.model_copy(
            update={
                "source_header_evidence": SourceHeaderEvidence.OBSERVED,
                "rows": (
                    {
                        column: "declared-empty-structural-witness"
                        for column in BAOSTOCK_DAILY_COLUMNS
                    },
                ),
            }
        )
    return validate_source_batch(
        validation_result,
        provider="baostock",
        dataset=DatasetName.DAILY_BAR,
        source_schema_version=BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
        columns=BAOSTOCK_DAILY_COLUMNS,
    )


def _require_exact_string(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise NormalizationError(f"{field_name} must be an exact BaoStock string")
    return value


def _require_exact_marker(value: object, *, expected: str, field_name: str) -> None:
    if not isinstance(value, str) or value != expected:
        raise NormalizationError(f"{field_name} must be exactly {expected!r}")


def _parse_baostock_decimal(value: object, *, field_name: str) -> Decimal:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or _BAOSTOCK_UNSIGNED_DECIMAL.fullmatch(value) is None
    ):
        raise NormalizationError(
            f"{field_name} must be an exact nonnegative BaoStock decimal string"
        )
    try:
        parsed = Decimal(value)
    except InvalidOperation as error:  # defensive after the exact grammar gate
        raise NormalizationError(
            f"{field_name} must be an exact nonnegative BaoStock decimal string"
        ) from error
    if not parsed.is_finite():
        raise NormalizationError(f"{field_name} must be finite")
    return parsed


def _parse_baostock_volume_shares(value: object, *, field_name: str) -> int:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or _BAOSTOCK_UNSIGNED_INTEGER.fullmatch(value) is None
    ):
        raise NormalizationError(
            f"{field_name} must be an exact nonnegative integer share count string"
        )
    return int(value)


def _require_stock_type(value: object, *, row_index: int) -> None:
    if (type(value) is int and value == 1) or value == "1":
        return
    raise NormalizationError(
        f"rows[{row_index}].type is not BaoStock's explicit A-share stock type 1"
    )


__all__ = [
    "BAOSTOCK_DAILY_COLUMNS",
    "BAOSTOCK_DAILY_CROSS_CHECK_ALL_IN_SCOPE_V1",
    "BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION",
    "BAOSTOCK_STOCK_BASIC_COLUMNS",
    "BAOSTOCK_TRADE_DATES_COLUMNS",
    "normalize_baostock_current_identities",
    "normalize_baostock_daily_bars",
    "normalize_baostock_symbol",
    "normalize_baostock_trade_dates",
]
