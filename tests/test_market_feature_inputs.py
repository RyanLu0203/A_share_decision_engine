from __future__ import annotations

import builtins
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.market_data import DailyIndicatorRecord
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.features.market_inputs import (
    MarketFeatureDependencyError,
    MarketFeatureInput,
    MarketFeatureInputError,
    load_market_feature_input,
)
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    market_records_to_arrow_table,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
DECISION_TIME = datetime(2026, 9, 4, 8, tzinfo=UTC)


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
        attestations: Mapping[DatasetName, _FakeAttestation] | None = None,
        view_names: Mapping[DatasetName, str] | None = None,
    ) -> None:
        self._decision_time = decision_time
        self._tables = dict(tables)
        self._attestations = (
            dict(attestations)
            if attestations is not None
            else {
                dataset: _attestation(dataset, table, decision_time=decision_time)
                for dataset, table in tables.items()
            }
        )
        self._view_names = dict(view_names) if view_names is not None else {
            DatasetName.DAILY_BAR: "market_daily_bar",
            DatasetName.DAILY_INDICATOR: "market_daily_indicator",
            DatasetName.ADJUSTMENT_FACTOR: "market_adjustment_factor",
            DatasetName.SUSPENSION: "market_suspension",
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
        return self._view_names[dataset]


def _attestation(
    dataset: DatasetName,
    table: pa.Table,
    *,
    decision_time: datetime = DECISION_TIME,
) -> _FakeAttestation:
    fingerprint = {
        DatasetName.DAILY_BAR: DAILY_BAR_SPEC.schema_fingerprint,
        DatasetName.DAILY_INDICATOR: DAILY_INDICATOR_SPEC.schema_fingerprint,
    }[dataset]
    return _FakeAttestation(
        dataset=dataset,
        canonical_schema_fingerprint=fingerprint,
        commit_created_at=datetime(2026, 9, 4, 7, tzinfo=UTC),
        decision_time=decision_time,
        projected_row_count=table.num_rows,
        effective_quality_status=QualityStatus.GREEN,
    )


def _pit(
    trade_date: date,
    *,
    available_at: datetime | None = None,
    run_id: str,
) -> PITMetadata:
    event_time = datetime.combine(trade_date, time(15), tzinfo=SHANGHAI)
    observed_at = event_time.astimezone(UTC) + timedelta(minutes=2)
    return PITMetadata(
        event_time=event_time,
        available_at=(
            observed_at - timedelta(minutes=1) if available_at is None else available_at
        ),
        observed_at=observed_at,
        ingested_at=observed_at + timedelta(minutes=1),
        provider="tushare",
        source_record_id=run_id,
        source_updated_at=None,
        revision_id=None,
        ingestion_run_id=run_id,
    )


def _indicator(
    symbol: str,
    trade_date: date,
    *,
    available_at: datetime | None = None,
) -> DailyIndicatorRecord:
    exchange = Exchange.SSE if symbol.endswith(".SH") else Exchange.SZSE
    return DailyIndicatorRecord(
        symbol=symbol,
        exchange=exchange,
        trade_date=trade_date,
        turnover_rate_pct=Decimal("1.250000000000"),
        free_float_turnover_rate_pct=None,
        volume_ratio=Decimal("0.750000000000"),
        total_market_cap_cny=Decimal("123456789.123456"),
        circulating_market_cap_cny=None,
        total_shares=10_000_000,
        circulating_shares=None,
        free_float_shares=None,
        pe_ttm=Decimal("12.500000000000"),
        pb=None,
        ps_ttm=None,
        dividend_yield_ttm_pct=None,
        pit=_pit(
            trade_date,
            available_at=available_at,
            run_id=f"run-{symbol}-{trade_date.isoformat()}",
        ),
    )


def _indicator_table() -> pa.Table:
    records = (
        _indicator("600000.SH", date(2026, 9, 3)),
        _indicator("000001.SZ", date(2026, 9, 2)),
        _indicator("600000.SH", date(2026, 9, 1)),
        _indicator("000001.SZ", date(2026, 9, 1)),
    )
    return market_records_to_arrow_table(records, spec=DAILY_INDICATOR_SPEC)


def test_loader_filters_deterministically_and_binds_catalog_attestation() -> None:
    table = _indicator_table()
    attestation = _attestation(DatasetName.DAILY_INDICATOR, table)
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
        attestations={DatasetName.DAILY_INDICATOR: attestation},
    )

    feature_input = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_INDICATOR,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 2),
        symbols=("600000.SH", "000001.SZ"),
    )

    assert feature_input.attestation is attestation
    assert feature_input.dataset is DatasetName.DAILY_INDICATOR
    assert feature_input.view_name == "market_daily_indicator"
    assert feature_input.decision_time == DECISION_TIME
    assert feature_input.start_date == date(2026, 9, 1)
    assert feature_input.end_date == date(2026, 9, 2)
    assert feature_input.symbols == ("000001.SZ", "600000.SH")
    assert feature_input.row_count == 3
    assert feature_input.quality_status is QualityStatus.GREEN
    assert feature_input.table.schema.equals(
        DAILY_INDICATOR_SPEC.arrow_schema,
        check_metadata=True,
    )
    assert [
        (row["trade_date"], row["symbol"])
        for row in feature_input.table.select(["trade_date", "symbol"]).to_pylist()
    ] == [
        (date(2026, 9, 1), "000001.SZ"),
        (date(2026, 9, 1), "600000.SH"),
        (date(2026, 9, 2), "000001.SZ"),
    ]
    first = feature_input.table.to_pylist()[0]
    assert first["turnover_rate_pct"] == Decimal("1.250000000000")
    assert first["free_float_turnover_rate_pct"] is None
    assert first["pit"]["available_at"].tzinfo is not None
    with pytest.raises(FrozenInstanceError):
        feature_input.start_date = date(2026, 9, 2)  # type: ignore[misc]


def test_empty_scope_retains_the_exact_registered_arrow_schema() -> None:
    table = _indicator_table()
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
    )

    feature_input = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_INDICATOR,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 3),
        symbols=(),
    )

    assert feature_input.symbols == ()
    assert feature_input.row_count == 0
    assert feature_input.table.schema.equals(
        DAILY_INDICATOR_SPEC.arrow_schema,
        check_metadata=True,
    )


@pytest.mark.parametrize(
    ("symbols", "expected"),
    [
        (("600000.SH", "600000.SH"), "duplicates"),
        (("600000",), "canonical"),
        (("600000.sh",), "canonical"),
        (("600000.US",), "canonical"),
    ],
)
def test_loader_rejects_duplicate_or_noncanonical_symbols(
    symbols: tuple[str, ...],
    expected: str,
) -> None:
    table = _indicator_table()
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
    )

    with pytest.raises(MarketFeatureInputError, match=expected):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 3),
            symbols=symbols,
        )


def test_loader_rejects_scalar_symbols_and_reversed_date_range() -> None:
    table = _indicator_table()
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
    )
    with pytest.raises(TypeError, match="iterable"):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 3),
            symbols="600000.SH",
        )
    with pytest.raises(MarketFeatureInputError, match="on or before"):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=date(2026, 9, 3),
            end_date=date(2026, 9, 1),
        )


def test_loader_rejects_unknown_and_unbound_datasets() -> None:
    table = _indicator_table()
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
    )
    with pytest.raises(MarketFeatureInputError, match="identity-registered"):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.FUNDAMENTAL_PIT,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 3),
        )
    with pytest.raises(MarketFeatureInputError, match="not bound"):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_BAR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 3),
        )


def test_loader_rejects_naive_catalog_decision_time() -> None:
    table = _indicator_table()
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME.replace(tzinfo=None),
        tables={DatasetName.DAILY_INDICATOR: table},
    )
    with pytest.raises(MarketFeatureInputError, match="timezone-aware"):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 3),
        )


def test_loader_rejects_future_date_scope_even_when_it_would_be_empty() -> None:
    table = _indicator_table()
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
    )

    with pytest.raises(MarketFeatureInputError, match="decision date"):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=date(2026, 9, 5),
            end_date=date(2026, 9, 5),
            symbols=(),
        )


@pytest.mark.parametrize(
    ("attack", "expected"),
    [
        ({"dataset": DatasetName.DAILY_BAR}, "dataset"),
        ({"canonical_schema_fingerprint": "0" * 64}, "schema"),
        ({"decision_time": DECISION_TIME + timedelta(seconds=1)}, "decision times"),
        ({"commit_created_at": DECISION_TIME + timedelta(seconds=1)}, "created after"),
        ({"projected_row_count": 999}, "row count"),
        ({"effective_quality_status": QualityStatus.RED}, "GREEN or AMBER"),
        ({"effective_quality_status": "green"}, "GREEN or AMBER"),
    ],
)
def test_loader_rejects_spliced_catalog_attestation(
    attack: dict[str, object],
    expected: str,
) -> None:
    table = _indicator_table()
    original = _attestation(DatasetName.DAILY_INDICATOR, table)
    attestation = replace(original, **attack)  # type: ignore[arg-type]
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
        attestations={DatasetName.DAILY_INDICATOR: attestation},
    )

    with pytest.raises(MarketFeatureInputError, match=expected):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 3),
        )


@pytest.mark.parametrize(
    "field_name",
    ["available_at", "observed_at", "ingested_at", "source_updated_at"],
)
def test_loader_fails_closed_on_pit_timestamps_after_catalog_decision_time(
    field_name: str,
) -> None:
    trade_date = date(2026, 9, 1)
    record = _indicator("600000.SH", trade_date)
    future = DECISION_TIME + timedelta(seconds=1)
    updates: dict[str, datetime] = {field_name: future}
    if field_name == "available_at":
        updates.update(
            observed_at=future + timedelta(seconds=1),
            ingested_at=future + timedelta(seconds=2),
        )
    elif field_name == "observed_at":
        updates["ingested_at"] = future + timedelta(seconds=1)
    record = record.model_copy(
        update={"pit": record.pit.model_copy(update=updates)}
    )
    table = market_records_to_arrow_table((record,), spec=DAILY_INDICATOR_SPEC)
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
    )

    with pytest.raises(MarketFeatureInputError, match=field_name):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=trade_date,
            end_date=trade_date,
        )


def test_loader_fails_closed_when_pit_event_time_exceeds_decision_time() -> None:
    trade_date = date(2026, 9, 1)
    decision_time = datetime(2026, 9, 1, 6, 59, tzinfo=UTC)
    table = market_records_to_arrow_table(
        (_indicator("600000.SH", trade_date),),
        spec=DAILY_INDICATOR_SPEC,
    )
    attestation = _FakeAttestation(
        dataset=DatasetName.DAILY_INDICATOR,
        canonical_schema_fingerprint=DAILY_INDICATOR_SPEC.schema_fingerprint,
        commit_created_at=datetime(2026, 9, 1, 6, tzinfo=UTC),
        decision_time=decision_time,
        projected_row_count=table.num_rows,
        effective_quality_status=QualityStatus.GREEN,
    )
    catalog = _FakeCatalog(
        decision_time=decision_time,
        tables={DatasetName.DAILY_INDICATOR: table},
        attestations={DatasetName.DAILY_INDICATOR: attestation},
    )

    with pytest.raises(MarketFeatureInputError, match="event_time"):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=trade_date,
            end_date=trade_date,
        )


def test_loader_fails_closed_when_pit_availability_is_null() -> None:
    trade_date = date(2026, 9, 1)
    record = _indicator("600000.SH", trade_date)
    record = record.model_copy(
        update={"pit": record.pit.model_copy(update={"available_at": None})}
    )
    table = market_records_to_arrow_table((record,), spec=DAILY_INDICATOR_SPEC)
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
    )

    with pytest.raises(MarketFeatureInputError, match="available_at"):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=trade_date,
            end_date=trade_date,
        )


def test_loader_rejects_schema_drift_before_filtering() -> None:
    table = _indicator_table().drop(["pb"])
    attestation = _FakeAttestation(
        dataset=DatasetName.DAILY_INDICATOR,
        canonical_schema_fingerprint=DAILY_INDICATOR_SPEC.schema_fingerprint,
        commit_created_at=datetime(2026, 9, 4, 7, tzinfo=UTC),
        decision_time=DECISION_TIME,
        projected_row_count=table.num_rows,
        effective_quality_status=QualityStatus.GREEN,
    )
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
        attestations={DatasetName.DAILY_INDICATOR: attestation},
    )

    with pytest.raises(MarketFeatureInputError, match="registered market schema"):
        load_market_feature_input(
            catalog,
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 3),
        )


def test_amber_status_is_preserved_and_public_reconstruction_is_closed() -> None:
    table = _indicator_table()
    attestation = replace(
        _attestation(DatasetName.DAILY_INDICATOR, table),
        effective_quality_status=QualityStatus.AMBER,
    )
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
        attestations={DatasetName.DAILY_INDICATOR: attestation},
    )
    feature_input = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_INDICATOR,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 2),
    )

    assert feature_input.quality_status is QualityStatus.AMBER
    original_rows = feature_input.row_count
    with pytest.raises(MarketFeatureInputError, match="must be created"):
        replace(
            feature_input,
            table=feature_input.table.slice(0, feature_input.row_count - 1),
        )
    with pytest.raises(MarketFeatureInputError, match="must be created"):
        replace(
            feature_input,
            attestation=replace(attestation, canonical_schema_fingerprint="0" * 64),
        )
    with pytest.raises(MarketFeatureInputError, match="must be created"):
        MarketFeatureInput(
            dataset=feature_input.dataset,
            view_name=feature_input.view_name,
            decision_time=feature_input.decision_time,
            start_date=feature_input.start_date,
            end_date=feature_input.end_date,
            symbols=feature_input.symbols,
            attestation=feature_input.attestation,
            table=feature_input.table,
        )
    assert feature_input.row_count == original_rows


def test_to_polars_has_a_clear_optional_dependency_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = _indicator_table()
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
    )
    feature_input = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_INDICATOR,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 3),
    )
    real_import = builtins.__import__

    def blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "polars":
            raise ModuleNotFoundError("blocked by test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    with pytest.raises(MarketFeatureDependencyError, match=r"\[etl\]"):
        feature_input.to_polars()


def test_to_polars_preserves_rows_order_null_decimal_and_timezone() -> None:
    pl = pytest.importorskip("polars")
    table = _indicator_table()
    catalog = _FakeCatalog(
        decision_time=DECISION_TIME,
        tables={DatasetName.DAILY_INDICATOR: table},
    )
    feature_input = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_INDICATOR,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 3),
    )

    frame = feature_input.to_polars()

    assert frame.columns == feature_input.table.column_names
    assert frame.to_dicts() == feature_input.table.to_pylist()
    assert frame.schema["turnover_rate_pct"] == pl.Decimal(24, 12)
    pit_type = frame.to_arrow().schema.field("pit").type
    assert isinstance(pit_type, pa.StructType)
    assert pit_type.field("available_at").type == pa.timestamp("us", tz="UTC")
