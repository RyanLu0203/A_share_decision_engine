from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.market_data import SuspensionState, validate_suspensions
from ashare_decision_engine.data.normalizers import (
    TUSHARE_SUSPENSION_COLUMNS,
    NormalizationError,
    ProviderSchemaError,
    normalize_tushare_suspensions,
)
from ashare_decision_engine.data.providers import (
    TUSHARE_SUSPENSION_FIELDS,
    ProviderError,
    ProviderErrorCategory,
    TushareAdapter,
)
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus
from ashare_decision_engine.data.security_master import Exchange

OBSERVED_AT = datetime(2026, 9, 1, 8, 30, tzinfo=UTC)
SOURCE_SCHEMA_VERSION = "tushare.suspend_d.source.v1"


class FakeTushareSuspensionClient:
    def __init__(
        self,
        payload: object,
        *,
        failure: Exception | None = None,
    ) -> None:
        self.payload = payload
        self.failure = failure
        self.suspension_calls: list[dict[str, str]] = []

    def suspend_d(
        self,
        *,
        fields: str,
        ts_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object:
        call = {"fields": fields}
        if ts_code is not None:
            call["ts_code"] = ts_code
        if trade_date is not None:
            call["trade_date"] = trade_date
        if start_date is not None:
            call["start_date"] = start_date
        if end_date is not None:
            call["end_date"] = end_date
        self.suspension_calls.append(call)
        if self.failure is not None:
            raise self.failure
        return self.payload

    def daily(
        self,
        *,
        fields: str,
        ts_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object:
        raise AssertionError("suspension tests must not call daily")

    def adj_factor(
        self,
        *,
        fields: str,
        ts_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object:
        raise AssertionError("suspension tests must not call adj_factor")

    def trade_cal(
        self,
        *,
        exchange: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object:
        raise AssertionError("suspension tests must not call trade_cal")


def suspension_request(
    *,
    symbols: tuple[str, ...] = ("600000.SH",),
    start_date: date | None = date(2026, 9, 1),
    end_date: date | None = date(2026, 9, 2),
    as_of: datetime | None = None,
    options: Mapping[str, Any] | None = None,
    request_id: str | None = "suspension-run:001",
) -> DataRequest:
    return DataRequest(
        dataset=DatasetName.SUSPENSION,
        request_id=request_id,
        start_date=start_date,
        end_date=end_date,
        symbols=symbols,
        as_of=as_of,
        options={} if options is None else options,
    )


def source_row(**updates: object) -> dict[str, object]:
    row: dict[str, object] = {
        "ts_code": "600000.SH",
        "trade_date": "20260901",
        "suspend_timing": None,
        "suspend_type": "S",
    }
    row.update(updates)
    return row


def suspension_result(
    rows: tuple[dict[str, object], ...] | None = None,
    *,
    observed_at: datetime = OBSERVED_AT,
    provider: str = "tushare",
    dataset: DatasetName = DatasetName.SUSPENSION,
    source_schema_version: str | None = SOURCE_SCHEMA_VERSION,
    request_id: str = "suspension-run:001",
) -> ProviderResult:
    actual_rows = (source_row(),) if rows is None else rows
    request = DataRequest(dataset=dataset, request_id=request_id)
    return ProviderResult(
        provider=provider,
        dataset=dataset,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=(
            tuple(actual_rows[0]) if actual_rows else tuple(TUSHARE_SUSPENSION_FIELDS.split(","))
        ),
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if actual_rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=actual_rows,
        request_id=request_id,
        source_schema_version=source_schema_version,
    )


def test_adapter_calls_suspend_d_for_one_symbol_and_preserves_request_id() -> None:
    rows = [source_row(), source_row(trade_date="20260902")]
    client = FakeTushareSuspensionClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(suspension_request())

    assert client.suspension_calls == [
        {
            "ts_code": "600000.SH",
            "start_date": "20260901",
            "end_date": "20260902",
            "fields": TUSHARE_SUSPENSION_FIELDS,
        }
    ]
    assert result.provider == "tushare"
    assert result.dataset is DatasetName.SUSPENSION
    assert result.request_id == "suspension-run:001"
    assert result.source_schema_version == SOURCE_SCHEMA_VERSION
    assert tuple(dict(row) for row in result.rows) == tuple(rows)


def test_adapter_calls_suspend_d_by_trade_date_for_one_full_market_day() -> None:
    rows = [
        source_row(),
        source_row(ts_code="000001.SZ", suspend_timing="09:30-10:00"),
        source_row(ts_code="920000.BJ", suspend_type="R"),
    ]
    client = FakeTushareSuspensionClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(
        suspension_request(
            symbols=(),
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 1),
        )
    )

    assert client.suspension_calls == [
        {
            "trade_date": "20260901",
            "fields": TUSHARE_SUSPENSION_FIELDS,
        }
    ]
    assert tuple(dict(row) for row in result.rows) == tuple(rows)


@pytest.mark.parametrize(
    "data_request",
    [
        suspension_request(symbols=("600000.SH", "600000.SH")),
        suspension_request(symbols=("600000.SH", "000001.SZ")),
        suspension_request(symbols=("600000.sh",)),
        suspension_request(symbols=("sh.600000",)),
        suspension_request(start_date=None),
        suspension_request(end_date=None),
        suspension_request(symbols=()),
        suspension_request(as_of=datetime(2026, 9, 1, tzinfo=UTC)),
        suspension_request(options={"suspend_type": "S"}),
    ],
)
def test_adapter_rejects_unsupported_suspension_request_shapes(
    data_request: DataRequest,
) -> None:
    client = FakeTushareSuspensionClient([])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(data_request)

    assert captured.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.suspension_calls == []


@pytest.mark.parametrize(
    "rows",
    [
        [source_row(ts_code="000001.SZ")],
        [source_row(trade_date="20260831")],
        [{key: value for key, value in source_row().items() if key != "ts_code"}],
        [{key: value for key, value in source_row().items() if key != "trade_date"}],
    ],
)
def test_adapter_rejects_rows_outside_or_missing_requested_scope(
    rows: list[dict[str, object]],
) -> None:
    client = FakeTushareSuspensionClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(suspension_request())

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "outside the requested symbol/date scope" in str(captured.value)
    assert len(client.suspension_calls) == 1


def test_adapter_does_not_invent_a_suspend_d_row_cap() -> None:
    rows = [source_row()] * 6_001
    client = FakeTushareSuspensionClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(suspension_request())

    assert len(result.rows) == 6_001
    assert len(client.suspension_calls) == 1


def test_adapter_suppresses_upstream_error_and_secret_text() -> None:
    secret = "suspend-d-token-must-never-escape"
    client = FakeTushareSuspensionClient([], failure=RuntimeError(secret))
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(suspension_request())

    assert captured.value.category is ProviderErrorCategory.UPSTREAM_FAILURE
    assert secret not in str(captured.value)
    assert captured.value.__cause__ is None


def test_normalizer_maps_three_states_exchanges_and_utc_event_times() -> None:
    result = suspension_result(
        (
            source_row(ts_code="920000.BJ", suspend_type="R"),
            source_row(ts_code="600000.SH"),
            source_row(ts_code="000001.SZ", suspend_timing="09:30-10:00"),
        )
    )

    batch = normalize_tushare_suspensions(result)

    assert batch.provider == "tushare"
    assert batch.dataset is DatasetName.SUSPENSION
    assert batch.request_id == "suspension-run:001"
    assert len(batch.schema_fingerprint) == 64
    assert tuple((record.symbol, record.exchange, record.state) for record in batch.records) == (
        ("000001.SZ", Exchange.SZSE, SuspensionState.INTRADAY_SUSPENSION),
        ("600000.SH", Exchange.SSE, SuspensionState.FULL_DAY_SUSPENSION),
        ("920000.BJ", Exchange.BSE, SuspensionState.RESUMPTION),
    )

    intraday, full_day, resumption = batch.records
    assert intraday.intraday_window is not None
    assert intraday.intraday_window.start_time == time(9, 30)
    assert intraday.intraday_window.end_time == time(10)
    assert intraday.pit.event_time == datetime(2026, 9, 1, 1, 30, tzinfo=UTC)
    assert full_day.intraday_window is None
    assert full_day.pit.event_time == datetime(2026, 8, 31, 16, tzinfo=UTC)
    assert resumption.intraday_window is None
    assert resumption.pit.event_time == datetime(2026, 8, 31, 16, tzinfo=UTC)
    assert all(record.schema_version == "suspension.v2" for record in batch.records)
    assert all(record.pit.available_at == OBSERVED_AT for record in batch.records)
    assert all(record.pit.observed_at == OBSERVED_AT for record in batch.records)
    assert all(record.pit.ingested_at == OBSERVED_AT for record in batch.records)


def test_normalizer_fixes_availability_to_observation_and_allows_preannouncement() -> None:
    preannounced_at = datetime(2026, 8, 31, 15, tzinfo=UTC)

    batch = normalize_tushare_suspensions(suspension_result(observed_at=preannounced_at))
    record = batch.records[0]

    assert record.state is SuspensionState.FULL_DAY_SUSPENSION
    assert record.pit.available_at == preannounced_at
    assert record.pit.observed_at == preannounced_at
    assert record.pit.available_at < record.pit.event_time


def test_normalizer_accepts_an_aware_ingested_at_override() -> None:
    ingested_at = OBSERVED_AT + timedelta(minutes=2)

    record = normalize_tushare_suspensions(
        suspension_result(),
        ingested_at=ingested_at,
    ).records[0]

    assert record.pit.available_at == OBSERVED_AT
    assert record.pit.observed_at == OBSERVED_AT
    assert record.pit.ingested_at == ingested_at

    with pytest.raises(NormalizationError, match="timezone-aware"):
        normalize_tushare_suspensions(
            suspension_result(),
            ingested_at=datetime(2026, 9, 1, 16, 32),
        )


@pytest.mark.parametrize(
    ("suspend_type", "suspend_timing", "message"),
    [
        ("S", "", "exact HH:MM-HH:MM"),
        ("S", "9:30-10:00", "exact HH:MM-HH:MM"),
        ("S", "09:60-10:00", "exact HH:MM-HH:MM"),
        ("S", "09:30 -10:00", "exact HH:MM-HH:MM"),
        ("S", 930, "exact HH:MM-HH:MM"),
        ("S", "09:30-09:30", "start must precede end"),
        ("S", "10:00-09:30", "start must precede end"),
        ("R", "09:30-10:00", "must be null for resumption"),
        ("X", None, "exactly 'S' or 'R'"),
        ("s", None, "exactly 'S' or 'R'"),
        (True, None, "exactly 'S' or 'R'"),
    ],
)
def test_normalizer_rejects_invalid_suspension_type_timing_combinations(
    suspend_type: object,
    suspend_timing: object,
    message: str,
) -> None:
    with pytest.raises(NormalizationError, match=message):
        normalize_tushare_suspensions(
            suspension_result(
                (
                    source_row(
                        suspend_type=suspend_type,
                        suspend_timing=suspend_timing,
                    ),
                )
            )
        )


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (suspension_result(provider="akshare"), "expected provider"),
        (
            suspension_result(dataset=DatasetName.DAILY_BAR),
            "expected dataset",
        ),
        (
            suspension_result(source_schema_version=None),
            "source_schema_version",
        ),
        (
            suspension_result(source_schema_version="tushare.suspend_d.source.v2"),
            "source_schema_version",
        ),
        (suspension_result((source_row(extra="drift"),)), "extra="),
        (
            suspension_result(
                ({key: value for key, value in source_row().items() if key != "suspend_timing"},)
            ),
            "missing=",
        ),
    ],
)
def test_normalizer_rejects_wrong_boundary_version_and_schema(
    result: ProviderResult,
    message: str,
) -> None:
    with pytest.raises(ProviderSchemaError, match=message):
        normalize_tushare_suspensions(result)


def test_empty_suspension_projection_is_valid_end_to_end() -> None:
    adapter = TushareAdapter(
        client=FakeTushareSuspensionClient([]),
        clock=lambda: OBSERVED_AT,
    )

    result = adapter.fetch(suspension_request())
    batch = normalize_tushare_suspensions(result)

    assert result.rows == ()
    assert result.source_columns == tuple(TUSHARE_SUSPENSION_FIELDS.split(","))
    assert result.source_header_evidence is SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
    assert batch.records == ()
    assert batch.request == result.request
    assert batch.request_fingerprint == result.request_fingerprint
    assert batch.source_header_evidence is result.source_header_evidence
    assert validate_suspensions(batch.records).status is QualityStatus.GREEN


def test_adapter_normalizes_documented_suspension_timing_nan_to_null() -> None:
    adapter = TushareAdapter(
        client=FakeTushareSuspensionClient([source_row(suspend_timing=float("nan"))]),
        clock=lambda: OBSERVED_AT,
    )

    result = adapter.fetch(suspension_request())
    batch = normalize_tushare_suspensions(result)

    assert result.rows[0]["suspend_timing"] is None
    assert batch.records[0].state is SuspensionState.FULL_DAY_SUSPENSION


@pytest.mark.parametrize("field_name", ["ts_code", "trade_date", "suspend_type"])
def test_normalizer_rejects_null_required_fields(field_name: str) -> None:
    with pytest.raises(NormalizationError, match="must not be null"):
        normalize_tushare_suspensions(suspension_result((source_row(**{field_name: None}),)))


@pytest.mark.parametrize(
    "symbol",
    ["600000", "sh.600000", "600000.sh", "600000.SH ", "600000.SHX"],
)
def test_normalizer_rejects_noncanonical_symbols(symbol: str) -> None:
    with pytest.raises(NormalizationError, match=r"ts_code|symbol"):
        normalize_tushare_suspensions(suspension_result((source_row(ts_code=symbol),)))


@pytest.mark.parametrize(
    "trade_date",
    [20260901, "2026-09-01", "20260230", "2026091"],
)
def test_normalizer_rejects_nonexact_trade_dates(trade_date: object) -> None:
    with pytest.raises(NormalizationError, match="YYYYMMDD"):
        normalize_tushare_suspensions(suspension_result((source_row(trade_date=trade_date),)))


def test_duplicate_suspension_keys_fail_the_quality_gate() -> None:
    with pytest.raises(DataQualityError, match="DUPLICATE_PRIMARY_KEY"):
        normalize_tushare_suspensions(suspension_result((source_row(), source_row())))


def test_adapter_to_normalizer_keeps_request_id_and_exact_projection() -> None:
    client = FakeTushareSuspensionClient([source_row()])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    provider_result = adapter.fetch(suspension_request(request_id="orchestrated-suspension.42"))
    batch = normalize_tushare_suspensions(provider_result)

    assert set(TUSHARE_SUSPENSION_COLUMNS) == set(TUSHARE_SUSPENSION_FIELDS.split(","))
    assert provider_result.request_id == "orchestrated-suspension.42"
    assert batch.request_id == "orchestrated-suspension.42"
    assert batch.records[0].pit.ingestion_run_id == "orchestrated-suspension.42"
