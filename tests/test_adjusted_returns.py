from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.market_data import AdjustmentFactorRecord, DailyBarRecord
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.features.adjusted_returns import (
    ADJUSTED_DAILY_RETURN_POLICY_VERSION,
    ADJUSTED_DAILY_RETURN_SCHEMA,
    ADJUSTED_DAILY_RETURN_SCHEMA_VERSION,
    AdjustedDailyReturnBatch,
    AdjustedDailyReturnError,
    AdjustedDailyReturnIntegrityError,
    AdjustedReturnStatus,
    derive_factor_adjusted_daily_returns,
)
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    market_records_to_arrow_table,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
DECISION_TIME = datetime(2026, 9, 9, 9, tzinfo=UTC)
SYMBOL = "600000.SH"


@dataclass(frozen=True, slots=True)
class _FakeAttestation:
    dataset: DatasetName
    canonical_schema_fingerprint: str
    commit_created_at: datetime
    decision_time: datetime
    projected_row_count: int
    effective_quality_status: QualityStatus


class _FakeCatalog:
    def __init__(
        self,
        *,
        decision_time: datetime,
        tables: Mapping[DatasetName, pa.Table],
        qualities: Mapping[DatasetName, QualityStatus] | None = None,
    ) -> None:
        self._decision_time = decision_time
        self._tables = dict(tables)
        quality_by_dataset = dict(qualities or {})
        self._attestations = {
            dataset: _FakeAttestation(
                dataset=dataset,
                canonical_schema_fingerprint=_schema_fingerprint(dataset),
                commit_created_at=decision_time - timedelta(hours=1),
                decision_time=decision_time,
                projected_row_count=table.num_rows,
                effective_quality_status=quality_by_dataset.get(
                    dataset,
                    QualityStatus.GREEN,
                ),
            )
            for dataset, table in self._tables.items()
        }

    @property
    def decision_time(self) -> datetime:
        return self._decision_time

    def attestation(self, dataset: DatasetName) -> _FakeAttestation:
        return self._attestations[dataset]

    def table_arrow(self, dataset: DatasetName) -> pa.Table:
        return self._tables[dataset]

    def view_name(self, dataset: DatasetName) -> str:
        if dataset not in self._tables:
            raise KeyError(dataset)
        return {
            DatasetName.DAILY_BAR: "market_daily_bar",
            DatasetName.ADJUSTMENT_FACTOR: "market_adjustment_factor",
        }[dataset]


def _schema_fingerprint(dataset: DatasetName) -> str:
    return {
        DatasetName.DAILY_BAR: DAILY_BAR_SPEC.schema_fingerprint,
        DatasetName.ADJUSTMENT_FACTOR: ADJUSTMENT_FACTOR_SPEC.schema_fingerprint,
    }[dataset]


def _exchange(symbol: str) -> Exchange:
    if symbol.endswith(".SH"):
        return Exchange.SSE
    if symbol.endswith(".SZ"):
        return Exchange.SZSE
    return Exchange.BSE


def _pit(
    trade_date: date,
    *,
    dataset: DatasetName,
    provider: str = "tushare",
    available_at: datetime | None = None,
    observed_at: datetime | None = None,
    ingested_at: datetime | None = None,
    run_id: str | None = None,
) -> PITMetadata:
    local_event_time = datetime.combine(
        trade_date,
        time(15) if dataset is DatasetName.DAILY_BAR else time(),
        tzinfo=SHANGHAI,
    )
    event_time = local_event_time.astimezone(UTC)
    resolved_available_at = available_at or event_time + timedelta(minutes=1)
    resolved_observed_at = observed_at or resolved_available_at + timedelta(minutes=1)
    resolved_ingested_at = ingested_at or resolved_observed_at + timedelta(minutes=1)
    return PITMetadata(
        event_time=event_time,
        available_at=resolved_available_at,
        observed_at=resolved_observed_at,
        ingested_at=resolved_ingested_at,
        provider=provider,
        source_record_id=f"{provider}-{dataset.value}-{trade_date.isoformat()}",
        source_updated_at=None,
        revision_id=None,
        ingestion_run_id=(
            run_id or f"run-{provider}-{dataset.value}-{trade_date.strftime('%Y%m%d')}"
        ),
    )


def _bar(
    trade_date: date,
    close: str | Decimal,
    *,
    symbol: str = SYMBOL,
    pre_close: str | Decimal | None = None,
    provider: str = "tushare",
    pit: PITMetadata | None = None,
) -> DailyBarRecord:
    close_value = Decimal(close)
    pre_close_value = close_value if pre_close is None else Decimal(pre_close)
    return DailyBarRecord(
        symbol=symbol,
        exchange=_exchange(symbol),
        trade_date=trade_date,
        open=close_value,
        high=close_value,
        low=close_value,
        close=close_value,
        pre_close=pre_close_value,
        volume_shares=100,
        amount_cny=close_value * 100,
        pit=pit
        or _pit(
            trade_date,
            dataset=DatasetName.DAILY_BAR,
            provider=provider,
        ),
    )


def _factor(
    trade_date: date,
    value: str | Decimal,
    *,
    symbol: str = SYMBOL,
    provider: str = "tushare",
    pit: PITMetadata | None = None,
) -> AdjustmentFactorRecord:
    return AdjustmentFactorRecord(
        symbol=symbol,
        exchange=_exchange(symbol),
        trade_date=trade_date,
        adjustment_factor=Decimal(value),
        pit=pit
        or _pit(
            trade_date,
            dataset=DatasetName.ADJUSTMENT_FACTOR,
            provider=provider,
        ),
    )


def _catalog(
    bars: Sequence[DailyBarRecord],
    factors: Sequence[AdjustmentFactorRecord],
    *,
    decision_time: datetime = DECISION_TIME,
    qualities: Mapping[DatasetName, QualityStatus] | None = None,
) -> _FakeCatalog:
    return _catalog_from_tables(
        market_records_to_arrow_table(bars, spec=DAILY_BAR_SPEC),
        market_records_to_arrow_table(factors, spec=ADJUSTMENT_FACTOR_SPEC),
        decision_time=decision_time,
        qualities=qualities,
    )


def _catalog_from_tables(
    bars: pa.Table,
    factors: pa.Table,
    *,
    decision_time: datetime = DECISION_TIME,
    qualities: Mapping[DatasetName, QualityStatus] | None = None,
) -> _FakeCatalog:
    return _FakeCatalog(
        decision_time=decision_time,
        tables={
            DatasetName.DAILY_BAR: bars,
            DatasetName.ADJUSTMENT_FACTOR: factors,
        },
        qualities=qualities,
    )


def _derive(
    catalog: _FakeCatalog,
    *,
    history_start_date: date,
    output_start_date: date,
    end_date: date,
    symbols: Sequence[str] | None = None,
) -> AdjustedDailyReturnBatch:
    return derive_factor_adjusted_daily_returns(
        catalog,
        history_start_date=history_start_date,
        output_start_date=output_start_date,
        end_date=end_date,
        symbols=symbols,
    )


@pytest.mark.parametrize(
    ("previous_close", "close", "previous_factor", "factor", "expected"),
    [
        ("10", "11", "1", "1", Decimal("0.100000000000")),
        ("10", "5", "1", "2", Decimal("0.000000000000")),
        ("10", "9", "1", "1", Decimal("-0.100000000000")),
    ],
)
def test_return_formula_uses_raw_closes_and_factor_ratio(
    previous_close: str,
    close: str,
    previous_factor: str,
    factor: str,
    expected: Decimal,
) -> None:
    previous_date = date(2026, 9, 4)
    current_date = date(2026, 9, 7)
    catalog = _catalog(
        [_bar(previous_date, previous_close), _bar(current_date, close)],
        [_factor(previous_date, previous_factor), _factor(current_date, factor)],
    )

    batch = _derive(
        catalog,
        history_start_date=previous_date,
        output_start_date=current_date,
        end_date=current_date,
    )

    assert batch.row_count == 1
    row = batch.table.to_pylist()[0]
    assert row["factor_adjusted_close_return"] == expected
    assert row["return_status"] == AdjustedReturnStatus.OK.value
    assert row["previous_trade_date"] == previous_date
    assert row["close_cny"] == Decimal(close).quantize(Decimal("0.000001"))
    assert row["previous_close_cny"] == Decimal(previous_close).quantize(Decimal("0.000001"))


def test_factor_anchor_scale_cancels_out_of_every_return() -> None:
    dates = (date(2026, 9, 3), date(2026, 9, 4), date(2026, 9, 7))
    bars = [_bar(day, close) for day, close in zip(dates, ("10", "12", "9"), strict=True)]
    base_factors = tuple(Decimal(value) for value in ("1.25", "1.50", "1.80"))
    base = _catalog(
        bars,
        [_factor(day, value) for day, value in zip(dates, base_factors, strict=True)],
    )
    rescaled = _catalog(
        bars,
        [
            _factor(day, value * Decimal("4"))
            for day, value in zip(dates, base_factors, strict=True)
        ],
    )

    base_batch = _derive(
        base,
        history_start_date=dates[0],
        output_start_date=dates[1],
        end_date=dates[-1],
    )
    rescaled_batch = _derive(
        rescaled,
        history_start_date=dates[0],
        output_start_date=dates[1],
        end_date=dates[-1],
    )

    assert base_batch.table["factor_adjusted_close_return"].to_pylist() == (
        rescaled_batch.table["factor_adjusted_close_return"].to_pylist()
    )


@pytest.mark.parametrize(
    ("current_factor", "expected"),
    [
        ("2.000000000001", Decimal("0.000000000000")),
        ("2.000000000003", Decimal("0.000000000002")),
        ("1.999999999999", Decimal("-0.000000000000")),
        ("1.999999999997", Decimal("-0.000000000002")),
    ],
)
def test_return_rounding_is_exact_decimal_half_even(
    current_factor: str,
    expected: Decimal,
) -> None:
    previous_date = date(2026, 9, 4)
    current_date = date(2026, 9, 7)
    batch = _derive(
        _catalog(
            [_bar(previous_date, "1"), _bar(current_date, "1")],
            [_factor(previous_date, "2"), _factor(current_date, current_factor)],
        ),
        history_start_date=previous_date,
        output_start_date=current_date,
        end_date=current_date,
    )

    assert batch.table["factor_adjusted_close_return"].to_pylist() == [expected]


def test_provider_pre_close_is_not_used_as_the_previous_total_return_close() -> None:
    previous_date = date(2026, 9, 4)
    current_date = date(2026, 9, 7)
    factors = [_factor(previous_date, "1"), _factor(current_date, "1")]
    ordinary = _catalog(
        [
            _bar(previous_date, "10", pre_close="9"),
            _bar(current_date, "11", pre_close="10"),
        ],
        factors,
    )
    ex_rights_reference = _catalog(
        [
            _bar(previous_date, "10", pre_close="987.654321"),
            _bar(current_date, "11", pre_close="0.000001"),
        ],
        factors,
    )

    ordinary_batch = _derive(
        ordinary,
        history_start_date=previous_date,
        output_start_date=current_date,
        end_date=current_date,
    )
    ex_rights_batch = _derive(
        ex_rights_reference,
        history_start_date=previous_date,
        output_start_date=current_date,
        end_date=current_date,
    )

    assert ordinary_batch.table.equals(ex_rights_batch.table, check_metadata=True)
    assert ordinary_batch.table["factor_adjusted_close_return"].to_pylist() == [
        Decimal("0.100000000000")
    ]


def test_lag_is_partitioned_by_symbol_and_never_crosses_securities() -> None:
    previous_date = date(2026, 9, 4)
    current_date = date(2026, 9, 7)
    second_symbol = "000001.SZ"
    batch = _derive(
        _catalog(
            [
                _bar(current_date, "50", symbol=second_symbol),
                _bar(previous_date, "10", symbol=SYMBOL),
                _bar(current_date, "11", symbol=SYMBOL),
                _bar(previous_date, "100", symbol=second_symbol),
            ],
            [
                _factor(current_date, "1", symbol=second_symbol),
                _factor(previous_date, "1", symbol=SYMBOL),
                _factor(current_date, "1", symbol=SYMBOL),
                _factor(previous_date, "1", symbol=second_symbol),
            ],
        ),
        history_start_date=previous_date,
        output_start_date=current_date,
        end_date=current_date,
        symbols=(SYMBOL, second_symbol),
    )

    rows = {row["symbol"]: row for row in batch.table.to_pylist()}
    assert rows[SYMBOL]["previous_close_cny"] == Decimal("10.000000")
    assert rows[SYMBOL]["factor_adjusted_close_return"] == Decimal("0.100000000000")
    assert rows[second_symbol]["previous_close_cny"] == Decimal("100.000000")
    assert rows[second_symbol]["factor_adjusted_close_return"] == Decimal("-0.500000000000")


def test_history_lookback_serves_output_start_without_leaking_history_rows() -> None:
    previous_date = date(2026, 9, 4)
    output_date = date(2026, 9, 7)
    batch = _derive(
        _catalog(
            [_bar(previous_date, "10"), _bar(output_date, "11")],
            [_factor(previous_date, "1"), _factor(output_date, "1")],
        ),
        history_start_date=previous_date,
        output_start_date=output_date,
        end_date=output_date,
    )

    assert batch.history_start_date == previous_date
    assert batch.output_start_date == output_date
    assert batch.table["trade_date"].to_pylist() == [output_date]
    assert batch.table["previous_trade_date"].to_pylist() == [previous_date]
    assert batch.table["return_status"].to_pylist() == [AdjustedReturnStatus.OK.value]


def test_first_input_bar_has_explicit_null_predecessor_and_reason() -> None:
    only_date = date(2026, 9, 7)
    batch = _derive(
        _catalog([_bar(only_date, "10")], [_factor(only_date, "1")]),
        history_start_date=only_date,
        output_start_date=only_date,
        end_date=only_date,
    )

    assert batch.row_count == 1
    row = batch.table.to_pylist()[0]
    assert row["previous_trade_date"] is None
    assert row["previous_close_cny"] is None
    assert row["previous_adjustment_factor"] is None
    assert row["factor_adjusted_close_return"] is None
    assert row["return_status"] == AdjustedReturnStatus.NO_PREVIOUS_INPUT_BAR.value


def test_previous_trade_date_uses_previous_observation_across_market_gap() -> None:
    friday = date(2026, 9, 4)
    tuesday = date(2026, 9, 8)
    batch = _derive(
        _catalog(
            [_bar(friday, "10"), _bar(tuesday, "10.5")],
            [_factor(friday, "1"), _factor(tuesday, "1")],
        ),
        history_start_date=friday,
        output_start_date=tuesday,
        end_date=tuesday,
    )

    row = batch.table.to_pylist()[0]
    assert row["previous_trade_date"] == friday
    assert row["factor_adjusted_close_return"] == Decimal("0.050000000000")


def test_any_history_bar_without_a_factor_rejects_the_whole_batch() -> None:
    previous_date = date(2026, 9, 4)
    output_date = date(2026, 9, 7)
    catalog = _catalog(
        [_bar(previous_date, "10"), _bar(output_date, "11")],
        [_factor(output_date, "1")],
    )

    with pytest.raises(AdjustedDailyReturnIntegrityError, match=r"factor|adjustment"):
        _derive(
            catalog,
            history_start_date=previous_date,
            output_start_date=output_date,
            end_date=output_date,
        )


def test_unmatched_early_history_bar_fails_even_when_it_cannot_be_output_lag() -> None:
    dates = (date(2026, 9, 3), date(2026, 9, 4), date(2026, 9, 7))
    catalog = _catalog(
        [_bar(day, str(10 + index)) for index, day in enumerate(dates)],
        [_factor(dates[1], "1"), _factor(dates[2], "1")],
    )

    with pytest.raises(AdjustedDailyReturnIntegrityError, match=r"factor|adjustment"):
        _derive(
            catalog,
            history_start_date=dates[0],
            output_start_date=dates[2],
            end_date=dates[2],
        )


def test_factor_without_a_matching_bar_is_allowed_and_cannot_become_a_lag() -> None:
    friday = date(2026, 9, 4)
    monday = date(2026, 9, 7)
    tuesday = date(2026, 9, 8)
    batch = _derive(
        _catalog(
            [_bar(friday, "10"), _bar(tuesday, "11")],
            [
                _factor(friday, "1"),
                _factor(monday, "99"),
                _factor(tuesday, "1"),
            ],
        ),
        history_start_date=friday,
        output_start_date=tuesday,
        end_date=tuesday,
    )

    row = batch.table.to_pylist()[0]
    assert row["previous_trade_date"] == friday
    assert row["previous_adjustment_factor"] == Decimal("1.000000000000")
    assert row["factor_adjusted_close_return"] == Decimal("0.100000000000")


def test_output_pit_timestamps_are_maxima_of_all_current_and_lagged_inputs() -> None:
    previous_date = date(2026, 9, 4)
    current_date = date(2026, 9, 7)
    previous_bar_pit = _pit(
        previous_date,
        dataset=DatasetName.DAILY_BAR,
        available_at=datetime(2026, 9, 7, 8, 10, tzinfo=UTC),
        observed_at=datetime(2026, 9, 7, 8, 20, tzinfo=UTC),
        ingested_at=datetime(2026, 9, 7, 8, 21, tzinfo=UTC),
    )
    previous_factor_pit = _pit(
        previous_date,
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        available_at=datetime(2026, 9, 7, 8, 30, tzinfo=UTC),
        observed_at=datetime(2026, 9, 7, 8, 31, tzinfo=UTC),
        ingested_at=datetime(2026, 9, 7, 8, 32, tzinfo=UTC),
    )
    current_bar_pit = _pit(
        current_date,
        dataset=DatasetName.DAILY_BAR,
        available_at=datetime(2026, 9, 7, 7, 1, tzinfo=UTC),
        observed_at=datetime(2026, 9, 7, 8, 40, tzinfo=UTC),
        ingested_at=datetime(2026, 9, 7, 8, 41, tzinfo=UTC),
    )
    current_factor_pit = _pit(
        current_date,
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        available_at=datetime(2026, 9, 7, 7, 2, tzinfo=UTC),
        observed_at=datetime(2026, 9, 7, 7, 3, tzinfo=UTC),
        ingested_at=datetime(2026, 9, 7, 8, 50, tzinfo=UTC),
    )
    batch = _derive(
        _catalog(
            [
                _bar(previous_date, "10", pit=previous_bar_pit),
                _bar(current_date, "11", pit=current_bar_pit),
            ],
            [
                _factor(previous_date, "1", pit=previous_factor_pit),
                _factor(current_date, "1", pit=current_factor_pit),
            ],
        ),
        history_start_date=previous_date,
        output_start_date=current_date,
        end_date=current_date,
    )

    row = batch.table.to_pylist()[0]
    assert row["event_time"] == current_bar_pit.event_time
    assert row["available_at"] == previous_factor_pit.available_at
    assert row["observed_at"] == current_bar_pit.observed_at
    assert row["ingested_at"] == current_factor_pit.ingested_at
    for field_name in ("event_time", "available_at", "observed_at", "ingested_at"):
        assert row[field_name].tzinfo is not None
        assert row[field_name].utcoffset() == timedelta(0)


def test_first_row_pit_uses_maxima_of_current_price_and_factor_only() -> None:
    trade_date = date(2026, 9, 7)
    bar_pit = _pit(
        trade_date,
        dataset=DatasetName.DAILY_BAR,
        available_at=datetime(2026, 9, 7, 7, 1, tzinfo=UTC),
        observed_at=datetime(2026, 9, 7, 8, 30, tzinfo=UTC),
        ingested_at=datetime(2026, 9, 7, 8, 31, tzinfo=UTC),
    )
    factor_pit = _pit(
        trade_date,
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        available_at=datetime(2026, 9, 7, 8, 10, tzinfo=UTC),
        observed_at=datetime(2026, 9, 7, 8, 11, tzinfo=UTC),
        ingested_at=datetime(2026, 9, 7, 8, 40, tzinfo=UTC),
    )
    batch = _derive(
        _catalog(
            [_bar(trade_date, "10", pit=bar_pit)],
            [_factor(trade_date, "1", pit=factor_pit)],
        ),
        history_start_date=trade_date,
        output_start_date=trade_date,
        end_date=trade_date,
    )

    row = batch.table.to_pylist()[0]
    assert row["return_status"] == AdjustedReturnStatus.NO_PREVIOUS_INPUT_BAR.value
    assert row["event_time"] == bar_pit.event_time
    assert row["available_at"] == factor_pit.available_at
    assert row["observed_at"] == bar_pit.observed_at
    assert row["ingested_at"] == factor_pit.ingested_at


@pytest.mark.parametrize(
    ("bar_quality", "factor_quality", "expected"),
    [
        (QualityStatus.GREEN, QualityStatus.GREEN, QualityStatus.GREEN),
        (QualityStatus.AMBER, QualityStatus.GREEN, QualityStatus.AMBER),
        (QualityStatus.GREEN, QualityStatus.AMBER, QualityStatus.AMBER),
        (QualityStatus.AMBER, QualityStatus.AMBER, QualityStatus.AMBER),
    ],
)
def test_batch_preserves_worst_input_quality_and_exact_attestations(
    bar_quality: QualityStatus,
    factor_quality: QualityStatus,
    expected: QualityStatus,
) -> None:
    trade_date = date(2026, 9, 7)
    catalog = _catalog(
        [_bar(trade_date, "10")],
        [_factor(trade_date, "1")],
        qualities={
            DatasetName.DAILY_BAR: bar_quality,
            DatasetName.ADJUSTMENT_FACTOR: factor_quality,
        },
    )

    batch = _derive(
        catalog,
        history_start_date=trade_date,
        output_start_date=trade_date,
        end_date=trade_date,
    )

    assert batch.quality_status is expected
    assert batch.daily_bar_attestation is catalog.attestation(DatasetName.DAILY_BAR)
    assert batch.adjustment_factor_attestation is catalog.attestation(DatasetName.ADJUSTMENT_FACTOR)


@pytest.mark.parametrize("red_dataset", [DatasetName.DAILY_BAR, DatasetName.ADJUSTMENT_FACTOR])
def test_red_upstream_quality_is_never_accepted(red_dataset: DatasetName) -> None:
    trade_date = date(2026, 9, 7)
    catalog = _catalog(
        [_bar(trade_date, "10")],
        [_factor(trade_date, "1")],
        qualities={red_dataset: QualityStatus.RED},
    )

    with pytest.raises(AdjustedDailyReturnIntegrityError):
        _derive(
            catalog,
            history_start_date=trade_date,
            output_start_date=trade_date,
            end_date=trade_date,
        )


def test_empty_scope_retains_exact_versioned_arrow_schema() -> None:
    trade_date = date(2026, 9, 7)
    batch = _derive(
        _catalog([_bar(trade_date, "10")], [_factor(trade_date, "1")]),
        history_start_date=trade_date,
        output_start_date=trade_date,
        end_date=trade_date,
        symbols=(),
    )

    assert batch.row_count == 0
    assert batch.policy_version == ADJUSTED_DAILY_RETURN_POLICY_VERSION
    assert batch.symbols == ()
    assert batch.table.schema.equals(
        ADJUSTED_DAILY_RETURN_SCHEMA,
        check_metadata=True,
    )
    assert batch.table.schema.names == [
        "schema_version",
        "symbol",
        "exchange",
        "trade_date",
        "previous_trade_date",
        "price_provider",
        "factor_provider",
        "close_cny",
        "previous_close_cny",
        "adjustment_factor",
        "previous_adjustment_factor",
        "factor_adjusted_close_return",
        "return_status",
        "event_time",
        "available_at",
        "observed_at",
        "ingested_at",
    ]
    assert [field.type for field in batch.table.schema] == [
        pa.string(),
        pa.string(),
        pa.string(),
        pa.date32(),
        pa.date32(),
        pa.string(),
        pa.string(),
        pa.decimal128(20, 6),
        pa.decimal128(20, 6),
        pa.decimal128(24, 12),
        pa.decimal128(24, 12),
        pa.decimal128(24, 12),
        pa.string(),
        pa.timestamp("us", tz="UTC"),
        pa.timestamp("us", tz="UTC"),
        pa.timestamp("us", tz="UTC"),
        pa.timestamp("us", tz="UTC"),
    ]
    assert [field.nullable for field in batch.table.schema] == [
        False,
        False,
        False,
        False,
        True,
        False,
        False,
        False,
        True,
        False,
        True,
        True,
        False,
        False,
        False,
        False,
        False,
    ]
    assert batch.table.schema.metadata == {
        b"schema_version": b"factor_adjusted_daily_return.v1",
        b"policy_version": b"tushare-adj-factor-ratio.v1",
        b"formula": b"(close_t*factor_t)/(close_t_minus_1*factor_t_minus_1)-1",
        b"rounding": b"1e-12_round_half_even",
        b"semantics": b"tushare_factor_adjusted_close_to_close_not_execution_price",
    }


@pytest.mark.parametrize(
    ("history_start", "output_start", "end"),
    [
        (date(2026, 9, 8), date(2026, 9, 7), date(2026, 9, 8)),
        (date(2026, 9, 7), date(2026, 9, 9), date(2026, 9, 8)),
        (date(2026, 9, 7), date(2026, 9, 8), date(2026, 9, 10)),
    ],
)
def test_invalid_or_future_ranges_fail_before_calculation(
    history_start: date,
    output_start: date,
    end: date,
) -> None:
    trade_date = date(2026, 9, 7)
    catalog = _catalog([_bar(trade_date, "10")], [_factor(trade_date, "1")])

    with pytest.raises(AdjustedDailyReturnError):
        _derive(
            catalog,
            history_start_date=history_start,
            output_start_date=output_start,
            end_date=end,
        )


@pytest.mark.parametrize("symbols", [(SYMBOL, SYMBOL), ("600000.XSHG",), "600000.SH"])
def test_invalid_symbol_scopes_are_wrapped_as_domain_errors(symbols: Any) -> None:
    trade_date = date(2026, 9, 7)
    catalog = _catalog([_bar(trade_date, "10")], [_factor(trade_date, "1")])

    with pytest.raises(AdjustedDailyReturnError):
        derive_factor_adjusted_daily_returns(
            catalog,
            history_start_date=trade_date,
            output_start_date=trade_date,
            end_date=trade_date,
            symbols=symbols,
        )


def test_one_shot_symbol_iterable_is_materialized_once_for_both_inputs() -> None:
    trade_date = date(2026, 9, 7)
    catalog = _catalog([_bar(trade_date, "10")], [_factor(trade_date, "1")])
    one_shot_symbols = (symbol for symbol in (SYMBOL,))

    batch = derive_factor_adjusted_daily_returns(
        catalog,
        history_start_date=trade_date,
        output_start_date=trade_date,
        end_date=trade_date,
        symbols=one_shot_symbols,
    )

    assert batch.symbols == (SYMBOL,)
    assert batch.table["symbol"].to_pylist() == [SYMBOL]


def test_return_decimal_boundary_is_accepted_but_overflow_rejects_whole_batch() -> None:
    previous_date = date(2026, 9, 4)
    current_date = date(2026, 9, 7)
    bars = [_bar(previous_date, "1"), _bar(current_date, "1")]
    boundary = _derive(
        _catalog(
            bars,
            [_factor(previous_date, "0.000000000001"), _factor(current_date, "1")],
        ),
        history_start_date=previous_date,
        output_start_date=current_date,
        end_date=current_date,
    )

    assert boundary.table["factor_adjusted_close_return"].to_pylist() == [
        Decimal("999999999999.000000000000")
    ]

    with pytest.raises(
        AdjustedDailyReturnIntegrityError,
        match=r"precision|overflow|return",
    ):
        _derive(
            _catalog(
                bars,
                [
                    _factor(previous_date, "0.000000000001"),
                    _factor(current_date, "2"),
                ],
            ),
            history_start_date=previous_date,
            output_start_date=current_date,
            end_date=current_date,
        )


@pytest.mark.parametrize("corruption", ["duplicate_bar", "duplicate_factor", "bad_schema"])
def test_duplicate_keys_and_schema_drift_fail_at_the_input_boundary(corruption: str) -> None:
    trade_date = date(2026, 9, 7)
    bars = market_records_to_arrow_table([_bar(trade_date, "10")], spec=DAILY_BAR_SPEC)
    factors = market_records_to_arrow_table(
        [_factor(trade_date, "1")],
        spec=ADJUSTMENT_FACTOR_SPEC,
    )
    if corruption == "duplicate_bar":
        bars = pa.concat_tables([bars, bars])
    elif corruption == "duplicate_factor":
        factors = pa.concat_tables([factors, factors])
    else:
        bars = bars.drop(["pre_close"])
    catalog = _catalog_from_tables(bars, factors)

    with pytest.raises(AdjustedDailyReturnIntegrityError):
        _derive(
            catalog,
            history_start_date=trade_date,
            output_start_date=trade_date,
            end_date=trade_date,
        )


@pytest.mark.parametrize(
    ("bar_providers", "factor_providers"),
    [
        (("baostock", "baostock"), ("tushare", "tushare")),
        (("tushare", "tushare"), ("baostock", "baostock")),
        (("tushare", "tushare"), ("tushare", "baostock")),
    ],
)
def test_non_tushare_primary_or_baostock_row_splice_is_rejected(
    bar_providers: tuple[str, str],
    factor_providers: tuple[str, str],
) -> None:
    dates = (date(2026, 9, 4), date(2026, 9, 7))
    catalog = _catalog(
        [
            _bar(day, "10", provider=provider)
            for day, provider in zip(dates, bar_providers, strict=True)
        ],
        [
            _factor(day, "1", provider=provider)
            for day, provider in zip(dates, factor_providers, strict=True)
        ],
    )

    with pytest.raises(AdjustedDailyReturnIntegrityError, match=r"tushare|provider"):
        _derive(
            catalog,
            history_start_date=dates[0],
            output_start_date=dates[1],
            end_date=dates[1],
        )


def test_extra_baostock_factor_cannot_hide_behind_same_date_tushare_factor() -> None:
    trade_date = date(2026, 9, 7)
    catalog = _catalog(
        [_bar(trade_date, "10")],
        [
            _factor(trade_date, "1", provider="tushare"),
            _factor(trade_date, "1", provider="baostock"),
        ],
    )

    with pytest.raises(AdjustedDailyReturnIntegrityError, match=r"tushare|provider"):
        _derive(
            catalog,
            history_start_date=trade_date,
            output_start_date=trade_date,
            end_date=trade_date,
        )


def test_batch_constructor_and_dataclass_replace_cannot_splice_trusted_evidence() -> None:
    trade_date = date(2026, 9, 7)
    batch = _derive(
        _catalog([_bar(trade_date, "10")], [_factor(trade_date, "1")]),
        history_start_date=trade_date,
        output_start_date=trade_date,
        end_date=trade_date,
    )

    with pytest.raises(AdjustedDailyReturnIntegrityError):
        AdjustedDailyReturnBatch(
            policy_version=batch.policy_version,
            decision_time=batch.decision_time,
            history_start_date=batch.history_start_date,
            output_start_date=batch.output_start_date,
            end_date=batch.end_date,
            symbols=batch.symbols,
            daily_bar_attestation=batch.daily_bar_attestation,
            adjustment_factor_attestation=batch.adjustment_factor_attestation,
            table=batch.table,
        )
    with pytest.raises(AdjustedDailyReturnIntegrityError):
        replace(batch)
    with pytest.raises(AdjustedDailyReturnIntegrityError):
        replace(batch, table=batch.table.slice(0, 0))


def test_permuted_and_chunked_inputs_produce_identical_exact_output() -> None:
    dates = (date(2026, 9, 3), date(2026, 9, 4), date(2026, 9, 7))
    symbols = ("000001.SZ", SYMBOL)
    bars = market_records_to_arrow_table(
        [
            _bar(day, str(10 + day_index + symbol_index), symbol=symbol)
            for day_index, day in enumerate(dates)
            for symbol_index, symbol in enumerate(symbols)
        ],
        spec=DAILY_BAR_SPEC,
    )
    factors = market_records_to_arrow_table(
        [
            _factor(day, str(1 + day_index / 10), symbol=symbol)
            for day_index, day in enumerate(dates)
            for symbol in symbols
        ],
        spec=ADJUSTMENT_FACTOR_SPEC,
    )
    indices = pa.array(tuple(reversed(range(bars.num_rows))), type=pa.int64())
    permuted_bars = bars.take(indices)
    permuted_factors = factors.take(indices)
    chunked_bars = pa.Table.from_batches(
        permuted_bars.to_batches(max_chunksize=1),
        schema=permuted_bars.schema,
    )
    chunked_factors = pa.Table.from_batches(
        permuted_factors.to_batches(max_chunksize=2),
        schema=permuted_factors.schema,
    )
    canonical = _derive(
        _catalog_from_tables(bars, factors),
        history_start_date=dates[0],
        output_start_date=dates[1],
        end_date=dates[-1],
        symbols=(SYMBOL, "000001.SZ"),
    )
    permuted_and_chunked = _derive(
        _catalog_from_tables(chunked_bars, chunked_factors),
        history_start_date=dates[0],
        output_start_date=dates[1],
        end_date=dates[-1],
        symbols=(SYMBOL, "000001.SZ"),
    )

    assert canonical.symbols == ("000001.SZ", SYMBOL)
    assert canonical.table.equals(permuted_and_chunked.table, check_metadata=True)
    assert canonical.table.schema.equals(
        ADJUSTED_DAILY_RETURN_SCHEMA,
        check_metadata=True,
    )
    assert set(canonical.table["schema_version"].to_pylist()) == {
        ADJUSTED_DAILY_RETURN_SCHEMA_VERSION
    }
