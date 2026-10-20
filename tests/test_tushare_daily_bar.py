from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from math import inf, nan
from typing import Any

import pydantic
import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.normalizers import (
    TUSHARE_DAILY_COLUMNS,
    NormalizationError,
    ProviderSchemaError,
    normalize_tushare_daily_bars,
)
from ashare_decision_engine.data.providers import (
    TUSHARE_DAILY_FIELDS,
    ProviderError,
    ProviderErrorCategory,
    TushareAdapter,
)
from ashare_decision_engine.data.quality import DataQualityError
from ashare_decision_engine.data.security_master import Exchange

OBSERVED_AT = datetime(2026, 9, 1, 8, 30, tzinfo=UTC)


class FakeTushareDailyClient:
    def __init__(
        self,
        payload: object,
        *,
        failure: Exception | None = None,
    ) -> None:
        self.payload = payload
        self.failure = failure
        self.daily_calls: list[dict[str, str]] = []

    def daily(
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
        self.daily_calls.append(call)
        if self.failure is not None:
            raise self.failure
        return self.payload

    def trade_cal(
        self,
        *,
        exchange: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object:
        raise AssertionError("daily-bar tests must not call trade_cal")

    def adj_factor(
        self,
        *,
        fields: str,
        ts_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object:
        raise AssertionError("daily-bar tests must not call adj_factor")

    def suspend_d(
        self,
        *,
        fields: str,
        ts_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object:
        raise AssertionError("daily-bar tests must not call suspend_d")


def daily_request(
    *,
    symbols: tuple[str, ...] = ("600000.SH",),
    start_date: date | None = date(2026, 9, 1),
    end_date: date | None = date(2026, 9, 2),
    as_of: datetime | None = None,
    options: Mapping[str, Any] | None = None,
    request_id: str | None = "daily-run:001",
) -> DataRequest:
    return DataRequest(
        dataset=DatasetName.DAILY_BAR,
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
        "open": 10.1,
        "high": "10.80",
        "low": 9.9,
        "close": "10.50",
        "pre_close": 10,
        "vol": 525152.77,
        "amount": 546159.0,
    }
    row.update(updates)
    return row


def daily_result(
    rows: tuple[dict[str, object], ...] | None = None,
    *,
    observed_at: datetime = OBSERVED_AT,
) -> ProviderResult:
    actual_rows = (source_row(),) if rows is None else rows
    request = daily_request(request_id="daily-run:001")
    return ProviderResult(
        provider="tushare",
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=(
            tuple(actual_rows[0]) if actual_rows else tuple(TUSHARE_DAILY_FIELDS.split(","))
        ),
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if actual_rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=actual_rows,
        request_id="daily-run:001",
        source_schema_version="tushare.daily.unadjusted.source.v1",
    )


def test_adapter_uses_single_symbol_daily_projection_and_preserves_request_id() -> None:
    rows = [source_row()]
    client = FakeTushareDailyClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(daily_request())

    assert client.daily_calls == [
        {
            "ts_code": "600000.SH",
            "start_date": "20260901",
            "end_date": "20260902",
            "fields": TUSHARE_DAILY_FIELDS,
        }
    ]
    assert result.provider == "tushare"
    assert result.dataset is DatasetName.DAILY_BAR
    assert result.request_id == "daily-run:001"
    assert result.source_schema_version == "tushare.daily.unadjusted.source.v1"
    assert tuple(dict(row) for row in result.rows) == tuple(rows)


def test_adapter_uses_trade_date_for_one_day_full_market_projection() -> None:
    rows = [
        source_row(),
        source_row(ts_code="000001.SZ"),
        source_row(ts_code="920000.BJ"),
    ]
    client = FakeTushareDailyClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(
        daily_request(
            symbols=(),
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 1),
        )
    )

    assert client.daily_calls == [
        {
            "trade_date": "20260901",
            "fields": TUSHARE_DAILY_FIELDS,
        }
    ]
    assert tuple(dict(row) for row in result.rows) == tuple(rows)


@pytest.mark.parametrize(
    "data_request",
    [
        daily_request(symbols=("600000.SH", "600000.SH")),
        daily_request(symbols=("600000.SH", "000001.SZ")),
        daily_request(symbols=()),
        daily_request(symbols=("600000.sh",)),
        daily_request(symbols=("sh.600000",)),
        daily_request(start_date=None),
        daily_request(end_date=None),
        daily_request(as_of=datetime(2026, 9, 1, tzinfo=UTC)),
        daily_request(options={"adj": "qfq"}),
        daily_request(start_date=date(2000, 1, 1), end_date=date(2026, 9, 1)),
    ],
)
def test_adapter_rejects_unsupported_or_potentially_unbounded_daily_shapes(
    data_request: DataRequest,
) -> None:
    client = FakeTushareDailyClient([])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as error:
        adapter.fetch(data_request)

    assert error.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.daily_calls == []


def test_adapter_suppresses_upstream_error_and_secret_text() -> None:
    secret = "token-should-never-escape"
    client = FakeTushareDailyClient([], failure=RuntimeError(secret))
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(daily_request())

    assert captured.value.category is ProviderErrorCategory.UPSTREAM_FAILURE
    assert secret not in str(captured.value)
    assert captured.value.__cause__ is None


def test_adapter_rejects_a_batch_at_the_documented_row_cap() -> None:
    client = FakeTushareDailyClient([source_row()] * 6_000)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(
            daily_request(
                symbols=(),
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 1),
            )
        )

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "6000-row" in str(captured.value)
    assert "completeness" in str(captured.value)


@pytest.mark.parametrize(
    "row",
    [
        source_row(ts_code="000001.SZ"),
        source_row(trade_date="20260831"),
        {key: value for key, value in source_row().items() if key != "trade_date"},
    ],
)
def test_adapter_rejects_daily_rows_outside_requested_scope(
    row: dict[str, object],
) -> None:
    client = FakeTushareDailyClient([row])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(daily_request())

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "symbol/date scope" in str(captured.value)


def test_adapter_rejects_wrong_date_in_full_market_daily_response() -> None:
    client = FakeTushareDailyClient([source_row(trade_date="20260902")])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(
            daily_request(
                symbols=(),
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 1),
            )
        )

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE


def test_normalizer_converts_official_units_and_builds_conservative_pit() -> None:
    batch = normalize_tushare_daily_bars(daily_result())
    record = batch.records[0]

    assert batch.provider == "tushare"
    assert batch.dataset is DatasetName.DAILY_BAR
    assert batch.request_id == "daily-run:001"
    assert len(batch.schema_fingerprint) == 64
    assert record.symbol == "600000.SH"
    assert record.exchange is Exchange.SSE
    assert record.trade_date == date(2026, 9, 1)
    assert record.open == Decimal("10.1")
    assert record.high == Decimal("10.80")
    assert record.low == Decimal("9.9")
    assert record.close == Decimal("10.50")
    assert record.pre_close == Decimal("10")
    assert record.volume_shares == 52_515_277
    assert record.amount_cny == Decimal("546159000.0")
    assert record.pit.event_time == datetime(2026, 9, 1, 7, tzinfo=UTC)
    assert record.pit.available_at == OBSERVED_AT
    assert record.pit.observed_at == OBSERVED_AT
    assert record.pit.ingested_at == OBSERVED_AT
    assert record.pit.ingestion_run_id == "daily-run:001"
    assert record.price_adjustment == "unadjusted"


def test_normalizer_maps_all_documented_a_share_suffixes_without_prefix_guessing() -> None:
    result = daily_result(
        (
            source_row(ts_code="920000.BJ"),
            source_row(ts_code="000001.SZ"),
            source_row(ts_code="600000.SH"),
        )
    )

    batch = normalize_tushare_daily_bars(result)

    assert tuple((record.symbol, record.exchange) for record in batch.records) == (
        ("000001.SZ", Exchange.SZSE),
        ("600000.SH", Exchange.SSE),
        ("920000.BJ", Exchange.BSE),
    )


def test_adapter_to_normalizer_keeps_one_run_id_and_source_shape() -> None:
    client = FakeTushareDailyClient([source_row()])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    provider_result = adapter.fetch(daily_request(request_id="orchestrated-run.42"))
    batch = normalize_tushare_daily_bars(provider_result)

    assert provider_result.request_id == "orchestrated-run.42"
    assert batch.request_id == "orchestrated-run.42"
    assert batch.request == provider_result.request
    assert batch.request_fingerprint == provider_result.request_fingerprint
    assert batch.source_columns == provider_result.source_columns
    assert batch.source_header_evidence is provider_result.source_header_evidence
    assert batch.records[0].pit.ingestion_run_id == "orchestrated-run.42"


@pytest.mark.parametrize(
    "source_columns",
    [
        tuple(column for column in TUSHARE_DAILY_FIELDS.split(",") if column != "amount"),
        (*TUSHARE_DAILY_FIELDS.split(","), "unexpected"),
    ],
)
def test_normalizer_rejects_missing_or_extra_source_header(
    source_columns: tuple[str, ...],
) -> None:
    result = daily_result().model_copy(update={"source_columns": source_columns})

    with pytest.raises(ProviderSchemaError, match="source header"):
        normalize_tushare_daily_bars(result)


def test_normalizer_rechecks_request_fingerprint_after_boundary_bypass() -> None:
    result = daily_result().model_copy(update={"request_fingerprint": "0" * 64})

    with pytest.raises(ProviderSchemaError, match="request_fingerprint"):
        normalize_tushare_daily_bars(result)


@pytest.mark.parametrize(
    "result, message",
    [
        (
            daily_result().model_copy(update={"provider": "akshare"}),
            "expected provider",
        ),
        (
            daily_result().model_copy(update={"dataset": DatasetName.DAILY_INDICATOR}),
            "expected dataset",
        ),
        (daily_result((source_row(amount_marker="drift"),)), "extra="),
        (
            daily_result(({key: value for key, value in source_row().items() if key != "amount"},)),
            "missing=",
        ),
        (daily_result(()), "at least one row"),
    ],
)
def test_normalizer_rejects_wrong_boundary_schema_and_empty_batches(
    result: ProviderResult,
    message: str,
) -> None:
    with pytest.raises(ProviderSchemaError, match=message):
        normalize_tushare_daily_bars(result)


@pytest.mark.parametrize(
    "field_name, unsafe",
    [
        ("open", True),
        ("high", False),
        ("low", "NaN"),
        ("close", "Infinity"),
        ("pre_close", " 10"),
        ("vol", "not-a-number"),
        ("vol", "1.001"),
        ("vol", -1),
        ("amount", -0.001),
    ],
)
def test_normalizer_rejects_unsafe_numeric_scalars(
    field_name: str,
    unsafe: object,
) -> None:
    with pytest.raises((NormalizationError, pydantic.ValidationError)):
        normalize_tushare_daily_bars(daily_result((source_row(**{field_name: unsafe}),)))


@pytest.mark.parametrize("unsafe", [None, nan, inf, -inf])
def test_normalizer_rejects_null_nan_and_infinity_before_canonicalization(
    unsafe: object,
) -> None:
    valid = daily_result()
    result = ProviderResult.model_construct(
        provider="tushare",
        dataset=DatasetName.DAILY_BAR,
        request=valid.request,
        request_fingerprint=valid.request_fingerprint,
        observed_at=OBSERVED_AT,
        source_columns=valid.source_columns,
        source_header_evidence=valid.source_header_evidence,
        rows=(source_row(vol=unsafe),),
        request_id=valid.request_id,
        source_schema_version="tushare.daily.unadjusted.source.v1",
        warnings=(),
    )

    with pytest.raises(NormalizationError, match=r"null|NaN|Infinity"):
        normalize_tushare_daily_bars(result)


@pytest.mark.parametrize(
    "field_name, unsafe",
    [
        ("open", 0),
        ("high", 9),
        ("low", 11),
        ("close", 11),
        ("pre_close", 0),
    ],
)
def test_normalizer_rejects_invalid_prices_and_ohlc(
    field_name: str,
    unsafe: object,
) -> None:
    with pytest.raises(pydantic.ValidationError):
        normalize_tushare_daily_bars(daily_result((source_row(**{field_name: unsafe}),)))


@pytest.mark.parametrize("symbol", ["600000", "sh.600000", "600000.sh", "000001.SH "])
def test_normalizer_rejects_noncanonical_tushare_symbols(symbol: str) -> None:
    with pytest.raises(NormalizationError, match=r"ts_code|symbol"):
        normalize_tushare_daily_bars(daily_result((source_row(ts_code=symbol),)))


def test_normalizer_rejects_impossible_or_naive_pit_times() -> None:
    before_close = datetime(2026, 9, 1, 6, 59, tzinfo=UTC)
    with pytest.raises(NormalizationError, match="observed before"):
        normalize_tushare_daily_bars(daily_result(observed_at=before_close))

    valid = daily_result()
    naive_result = ProviderResult.model_construct(
        provider="tushare",
        dataset=DatasetName.DAILY_BAR,
        request=valid.request,
        request_fingerprint=valid.request_fingerprint,
        observed_at=datetime(2026, 9, 1, 15),
        source_columns=valid.source_columns,
        source_header_evidence=valid.source_header_evidence,
        rows=valid.rows,
        request_id=valid.request_id,
        source_schema_version="tushare.daily.unadjusted.source.v1",
        warnings=(),
    )
    with pytest.raises(NormalizationError, match="timezone-aware"):
        normalize_tushare_daily_bars(naive_result)


def test_landing_observation_pins_availability_and_ingested_at_may_advance() -> None:
    batch = normalize_tushare_daily_bars(
        daily_result(),
        ingested_at=datetime(2026, 9, 1, 8, 31, tzinfo=UTC),
    )

    assert batch.records[0].pit.available_at == OBSERVED_AT
    assert batch.records[0].pit.ingested_at == datetime(2026, 9, 1, 8, 31, tzinfo=UTC)


def test_normalizer_rejects_wrong_market_source_schema_version() -> None:
    result = daily_result().model_copy(
        update={"source_schema_version": "tushare.pro_bar.qfq.source.v1"}
    )

    with pytest.raises(ProviderSchemaError, match="source_schema_version"):
        normalize_tushare_daily_bars(result)


def test_duplicate_canonical_bar_keys_fail_the_quality_gate() -> None:
    with pytest.raises(DataQualityError, match="DUPLICATE_PRIMARY_KEY"):
        normalize_tushare_daily_bars(daily_result((source_row(), source_row())))


def test_daily_schema_fingerprint_depends_on_exact_official_projection() -> None:
    batch = normalize_tushare_daily_bars(daily_result())

    assert set(TUSHARE_DAILY_COLUMNS) == set(TUSHARE_DAILY_FIELDS.split(","))
    assert (
        batch.schema_fingerprint
        == normalize_tushare_daily_bars(
            daily_result((dict(reversed(tuple(source_row().items()))),))
        ).schema_fingerprint
    )
