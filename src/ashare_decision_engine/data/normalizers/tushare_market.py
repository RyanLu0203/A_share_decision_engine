"""Pure normalizers for narrow Tushare daily-market projections."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Final
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata, ProviderResult
from ashare_decision_engine.data.market_data import (
    AdjustmentFactorRecord,
    DailyBarRecord,
    DailyIndicatorRecord,
    IntradaySuspensionWindow,
    SuspensionRecord,
    SuspensionState,
    validate_adjustment_factors,
    validate_daily_bars,
    validate_daily_indicators,
    validate_suspensions,
)
from ashare_decision_engine.data.normalizers.common import (
    NormalizationError,
    NormalizedBatch,
    parse_compact_date,
    require_aware_utc,
    validate_source_batch,
)
from ashare_decision_engine.data.normalizers.tushare import normalize_tushare_symbol
from ashare_decision_engine.data.security_master import Exchange

TUSHARE_DAILY_COLUMNS = frozenset(
    {
        "ts_code",
        "trade_date",
        "open",
        "high",
        "low",
        "close",
        "pre_close",
        "vol",
        "amount",
    }
)
TUSHARE_ADJUSTMENT_FACTOR_COLUMNS = frozenset({"ts_code", "trade_date", "adj_factor"})
TUSHARE_DAILY_INDICATOR_COLUMNS = frozenset(
    {
        "ts_code",
        "trade_date",
        "turnover_rate",
        "turnover_rate_f",
        "volume_ratio",
        "pe_ttm",
        "pb",
        "ps_ttm",
        "dv_ttm",
        "total_share",
        "float_share",
        "free_share",
        "total_mv",
        "circ_mv",
    }
)
TUSHARE_SUSPENSION_COLUMNS = frozenset({"ts_code", "trade_date", "suspend_timing", "suspend_type"})

# Tushare documents ``vol`` in hands and ``amount`` in thousand CNY.
TUSHARE_HAND_TO_SHARES = Decimal("100")
TUSHARE_THOUSAND_CNY_TO_CNY = Decimal("1000")
TUSHARE_TEN_THOUSAND_TO_CANONICAL_UNITS = Decimal("10000")

# These identifiers name complete normalization *and selection* profiles, not
# merely source schemas.  A persisted BatchManifest may name only one of these
# exact values when it expects deterministic Bronze-to-canonical replay.
TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1: Final[str] = (
    "tushare.daily.unadjusted.primary-all-in-scope.v1"
)
TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1: Final[str] = (
    "tushare.daily_basic.primary-all-in-scope.v1"
)
TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1: Final[str] = (
    "tushare.adj_factor.primary-all-in-scope.v1"
)
TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1: Final[str] = "tushare.suspend_d.primary-all-in-scope.v1"

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_EXCHANGE_BY_SUFFIX = {
    "SH": Exchange.SSE,
    "SZ": Exchange.SZSE,
    "BJ": Exchange.BSE,
}
_SUSPENSION_WINDOW = re.compile(
    r"^(?P<start_hour>[01]\d|2[0-3]):(?P<start_minute>[0-5]\d)-"
    r"(?P<end_hour>[01]\d|2[0-3]):(?P<end_minute>[0-5]\d)$"
)


def normalize_tushare_daily_bars(
    result: ProviderResult,
    *,
    ingested_at: datetime | None = None,
) -> NormalizedBatch[DailyBarRecord]:
    """Normalize one exact Tushare ``daily`` batch into unadjusted bars.

    Tushare's native units are converted explicitly: one ``vol`` hand is 100
    shares and one ``amount`` unit is CNY 1,000. Availability defaults to the
    observation time and can never precede the market-close event represented
    by a bar.
    """

    fingerprint = _validate_market_source_batch(
        result,
        dataset=DatasetName.DAILY_BAR,
        columns=TUSHARE_DAILY_COLUMNS,
        source_schema_version="tushare.daily.unadjusted.source.v1",
    )
    normalized_observed_at = require_aware_utc(
        result.observed_at,
        field_name="observed_at",
    )
    normalized_ingested_at = require_aware_utc(
        normalized_observed_at if ingested_at is None else ingested_at,
        field_name="ingested_at",
    )
    normalized_available_at = require_aware_utc(
        normalized_observed_at,
        field_name="available_at",
    )

    records: list[DailyBarRecord] = []
    for index, row in enumerate(result.rows):
        symbol, exchange = _parse_symbol(row["ts_code"], row_index=index)
        trade_date = parse_compact_date(
            row["trade_date"],
            field_name=f"rows[{index}].trade_date",
        )
        event_time = datetime.combine(
            trade_date,
            time(15),
            tzinfo=_SHANGHAI,
        ).astimezone(UTC)
        if normalized_observed_at < event_time:
            raise NormalizationError(f"rows[{index}] was observed before its Shanghai close event")
        if normalized_available_at < event_time:
            raise NormalizationError(
                f"rows[{index}] available_at cannot precede its Shanghai close event"
            )

        records.append(
            DailyBarRecord(
                symbol=symbol,
                exchange=exchange,
                trade_date=trade_date,
                open=_parse_provider_decimal(
                    row["open"],
                    field_name=f"rows[{index}].open",
                ),
                high=_parse_provider_decimal(
                    row["high"],
                    field_name=f"rows[{index}].high",
                ),
                low=_parse_provider_decimal(
                    row["low"],
                    field_name=f"rows[{index}].low",
                ),
                close=_parse_provider_decimal(
                    row["close"],
                    field_name=f"rows[{index}].close",
                ),
                pre_close=_parse_provider_decimal(
                    row["pre_close"],
                    field_name=f"rows[{index}].pre_close",
                ),
                volume_shares=_parse_volume_shares(
                    row["vol"],
                    field_name=f"rows[{index}].vol",
                ),
                amount_cny=_parse_amount_cny(
                    row["amount"],
                    field_name=f"rows[{index}].amount",
                ),
                pit=PITMetadata(
                    event_time=event_time,
                    available_at=normalized_available_at,
                    observed_at=normalized_observed_at,
                    ingested_at=normalized_ingested_at,
                    provider="tushare",
                    source_record_id=f"{symbol}/{trade_date.isoformat()}",
                    ingestion_run_id=result.request_id,
                ),
            )
        )

    canonical = tuple(sorted(records, key=lambda record: (record.trade_date, record.symbol)))
    validate_daily_bars(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(
        result,
        schema_fingerprint=fingerprint,
        records=canonical,
    )


def normalize_tushare_adjustment_factors(
    result: ProviderResult,
    *,
    ingested_at: datetime | None = None,
) -> NormalizedBatch[AdjustmentFactorRecord]:
    """Normalize exact ``adj_factor`` rows as effective-date facts.

    The provider documents that the current trade-date factor is loaded before
    the market opens. Accordingly, this record represents a factor effective on
    ``trade_date`` rather than a closing-price observation: its event is local
    midnight and a legitimate pre-market observation remains valid. This
    function preserves the factor itself and never constructs qfq/hfq prices.
    """

    fingerprint = _validate_market_source_batch(
        result,
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        columns=TUSHARE_ADJUSTMENT_FACTOR_COLUMNS,
        source_schema_version="tushare.adj_factor.source.v1",
    )
    normalized_observed_at = require_aware_utc(
        result.observed_at,
        field_name="observed_at",
    )
    normalized_ingested_at = require_aware_utc(
        normalized_observed_at if ingested_at is None else ingested_at,
        field_name="ingested_at",
    )
    normalized_available_at = require_aware_utc(
        normalized_observed_at,
        field_name="available_at",
    )

    records: list[AdjustmentFactorRecord] = []
    for index, row in enumerate(result.rows):
        symbol, exchange = _parse_symbol(row["ts_code"], row_index=index)
        trade_date = parse_compact_date(
            row["trade_date"],
            field_name=f"rows[{index}].trade_date",
        )
        event_time = datetime.combine(
            trade_date,
            time(),
            tzinfo=_SHANGHAI,
        ).astimezone(UTC)
        if normalized_observed_at < event_time:
            raise NormalizationError(
                f"rows[{index}] was observed before its Shanghai effective date"
            )
        if normalized_available_at < event_time:
            raise NormalizationError(
                f"rows[{index}] available_at cannot precede its Shanghai effective date"
            )
        adjustment_factor = _parse_provider_decimal(
            row["adj_factor"],
            field_name=f"rows[{index}].adj_factor",
        )
        if adjustment_factor <= 0:
            raise NormalizationError(f"rows[{index}].adj_factor must be strictly positive")

        records.append(
            AdjustmentFactorRecord(
                symbol=symbol,
                exchange=exchange,
                trade_date=trade_date,
                adjustment_factor=adjustment_factor,
                pit=PITMetadata(
                    event_time=event_time,
                    available_at=normalized_available_at,
                    observed_at=normalized_observed_at,
                    ingested_at=normalized_ingested_at,
                    provider="tushare",
                    source_record_id=f"{symbol}/{trade_date.isoformat()}",
                    ingestion_run_id=result.request_id,
                ),
            )
        )

    canonical = tuple(sorted(records, key=lambda record: (record.trade_date, record.symbol)))
    validate_adjustment_factors(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(
        result,
        schema_fingerprint=fingerprint,
        records=canonical,
    )


def normalize_tushare_daily_indicators(
    result: ProviderResult,
    *,
    ingested_at: datetime | None = None,
) -> NormalizedBatch[DailyIndicatorRecord]:
    """Normalize one exact Tushare ``daily_basic`` projection.

    Provider percentage fields remain percentage points. Share counts are
    converted from ten-thousand shares to individual shares, and market
    capitalizations are converted from ten-thousand CNY to CNY. Documented
    missing metrics remain null; no valuation or liquidity value is imputed.
    """

    fingerprint = _validate_market_source_batch(
        result,
        dataset=DatasetName.DAILY_INDICATOR,
        columns=TUSHARE_DAILY_INDICATOR_COLUMNS,
        source_schema_version="tushare.daily_basic.source.v1",
        nullable_columns=TUSHARE_DAILY_INDICATOR_COLUMNS - frozenset({"ts_code", "trade_date"}),
    )
    normalized_observed_at = require_aware_utc(
        result.observed_at,
        field_name="observed_at",
    )
    normalized_ingested_at = require_aware_utc(
        normalized_observed_at if ingested_at is None else ingested_at,
        field_name="ingested_at",
    )

    records: list[DailyIndicatorRecord] = []
    for index, row in enumerate(result.rows):
        symbol, exchange = _parse_symbol(row["ts_code"], row_index=index)
        trade_date = parse_compact_date(
            row["trade_date"],
            field_name=f"rows[{index}].trade_date",
        )
        event_time = datetime.combine(
            trade_date,
            time(15),
            tzinfo=_SHANGHAI,
        ).astimezone(UTC)
        if normalized_observed_at < event_time:
            raise NormalizationError(f"rows[{index}] was observed before its Shanghai close event")

        records.append(
            DailyIndicatorRecord(
                symbol=symbol,
                exchange=exchange,
                trade_date=trade_date,
                turnover_rate_pct=_parse_optional_nonnegative_decimal(
                    row["turnover_rate"],
                    field_name=f"rows[{index}].turnover_rate",
                ),
                free_float_turnover_rate_pct=_parse_optional_nonnegative_decimal(
                    row["turnover_rate_f"],
                    field_name=f"rows[{index}].turnover_rate_f",
                ),
                volume_ratio=_parse_optional_nonnegative_decimal(
                    row["volume_ratio"],
                    field_name=f"rows[{index}].volume_ratio",
                ),
                pe_ttm=_parse_optional_provider_decimal(
                    row["pe_ttm"],
                    field_name=f"rows[{index}].pe_ttm",
                ),
                pb=_parse_optional_provider_decimal(
                    row["pb"],
                    field_name=f"rows[{index}].pb",
                ),
                ps_ttm=_parse_optional_provider_decimal(
                    row["ps_ttm"],
                    field_name=f"rows[{index}].ps_ttm",
                ),
                dividend_yield_ttm_pct=_parse_optional_nonnegative_decimal(
                    row["dv_ttm"],
                    field_name=f"rows[{index}].dv_ttm",
                ),
                total_shares=_parse_optional_share_count(
                    row["total_share"],
                    field_name=f"rows[{index}].total_share",
                ),
                circulating_shares=_parse_optional_share_count(
                    row["float_share"],
                    field_name=f"rows[{index}].float_share",
                ),
                free_float_shares=_parse_optional_share_count(
                    row["free_share"],
                    field_name=f"rows[{index}].free_share",
                ),
                total_market_cap_cny=_parse_optional_market_cap_cny(
                    row["total_mv"],
                    field_name=f"rows[{index}].total_mv",
                ),
                circulating_market_cap_cny=_parse_optional_market_cap_cny(
                    row["circ_mv"],
                    field_name=f"rows[{index}].circ_mv",
                ),
                pit=PITMetadata(
                    event_time=event_time,
                    available_at=normalized_observed_at,
                    observed_at=normalized_observed_at,
                    ingested_at=normalized_ingested_at,
                    provider="tushare",
                    source_record_id=f"{symbol}/{trade_date.isoformat()}",
                    ingestion_run_id=result.request_id,
                ),
            )
        )

    canonical = tuple(sorted(records, key=lambda record: (record.trade_date, record.symbol)))
    validate_daily_indicators(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(
        result,
        schema_fingerprint=fingerprint,
        records=canonical,
    )


def normalize_tushare_suspensions(
    result: ProviderResult,
    *,
    ingested_at: datetime | None = None,
) -> NormalizedBatch[SuspensionRecord]:
    """Normalize exact ``suspend_d`` events without collapsing their meaning.

    ``S`` plus a documented null timing is a full-day suspension. ``S`` plus
    one exact ``HH:MM-HH:MM`` interval is an intraday suspension. ``R`` plus a
    null timing is a resumption. Other combinations fail closed rather than
    retaining a provider-native string as a canonical fact.
    """

    fingerprint = _validate_market_source_batch(
        result,
        dataset=DatasetName.SUSPENSION,
        columns=TUSHARE_SUSPENSION_COLUMNS,
        source_schema_version="tushare.suspend_d.source.v1",
        nullable_columns=frozenset({"suspend_timing"}),
        allow_empty=True,
    )
    normalized_observed_at = require_aware_utc(
        result.observed_at,
        field_name="observed_at",
    )
    normalized_ingested_at = require_aware_utc(
        normalized_observed_at if ingested_at is None else ingested_at,
        field_name="ingested_at",
    )

    records: list[SuspensionRecord] = []
    for index, row in enumerate(result.rows):
        symbol, exchange = _parse_symbol(row["ts_code"], row_index=index)
        trade_date = parse_compact_date(
            row["trade_date"],
            field_name=f"rows[{index}].trade_date",
        )
        state, window = _parse_suspension_state(
            suspend_type=row["suspend_type"],
            suspend_timing=row["suspend_timing"],
            row_index=index,
        )
        event_wall_time = window.start_time if window is not None else time()
        event_time = datetime.combine(
            trade_date,
            event_wall_time,
            tzinfo=_SHANGHAI,
        ).astimezone(UTC)
        records.append(
            SuspensionRecord(
                symbol=symbol,
                exchange=exchange,
                trade_date=trade_date,
                state=state,
                intraday_window=window,
                pit=PITMetadata(
                    event_time=event_time,
                    available_at=normalized_observed_at,
                    observed_at=normalized_observed_at,
                    ingested_at=normalized_ingested_at,
                    provider="tushare",
                    source_record_id=(f"{symbol}/{trade_date.isoformat()}/{state.value}"),
                    ingestion_run_id=result.request_id,
                ),
            )
        )

    canonical = tuple(
        sorted(
            records,
            key=lambda record: (
                record.trade_date,
                record.symbol,
                record.state.value,
            ),
        )
    )
    validate_suspensions(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(
        result,
        schema_fingerprint=fingerprint,
        records=canonical,
    )


def _validate_market_source_batch(
    result: ProviderResult,
    *,
    dataset: DatasetName,
    columns: frozenset[str],
    source_schema_version: str,
    nullable_columns: frozenset[str] = frozenset(),
    allow_empty: bool = False,
) -> str:
    return validate_source_batch(
        result,
        provider="tushare",
        dataset=dataset,
        columns=columns,
        source_schema_version=source_schema_version,
        nullable_columns=nullable_columns,
        allow_empty=allow_empty,
    )


def _parse_suspension_state(
    *,
    suspend_type: object,
    suspend_timing: object,
    row_index: int,
) -> tuple[SuspensionState, IntradaySuspensionWindow | None]:
    if suspend_type == "S":
        if suspend_timing is None:
            return SuspensionState.FULL_DAY_SUSPENSION, None
        return (
            SuspensionState.INTRADAY_SUSPENSION,
            _parse_suspension_window(suspend_timing, row_index=row_index),
        )
    if suspend_type == "R":
        if suspend_timing is not None:
            raise NormalizationError(
                f"rows[{row_index}].suspend_timing must be null for resumption"
            )
        return SuspensionState.RESUMPTION, None
    raise NormalizationError(f"rows[{row_index}].suspend_type must be exactly 'S' or 'R'")


def _parse_suspension_window(
    value: object,
    *,
    row_index: int,
) -> IntradaySuspensionWindow:
    if not isinstance(value, str):
        raise NormalizationError(
            f"rows[{row_index}].suspend_timing must be null or exact HH:MM-HH:MM"
        )
    match = _SUSPENSION_WINDOW.fullmatch(value)
    if match is None:
        raise NormalizationError(
            f"rows[{row_index}].suspend_timing must be null or exact HH:MM-HH:MM"
        )
    start_time = time(
        int(match.group("start_hour")),
        int(match.group("start_minute")),
    )
    end_time = time(
        int(match.group("end_hour")),
        int(match.group("end_minute")),
    )
    if start_time >= end_time:
        raise NormalizationError(f"rows[{row_index}].suspend_timing start must precede end")
    return IntradaySuspensionWindow(
        start_time=start_time,
        end_time=end_time,
    )


def _parse_symbol(value: object, *, row_index: int) -> tuple[str, Exchange]:
    if not isinstance(value, str) or len(value) != 9 or value[6] != ".":
        raise NormalizationError(f"rows[{row_index}].ts_code must use exact dddddd.SH/SZ/BJ form")
    exchange = _EXCHANGE_BY_SUFFIX.get(value[7:])
    if exchange is None:
        raise NormalizationError(
            f"rows[{row_index}].ts_code has no accepted explicit exchange suffix"
        )
    return normalize_tushare_symbol(value, exchange), exchange


def _parse_provider_decimal(value: object, *, field_name: str) -> Decimal:
    """Map only explicit provider scalar types to a finite Decimal."""

    if isinstance(value, bool):
        raise NormalizationError(f"{field_name} must be a numeric provider scalar")
    if type(value) is int:
        parsed = Decimal(value)
    elif type(value) is float:
        if not isfinite(value):
            raise NormalizationError(f"{field_name} must be finite")
        parsed = Decimal(str(value))
    elif isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, str):
        if not value or not value.isascii() or value != value.strip():
            raise NormalizationError(f"{field_name} must be an exact numeric provider scalar")
        try:
            parsed = Decimal(value)
        except InvalidOperation as error:
            raise NormalizationError(
                f"{field_name} must be an exact numeric provider scalar"
            ) from error
    else:
        raise NormalizationError(f"{field_name} must be a numeric provider scalar")
    if not parsed.is_finite():
        raise NormalizationError(f"{field_name} must be finite")
    return parsed


def _parse_optional_provider_decimal(
    value: object,
    *,
    field_name: str,
) -> Decimal | None:
    if value is None:
        return None
    return _parse_provider_decimal(value, field_name=field_name)


def _parse_optional_nonnegative_decimal(
    value: object,
    *,
    field_name: str,
) -> Decimal | None:
    parsed = _parse_optional_provider_decimal(value, field_name=field_name)
    if parsed is not None and parsed < 0:
        raise NormalizationError(f"{field_name} must not be negative")
    return parsed


def _parse_optional_share_count(value: object, *, field_name: str) -> int | None:
    parsed = _parse_optional_nonnegative_decimal(value, field_name=field_name)
    if parsed is None:
        return None
    shares = parsed * TUSHARE_TEN_THOUSAND_TO_CANONICAL_UNITS
    integral = shares.to_integral_value()
    if shares != integral:
        raise NormalizationError(f"{field_name} must convert to an integral number of shares")
    return int(integral)


def _parse_optional_market_cap_cny(
    value: object,
    *,
    field_name: str,
) -> Decimal | None:
    parsed = _parse_optional_nonnegative_decimal(value, field_name=field_name)
    if parsed is None:
        return None
    return parsed * TUSHARE_TEN_THOUSAND_TO_CANONICAL_UNITS


def _parse_volume_shares(value: object, *, field_name: str) -> int:
    shares = _parse_provider_decimal(value, field_name=field_name) * TUSHARE_HAND_TO_SHARES
    if shares < 0:
        raise NormalizationError(f"{field_name} must not be negative")
    integral = shares.to_integral_value()
    if shares != integral:
        raise NormalizationError(f"{field_name} must convert to an integral number of shares")
    return int(integral)


def _parse_amount_cny(value: object, *, field_name: str) -> Decimal:
    amount = _parse_provider_decimal(value, field_name=field_name) * TUSHARE_THOUSAND_CNY_TO_CNY
    if amount < 0:
        raise NormalizationError(f"{field_name} must not be negative")
    return amount


__all__ = [
    "TUSHARE_ADJUSTMENT_FACTOR_COLUMNS",
    "TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1",
    "TUSHARE_DAILY_COLUMNS",
    "TUSHARE_DAILY_INDICATOR_COLUMNS",
    "TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1",
    "TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1",
    "TUSHARE_HAND_TO_SHARES",
    "TUSHARE_SUSPENSION_COLUMNS",
    "TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1",
    "TUSHARE_TEN_THOUSAND_TO_CANONICAL_UNITS",
    "TUSHARE_THOUSAND_CNY_TO_CNY",
    "normalize_tushare_adjustment_factors",
    "normalize_tushare_daily_bars",
    "normalize_tushare_daily_indicators",
    "normalize_tushare_suspensions",
]
