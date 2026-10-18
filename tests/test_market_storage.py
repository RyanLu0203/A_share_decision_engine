from __future__ import annotations

import hashlib
from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.market_data import (
    AdjustmentFactorRecord,
    DailyBarRecord,
    DailyIndicatorRecord,
    IntradaySuspensionWindow,
    SuspensionRecord,
    SuspensionState,
)
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    MarketStorageError,
    canonical_market_table_content_hash,
    market_record_to_arrow_row,
    market_records_to_arrow_table,
    market_table_to_records,
    strict_cast_market_table,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
TRADE_DATE = date(2026, 9, 1)


def pit(
    event_time_of_day: time,
    *,
    provider: str = "fixture",
    available: bool = True,
) -> PITMetadata:
    event_time = datetime.combine(TRADE_DATE, event_time_of_day, tzinfo=SHANGHAI)
    observed_at = event_time.astimezone(UTC) + timedelta(minutes=2)
    return PITMetadata(
        event_time=event_time,
        available_at=observed_at - timedelta(minutes=1) if available else None,
        observed_at=observed_at,
        ingested_at=observed_at + timedelta(minutes=1),
        provider=provider,
        source_record_id=f"600000.SH/{TRADE_DATE.isoformat()}",
        source_updated_at=observed_at,
        revision_id="revision-1",
        ingestion_run_id=f"run-{provider}",
    )


def bar(**updates: Any) -> DailyBarRecord:
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "exchange": Exchange.SSE,
        "trade_date": TRADE_DATE,
        "open": Decimal("10.00"),
        "high": Decimal("10.80"),
        "low": Decimal("9.90"),
        "close": Decimal("10.50"),
        "pre_close": Decimal("9.95"),
        "volume_shares": 1_000_000,
        "amount_cny": Decimal("10400000.25"),
        "pit": pit(time(15)),
    }
    values.update(updates)
    return DailyBarRecord(**values)


def factor() -> AdjustmentFactorRecord:
    return AdjustmentFactorRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        adjustment_factor=Decimal("1.234567"),
        pit=pit(time()),
    )


def indicator(**updates: Any) -> DailyIndicatorRecord:
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "exchange": Exchange.SSE,
        "trade_date": TRADE_DATE,
        "turnover_rate_pct": Decimal("1.234567890123"),
        "free_float_turnover_rate_pct": Decimal("1.500000000000"),
        "volume_ratio": Decimal("0.987654321012"),
        "total_market_cap_cny": Decimal("1234567890123.123456"),
        "circulating_market_cap_cny": Decimal("987654321012.123456"),
        "total_shares": 10_000_000_000,
        "circulating_shares": 8_000_000_000,
        "free_float_shares": 6_000_000_000,
        "pe_ttm": Decimal("12.345678901234"),
        "pb": Decimal("1.234567890123"),
        "ps_ttm": Decimal("2.345678901234"),
        "dividend_yield_ttm_pct": Decimal("3.456789012345"),
        "pit": pit(time(15)),
    }
    values.update(updates)
    return DailyIndicatorRecord(**values)


def suspension(
    *,
    state: SuspensionState = SuspensionState.INTRADAY_SUSPENSION,
) -> SuspensionRecord:
    window = (
        IntradaySuspensionWindow(
            start_time=time(9, 30),
            end_time=time(10, 30),
        )
        if state is SuspensionState.INTRADAY_SUSPENSION
        else None
    )
    return SuspensionRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        state=state,
        intraday_window=window,
        suspension_reason="material announcement",
        pit=pit(window.start_time if window is not None else time()),
    )


def test_market_specs_pin_columns_units_nullability_keys_and_date() -> None:
    assert DAILY_BAR_SPEC.arrow_schema.names == [
        "schema_version",
        "symbol",
        "exchange",
        "trade_date",
        "provider",
        "price_adjustment",
        "open",
        "high",
        "low",
        "close",
        "pre_close",
        "volume_shares",
        "amount_cny",
        "pit",
    ]
    assert DAILY_BAR_SPEC.primary_key == ("symbol", "trade_date", "provider")
    assert DAILY_BAR_SPEC.sort_key == ("trade_date", "symbol", "provider")
    assert DAILY_BAR_SPEC.date_column == "trade_date"
    assert DAILY_BAR_SPEC.arrow_schema.field("open").type == pa.decimal128(20, 6)
    assert DAILY_BAR_SPEC.arrow_schema.field("open").metadata == {
        b"unit": b"CNY_per_share",
        b"adjustment": b"unadjusted",
    }
    assert DAILY_BAR_SPEC.arrow_schema.field("volume_shares").metadata == {b"unit": b"shares"}
    assert DAILY_BAR_SPEC.arrow_schema.field("amount_cny").metadata == {b"unit": b"CNY"}

    assert ADJUSTMENT_FACTOR_SPEC.arrow_schema.field("adjustment_factor").type == (
        pa.decimal128(24, 12)
    )
    assert ADJUSTMENT_FACTOR_SPEC.arrow_schema.field("adjustment_factor").metadata == {
        b"unit": b"dimensionless",
        b"semantics": b"provider_factor_no_implicit_qfq_or_hfq_view",
    }
    assert DAILY_INDICATOR_SPEC.primary_key == (
        "symbol",
        "trade_date",
        "provider",
    )
    assert DAILY_INDICATOR_SPEC.date_column == "trade_date"
    assert DAILY_INDICATOR_SPEC.arrow_schema.field("turnover_rate_pct").metadata == {
        b"unit": b"percentage_points"
    }
    assert DAILY_INDICATOR_SPEC.arrow_schema.field("volume_ratio").metadata == {
        b"unit": b"dimensionless_ratio"
    }
    assert DAILY_INDICATOR_SPEC.arrow_schema.field("total_market_cap_cny").metadata == {
        b"unit": b"CNY"
    }
    assert DAILY_INDICATOR_SPEC.arrow_schema.field("free_float_shares").metadata == {
        b"unit": b"shares"
    }
    assert DAILY_INDICATOR_SPEC.arrow_schema.field("pe_ttm").metadata == {b"unit": b"multiple"}
    indicator_fields = DAILY_INDICATOR_SPEC.arrow_schema.names[5:-1]
    assert indicator_fields == [
        "turnover_rate_pct",
        "free_float_turnover_rate_pct",
        "volume_ratio",
        "total_market_cap_cny",
        "circulating_market_cap_cny",
        "total_shares",
        "circulating_shares",
        "free_float_shares",
        "pe_ttm",
        "pb",
        "ps_ttm",
        "dividend_yield_ttm_pct",
    ]
    assert all(
        DAILY_INDICATOR_SPEC.arrow_schema.field(field_name).nullable
        for field_name in indicator_fields
    )
    assert DAILY_INDICATOR_SPEC.arrow_schema.field("total_shares").type == pa.int64()
    assert DAILY_INDICATOR_SPEC.arrow_schema.field("turnover_rate_pct").type == (
        pa.decimal128(24, 12)
    )
    assert DAILY_INDICATOR_SPEC.arrow_schema.field("total_market_cap_cny").type == (
        pa.decimal128(32, 6)
    )
    assert SUSPENSION_SPEC.primary_key == (
        "symbol",
        "trade_date",
        "provider",
        "state",
    )
    assert SUSPENSION_SPEC.arrow_schema.field("intraday_window").nullable
    assert SUSPENSION_SPEC.arrow_schema.field("suspension_reason").nullable

    pit_field = DAILY_BAR_SPEC.arrow_schema.field("pit")
    assert not pit_field.nullable
    assert pit_field.type.names == [
        "event_time",
        "available_at",
        "observed_at",
        "ingested_at",
        "source_record_id",
        "source_updated_at",
        "revision_id",
        "ingestion_run_id",
    ]
    assert pit_field.type.field("event_time").type == pa.timestamp("us", tz="UTC")
    assert not pit_field.type.field("event_time").nullable
    assert pit_field.type.field("available_at").nullable


def test_specs_are_frozen_and_fingerprint_the_exact_schema_metadata() -> None:
    assert (
        DAILY_BAR_SPEC.schema_fingerprint
        == hashlib.sha256(DAILY_BAR_SPEC.arrow_schema.serialize().to_pybytes()).hexdigest()
    )
    assert len(DAILY_BAR_SPEC.schema_fingerprint) == 64
    assert (
        len(
            {
                DAILY_BAR_SPEC.schema_fingerprint,
                DAILY_INDICATOR_SPEC.schema_fingerprint,
                ADJUSTMENT_FACTOR_SPEC.schema_fingerprint,
                SUSPENSION_SPEC.schema_fingerprint,
            }
        )
        == 4
    )

    altered = DAILY_BAR_SPEC.arrow_schema.with_metadata(
        {**(DAILY_BAR_SPEC.arrow_schema.metadata or {}), b"market_timezone": b"UTC"}
    )
    assert hashlib.sha256(altered.serialize().to_pybytes()).hexdigest() != (
        DAILY_BAR_SPEC.schema_fingerprint
    )
    with pytest.raises(FrozenInstanceError):
        DAILY_BAR_SPEC.table = "changed"


def test_record_to_row_is_canonical_and_contains_no_provider_native_columns() -> None:
    record = bar()

    row = market_record_to_arrow_row(record)

    assert tuple(row) == tuple(DAILY_BAR_SPEC.arrow_schema.names)
    assert row["exchange"] == "SSE"
    assert row["provider"] == "fixture"
    assert row["price_adjustment"] == "unadjusted"
    assert "ts_code" not in row
    assert "vol" not in row
    pit_row = row["pit"]
    assert isinstance(pit_row, dict)
    assert "provider" not in pit_row
    assert pit_row["event_time"] == datetime(2026, 9, 1, 7, tzinfo=UTC)


@pytest.mark.parametrize(
    "record, spec",
    [
        (bar(), DAILY_BAR_SPEC),
        (indicator(), DAILY_INDICATOR_SPEC),
        (factor(), ADJUSTMENT_FACTOR_SPEC),
        (suspension(), SUSPENSION_SPEC),
        (
            suspension(state=SuspensionState.FULL_DAY_SUSPENSION),
            SUSPENSION_SPEC,
        ),
    ],
)
def test_market_record_arrow_round_trip(
    record: DailyBarRecord | DailyIndicatorRecord | AdjustmentFactorRecord | SuspensionRecord,
    spec: MarketDatasetSpec,
) -> None:

    table = market_records_to_arrow_table((record,), spec=spec)
    replayed = market_table_to_records(table, spec=spec)

    assert table.schema.equals(spec.arrow_schema, check_metadata=True)
    assert replayed == (record,)


def test_suspension_enum_window_and_wall_clock_are_serialized_explicitly() -> None:
    table = market_records_to_arrow_table((suspension(),), spec=SUSPENSION_SPEC)
    row = table.to_pylist()[0]

    assert row["state"] == "intraday_suspension"
    assert row["intraday_window"] == {
        "schema_version": "intraday_suspension_window.v1",
        "timezone": "Asia/Shanghai",
        "start_time": time(9, 30),
        "end_time": time(10, 30),
    }
    assert row["pit"]["event_time"] == datetime(2026, 9, 1, 1, 30, tzinfo=UTC)


def test_table_conversion_sorts_deterministically_and_rejects_duplicate_keys() -> None:
    shanghai = bar()
    shenzhen = bar(
        symbol="000001.SZ",
        exchange=Exchange.SZSE,
        pit=pit(time(15), provider="fixture"),
    )

    table = market_records_to_arrow_table((shanghai, shenzhen), spec=DAILY_BAR_SPEC)

    assert table.column("symbol").to_pylist() == ["000001.SZ", "600000.SH"]
    with pytest.raises(MarketStorageError, match="duplicate canonical market primary key"):
        market_records_to_arrow_table((shanghai, shanghai), spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketStorageError, match="does not match DailyBarRecord"):
        market_records_to_arrow_table((factor(),), spec=DAILY_BAR_SPEC)

    externally_unsorted = table.take(pa.array([1, 0], type=pa.int64()))
    canonical = strict_cast_market_table(externally_unsorted, spec=DAILY_BAR_SPEC)
    assert canonical.column("symbol").to_pylist() == ["000001.SZ", "600000.SH"]


def test_nullable_pit_availability_round_trips_without_fabrication() -> None:
    unavailable = bar(pit=pit(time(15), available=False))

    table = market_records_to_arrow_table((unavailable,), spec=DAILY_BAR_SPEC)

    assert table.to_pylist()[0]["pit"]["available_at"] is None
    assert market_table_to_records(table, spec=DAILY_BAR_SPEC) == (unavailable,)


def test_daily_indicator_all_nullable_metrics_round_trip_without_fill_values() -> None:
    all_null = DailyIndicatorRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        pit=pit(time(15)),
    )

    table = market_records_to_arrow_table((all_null,), spec=DAILY_INDICATOR_SPEC)
    row = table.to_pylist()[0]

    assert all(row[field_name] is None for field_name in table.column_names[5:-1])
    assert market_table_to_records(table, spec=DAILY_INDICATOR_SPEC) == (all_null,)


def test_daily_indicator_decimal_scale_and_share_width_fail_closed() -> None:
    excessive_decimal_scale = indicator(turnover_rate_pct=Decimal("1.1234567890123"))
    excessive_share_width = indicator(
        total_shares=2**63,
        circulating_shares=None,
        free_float_shares=None,
    )

    with pytest.raises(MarketStorageError, match=r"conform|Rescaling"):
        market_records_to_arrow_table(
            (excessive_decimal_scale,),
            spec=DAILY_INDICATOR_SPEC,
        )
    with pytest.raises(MarketStorageError, match=r"conform|too large|overflow"):
        market_records_to_arrow_table(
            (excessive_share_width,),
            spec=DAILY_INDICATOR_SPEC,
        )


def test_daily_indicator_primary_key_includes_provider_and_rejects_duplicates() -> None:
    record = indicator()

    assert market_record_to_arrow_row(record)["provider"] == "fixture"
    with pytest.raises(MarketStorageError, match="duplicate canonical market primary key"):
        market_records_to_arrow_table((record, record), spec=DAILY_INDICATOR_SPEC)


def test_decimal_scale_overflow_is_rejected_instead_of_rounded() -> None:
    excessive_scale = bar(open=Decimal("10.1234567"))

    with pytest.raises(MarketStorageError, match=r"conform|Rescaling"):
        market_records_to_arrow_table((excessive_scale,), spec=DAILY_BAR_SPEC)


def test_strict_cast_rejects_extra_reordered_and_wrong_typed_columns() -> None:
    table = market_records_to_arrow_table((bar(),), spec=DAILY_BAR_SPEC)
    extra = table.append_column("ts_code", pa.array(["600000.SH"]))
    reordered = table.select(list(reversed(table.column_names)))
    wrong_type = table.set_column(
        table.column_names.index("volume_shares"),
        "volume_shares",
        pa.array(["1000000"], type=pa.string()),
    )

    for drifted in (extra, reordered):
        with pytest.raises(MarketStorageError, match="columns/order"):
            strict_cast_market_table(drifted, spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketStorageError, match="has type string"):
        strict_cast_market_table(wrong_type, spec=DAILY_BAR_SPEC)


def test_strict_cast_rejects_nulls_invalid_enums_and_conflicting_metadata() -> None:
    table = market_records_to_arrow_table((bar(),), spec=DAILY_BAR_SPEC)
    null_provider = table.set_column(
        table.column_names.index("provider"),
        DAILY_BAR_SPEC.arrow_schema.field("provider"),
        pa.array([None], type=pa.string()),
    )
    invalid_exchange = table.set_column(
        table.column_names.index("exchange"),
        DAILY_BAR_SPEC.arrow_schema.field("exchange"),
        pa.array(["NYSE"], type=pa.string()),
    )
    conflicting_metadata = table.replace_schema_metadata({b"canonical_schema": b"daily_bar.v2"})
    missing_schema_metadata = table.replace_schema_metadata(None)
    open_index = table.column_names.index("open")
    open_field = DAILY_BAR_SPEC.arrow_schema.field("open")
    missing_unit_metadata = table.set_column(
        open_index,
        pa.field("open", open_field.type, nullable=False),
        table.column(open_index),
    )

    with pytest.raises(MarketStorageError, match="non-nullable"):
        strict_cast_market_table(null_provider, spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketStorageError, match="canonical daily_bar contract"):
        strict_cast_market_table(invalid_exchange, spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketStorageError, match="metadata does not exactly match"):
        strict_cast_market_table(conflicting_metadata, spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketStorageError, match="schema metadata does not exactly match"):
        strict_cast_market_table(missing_schema_metadata, spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketStorageError, match="column 'open' metadata"):
        strict_cast_market_table(missing_unit_metadata, spec=DAILY_BAR_SPEC)


def test_strict_cast_rejects_invalid_schema_constant_and_suspension_enum() -> None:
    bar_table = market_records_to_arrow_table((bar(),), spec=DAILY_BAR_SPEC)
    wrong_schema_version = bar_table.set_column(
        0,
        DAILY_BAR_SPEC.arrow_schema.field("schema_version"),
        pa.array(["daily_bar.v2"], type=pa.string()),
    )
    suspension_table = market_records_to_arrow_table((suspension(),), spec=SUSPENSION_SPEC)
    wrong_state = suspension_table.set_column(
        suspension_table.column_names.index("state"),
        SUSPENSION_SPEC.arrow_schema.field("state"),
        pa.array(["provider_native_S"], type=pa.string()),
    )

    with pytest.raises(MarketStorageError, match="canonical daily_bar contract"):
        strict_cast_market_table(wrong_schema_version, spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketStorageError, match="canonical suspension contract"):
        strict_cast_market_table(wrong_state, spec=SUSPENSION_SPEC)


def test_nested_required_pit_timestamp_cannot_be_null() -> None:
    table = market_records_to_arrow_table((bar(),), spec=DAILY_BAR_SPEC)
    pit_type = DAILY_BAR_SPEC.arrow_schema.field("pit").type
    pit_row = table.to_pylist()[0]["pit"]
    pit_row["event_time"] = None
    invalid_pit = pa.array([pit_row], type=pit_type)
    drifted = table.set_column(
        table.column_names.index("pit"),
        DAILY_BAR_SPEC.arrow_schema.field("pit"),
        invalid_pit,
    )

    with pytest.raises(MarketStorageError, match=r"pit.event_time.*non-nullable"):
        strict_cast_market_table(drifted, spec=DAILY_BAR_SPEC)


def test_canonical_content_hash_is_order_and_chunk_layout_independent() -> None:
    shanghai = bar()
    shenzhen = bar(
        symbol="000001.SZ",
        exchange=Exchange.SZSE,
        pit=pit(time(15), provider="fixture"),
    )
    canonical = market_records_to_arrow_table(
        (shenzhen, shanghai),
        spec=DAILY_BAR_SPEC,
    )
    unsorted_chunked = pa.concat_tables(
        (
            market_records_to_arrow_table((shanghai,), spec=DAILY_BAR_SPEC),
            market_records_to_arrow_table((shenzhen,), spec=DAILY_BAR_SPEC),
        )
    )

    assert canonical.num_columns == unsorted_chunked.num_columns
    assert unsorted_chunked.column("symbol").num_chunks == 2
    assert canonical_market_table_content_hash(
        canonical,
        spec=DAILY_BAR_SPEC,
    ) == canonical_market_table_content_hash(
        unsorted_chunked,
        spec=DAILY_BAR_SPEC,
    )


def test_canonical_content_hash_binds_values_nulls_and_pit_lineage() -> None:
    baseline = market_records_to_arrow_table((bar(),), spec=DAILY_BAR_SPEC)
    changed_amount = market_records_to_arrow_table(
        (bar(amount_cny=Decimal("10500000.25")),),
        spec=DAILY_BAR_SPEC,
    )
    changed_pit = market_records_to_arrow_table(
        (bar(pit=pit(time(15)).model_copy(update={"revision_id": "revision-2"})),),
        spec=DAILY_BAR_SPEC,
    )
    populated_indicator = market_records_to_arrow_table(
        (indicator(),),
        spec=DAILY_INDICATOR_SPEC,
    )
    null_indicator = market_records_to_arrow_table(
        (
            indicator(
                turnover_rate_pct=None,
                free_float_turnover_rate_pct=None,
                volume_ratio=None,
                total_market_cap_cny=None,
                circulating_market_cap_cny=None,
                total_shares=None,
                circulating_shares=None,
                free_float_shares=None,
                pe_ttm=None,
                pb=None,
                ps_ttm=None,
                dividend_yield_ttm_pct=None,
            ),
        ),
        spec=DAILY_INDICATOR_SPEC,
    )

    baseline_hash = canonical_market_table_content_hash(
        baseline,
        spec=DAILY_BAR_SPEC,
    )
    assert baseline_hash != canonical_market_table_content_hash(
        changed_amount,
        spec=DAILY_BAR_SPEC,
    )
    assert baseline_hash != canonical_market_table_content_hash(
        changed_pit,
        spec=DAILY_BAR_SPEC,
    )
    assert canonical_market_table_content_hash(
        populated_indicator,
        spec=DAILY_INDICATOR_SPEC,
    ) != canonical_market_table_content_hash(
        null_indicator,
        spec=DAILY_INDICATOR_SPEC,
    )


def test_canonical_content_hash_supports_empty_table_and_has_golden_vectors() -> None:
    empty = market_records_to_arrow_table((), spec=DAILY_BAR_SPEC)
    one_row = market_records_to_arrow_table((bar(),), spec=DAILY_BAR_SPEC)

    assert canonical_market_table_content_hash(empty, spec=DAILY_BAR_SPEC) == (
        "37dc048e3de9945ba3373c55d1ce50a0ef5990710054442c36749ecf61e85711"
    )
    assert canonical_market_table_content_hash(one_row, spec=DAILY_BAR_SPEC) == (
        "80a837d8bb3e3de0dccbe125c995294e5cd471b0110971d639ca0eadcf34389d"
    )


def test_canonical_content_hash_reuses_the_strict_arrow_boundary() -> None:
    table = market_records_to_arrow_table((bar(),), spec=DAILY_BAR_SPEC)
    metadata_drift = table.replace_schema_metadata({b"canonical_schema": b"daily_bar.v2"})

    with pytest.raises(MarketStorageError, match="metadata does not exactly match"):
        canonical_market_table_content_hash(metadata_drift, spec=DAILY_BAR_SPEC)
    invalid_spec: Any = None
    with pytest.raises(TypeError, match="MarketDatasetSpec"):
        canonical_market_table_content_hash(table, spec=invalid_spec)


def test_strict_boundary_rejects_values_that_only_become_canonical_after_model_parsing() -> None:
    table = market_records_to_arrow_table((suspension(),), spec=SUSPENSION_SPEC)
    reason_index = table.column_names.index("suspension_reason")
    noncanonical = table.set_column(
        reason_index,
        SUSPENSION_SPEC.arrow_schema.field("suspension_reason"),
        pa.array(["  material announcement  "], type=pa.string()),
    )

    with pytest.raises(MarketStorageError, match="not in canonical suspension storage form"):
        strict_cast_market_table(noncanonical, spec=SUSPENSION_SPEC)
    with pytest.raises(MarketStorageError, match="not in canonical suspension storage form"):
        canonical_market_table_content_hash(noncanonical, spec=SUSPENSION_SPEC)


def test_content_hash_rejects_unregistered_schema_variants() -> None:
    fields = list(DAILY_BAR_SPEC.arrow_schema)
    open_index = DAILY_BAR_SPEC.arrow_schema.names.index("open")
    open_field = fields[open_index]
    fields[open_index] = pa.field(
        open_field.name,
        pa.decimal128(21, 6),
        nullable=open_field.nullable,
        metadata=open_field.metadata,
    )
    widened_schema = pa.schema(fields, metadata=DAILY_BAR_SPEC.arrow_schema.metadata)
    unregistered = MarketDatasetSpec(
        dataset=DAILY_BAR_SPEC.dataset,
        table=DAILY_BAR_SPEC.table,
        schema_version=DAILY_BAR_SPEC.schema_version,
        writer_version=DAILY_BAR_SPEC.writer_version,
        arrow_schema=widened_schema,
        record_type=DailyBarRecord,
        primary_key=DAILY_BAR_SPEC.primary_key,
        sort_key=DAILY_BAR_SPEC.sort_key,
        date_column=DAILY_BAR_SPEC.date_column,
    )
    empty = pa.Table.from_pylist([], schema=widened_schema)

    with pytest.raises(MarketStorageError, match="registered canonical"):
        canonical_market_table_content_hash(empty, spec=unregistered)


@pytest.mark.parametrize(
    ("record", "spec", "expected_hash"),
    [
        (bar(), DAILY_BAR_SPEC, "80a837d8bb3e3de0dccbe125c995294e5cd471b0110971d639ca0eadcf34389d"),
        (
            indicator(),
            DAILY_INDICATOR_SPEC,
            "42af6a75cadff05180480f87174f3255ae4ab40b262a938f3a513159e31379d1",
        ),
        (
            factor(),
            ADJUSTMENT_FACTOR_SPEC,
            "bfd7327f3428252597285bfb0549af733663aff87240d20bf176b9bf852952c5",
        ),
        (
            suspension(),
            SUSPENSION_SPEC,
            "818f8f4c75cd08de3d39d2f7253d696c6ea03fbafdd9c98564a0080a3e642d9a",
        ),
    ],
)
def test_each_registered_market_schema_has_a_logical_hash_golden_vector(
    record: DailyBarRecord | DailyIndicatorRecord | AdjustmentFactorRecord | SuspensionRecord,
    spec: MarketDatasetSpec,
    expected_hash: str,
) -> None:
    table = market_records_to_arrow_table((record,), spec=spec)

    assert canonical_market_table_content_hash(table, spec=spec) == expected_hash


def test_empty_content_hashes_are_domain_separated_across_registered_datasets() -> None:
    specs = (
        DAILY_BAR_SPEC,
        DAILY_INDICATOR_SPEC,
        ADJUSTMENT_FACTOR_SPEC,
        SUSPENSION_SPEC,
    )

    hashes = {
        canonical_market_table_content_hash(
            market_records_to_arrow_table((), spec=spec),
            spec=spec,
        )
        for spec in specs
    }

    assert len(hashes) == len(specs)
