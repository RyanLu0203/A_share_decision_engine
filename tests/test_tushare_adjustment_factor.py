from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from math import inf, nan
from typing import Any

import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.normalizers import (
    TUSHARE_ADJUSTMENT_FACTOR_COLUMNS,
    NormalizationError,
    ProviderSchemaError,
    normalize_tushare_adjustment_factors,
)
from ashare_decision_engine.data.providers import (
    TUSHARE_ADJUSTMENT_FACTOR_FIELDS,
    ProviderError,
    ProviderErrorCategory,
    TushareAdapter,
)
from ashare_decision_engine.data.quality import DataQualityError
from ashare_decision_engine.data.security_master import Exchange

OBSERVED_AT = datetime(2026, 9, 1, 1, 30, tzinfo=UTC)


class FakeTushareAdjustmentClient:
    def __init__(
        self,
        payload: object,
        *,
        failure: Exception | None = None,
    ) -> None:
        self.payload = payload
        self.failure = failure
        self.adjustment_calls: list[dict[str, str]] = []

    def adj_factor(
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
        self.adjustment_calls.append(call)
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
        raise AssertionError("adjustment-factor tests must not call daily")

    def trade_cal(
        self,
        *,
        exchange: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object:
        raise AssertionError("adjustment-factor tests must not call trade_cal")

    def suspend_d(
        self,
        *,
        fields: str,
        ts_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object:
        raise AssertionError("adjustment-factor tests must not call suspend_d")


def adjustment_request(
    *,
    symbols: tuple[str, ...] = ("000001.SZ",),
    start_date: date | None = date(2026, 8, 31),
    end_date: date | None = date(2026, 9, 1),
    as_of: datetime | None = None,
    options: Mapping[str, Any] | None = None,
    request_id: str | None = "adjustment-run:001",
) -> DataRequest:
    return DataRequest(
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        request_id=request_id,
        start_date=start_date,
        end_date=end_date,
        symbols=symbols,
        as_of=as_of,
        options={} if options is None else options,
    )


def source_row(**updates: object) -> dict[str, object]:
    row: dict[str, object] = {
        "ts_code": "000001.SZ",
        "trade_date": "20260901",
        "adj_factor": "108.031",
    }
    row.update(updates)
    return row


def adjustment_result(
    rows: tuple[dict[str, object], ...] | None = None,
    *,
    observed_at: datetime = OBSERVED_AT,
) -> ProviderResult:
    actual_rows = (source_row(),) if rows is None else rows
    request = adjustment_request(request_id="adjustment-run:001")
    return ProviderResult(
        provider="tushare",
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=(
            tuple(actual_rows[0])
            if actual_rows
            else tuple(TUSHARE_ADJUSTMENT_FACTOR_FIELDS.split(","))
        ),
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if actual_rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=actual_rows,
        request_id="adjustment-run:001",
        source_schema_version="tushare.adj_factor.source.v1",
    )


def test_adapter_calls_adj_factor_for_one_symbol_and_preserves_request_id() -> None:
    rows = [source_row()]
    client = FakeTushareAdjustmentClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(adjustment_request())

    assert client.adjustment_calls == [
        {
            "ts_code": "000001.SZ",
            "start_date": "20260831",
            "end_date": "20260901",
            "fields": TUSHARE_ADJUSTMENT_FACTOR_FIELDS,
        }
    ]
    assert result.provider == "tushare"
    assert result.dataset is DatasetName.ADJUSTMENT_FACTOR
    assert result.request_id == "adjustment-run:001"
    assert result.source_schema_version == "tushare.adj_factor.source.v1"
    assert tuple(dict(row) for row in result.rows) == tuple(rows)


def test_adapter_calls_adj_factor_by_trade_date_for_one_full_market_day() -> None:
    rows = [
        source_row(),
        source_row(ts_code="600000.SH"),
        source_row(ts_code="920000.BJ"),
    ]
    client = FakeTushareAdjustmentClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(
        adjustment_request(
            symbols=(),
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 1),
        )
    )

    assert client.adjustment_calls == [
        {
            "trade_date": "20260901",
            "fields": TUSHARE_ADJUSTMENT_FACTOR_FIELDS,
        }
    ]
    assert tuple(dict(row) for row in result.rows) == tuple(rows)


@pytest.mark.parametrize(
    "data_request",
    [
        adjustment_request(symbols=("000001.SZ", "600000.SH")),
        adjustment_request(symbols=("000001.sz",)),
        adjustment_request(symbols=("sz.000001",)),
        adjustment_request(start_date=None),
        adjustment_request(end_date=None),
        adjustment_request(symbols=()),
        adjustment_request(as_of=datetime(2026, 9, 1, tzinfo=UTC)),
        adjustment_request(options={"adj": "qfq"}),
    ],
)
def test_adapter_rejects_unsupported_adjustment_request_shapes(
    data_request: DataRequest,
) -> None:
    client = FakeTushareAdjustmentClient([])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(data_request)

    assert captured.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.adjustment_calls == []


def test_adapter_suppresses_adj_factor_upstream_secret_text() -> None:
    secret = "adj-factor-token-must-not-escape"
    client = FakeTushareAdjustmentClient([], failure=RuntimeError(secret))
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(adjustment_request())

    assert captured.value.category is ProviderErrorCategory.UPSTREAM_FAILURE
    assert secret not in str(captured.value)
    assert captured.value.__cause__ is None


@pytest.mark.parametrize(
    "row",
    [
        source_row(ts_code="600000.SH"),
        source_row(trade_date="20260830"),
        {key: value for key, value in source_row().items() if key != "ts_code"},
    ],
)
def test_adapter_rejects_adjustment_rows_outside_requested_scope(
    row: dict[str, object],
) -> None:
    client = FakeTushareAdjustmentClient([row])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(adjustment_request())

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "symbol/date scope" in str(captured.value)


def test_adapter_rejects_wrong_date_in_full_market_adjustment_response() -> None:
    client = FakeTushareAdjustmentClient([source_row(trade_date="20260902")])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(
            adjustment_request(
                symbols=(),
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 1),
            )
        )

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE


def test_normalizer_preserves_factor_as_effective_date_fact_with_premarket_pit() -> None:
    batch = normalize_tushare_adjustment_factors(adjustment_result())
    record = batch.records[0]

    assert batch.provider == "tushare"
    assert batch.dataset is DatasetName.ADJUSTMENT_FACTOR
    assert batch.request_id == "adjustment-run:001"
    assert len(batch.schema_fingerprint) == 64
    assert record.symbol == "000001.SZ"
    assert record.exchange is Exchange.SZSE
    assert record.trade_date == date(2026, 9, 1)
    assert record.adjustment_factor == Decimal("108.031")
    assert record.pit.event_time == datetime(2026, 8, 31, 16, tzinfo=UTC)
    assert record.pit.available_at == OBSERVED_AT
    assert record.pit.observed_at == OBSERVED_AT
    assert record.pit.ingestion_run_id == "adjustment-run:001"
    assert not hasattr(record, "close")
    assert "price_adjustment" not in record.model_dump()


def test_normalizer_maps_explicit_exchange_suffixes_and_sorts_records() -> None:
    result = adjustment_result(
        (
            source_row(ts_code="920000.BJ", adj_factor=1),
            source_row(ts_code="600000.SH", adj_factor=2.5),
            source_row(ts_code="000001.SZ", adj_factor="108.031"),
        )
    )

    batch = normalize_tushare_adjustment_factors(result)

    assert tuple(
        (record.symbol, record.exchange, record.adjustment_factor) for record in batch.records
    ) == (
        ("000001.SZ", Exchange.SZSE, Decimal("108.031")),
        ("600000.SH", Exchange.SSE, Decimal("2.5")),
        ("920000.BJ", Exchange.BSE, Decimal("1")),
    )


def test_adapter_to_normalizer_keeps_adjustment_run_id() -> None:
    client = FakeTushareAdjustmentClient([source_row()])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    provider_result = adapter.fetch(adjustment_request(request_id="orchestrated-adjustment.42"))
    batch = normalize_tushare_adjustment_factors(provider_result)

    assert batch.request_id == "orchestrated-adjustment.42"
    assert batch.records[0].pit.ingestion_run_id == "orchestrated-adjustment.42"


@pytest.mark.parametrize(
    "result, message",
    [
        (
            adjustment_result().model_copy(update={"provider": "akshare"}),
            "expected provider",
        ),
        (
            adjustment_result().model_copy(update={"dataset": DatasetName.DAILY_BAR}),
            "expected dataset",
        ),
        (adjustment_result((source_row(extra="drift"),)), "extra="),
        (
            adjustment_result(
                ({key: value for key, value in source_row().items() if key != "adj_factor"},)
            ),
            "missing=",
        ),
        (adjustment_result(()), "at least one row"),
    ],
)
def test_normalizer_rejects_wrong_adjustment_boundary_and_schema(
    result: ProviderResult,
    message: str,
) -> None:
    with pytest.raises(ProviderSchemaError, match=message):
        normalize_tushare_adjustment_factors(result)


@pytest.mark.parametrize(
    "unsafe",
    [True, False, 0, -1, "0", "-0.1", "NaN", "Infinity", " 1", "not-a-number"],
)
def test_normalizer_rejects_nonpositive_or_unsafe_factors(unsafe: object) -> None:
    with pytest.raises(NormalizationError):
        normalize_tushare_adjustment_factors(adjustment_result((source_row(adj_factor=unsafe),)))


@pytest.mark.parametrize("unsafe", [None, nan, inf, -inf])
def test_normalizer_rejects_null_and_nonfinite_adjustment_values(
    unsafe: object,
) -> None:
    valid = adjustment_result()
    result = ProviderResult.model_construct(
        provider="tushare",
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        request=valid.request,
        request_fingerprint=valid.request_fingerprint,
        observed_at=OBSERVED_AT,
        source_columns=valid.source_columns,
        source_header_evidence=valid.source_header_evidence,
        rows=(source_row(adj_factor=unsafe),),
        request_id=valid.request_id,
        source_schema_version="tushare.adj_factor.source.v1",
        warnings=(),
    )

    with pytest.raises(NormalizationError, match=r"null|NaN|Infinity"):
        normalize_tushare_adjustment_factors(result)


@pytest.mark.parametrize(
    "symbol",
    ["000001", "sz.000001", "000001.sz", "000001.SZ ", "000001.SHX"],
)
def test_normalizer_rejects_noncanonical_adjustment_symbols(symbol: str) -> None:
    with pytest.raises(NormalizationError, match=r"ts_code|symbol"):
        normalize_tushare_adjustment_factors(adjustment_result((source_row(ts_code=symbol),)))


@pytest.mark.parametrize(
    "trade_date",
    [20260901, "2026-09-01", "20260230", "2026091"],
)
def test_normalizer_rejects_nonexact_adjustment_dates(trade_date: object) -> None:
    with pytest.raises(NormalizationError, match="YYYYMMDD"):
        normalize_tushare_adjustment_factors(
            adjustment_result((source_row(trade_date=trade_date),))
        )


def test_adjustment_effective_date_pit_rejects_times_before_local_midnight() -> None:
    before_effective_date = datetime(2026, 8, 31, 15, 59, tzinfo=UTC)

    with pytest.raises(NormalizationError, match="observed before"):
        normalize_tushare_adjustment_factors(adjustment_result(observed_at=before_effective_date))


def test_adjustment_availability_is_pinned_and_ingested_at_may_advance() -> None:
    with pytest.raises(NormalizationError, match="timezone-aware"):
        normalize_tushare_adjustment_factors(
            adjustment_result(),
            ingested_at=datetime(2026, 9, 1, 9, 20),
        )

    batch = normalize_tushare_adjustment_factors(
        adjustment_result(),
        ingested_at=datetime(2026, 9, 1, 1, 31, tzinfo=UTC),
    )
    assert batch.records[0].pit.available_at == OBSERVED_AT
    assert batch.records[0].pit.ingested_at == datetime(2026, 9, 1, 1, 31, tzinfo=UTC)


def test_naive_adjustment_observation_is_rejected_after_model_bypass() -> None:
    valid = adjustment_result()
    result = ProviderResult.model_construct(
        provider="tushare",
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        request=valid.request,
        request_fingerprint=valid.request_fingerprint,
        observed_at=datetime(2026, 9, 1, 9, 20),
        source_columns=valid.source_columns,
        source_header_evidence=valid.source_header_evidence,
        rows=valid.rows,
        request_id=valid.request_id,
        source_schema_version="tushare.adj_factor.source.v1",
        warnings=(),
    )

    with pytest.raises(NormalizationError, match="timezone-aware"):
        normalize_tushare_adjustment_factors(
            result,
            ingested_at=datetime(2026, 9, 1, 1, 31, tzinfo=UTC),
        )


def test_adjustment_rejects_wrong_market_source_schema_version() -> None:
    result = adjustment_result().model_copy(
        update={"source_schema_version": "tushare.adj_factor.qfq.source.v1"}
    )

    with pytest.raises(ProviderSchemaError, match="source_schema_version"):
        normalize_tushare_adjustment_factors(result)


def test_duplicate_adjustment_keys_fail_the_quality_gate() -> None:
    with pytest.raises(DataQualityError, match="DUPLICATE_PRIMARY_KEY"):
        normalize_tushare_adjustment_factors(adjustment_result((source_row(), source_row())))


def test_adjustment_schema_fingerprint_matches_exact_projection() -> None:
    batch = normalize_tushare_adjustment_factors(adjustment_result())
    reordered = dict(reversed(tuple(source_row().items())))

    assert set(TUSHARE_ADJUSTMENT_FACTOR_COLUMNS) == set(
        TUSHARE_ADJUSTMENT_FACTOR_FIELDS.split(",")
    )
    assert (
        batch.schema_fingerprint
        == normalize_tushare_adjustment_factors(adjustment_result((reordered,))).schema_fingerprint
    )
