"""Explicit Arrow contracts for canonical partitioned market facts.

This module is deliberately pure: it performs no filesystem, database, clock,
or network access.  It defines the exact Arrow representation that a later
partition publisher may persist and provides strict conversions at the
Pydantic/Arrow boundary.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Final, Protocol

import pyarrow as pa
import pyarrow.compute as pc
from pydantic import ValidationError

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.market_data import (
    AdjustmentFactorRecord,
    DailyBarRecord,
    DailyIndicatorRecord,
    IntradaySuspensionWindow,
    SuspensionRecord,
    SuspensionState,
)
from ashare_decision_engine.data.security_master import Exchange

type MarketRecord = (
    DailyBarRecord | DailyIndicatorRecord | AdjustmentFactorRecord | SuspensionRecord
)
type MarketRecordClass = (
    type[DailyBarRecord]
    | type[DailyIndicatorRecord]
    | type[AdjustmentFactorRecord]
    | type[SuspensionRecord]
)

_TABLE_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]*$")
_VERSION_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_.-]*$")
_PROVIDER_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]*$")

_MARKET_TABLE_CONTENT_HASH_DOMAIN: Final[bytes] = (
    b"ashare-decision-engine:market-table-content:v1\0"
)


class _Digest(Protocol):
    def update(self, data: bytes, /) -> object: ...


_PRICE_CNY_TYPE: Final[pa.Decimal128Type] = pa.decimal128(20, 6)
_AMOUNT_CNY_TYPE: Final[pa.Decimal128Type] = pa.decimal128(26, 6)
_RATIO_TYPE: Final[pa.Decimal128Type] = pa.decimal128(24, 12)
_MARKET_CAP_CNY_TYPE: Final[pa.Decimal128Type] = pa.decimal128(32, 6)
_VALUATION_MULTIPLE_TYPE: Final[pa.Decimal128Type] = pa.decimal128(24, 12)
_ADJUSTMENT_FACTOR_TYPE: Final[pa.Decimal128Type] = pa.decimal128(24, 12)
_UTC_TIMESTAMP_TYPE: Final[pa.TimestampType] = pa.timestamp("us", tz="UTC")


class MarketStorageError(ValueError):
    """Raised when canonical market facts cannot satisfy their Arrow contract."""


def _metadata(**values: str) -> dict[bytes, bytes]:
    return {key.encode("ascii"): value.encode("ascii") for key, value in values.items()}


_PIT_STORAGE_TYPE: Final[pa.StructType] = pa.struct(
    [
        pa.field(
            "event_time",
            _UTC_TIMESTAMP_TYPE,
            nullable=False,
            metadata=_metadata(semantics="economic_event_time"),
        ),
        pa.field(
            "available_at",
            _UTC_TIMESTAMP_TYPE,
            metadata=_metadata(semantics="earliest_strategy_availability"),
        ),
        pa.field(
            "observed_at",
            _UTC_TIMESTAMP_TYPE,
            nullable=False,
            metadata=_metadata(semantics="system_observation_time"),
        ),
        pa.field(
            "ingested_at",
            _UTC_TIMESTAMP_TYPE,
            nullable=False,
            metadata=_metadata(semantics="canonical_ingestion_time"),
        ),
        pa.field("source_record_id", pa.string()),
        pa.field("source_updated_at", _UTC_TIMESTAMP_TYPE),
        pa.field("revision_id", pa.string()),
        pa.field("ingestion_run_id", pa.string(), nullable=False),
    ]
)

_INTRADAY_WINDOW_TYPE: Final[pa.StructType] = pa.struct(
    [
        pa.field("schema_version", pa.string(), nullable=False),
        pa.field("timezone", pa.string(), nullable=False),
        pa.field(
            "start_time",
            pa.time64("us"),
            nullable=False,
            metadata=_metadata(timezone="Asia/Shanghai", semantics="inclusive_start"),
        ),
        pa.field(
            "end_time",
            pa.time64("us"),
            nullable=False,
            metadata=_metadata(timezone="Asia/Shanghai", semantics="exclusive_end"),
        ),
    ]
)


def _schema_metadata(schema_version: str) -> dict[bytes, bytes]:
    return _metadata(
        canonical_schema=schema_version,
        storage_contract="market-arrow.v1",
        timestamp_timezone="UTC",
        market_timezone="Asia/Shanghai",
        provider_layout="top_level_primary_key_and_pit_lineage",
    )


def _identity_fields() -> list[pa.Field]:
    return [
        pa.field("schema_version", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("exchange", pa.string(), nullable=False),
        pa.field(
            "trade_date",
            pa.date32(),
            nullable=False,
            metadata=_metadata(timezone="Asia/Shanghai", semantics="market_event_date"),
        ),
        pa.field(
            "provider",
            pa.string(),
            nullable=False,
            metadata=_metadata(semantics="canonical_provenance_provider"),
        ),
    ]


def _pit_field() -> pa.Field:
    return pa.field(
        "pit",
        _PIT_STORAGE_TYPE,
        nullable=False,
        metadata=_metadata(
            semantics="point_in_time_and_lineage",
            provider="promoted_to_top_level_provider_column",
        ),
    )


_DAILY_BAR_SCHEMA: Final[pa.Schema] = pa.schema(
    [
        *_identity_fields(),
        pa.field(
            "price_adjustment",
            pa.string(),
            nullable=False,
            metadata=_metadata(convention="unadjusted_executable_price"),
        ),
        pa.field(
            "open",
            _PRICE_CNY_TYPE,
            nullable=False,
            metadata=_metadata(unit="CNY_per_share", adjustment="unadjusted"),
        ),
        pa.field(
            "high",
            _PRICE_CNY_TYPE,
            nullable=False,
            metadata=_metadata(unit="CNY_per_share", adjustment="unadjusted"),
        ),
        pa.field(
            "low",
            _PRICE_CNY_TYPE,
            nullable=False,
            metadata=_metadata(unit="CNY_per_share", adjustment="unadjusted"),
        ),
        pa.field(
            "close",
            _PRICE_CNY_TYPE,
            nullable=False,
            metadata=_metadata(unit="CNY_per_share", adjustment="unadjusted"),
        ),
        pa.field(
            "pre_close",
            _PRICE_CNY_TYPE,
            nullable=False,
            metadata=_metadata(
                unit="CNY_per_share",
                adjustment="unadjusted_provider_reference_close",
            ),
        ),
        pa.field(
            "volume_shares",
            pa.int64(),
            nullable=False,
            metadata=_metadata(unit="shares"),
        ),
        pa.field(
            "amount_cny",
            _AMOUNT_CNY_TYPE,
            nullable=False,
            metadata=_metadata(unit="CNY"),
        ),
        _pit_field(),
    ],
    metadata=_schema_metadata("daily_bar.v1"),
)

_DAILY_INDICATOR_SCHEMA: Final[pa.Schema] = pa.schema(
    [
        *_identity_fields(),
        pa.field(
            "turnover_rate_pct",
            _RATIO_TYPE,
            metadata=_metadata(unit="percentage_points"),
        ),
        pa.field(
            "free_float_turnover_rate_pct",
            _RATIO_TYPE,
            metadata=_metadata(unit="percentage_points"),
        ),
        pa.field(
            "volume_ratio",
            _RATIO_TYPE,
            metadata=_metadata(unit="dimensionless_ratio"),
        ),
        pa.field(
            "total_market_cap_cny",
            _MARKET_CAP_CNY_TYPE,
            metadata=_metadata(unit="CNY"),
        ),
        pa.field(
            "circulating_market_cap_cny",
            _MARKET_CAP_CNY_TYPE,
            metadata=_metadata(unit="CNY"),
        ),
        pa.field(
            "total_shares",
            pa.int64(),
            metadata=_metadata(unit="shares"),
        ),
        pa.field(
            "circulating_shares",
            pa.int64(),
            metadata=_metadata(unit="shares"),
        ),
        pa.field(
            "free_float_shares",
            pa.int64(),
            metadata=_metadata(unit="shares"),
        ),
        pa.field(
            "pe_ttm",
            _VALUATION_MULTIPLE_TYPE,
            metadata=_metadata(unit="multiple"),
        ),
        pa.field(
            "pb",
            _VALUATION_MULTIPLE_TYPE,
            metadata=_metadata(unit="multiple"),
        ),
        pa.field(
            "ps_ttm",
            _VALUATION_MULTIPLE_TYPE,
            metadata=_metadata(unit="multiple"),
        ),
        pa.field(
            "dividend_yield_ttm_pct",
            _RATIO_TYPE,
            metadata=_metadata(unit="percentage_points"),
        ),
        _pit_field(),
    ],
    metadata=_schema_metadata("daily_indicator.v1"),
)

_ADJUSTMENT_FACTOR_SCHEMA: Final[pa.Schema] = pa.schema(
    [
        *_identity_fields(),
        pa.field(
            "adjustment_factor",
            _ADJUSTMENT_FACTOR_TYPE,
            nullable=False,
            metadata=_metadata(
                unit="dimensionless",
                semantics="provider_factor_no_implicit_qfq_or_hfq_view",
            ),
        ),
        _pit_field(),
    ],
    metadata=_schema_metadata("adjustment_factor.v1"),
)

_SUSPENSION_SCHEMA: Final[pa.Schema] = pa.schema(
    [
        *_identity_fields(),
        pa.field(
            "state",
            pa.string(),
            nullable=False,
            metadata=_metadata(enum="SuspensionState"),
        ),
        pa.field("intraday_window", _INTRADAY_WINDOW_TYPE),
        pa.field("suspension_reason", pa.string()),
        _pit_field(),
    ],
    metadata=_schema_metadata("suspension.v2"),
)


@dataclass(frozen=True, slots=True)
class MarketDatasetSpec:
    """Immutable Arrow, key, sorting, and record contract for one market table."""

    dataset: DatasetName
    table: str
    schema_version: str
    writer_version: str
    arrow_schema: pa.Schema
    record_type: MarketRecordClass
    primary_key: tuple[str, ...]
    sort_key: tuple[str, ...]
    date_column: str

    def __post_init__(self) -> None:
        if _TABLE_IDENTIFIER.fullmatch(self.table) is None:
            raise ValueError("table must be a lower-case snake-case identifier")
        for name in ("schema_version", "writer_version"):
            value = str(getattr(self, name))
            if _VERSION_IDENTIFIER.fullmatch(value) is None:
                raise ValueError(f"{name} must be a stable lower-case version identifier")
        if not isinstance(self.arrow_schema, pa.Schema):
            raise TypeError("arrow_schema must be an explicit pyarrow.Schema")
        if self.record_type not in {
            DailyBarRecord,
            DailyIndicatorRecord,
            AdjustmentFactorRecord,
            SuspensionRecord,
        }:
            raise TypeError("record_type must be one supported canonical market record")
        if self.record_type.dataset_name is not self.dataset:
            raise ValueError("record_type dataset does not match spec.dataset")
        record_schema_version = self.record_type.model_fields["schema_version"].default
        if record_schema_version != self.schema_version:
            raise ValueError("record_type schema version does not match spec.schema_version")

        names = self.arrow_schema.names
        if len(names) != len(set(names)):
            raise ValueError("arrow_schema field names must be unique")
        if not self.primary_key or len(self.primary_key) != len(set(self.primary_key)):
            raise ValueError("primary_key must contain unique columns")
        if not self.sort_key or len(self.sort_key) != len(set(self.sort_key)):
            raise ValueError("sort_key must contain unique columns")
        if not set(self.primary_key).issubset(self.sort_key):
            raise ValueError("sort_key must contain every primary-key column")
        missing = set((*self.primary_key, *self.sort_key, self.date_column)).difference(names)
        if missing:
            raise ValueError(f"key/date columns are absent from schema: {sorted(missing)}")
        if self.date_column not in self.sort_key:
            raise ValueError("sort_key must contain date_column")
        if not pa.types.is_date(self.arrow_schema.field(self.date_column).type):
            raise ValueError("date_column must use an Arrow date type")
        for column in self.primary_key:
            if self.arrow_schema.field(column).nullable:
                raise ValueError("primary-key columns must be non-nullable")
        if "provider" not in self.primary_key:
            raise ValueError("provider must be explicit in every market primary key")
        if self.arrow_schema.field("schema_version").type != pa.string():
            raise ValueError("schema_version must be an Arrow string")
        if self.arrow_schema.metadata != _schema_metadata(self.schema_version):
            raise ValueError("arrow_schema metadata does not match the market contract")

    @property
    def schema_fingerprint(self) -> str:
        """SHA-256 of the exact Arrow schema, including all unit metadata."""

        return hashlib.sha256(self.arrow_schema.serialize().to_pybytes()).hexdigest()


DAILY_BAR_SPEC: Final[MarketDatasetSpec] = MarketDatasetSpec(
    dataset=DatasetName.DAILY_BAR,
    table="daily_bar",
    schema_version="daily_bar.v1",
    writer_version="market-arrow.v1",
    arrow_schema=_DAILY_BAR_SCHEMA,
    record_type=DailyBarRecord,
    primary_key=("symbol", "trade_date", "provider"),
    sort_key=("trade_date", "symbol", "provider"),
    date_column="trade_date",
)

DAILY_INDICATOR_SPEC: Final[MarketDatasetSpec] = MarketDatasetSpec(
    dataset=DatasetName.DAILY_INDICATOR,
    table="daily_indicator",
    schema_version="daily_indicator.v1",
    writer_version="market-arrow.v1",
    arrow_schema=_DAILY_INDICATOR_SCHEMA,
    record_type=DailyIndicatorRecord,
    primary_key=("symbol", "trade_date", "provider"),
    sort_key=("trade_date", "symbol", "provider"),
    date_column="trade_date",
)

ADJUSTMENT_FACTOR_SPEC: Final[MarketDatasetSpec] = MarketDatasetSpec(
    dataset=DatasetName.ADJUSTMENT_FACTOR,
    table="adjustment_factor",
    schema_version="adjustment_factor.v1",
    writer_version="market-arrow.v1",
    arrow_schema=_ADJUSTMENT_FACTOR_SCHEMA,
    record_type=AdjustmentFactorRecord,
    primary_key=("symbol", "trade_date", "provider"),
    sort_key=("trade_date", "symbol", "provider"),
    date_column="trade_date",
)

SUSPENSION_SPEC: Final[MarketDatasetSpec] = MarketDatasetSpec(
    dataset=DatasetName.SUSPENSION,
    table="suspension",
    schema_version="suspension.v2",
    writer_version="market-arrow.v1",
    arrow_schema=_SUSPENSION_SCHEMA,
    record_type=SuspensionRecord,
    primary_key=("symbol", "trade_date", "provider", "state"),
    sort_key=("trade_date", "symbol", "provider", "state"),
    date_column="trade_date",
)

_REGISTERED_MARKET_SPECS: Final[tuple[MarketDatasetSpec, ...]] = (
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    ADJUSTMENT_FACTOR_SPEC,
    SUSPENSION_SPEC,
)


def market_record_to_arrow_row(record: MarketRecord) -> dict[str, object]:
    """Convert one supported Pydantic record into its exact Arrow row shape."""

    if type(record) is DailyBarRecord:
        return {
            "schema_version": record.schema_version,
            "symbol": record.symbol,
            "exchange": record.exchange.value,
            "trade_date": record.trade_date,
            "provider": record.pit.provider,
            "price_adjustment": record.price_adjustment,
            "open": record.open,
            "high": record.high,
            "low": record.low,
            "close": record.close,
            "pre_close": record.pre_close,
            "volume_shares": record.volume_shares,
            "amount_cny": record.amount_cny,
            "pit": _pit_to_storage(record.pit),
        }
    if type(record) is AdjustmentFactorRecord:
        return {
            "schema_version": record.schema_version,
            "symbol": record.symbol,
            "exchange": record.exchange.value,
            "trade_date": record.trade_date,
            "provider": record.pit.provider,
            "adjustment_factor": record.adjustment_factor,
            "pit": _pit_to_storage(record.pit),
        }
    if type(record) is DailyIndicatorRecord:
        return {
            "schema_version": record.schema_version,
            "symbol": record.symbol,
            "exchange": record.exchange.value,
            "trade_date": record.trade_date,
            "provider": record.pit.provider,
            "turnover_rate_pct": record.turnover_rate_pct,
            "free_float_turnover_rate_pct": record.free_float_turnover_rate_pct,
            "volume_ratio": record.volume_ratio,
            "total_market_cap_cny": record.total_market_cap_cny,
            "circulating_market_cap_cny": record.circulating_market_cap_cny,
            "total_shares": record.total_shares,
            "circulating_shares": record.circulating_shares,
            "free_float_shares": record.free_float_shares,
            "pe_ttm": record.pe_ttm,
            "pb": record.pb,
            "ps_ttm": record.ps_ttm,
            "dividend_yield_ttm_pct": record.dividend_yield_ttm_pct,
            "pit": _pit_to_storage(record.pit),
        }
    if type(record) is SuspensionRecord:
        return {
            "schema_version": record.schema_version,
            "symbol": record.symbol,
            "exchange": record.exchange.value,
            "trade_date": record.trade_date,
            "provider": record.pit.provider,
            "state": record.state.value,
            "intraday_window": _window_to_storage(record.intraday_window),
            "suspension_reason": record.suspension_reason,
            "pit": _pit_to_storage(record.pit),
        }
    raise TypeError("record must be a supported canonical market record")


def market_records_to_arrow_table(
    records: Iterable[MarketRecord],
    *,
    spec: MarketDatasetSpec,
) -> pa.Table:
    """Build a deterministic exact-schema Arrow table from canonical records.

    No source/provider-native columns are accepted.  Decimal values that exceed
    the declared precision or scale fail rather than being rounded.
    """

    materialized = tuple(records)
    for index, record in enumerate(materialized):
        if type(record) is not spec.record_type:
            raise MarketStorageError(f"record {index} does not match {spec.record_type.__name__}")
    rows = [market_record_to_arrow_row(record) for record in materialized]
    try:
        table = pa.Table.from_pylist(rows, schema=spec.arrow_schema)
    except (ArrowError, OverflowError, TypeError, ValueError) as error:
        raise MarketStorageError(
            f"records do not conform to {spec.schema_version}: {error}"
        ) from error
    return strict_cast_market_table(table, spec=spec)


def strict_cast_market_table(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
) -> pa.Table:
    """Return ``table`` with the exact contract schema or fail closed.

    Column names and order, Arrow data types, nested layouts, constants,
    enumerations, nullability, primary keys, and canonical record invariants are
    checked. Rows are returned in the spec's canonical sort order. Safe widening,
    missing metadata, and string/numeric coercion are intentionally not accepted
    because they can hide provider or storage schema drift.
    """

    if not isinstance(table, pa.Table):
        raise TypeError("table must be a pyarrow.Table")
    if table.column_names != spec.arrow_schema.names:
        missing = sorted(set(spec.arrow_schema.names).difference(table.column_names))
        extra = sorted(set(table.column_names).difference(spec.arrow_schema.names))
        raise MarketStorageError(
            "market table columns/order do not match the contract "
            f"(missing={missing}, extra={extra})"
        )
    if table.schema.metadata != spec.arrow_schema.metadata:
        raise MarketStorageError("market table schema metadata does not exactly match the contract")

    for actual, expected in zip(table.schema, spec.arrow_schema, strict=True):
        if actual.type != expected.type:
            raise MarketStorageError(
                f"column {expected.name!r} has type {actual.type}, expected {expected.type}"
            )
        if actual.nullable != expected.nullable:
            raise MarketStorageError(
                f"column {expected.name!r} nullability does not match the contract"
            )
        if actual.metadata != expected.metadata:
            raise MarketStorageError(
                f"column {expected.name!r} metadata does not exactly match the contract"
            )

    rows = table.to_pylist()
    for index, row in enumerate(rows):
        for field in spec.arrow_schema:
            _validate_nullability(row[field.name], field, path=f"row {index}.{field.name}")

    try:
        cast = table.cast(spec.arrow_schema, safe=True)
    except (ArrowError, TypeError, ValueError) as error:
        raise MarketStorageError(
            f"market table cannot satisfy the exact schema: {error}"
        ) from error
    if not cast.schema.equals(spec.arrow_schema, check_metadata=True):
        raise MarketStorageError("strict Arrow cast did not produce the exact schema")

    _validate_primary_key(cast, spec.primary_key)
    for index, row in enumerate(cast.to_pylist()):
        try:
            record = _record_from_storage_row(row, spec=spec)
        except (ValidationError, ValueError, TypeError) as error:
            raise MarketStorageError(
                f"row {index} violates the canonical {spec.table} contract: {error}"
            ) from error
        if market_record_to_arrow_row(record) != row:
            raise MarketStorageError(f"row {index} is not in canonical {spec.table} storage form")
    if cast.num_rows:
        indices = pc.sort_indices(
            cast,
            sort_keys=[(column, "ascending") for column in spec.sort_key],
        )
        cast = cast.take(indices)
    return cast


def market_table_to_records(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
) -> tuple[MarketRecord, ...]:
    """Reconstruct frozen canonical records from one exact-schema Arrow table."""

    cast = strict_cast_market_table(table, spec=spec)
    return tuple(_record_from_storage_row(row, spec=spec) for row in cast.to_pylist())


def canonical_market_table_content_hash(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
) -> str:
    """Hash canonical logical rows independently of their physical file layout.

    The input first crosses the complete strict Arrow and canonical-record
    boundary, which also orders rows by ``spec.sort_key``.  The digest then
    frames a versioned, domain-separated header and every logical row as
    canonical JSON.  It therefore changes with schema/key semantics or any row
    value, while remaining independent of input row order, Arrow chunking,
    Parquet compression, row groups and file names.

    This function does not read or verify files and does not publish a manifest.
    A partition publisher must still bind the returned digest to exact Parquet
    byte checksums and independently verify that every row belongs to the
    declared partition.
    """

    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if all(spec is not registered for registered in _REGISTERED_MARKET_SPECS):
        raise MarketStorageError(
            "content hashing requires a registered canonical market dataset spec"
        )
    canonical = strict_cast_market_table(table, spec=spec)
    digest = hashlib.sha256()
    digest.update(_MARKET_TABLE_CONTENT_HASH_DOMAIN)
    _update_content_hash_frame(
        digest,
        {
            "algorithm": "market-table-content.v1",
            "canonical_schema_fingerprint": spec.schema_fingerprint,
            "columns": tuple(field.name for field in spec.arrow_schema),
            "dataset": spec.dataset.value,
            "date_column": spec.date_column,
            "primary_key": spec.primary_key,
            "row_count": canonical.num_rows,
            "schema_version": spec.schema_version,
            "sort_key": spec.sort_key,
            "table": spec.table,
        },
    )
    for batch in canonical.to_batches(max_chunksize=1024):
        for row in batch.to_pylist():
            _update_content_hash_frame(
                digest,
                tuple(
                    _canonical_arrow_value(row[field.name], field.type)
                    for field in spec.arrow_schema
                ),
            )
    return digest.hexdigest()


def _update_content_hash_frame(digest: _Digest, value: object) -> None:
    payload = json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    digest.update(len(payload).to_bytes(8, byteorder="big", signed=False))
    digest.update(payload)


def _canonical_arrow_value(value: object, data_type: pa.DataType) -> object:
    if value is None:
        return ("null",)
    if pa.types.is_string(data_type):
        if type(value) is not str:
            raise MarketStorageError("canonical string value has an invalid Python type")
        return ("string", value)
    if pa.types.is_integer(data_type):
        if type(value) is not int:
            raise MarketStorageError("canonical integer value has an invalid Python type")
        return ("integer", str(value))
    if pa.types.is_decimal(data_type):
        if type(value) is not Decimal or not value.is_finite():
            raise MarketStorageError("canonical decimal value must be finite Decimal")
        scale = data_type.scale
        return ("decimal", format(value, f".{scale}f"))
    if pa.types.is_timestamp(data_type):
        if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
            raise MarketStorageError("canonical timestamp must be timezone-aware datetime")
        normalized = value.astimezone(UTC).isoformat(timespec="microseconds")
        return ("timestamp_utc", normalized.replace("+00:00", "Z"))
    if pa.types.is_date(data_type):
        if type(value) is not date:
            raise MarketStorageError("canonical date value has an invalid Python type")
        return ("date", value.isoformat())
    if pa.types.is_time(data_type):
        if type(value) is not time or value.tzinfo is not None:
            raise MarketStorageError("canonical time must be a timezone-free wall-clock time")
        return ("time", value.isoformat(timespec="microseconds"))
    if pa.types.is_struct(data_type):
        if not isinstance(value, Mapping):
            raise MarketStorageError("canonical struct value must be a mapping")
        expected_names = tuple(field.name for field in data_type)
        if set(value) != set(expected_names):
            raise MarketStorageError("canonical struct fields do not match their Arrow type")
        return (
            "struct",
            tuple(
                (field.name, _canonical_arrow_value(value[field.name], field.type))
                for field in data_type
            ),
        )
    raise MarketStorageError(f"unsupported canonical Arrow value type: {data_type}")


def _pit_to_storage(pit: PITMetadata) -> dict[str, object]:
    return {
        "event_time": pit.event_time,
        "available_at": pit.available_at,
        "observed_at": pit.observed_at,
        "ingested_at": pit.ingested_at,
        "source_record_id": pit.source_record_id,
        "source_updated_at": pit.source_updated_at,
        "revision_id": pit.revision_id,
        "ingestion_run_id": pit.ingestion_run_id,
    }


def _window_to_storage(
    window: IntradaySuspensionWindow | None,
) -> dict[str, object] | None:
    if window is None:
        return None
    return {
        "schema_version": window.schema_version,
        "timezone": window.timezone,
        "start_time": window.start_time,
        "end_time": window.end_time,
    }


def _record_from_storage_row(
    row: Mapping[str, object],
    *,
    spec: MarketDatasetSpec,
) -> MarketRecord:
    payload = dict(row)
    provider = payload.pop("provider", None)
    if not isinstance(provider, str):
        raise MarketStorageError("provider must be a string")
    pit_value = payload.get("pit")
    if not isinstance(pit_value, Mapping):
        raise MarketStorageError("pit must be a struct mapping")
    pit_payload = dict(pit_value)
    pit_payload["provider"] = provider
    payload["pit"] = PITMetadata.model_validate(pit_payload)

    exchange = payload.get("exchange")
    if not isinstance(exchange, str):
        raise MarketStorageError("exchange must be a string")
    payload["exchange"] = Exchange(exchange)

    if spec.record_type is DailyBarRecord:
        return DailyBarRecord.model_validate(payload)
    if spec.record_type is DailyIndicatorRecord:
        return DailyIndicatorRecord.model_validate(payload)
    if spec.record_type is AdjustmentFactorRecord:
        return AdjustmentFactorRecord.model_validate(payload)
    if spec.record_type is SuspensionRecord:
        state = payload.get("state")
        if not isinstance(state, str):
            raise MarketStorageError("suspension state must be a string")
        payload["state"] = SuspensionState(state)
        window = payload.get("intraday_window")
        if window is not None:
            if not isinstance(window, Mapping):
                raise MarketStorageError("intraday_window must be a struct mapping")
            payload["intraday_window"] = IntradaySuspensionWindow.model_validate(window)
        return SuspensionRecord.model_validate(payload)
    raise MarketStorageError("unsupported market dataset spec")


def _validate_nullability(value: object, field: pa.Field, *, path: str) -> None:
    if value is None:
        if not field.nullable:
            raise MarketStorageError(f"{path} is null but the contract is non-nullable")
        return
    if pa.types.is_struct(field.type):
        if not isinstance(value, Mapping):
            raise MarketStorageError(f"{path} must be a struct mapping")
        expected_names = {child.name for child in field.type}
        if set(value) != expected_names:
            raise MarketStorageError(f"{path} nested fields do not match the contract")
        for child in field.type:
            _validate_nullability(
                value[child.name],
                child,
                path=f"{path}.{child.name}",
            )


def _validate_primary_key(table: pa.Table, primary_key: tuple[str, ...]) -> None:
    columns = [table.column(column).combine_chunks() for column in primary_key]
    for name, column in zip(primary_key, columns, strict=True):
        if column.null_count:
            raise MarketStorageError(f"primary-key column {name!r} contains null values")
    keys = tuple(zip(*(column.to_pylist() for column in columns), strict=True))
    if len(keys) != len(set(keys)):
        raise MarketStorageError("duplicate canonical market primary key")


ArrowError = pa.ArrowException


__all__ = [
    "ADJUSTMENT_FACTOR_SPEC",
    "DAILY_BAR_SPEC",
    "DAILY_INDICATOR_SPEC",
    "SUSPENSION_SPEC",
    "MarketDatasetSpec",
    "MarketStorageError",
    "canonical_market_table_content_hash",
    "market_record_to_arrow_row",
    "market_records_to_arrow_table",
    "market_table_to_records",
    "strict_cast_market_table",
]
