"""Deterministic Tushare factor-adjusted close-to-close returns.

The canonical daily-bar prices remain unadjusted executable prices.  This
module derives a feature-only total-return series by joining each accepted bar
to the exact same-day Tushare adjustment factor and comparing adjacent actual
bar observations for the same symbol/provider.  It performs no I/O and never
uses ``pre_close`` as a substitute for the previous accepted bar.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import InitVar, dataclass, field
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo

import pyarrow as pa

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.features.market_inputs import (
    MarketCatalogAttestation,
    MarketFeatureInput,
    MarketFeatureInputError,
    VerifiedMarketCatalog,
    load_market_feature_input,
)
from ashare_decision_engine.features.provider_price_returns import POLICY as _PROVIDER_PRICE_POLICY
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
)

ADJUSTED_DAILY_RETURN_SCHEMA_VERSION: Final = "factor_adjusted_daily_return.v1"
ADJUSTED_DAILY_RETURN_POLICY_VERSION: Final = "tushare-adj-factor-ratio.v1"

_PROVIDER: Final = "tushare"
_FORMULA: Final = (
    "(close_t*factor_t)/(close_t_minus_1*factor_t_minus_1)-1"
)
_RETURN_QUANTUM: Final = Decimal("0.000000000001")
_RETURN_INTEGER_LIMIT: Final = Decimal(10) ** 12
_CANONICAL_SYMBOL: Final = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_MARKET_TIMEZONE: Final = ZoneInfo("Asia/Shanghai")
_EXCHANGE_BY_SUFFIX: Final[dict[str, str]] = {
    "SH": "SSE",
    "SZ": "SZSE",
    "BJ": "BSE",
}
_FACTORY_TOKEN: Final = object()
_QUALITY_RANK: Final[dict[QualityStatus, int]] = {
    QualityStatus.GREEN: 0,
    QualityStatus.AMBER: 1,
    QualityStatus.RED: 2,
}


def _metadata(**values: str) -> dict[bytes, bytes]:
    return {key.encode("ascii"): value.encode("ascii") for key, value in values.items()}


_PRICE_TYPE: Final = pa.decimal128(20, 6)
_FACTOR_TYPE: Final = pa.decimal128(24, 12)
_RETURN_TYPE: Final = pa.decimal128(24, 12)
_UTC_TIMESTAMP_TYPE: Final = pa.timestamp("us", tz="UTC")

ADJUSTED_DAILY_RETURN_SCHEMA: Final[pa.Schema] = pa.schema(
    [
        pa.field("schema_version", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("exchange", pa.string(), nullable=False),
        pa.field(
            "trade_date",
            pa.date32(),
            nullable=False,
            metadata=_metadata(
                timezone="Asia/Shanghai",
                semantics="current_bar_market_event_date",
            ),
        ),
        pa.field(
            "previous_trade_date",
            pa.date32(),
            metadata=_metadata(
                timezone="Asia/Shanghai",
                semantics="previous_actual_input_bar_date",
            ),
        ),
        pa.field(
            "price_provider",
            pa.string(),
            nullable=False,
            metadata=_metadata(role="unadjusted_price_provider"),
        ),
        pa.field(
            "factor_provider",
            pa.string(),
            nullable=False,
            metadata=_metadata(role="adjustment_factor_provider"),
        ),
        pa.field(
            "close_cny",
            _PRICE_TYPE,
            nullable=False,
            metadata=_metadata(unit="CNY_per_share", adjustment="unadjusted"),
        ),
        pa.field(
            "previous_close_cny",
            _PRICE_TYPE,
            metadata=_metadata(unit="CNY_per_share", adjustment="unadjusted"),
        ),
        pa.field(
            "adjustment_factor",
            _FACTOR_TYPE,
            nullable=False,
            metadata=_metadata(
                unit="dimensionless",
                semantics="tushare_adjustment_factor",
            ),
        ),
        pa.field(
            "previous_adjustment_factor",
            _FACTOR_TYPE,
            metadata=_metadata(
                unit="dimensionless",
                semantics="tushare_adjustment_factor",
            ),
        ),
        pa.field(
            "factor_adjusted_close_return",
            _RETURN_TYPE,
            metadata=_metadata(unit="decimal_fraction", formula=_FORMULA),
        ),
        pa.field(
            "return_status",
            pa.string(),
            nullable=False,
            metadata=_metadata(enum="AdjustedReturnStatus"),
        ),
        pa.field(
            "event_time",
            _UTC_TIMESTAMP_TYPE,
            nullable=False,
            metadata=_metadata(semantics="current_bar_event_time"),
        ),
        pa.field(
            "available_at",
            _UTC_TIMESTAMP_TYPE,
            nullable=False,
            metadata=_metadata(semantics="maximum_upstream_availability_time"),
        ),
        pa.field(
            "observed_at",
            _UTC_TIMESTAMP_TYPE,
            nullable=False,
            metadata=_metadata(semantics="maximum_upstream_observation_time"),
        ),
        pa.field(
            "ingested_at",
            _UTC_TIMESTAMP_TYPE,
            nullable=False,
            metadata=_metadata(semantics="maximum_upstream_ingestion_time"),
        ),
    ],
    metadata=_metadata(
        schema_version=ADJUSTED_DAILY_RETURN_SCHEMA_VERSION,
        policy_version=ADJUSTED_DAILY_RETURN_POLICY_VERSION,
        formula=_FORMULA,
        rounding="1e-12_round_half_even",
        semantics="tushare_factor_adjusted_close_to_close_not_execution_price",
    ),
)


PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA_VERSION: Final = "provider_factor_adjusted_price_change.v1"
SUPPORTED_ADJUSTED_RETURN_POLICIES: Final = frozenset(
    (ADJUSTED_DAILY_RETURN_POLICY_VERSION, _PROVIDER_PRICE_POLICY)
)
PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA: Final[pa.Schema] = pa.schema(
    [
        field.with_metadata(
            _metadata(unit="dimensionless", semantics="baostock_back_adjusted_price_factor.v1")
        )
        if field.name in {"adjustment_factor", "previous_adjustment_factor"}
        else field
        for field in ADJUSTED_DAILY_RETURN_SCHEMA
    ],
    metadata=_metadata(
        schema_version=PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA_VERSION,
        policy_version=_PROVIDER_PRICE_POLICY,
        formula="(close_t*factor_t)/(previous_actual_close*previous_factor)-1",
        rounding="1e-12_round_half_even_precision64",
        semantics="provider_adjusted_price_change_not_investor_total_return",
        policy_use_authorized="false",
    ),
)


class AdjustedReturnStatus(StrEnum):
    """Whether a row has a previous actual input bar inside the history scope."""

    OK = "OK"
    NO_PREVIOUS_INPUT_BAR = "NO_PREVIOUS_INPUT_BAR"


class AdjustedDailyReturnError(ValueError):
    """Base error for invalid adjusted-return requests and inputs."""


class AdjustedDailyReturnIntegrityError(AdjustedDailyReturnError):
    """Raised when verified inputs cannot satisfy the derivation contract."""


@dataclass(frozen=True, slots=True)
class AdjustedDailyReturnBatch:
    """One immutable, factory-only adjusted-return result and its lineage."""

    policy_version: str
    decision_time: datetime
    history_start_date: date
    output_start_date: date
    end_date: date
    symbols: tuple[str, ...] | None
    daily_bar_attestation: MarketCatalogAttestation
    adjustment_factor_attestation: MarketCatalogAttestation
    table: pa.Table
    _quality_status: QualityStatus = field(init=False, repr=False, compare=False)
    _factory_token: InitVar[object] = None

    def __post_init__(self, _factory_token: object) -> None:
        if _factory_token is not _FACTORY_TOKEN:
            raise AdjustedDailyReturnIntegrityError(
                "AdjustedDailyReturnBatch values must be created by "
                "derive_factor_adjusted_daily_returns()"
            )
        if self.policy_version not in SUPPORTED_ADJUSTED_RETURN_POLICIES:
            raise AdjustedDailyReturnIntegrityError("batch policy_version is invalid")
        decision_time = _aware_utc(
            self.decision_time,
            field_name="decision_time",
            error_type=AdjustedDailyReturnIntegrityError,
        )
        object.__setattr__(self, "decision_time", decision_time)
        _require_dates(
            self.history_start_date,
            self.output_start_date,
            self.end_date,
            error_type=AdjustedDailyReturnIntegrityError,
        )
        _require_symbols_are_normalized(self.symbols)
        daily_bar_status = _require_attestation(
            self.daily_bar_attestation,
            dataset=DatasetName.DAILY_BAR,
            decision_time=decision_time,
            canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
            minimum_projected_rows=self.table.num_rows,
        )
        adjustment_factor_status = _require_attestation(
            self.adjustment_factor_attestation,
            dataset=DatasetName.ADJUSTMENT_FACTOR,
            decision_time=decision_time,
            canonical_schema_fingerprint=ADJUSTMENT_FACTOR_SPEC.schema_fingerprint,
            minimum_projected_rows=self.table.num_rows,
        )
        object.__setattr__(
            self,
            "_quality_status",
            _worst_quality(daily_bar_status, adjustment_factor_status),
        )
        _validate_output_table(
            self.table,
            history_start_date=self.history_start_date,
            output_start_date=self.output_start_date,
            end_date=self.end_date,
            symbols=self.symbols,
            decision_time=decision_time,
            policy_version=self.policy_version,
        )

    @property
    def row_count(self) -> int:
        """Return the number of output rows."""

        return int(self.table.num_rows)

    @property
    def quality_status(self) -> QualityStatus:
        """Preserve the worse of the two verified upstream statuses."""

        return self._quality_status


def derive_factor_adjusted_daily_returns(
    catalog: VerifiedMarketCatalog,
    *,
    history_start_date: date,
    output_start_date: date,
    end_date: date,
    symbols: Iterable[str] | None = None,
) -> AdjustedDailyReturnBatch:
    """Derive deterministic factor-adjusted returns from two verified inputs.

    ``history_start_date`` may precede ``output_start_date`` so the first
    requested output row can use an earlier actual bar.  A missing calendar day
    is irrelevant: adjacency is defined by accepted bars, per symbol/provider.
    Every bar must have exactly one same-day Tushare factor.  Extra factor rows
    are ignored, while wrong-provider, duplicate or missing evidence fails the
    complete batch.
    """

    _require_dates(
        history_start_date,
        output_start_date,
        end_date,
        error_type=AdjustedDailyReturnError,
    )
    materialized_symbols = _materialize_symbols(symbols)

    try:
        daily_bars = load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_BAR,
            start_date=history_start_date,
            end_date=end_date,
            symbols=materialized_symbols,
        )
        adjustment_factors = load_market_feature_input(
            catalog,
            dataset=DatasetName.ADJUSTMENT_FACTOR,
            start_date=history_start_date,
            end_date=end_date,
            symbols=materialized_symbols,
        )
    except (MarketFeatureInputError, TypeError, ValueError) as error:
        raise AdjustedDailyReturnIntegrityError(
            "verified market inputs cannot satisfy the adjusted-return request"
        ) from error

    try:
        _require_matching_inputs(
            daily_bars,
            adjustment_factors,
            history_start_date=history_start_date,
            end_date=end_date,
        )
        output = _derive_table(
            daily_bars.table,
            adjustment_factors.table,
            output_start_date=output_start_date,
        )
        return AdjustedDailyReturnBatch(
            policy_version=ADJUSTED_DAILY_RETURN_POLICY_VERSION,
            decision_time=daily_bars.decision_time,
            history_start_date=history_start_date,
            output_start_date=output_start_date,
            end_date=end_date,
            symbols=daily_bars.symbols,
            daily_bar_attestation=daily_bars.attestation,
            adjustment_factor_attestation=adjustment_factors.attestation,
            table=output,
            _factory_token=_FACTORY_TOKEN,
        )
    except AdjustedDailyReturnError:
        raise
    except (DecimalException, OverflowError, pa.ArrowException, TypeError, ValueError) as error:
        raise AdjustedDailyReturnIntegrityError(
            "adjusted-return derivation failed its exact numeric or Arrow contract"
        ) from error


def _require_dates(
    history_start_date: date,
    output_start_date: date,
    end_date: date,
    *,
    error_type: type[AdjustedDailyReturnError],
) -> None:
    if any(type(value) is not date for value in (history_start_date, output_start_date, end_date)):
        raise error_type("history_start_date, output_start_date and end_date must be dates")
    if not history_start_date <= output_start_date <= end_date:
        raise error_type(
            "dates must satisfy history_start_date <= output_start_date <= end_date"
        )


def _materialize_symbols(symbols: Iterable[str] | None) -> tuple[str, ...] | None:
    if symbols is None:
        return None
    if isinstance(symbols, (str, bytes)):
        raise AdjustedDailyReturnError(
            "symbols must be an iterable of canonical symbol strings"
        )
    try:
        materialized = tuple(symbols)
    except TypeError as error:
        raise AdjustedDailyReturnError("symbols must be iterable") from error
    if any(type(symbol) is not str for symbol in materialized):
        raise AdjustedDailyReturnError("symbols must contain only strings")
    if any(_CANONICAL_SYMBOL.fullmatch(symbol) is None for symbol in materialized):
        raise AdjustedDailyReturnError(
            "symbols must use canonical dddddd.SH/SZ/BJ format"
        )
    if len(materialized) != len(set(materialized)):
        raise AdjustedDailyReturnError("symbols must not contain duplicates")
    return tuple(sorted(materialized))


def _require_symbols_are_normalized(symbols: tuple[str, ...] | None) -> None:
    if symbols is None:
        return
    if type(symbols) is not tuple or any(type(symbol) is not str for symbol in symbols):
        raise AdjustedDailyReturnIntegrityError(
            "batch symbols must be a tuple of canonical strings or None"
        )
    if any(_CANONICAL_SYMBOL.fullmatch(symbol) is None for symbol in symbols):
        raise AdjustedDailyReturnIntegrityError("batch contains a non-canonical symbol")
    if symbols != tuple(sorted(set(symbols))):
        raise AdjustedDailyReturnIntegrityError(
            "batch symbols must be canonical sorted unique values"
        )


def _aware_utc(
    value: datetime,
    *,
    field_name: str,
    error_type: type[AdjustedDailyReturnError],
) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise error_type(f"{field_name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _require_attestation(
    attestation: MarketCatalogAttestation,
    *,
    dataset: DatasetName,
    decision_time: datetime,
    canonical_schema_fingerprint: str,
    minimum_projected_rows: int,
) -> QualityStatus:
    try:
        attested_dataset = attestation.dataset
        attested_decision_time = _aware_utc(
            attestation.decision_time,
            field_name=f"{dataset.value} attestation.decision_time",
            error_type=AdjustedDailyReturnIntegrityError,
        )
        attested_schema_fingerprint = attestation.canonical_schema_fingerprint
        commit_created_at = _aware_utc(
            attestation.commit_created_at,
            field_name=f"{dataset.value} attestation.commit_created_at",
            error_type=AdjustedDailyReturnIntegrityError,
        )
        projected_row_count = attestation.projected_row_count
        status = attestation.effective_quality_status
    except AttributeError as error:
        raise AdjustedDailyReturnIntegrityError(
            f"{dataset.value} attestation is incomplete"
        ) from error
    if attested_dataset is not dataset:
        raise AdjustedDailyReturnIntegrityError(
            f"{dataset.value} attestation has the wrong dataset"
        )
    if attested_decision_time != decision_time:
        raise AdjustedDailyReturnIntegrityError(
            "upstream attestations and batch decision_time must agree"
        )
    if attested_schema_fingerprint != canonical_schema_fingerprint:
        raise AdjustedDailyReturnIntegrityError(
            f"{dataset.value} attestation schema fingerprint is invalid"
        )
    if commit_created_at > decision_time:
        raise AdjustedDailyReturnIntegrityError(
            f"{dataset.value} attestation commit is after decision_time"
        )
    if (
        type(projected_row_count) is not int
        or projected_row_count < 0
        or projected_row_count < minimum_projected_rows
    ):
        raise AdjustedDailyReturnIntegrityError(
            f"{dataset.value} attestation projected row count is invalid"
        )
    if not isinstance(status, QualityStatus) or status not in {
        QualityStatus.GREEN,
        QualityStatus.AMBER,
    }:
        raise AdjustedDailyReturnIntegrityError(
            f"{dataset.value} effective quality must be GREEN or AMBER"
        )
    return status


def _worst_quality(*statuses: QualityStatus) -> QualityStatus:
    if not statuses or any(not isinstance(status, QualityStatus) for status in statuses):
        raise AdjustedDailyReturnIntegrityError("upstream quality status is invalid")
    return max(statuses, key=_QUALITY_RANK.__getitem__)


def _require_matching_inputs(
    daily_bars: MarketFeatureInput,
    adjustment_factors: MarketFeatureInput,
    *,
    history_start_date: date,
    end_date: date,
) -> None:
    if not isinstance(daily_bars, MarketFeatureInput) or not isinstance(
        adjustment_factors,
        MarketFeatureInput,
    ):
        raise AdjustedDailyReturnIntegrityError(
            "feature loader did not return MarketFeatureInput values"
        )
    if daily_bars.dataset is not DatasetName.DAILY_BAR:
        raise AdjustedDailyReturnIntegrityError("daily-bar input has the wrong dataset")
    if adjustment_factors.dataset is not DatasetName.ADJUSTMENT_FACTOR:
        raise AdjustedDailyReturnIntegrityError("adjustment-factor input has the wrong dataset")
    if (
        daily_bars.start_date != history_start_date
        or adjustment_factors.start_date != history_start_date
        or daily_bars.end_date != end_date
        or adjustment_factors.end_date != end_date
    ):
        raise AdjustedDailyReturnIntegrityError("upstream feature scopes do not match")
    if daily_bars.symbols != adjustment_factors.symbols:
        raise AdjustedDailyReturnIntegrityError("upstream symbol scopes do not match")
    if daily_bars.decision_time != adjustment_factors.decision_time:
        raise AdjustedDailyReturnIntegrityError("upstream decision times do not match")
    _require_attestation(
        daily_bars.attestation,
        dataset=DatasetName.DAILY_BAR,
        decision_time=daily_bars.decision_time,
        canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
        minimum_projected_rows=daily_bars.row_count,
    )
    _require_attestation(
        adjustment_factors.attestation,
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        decision_time=daily_bars.decision_time,
        canonical_schema_fingerprint=ADJUSTMENT_FACTOR_SPEC.schema_fingerprint,
        minimum_projected_rows=adjustment_factors.row_count,
    )


def _derive_table(
    daily_bars: pa.Table,
    adjustment_factors: pa.Table,
    *,
    output_start_date: date,
) -> pa.Table:
    bar_rows = daily_bars.to_pylist()
    factor_rows = adjustment_factors.to_pylist()
    factors_by_key: dict[tuple[str, date, str], Mapping[str, object]] = {}
    for index, factor in enumerate(factor_rows):
        key = _factor_key(factor, index=index)
        if key in factors_by_key:
            raise AdjustedDailyReturnIntegrityError(
                f"duplicate adjustment factor for {key!r}"
            )
        factors_by_key[key] = factor

    matched: list[tuple[Mapping[str, object], Mapping[str, object]]] = []
    seen_bars: set[tuple[str, date, str]] = set()
    for index, bar in enumerate(bar_rows):
        key = _bar_key(bar, index=index)
        if key in seen_bars:
            raise AdjustedDailyReturnIntegrityError(f"duplicate daily bar for {key!r}")
        seen_bars.add(key)
        factor = factors_by_key.get(key)
        if factor is None:
            raise AdjustedDailyReturnIntegrityError(
                f"daily bar has no exact same-day Tushare factor: {key!r}"
            )
        if factor.get("exchange") != bar.get("exchange"):
            raise AdjustedDailyReturnIntegrityError(
                f"daily bar and adjustment factor exchange differ for {key!r}"
            )
        matched.append((bar, factor))

    matched.sort(key=lambda item: _bar_sort_key(item[0]))
    previous_by_group: dict[
        tuple[str, str, str],
        tuple[Mapping[str, object], Mapping[str, object]],
    ] = {}
    output_rows: list[dict[str, object]] = []
    for bar, factor in matched:
        symbol = _string_value(bar, "symbol")
        price_provider = _string_value(bar, "provider")
        factor_provider = _string_value(factor, "provider")
        trade_date = _date_value(bar, "trade_date")
        group = (symbol, price_provider, factor_provider)
        previous = previous_by_group.get(group)
        if trade_date >= output_start_date:
            output_rows.append(_derive_row(bar, factor, previous=previous))
        previous_by_group[group] = (bar, factor)

    output_rows.sort(
        key=lambda row: (
            _date_value(row, "trade_date"),
            _string_value(row, "symbol"),
            _string_value(row, "price_provider"),
            _string_value(row, "factor_provider"),
        )
    )
    try:
        return pa.Table.from_pylist(output_rows, schema=ADJUSTED_DAILY_RETURN_SCHEMA)
    except (DecimalException, OverflowError, pa.ArrowException, TypeError, ValueError) as error:
        raise AdjustedDailyReturnIntegrityError(
            "derived rows cannot satisfy the exact adjusted-return Arrow schema"
        ) from error


def _factor_key(row: Mapping[str, object], *, index: int) -> tuple[str, date, str]:
    provider = _string_value(row, "provider")
    if provider != _PROVIDER:
        raise AdjustedDailyReturnIntegrityError(
            f"adjustment factor row {index} provider must be exactly {_PROVIDER!r}"
        )
    factor = _decimal_value(row, "adjustment_factor")
    if factor <= 0:
        raise AdjustedDailyReturnIntegrityError(
            f"adjustment factor row {index} must be strictly positive"
        )
    return (_string_value(row, "symbol"), _date_value(row, "trade_date"), provider)


def _bar_key(row: Mapping[str, object], *, index: int) -> tuple[str, date, str]:
    provider = _string_value(row, "provider")
    if provider != _PROVIDER:
        raise AdjustedDailyReturnIntegrityError(
            f"daily bar row {index} provider must be exactly {_PROVIDER!r}"
        )
    close = _decimal_value(row, "close")
    if close <= 0:
        raise AdjustedDailyReturnIntegrityError(
            f"daily bar row {index} close must be strictly positive"
        )
    return (_string_value(row, "symbol"), _date_value(row, "trade_date"), provider)


def _bar_sort_key(row: Mapping[str, object]) -> tuple[date, str, str]:
    return (
        _date_value(row, "trade_date"),
        _string_value(row, "symbol"),
        _string_value(row, "provider"),
    )


def _derive_row(
    bar: Mapping[str, object],
    factor: Mapping[str, object],
    *,
    previous: tuple[Mapping[str, object], Mapping[str, object]] | None,
) -> dict[str, object]:
    close = _decimal_value(bar, "close")
    adjustment_factor = _decimal_value(factor, "adjustment_factor")
    sources: list[Mapping[str, object]] = [bar, factor]
    if previous is None:
        previous_trade_date = None
        previous_close = None
        previous_factor = None
        adjusted_return = None
        status = AdjustedReturnStatus.NO_PREVIOUS_INPUT_BAR
    else:
        previous_bar, previous_factor_row = previous
        previous_trade_date = _date_value(previous_bar, "trade_date")
        previous_close = _decimal_value(previous_bar, "close")
        previous_factor = _decimal_value(previous_factor_row, "adjustment_factor")
        adjusted_return = _calculate_return(
            close=close,
            factor=adjustment_factor,
            previous_close=previous_close,
            previous_factor=previous_factor,
        )
        status = AdjustedReturnStatus.OK
        sources.extend((previous_bar, previous_factor_row))

    current_bar_pit = _pit_mapping(bar)
    event_time = _timestamp_value(current_bar_pit, "event_time")
    return {
        "schema_version": ADJUSTED_DAILY_RETURN_SCHEMA_VERSION,
        "symbol": _string_value(bar, "symbol"),
        "exchange": _string_value(bar, "exchange"),
        "trade_date": _date_value(bar, "trade_date"),
        "previous_trade_date": previous_trade_date,
        "price_provider": _string_value(bar, "provider"),
        "factor_provider": _string_value(factor, "provider"),
        "close_cny": close,
        "previous_close_cny": previous_close,
        "adjustment_factor": adjustment_factor,
        "previous_adjustment_factor": previous_factor,
        "factor_adjusted_close_return": adjusted_return,
        "return_status": status.value,
        "event_time": event_time,
        "available_at": _maximum_source_time(sources, "available_at"),
        "observed_at": _maximum_source_time(sources, "observed_at"),
        "ingested_at": _maximum_source_time(sources, "ingested_at"),
    }


def _calculate_return(
    *,
    close: Decimal,
    factor: Decimal,
    previous_close: Decimal,
    previous_factor: Decimal,
) -> Decimal:
    if any(
        not isinstance(value, Decimal) or not value.is_finite() or value <= 0
        for value in (close, factor, previous_close, previous_factor)
    ):
        raise AdjustedDailyReturnIntegrityError(
            "return inputs must be finite, strictly positive Decimal values"
        )
    try:
        with localcontext() as context:
            context.prec = 64
            raw_return = (close * factor) / (previous_close * previous_factor) - Decimal(1)
            rounded = raw_return.quantize(_RETURN_QUANTUM, rounding=ROUND_HALF_EVEN)
    except DecimalException as error:
        raise AdjustedDailyReturnIntegrityError(
            "adjusted return cannot be represented under the v1 decimal policy"
        ) from error
    if not rounded.is_finite() or abs(rounded) >= _RETURN_INTEGER_LIMIT:
        raise AdjustedDailyReturnIntegrityError(
            "adjusted return exceeds decimal128(24,12)"
        )
    if rounded == 0:
        return Decimal("0.000000000000")
    return rounded


def _maximum_source_time(
    sources: Sequence[Mapping[str, object]],
    field_name: str,
) -> datetime:
    timestamps = tuple(_timestamp_value(_pit_mapping(source), field_name) for source in sources)
    if not timestamps:
        raise AdjustedDailyReturnIntegrityError("derived PIT source set is empty")
    return max(timestamps)


def _pit_mapping(row: Mapping[str, object]) -> Mapping[str, object]:
    pit = row.get("pit")
    if not isinstance(pit, Mapping):
        raise AdjustedDailyReturnIntegrityError("upstream row has invalid PIT metadata")
    return pit


def _string_value(row: Mapping[str, object], field_name: str) -> str:
    value = row.get(field_name)
    if type(value) is not str:
        raise AdjustedDailyReturnIntegrityError(f"{field_name} must be a string")
    return value


def _date_value(row: Mapping[str, object], field_name: str) -> date:
    value = row.get(field_name)
    if type(value) is not date:
        raise AdjustedDailyReturnIntegrityError(f"{field_name} must be a date")
    return value


def _decimal_value(row: Mapping[str, object], field_name: str) -> Decimal:
    value = row.get(field_name)
    if not isinstance(value, Decimal) or not value.is_finite():
        raise AdjustedDailyReturnIntegrityError(f"{field_name} must be a finite Decimal")
    return value


def _timestamp_value(row: Mapping[str, object], field_name: str) -> datetime:
    value = row.get(field_name)
    return _aware_utc(
        value,  # type: ignore[arg-type]
        field_name=field_name,
        error_type=AdjustedDailyReturnIntegrityError,
    )


def _validate_output_table(
    table: pa.Table,
    *,
    history_start_date: date,
    output_start_date: date,
    end_date: date,
    symbols: tuple[str, ...] | None,
    decision_time: datetime,
    policy_version: str = ADJUSTED_DAILY_RETURN_POLICY_VERSION,
) -> None:
    if policy_version not in SUPPORTED_ADJUSTED_RETURN_POLICIES:
        raise AdjustedDailyReturnIntegrityError("unsupported return policy")
    legacy = policy_version == ADJUSTED_DAILY_RETURN_POLICY_VERSION
    schema = ADJUSTED_DAILY_RETURN_SCHEMA if legacy else PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA
    schema_version = ADJUSTED_DAILY_RETURN_SCHEMA_VERSION if legacy else PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA_VERSION
    provider = _PROVIDER if legacy else "baostock"
    if not isinstance(table, pa.Table):
        raise AdjustedDailyReturnIntegrityError("batch table must be a pyarrow.Table")
    if not table.schema.equals(schema, check_metadata=True):
        raise AdjustedDailyReturnIntegrityError(
            "batch table does not use the exact adjusted-return Arrow schema"
        )
    if end_date > decision_time.astimezone(_MARKET_TIMEZONE).date():
        raise AdjustedDailyReturnIntegrityError(
            "batch end_date is after the Shanghai decision date"
        )
    for schema_field in schema:
        if not schema_field.nullable and table[schema_field.name].null_count:
            raise AdjustedDailyReturnIntegrityError(
                f"non-nullable output field {schema_field.name!r} contains nulls"
            )

    allowed_symbols = None if symbols is None else frozenset(symbols)
    previous_sort_key: tuple[date, str, str, str] | None = None
    seen_keys: set[tuple[date, str, str, str]] = set()
    for index, row in enumerate(table.to_pylist()):
        if row.get("schema_version") != schema_version:
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} has the wrong schema_version"
            )
        trade_date = _date_value(row, "trade_date")
        symbol = _string_value(row, "symbol")
        price_provider = _string_value(row, "price_provider")
        factor_provider = _string_value(row, "factor_provider")
        key = (trade_date, symbol, price_provider, factor_provider)
        if key in seen_keys or (previous_sort_key is not None and key < previous_sort_key):
            raise AdjustedDailyReturnIntegrityError(
                "output rows must have unique canonical trade_date/symbol/provider order"
            )
        seen_keys.add(key)
        previous_sort_key = key
        if not output_start_date <= trade_date <= end_date:
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} escapes the requested date range"
            )
        if _CANONICAL_SYMBOL.fullmatch(symbol) is None or (
            allowed_symbols is not None and symbol not in allowed_symbols
        ):
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} escapes the requested symbol scope"
            )
        expected_exchange = _EXCHANGE_BY_SUFFIX[symbol[-2:]]
        if _string_value(row, "exchange") != expected_exchange:
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} exchange does not match its symbol"
            )
        if price_provider != provider or factor_provider != provider:
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} provider must be exactly {provider!r}"
            )

        close = _decimal_value(row, "close_cny")
        factor = _decimal_value(row, "adjustment_factor")
        previous_date = row.get("previous_trade_date")
        previous_close = row.get("previous_close_cny")
        previous_factor = row.get("previous_adjustment_factor")
        adjusted_return = row.get("factor_adjusted_close_return")
        try:
            status = AdjustedReturnStatus(_string_value(row, "return_status"))
        except ValueError as error:
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} has an invalid return_status"
            ) from error
        if status is AdjustedReturnStatus.NO_PREVIOUS_INPUT_BAR:
            if any(
                value is not None
                for value in (previous_date, previous_close, previous_factor, adjusted_return)
            ):
                raise AdjustedDailyReturnIntegrityError(
                    f"output row {index} without a previous bar must keep prior fields null"
                )
        else:
            if (
                type(previous_date) is not date
                or previous_date < history_start_date
                or previous_date >= trade_date
            ):
                raise AdjustedDailyReturnIntegrityError(
                    f"output row {index} has an invalid previous_trade_date"
                )
            if not isinstance(previous_close, Decimal) or not isinstance(
                previous_factor,
                Decimal,
            ):
                raise AdjustedDailyReturnIntegrityError(
                    f"output row {index} has invalid previous numeric inputs"
                )
            expected_return = _calculate_return(
                close=close,
                factor=factor,
                previous_close=previous_close,
                previous_factor=previous_factor,
            )
            if adjusted_return != expected_return:
                raise AdjustedDailyReturnIntegrityError(
                    f"output row {index} return does not match the v1 formula"
                )

        event_time = _timestamp_value(row, "event_time")
        available_at = _timestamp_value(row, "available_at")
        observed_at = _timestamp_value(row, "observed_at")
        ingested_at = _timestamp_value(row, "ingested_at")
        if event_time.astimezone(_MARKET_TIMEZONE).date() != trade_date:
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} event_time does not match trade_date"
            )
        if event_time.astimezone(_MARKET_TIMEZONE).time() != time(15):
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} event_time is not the canonical daily-bar close"
            )
        if not event_time <= available_at <= observed_at <= ingested_at:
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} derived PIT times are inconsistent"
            )
        if any(timestamp > decision_time for timestamp in (event_time, available_at, observed_at, ingested_at)):
            raise AdjustedDailyReturnIntegrityError(
                f"output row {index} exceeds decision_time"
            )


__all__ = [
    "ADJUSTED_DAILY_RETURN_POLICY_VERSION",
    "ADJUSTED_DAILY_RETURN_SCHEMA",
    "ADJUSTED_DAILY_RETURN_SCHEMA_VERSION",
    "AdjustedDailyReturnBatch",
    "AdjustedDailyReturnError",
    "AdjustedDailyReturnIntegrityError",
    "AdjustedReturnStatus",
    "derive_factor_adjusted_daily_returns",
]
