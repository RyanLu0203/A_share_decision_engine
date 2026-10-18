from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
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
    TUSHARE_DAILY_INDICATOR_COLUMNS,
    NormalizationError,
    ProviderSchemaError,
    normalize_tushare_daily_indicators,
)
from ashare_decision_engine.data.providers import (
    TUSHARE_DAILY_INDICATOR_FIELDS,
    ProviderError,
    ProviderErrorCategory,
    TushareAdapter,
)
from ashare_decision_engine.data.quality import DataQualityError
from ashare_decision_engine.data.security_master import Exchange

OBSERVED_AT = datetime(2026, 9, 1, 8, 30, tzinfo=UTC)
SOURCE_SCHEMA_VERSION = "tushare.daily_basic.source.v1"


class FakeTushareDailyIndicatorClient:
    def __init__(
        self,
        payload: object,
        *,
        failure: Exception | None = None,
    ) -> None:
        self.payload = payload
        self.failure = failure
        self.daily_basic_calls: list[dict[str, str]] = []

    def daily_basic(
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
        self.daily_basic_calls.append(call)
        if self.failure is not None:
            raise self.failure
        return self.payload

    def daily(self, **_kwargs: str) -> object:
        raise AssertionError("daily-indicator tests must not call daily")

    def adj_factor(self, **_kwargs: str) -> object:
        raise AssertionError("daily-indicator tests must not call adj_factor")

    def suspend_d(self, **_kwargs: str) -> object:
        raise AssertionError("daily-indicator tests must not call suspend_d")

    def trade_cal(self, **_kwargs: str) -> object:
        raise AssertionError("daily-indicator tests must not call trade_cal")


class FakeFrame:
    def __init__(
        self,
        rows: list[dict[str, object]],
        *,
        columns: tuple[str, ...],
    ) -> None:
        self._rows = rows
        self.columns = columns

    def to_dict(self, *, orient: str) -> list[dict[str, object]]:
        assert orient == "records"
        return [dict(row) for row in self._rows]


def indicator_request(
    *,
    symbols: tuple[str, ...] = ("600000.SH",),
    start_date: date | None = date(2026, 9, 1),
    end_date: date | None = date(2026, 9, 2),
    as_of: datetime | None = None,
    options: Mapping[str, Any] | None = None,
    request_id: str | None = "indicator-run:001",
) -> DataRequest:
    return DataRequest(
        dataset=DatasetName.DAILY_INDICATOR,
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
        "turnover_rate": "1.2500",
        "turnover_rate_f": 1.5,
        "volume_ratio": "0.80",
        "pe_ttm": "-12.50",
        "pb": 1.2,
        "ps_ttm": "2.10",
        "dv_ttm": "0.5500",
        "total_share": "10000.0001",
        "float_share": 8000,
        "free_share": "6000.1234",
        "total_mv": "123456.789",
        "circ_mv": "98765.4321",
    }
    row.update(updates)
    return row


def indicator_result(
    rows: tuple[dict[str, object], ...] | None = None,
    *,
    observed_at: datetime = OBSERVED_AT,
    provider: str = "tushare",
    dataset: DatasetName = DatasetName.DAILY_INDICATOR,
    source_schema_version: str | None = SOURCE_SCHEMA_VERSION,
    request_id: str = "indicator-run:001",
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
            tuple(actual_rows[0])
            if actual_rows
            else tuple(TUSHARE_DAILY_INDICATOR_FIELDS.split(","))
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


def test_adapter_calls_daily_basic_for_one_symbol_and_preserves_request_id() -> None:
    rows = [source_row(), source_row(trade_date="20260902")]
    client = FakeTushareDailyIndicatorClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(indicator_request())

    assert client.daily_basic_calls == [
        {
            "ts_code": "600000.SH",
            "start_date": "20260901",
            "end_date": "20260902",
            "fields": TUSHARE_DAILY_INDICATOR_FIELDS,
        }
    ]
    assert result.provider == "tushare"
    assert result.dataset is DatasetName.DAILY_INDICATOR
    assert result.request_id == "indicator-run:001"
    assert result.source_schema_version == SOURCE_SCHEMA_VERSION
    assert tuple(dict(row) for row in result.rows) == tuple(rows)


def test_adapter_calls_daily_basic_by_trade_date_for_one_full_market_day() -> None:
    rows = [
        source_row(),
        source_row(ts_code="000001.SZ"),
        source_row(ts_code="920000.BJ"),
    ]
    client = FakeTushareDailyIndicatorClient(rows)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(
        indicator_request(
            symbols=(),
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 1),
        )
    )

    assert client.daily_basic_calls == [
        {
            "trade_date": "20260901",
            "fields": TUSHARE_DAILY_INDICATOR_FIELDS,
        }
    ]
    assert tuple(dict(row) for row in result.rows) == tuple(rows)


@pytest.mark.parametrize(
    "data_request",
    [
        indicator_request(symbols=("600000.SH", "600000.SH")),
        indicator_request(symbols=("600000.SH", "000001.SZ")),
        indicator_request(symbols=("600000.sh",)),
        indicator_request(symbols=("sh.600000",)),
        indicator_request(start_date=None),
        indicator_request(end_date=None),
        indicator_request(symbols=()),
        indicator_request(as_of=datetime(2026, 9, 1, tzinfo=UTC)),
        indicator_request(options={"fields": "pe_ttm"}),
        indicator_request(
            start_date=date(2000, 1, 1),
            end_date=date(2000, 1, 1) + timedelta(days=6_000),
        ),
    ],
)
def test_adapter_rejects_unsupported_or_potentially_unbounded_request_shapes(
    data_request: DataRequest,
) -> None:
    client = FakeTushareDailyIndicatorClient([])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(data_request)

    assert captured.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.daily_basic_calls == []


def test_adapter_allows_exactly_6000_natural_days_for_one_symbol() -> None:
    start = date(2010, 1, 1)
    end = start + timedelta(days=5_999)
    row = source_row(trade_date=end.strftime("%Y%m%d"))
    client = FakeTushareDailyIndicatorClient([row])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(indicator_request(start_date=start, end_date=end))

    assert len(result.rows) == 1
    assert client.daily_basic_calls[0]["start_date"] == "20100101"
    assert client.daily_basic_calls[0]["end_date"] == end.strftime("%Y%m%d")


@pytest.mark.parametrize(
    "row",
    [
        source_row(ts_code="000001.SZ"),
        source_row(trade_date="20260831"),
        source_row(trade_date="20260230"),
        {key: value for key, value in source_row().items() if key != "ts_code"},
        {key: value for key, value in source_row().items() if key != "trade_date"},
    ],
)
def test_adapter_rejects_rows_outside_or_missing_requested_scope(
    row: dict[str, object],
) -> None:
    client = FakeTushareDailyIndicatorClient([row])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(indicator_request())

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "symbol/date scope" in str(captured.value)


def test_adapter_rejects_wrong_date_in_full_market_response() -> None:
    client = FakeTushareDailyIndicatorClient([source_row(trade_date="20260902")])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(
            indicator_request(
                symbols=(),
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 1),
            )
        )

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE


def test_adapter_rejects_batches_at_the_documented_6000_row_cap() -> None:
    client = FakeTushareDailyIndicatorClient([source_row()] * 6_000)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(
            indicator_request(
                symbols=(),
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 1),
            )
        )

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "6000-row" in str(captured.value)
    assert "completeness" in str(captured.value)


def test_adapter_accepts_one_row_below_the_documented_cap() -> None:
    client = FakeTushareDailyIndicatorClient([source_row()] * 5_999)
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    result = adapter.fetch(
        indicator_request(
            symbols=(),
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 1),
        )
    )

    assert len(result.rows) == 5_999


def test_adapter_suppresses_upstream_error_and_secret_text() -> None:
    secret = "daily-basic-token-must-never-escape"
    client = FakeTushareDailyIndicatorClient([], failure=RuntimeError(secret))
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(indicator_request())

    assert captured.value.category is ProviderErrorCategory.UPSTREAM_FAILURE
    assert secret not in str(captured.value)
    assert captured.value.__cause__ is None


def test_dataframe_nullable_nan_is_normalized_only_for_documented_metrics() -> None:
    nan_row = source_row(pe_ttm=float("nan"), pb=float("nan"))
    frame = FakeFrame(
        [nan_row],
        columns=tuple(TUSHARE_DAILY_INDICATOR_FIELDS.split(",")),
    )
    adapter = TushareAdapter(
        client=FakeTushareDailyIndicatorClient(frame),
        clock=lambda: OBSERVED_AT,
    )

    result = adapter.fetch(indicator_request())
    record = normalize_tushare_daily_indicators(result).records[0]

    assert result.source_header_evidence is SourceHeaderEvidence.OBSERVED
    assert result.rows[0]["pe_ttm"] is None
    assert result.rows[0]["pb"] is None
    assert record.pe_ttm is None
    assert record.pb is None


@pytest.mark.parametrize("unsafe", [float("inf"), float("-inf")])
def test_dataframe_infinity_is_never_treated_as_nullable_missing(unsafe: float) -> None:
    frame = FakeFrame(
        [source_row(pe_ttm=unsafe)],
        columns=tuple(TUSHARE_DAILY_INDICATOR_FIELDS.split(",")),
    )
    adapter = TushareAdapter(
        client=FakeTushareDailyIndicatorClient(frame),
        clock=lambda: OBSERVED_AT,
    )

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(indicator_request())

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE


def test_normalizer_maps_units_percentage_semantics_and_conservative_pit() -> None:
    batch = normalize_tushare_daily_indicators(indicator_result())
    record = batch.records[0]

    assert batch.provider == "tushare"
    assert batch.dataset is DatasetName.DAILY_INDICATOR
    assert batch.request_id == "indicator-run:001"
    assert len(batch.schema_fingerprint) == 64
    assert record.symbol == "600000.SH"
    assert record.exchange is Exchange.SSE
    assert record.trade_date == date(2026, 9, 1)
    assert record.turnover_rate_pct == Decimal("1.2500")
    assert record.free_float_turnover_rate_pct == Decimal("1.5")
    assert record.volume_ratio == Decimal("0.80")
    assert record.pe_ttm == Decimal("-12.50")
    assert record.pb == Decimal("1.2")
    assert record.ps_ttm == Decimal("2.10")
    assert record.dividend_yield_ttm_pct == Decimal("0.5500")
    assert record.total_shares == 100_000_001
    assert record.circulating_shares == 80_000_000
    assert record.free_float_shares == 60_001_234
    assert record.total_market_cap_cny == Decimal("1234567890.000")
    assert record.circulating_market_cap_cny == Decimal("987654321.0000")
    assert record.pit.event_time == datetime(2026, 9, 1, 7, tzinfo=UTC)
    assert record.pit.available_at == OBSERVED_AT
    assert record.pit.observed_at == OBSERVED_AT
    assert record.pit.ingested_at == OBSERVED_AT
    assert record.pit.ingestion_run_id == "indicator-run:001"
    assert record.primary_key == ("600000.SH", date(2026, 9, 1), "tushare")


def test_normalizer_preserves_documented_metric_nulls_without_imputation() -> None:
    null_metrics = {
        field: None
        for field in TUSHARE_DAILY_INDICATOR_COLUMNS
        if field not in {"ts_code", "trade_date"}
    }

    record = normalize_tushare_daily_indicators(
        indicator_result((source_row(**null_metrics),))
    ).records[0]

    assert record.turnover_rate_pct is None
    assert record.free_float_turnover_rate_pct is None
    assert record.volume_ratio is None
    assert record.total_market_cap_cny is None
    assert record.circulating_market_cap_cny is None
    assert record.total_shares is None
    assert record.circulating_shares is None
    assert record.free_float_shares is None
    assert record.pe_ttm is None
    assert record.pb is None
    assert record.ps_ttm is None
    assert record.dividend_yield_ttm_pct is None


def test_normalizer_maps_three_explicit_exchange_suffixes_and_sorts() -> None:
    result = indicator_result(
        (
            source_row(ts_code="920000.BJ"),
            source_row(ts_code="600000.SH"),
            source_row(ts_code="000001.SZ"),
        )
    )

    batch = normalize_tushare_daily_indicators(result)

    assert tuple((record.symbol, record.exchange) for record in batch.records) == (
        ("000001.SZ", Exchange.SZSE),
        ("600000.SH", Exchange.SSE),
        ("920000.BJ", Exchange.BSE),
    )


def test_adapter_to_normalizer_keeps_one_run_id_and_exact_projection() -> None:
    client = FakeTushareDailyIndicatorClient([source_row()])
    adapter = TushareAdapter(client=client, clock=lambda: OBSERVED_AT)

    provider_result = adapter.fetch(indicator_request(request_id="indicator-orchestration.42"))
    batch = normalize_tushare_daily_indicators(provider_result)

    assert set(TUSHARE_DAILY_INDICATOR_COLUMNS) == set(TUSHARE_DAILY_INDICATOR_FIELDS.split(","))
    assert provider_result.request_id == "indicator-orchestration.42"
    assert batch.request_id == "indicator-orchestration.42"
    assert batch.records[0].pit.ingestion_run_id == "indicator-orchestration.42"


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (indicator_result(provider="akshare"), "expected provider"),
        (indicator_result(dataset=DatasetName.DAILY_BAR), "expected dataset"),
        (indicator_result(source_schema_version=None), "source_schema_version"),
        (
            indicator_result(source_schema_version="tushare.daily_basic.source.v2"),
            "source_schema_version",
        ),
        (indicator_result((source_row(extra="drift"),)), "extra="),
        (
            indicator_result(
                ({key: value for key, value in source_row().items() if key != "total_mv"},)
            ),
            "missing=",
        ),
        (indicator_result(()), "at least one row"),
    ],
)
def test_normalizer_rejects_wrong_boundary_version_schema_and_empty_batches(
    result: ProviderResult,
    message: str,
) -> None:
    with pytest.raises(ProviderSchemaError, match=message):
        normalize_tushare_daily_indicators(result)


@pytest.mark.parametrize("field_name", ["ts_code", "trade_date"])
def test_normalizer_rejects_null_identity_fields(field_name: str) -> None:
    with pytest.raises(NormalizationError, match="must not be null"):
        normalize_tushare_daily_indicators(indicator_result((source_row(**{field_name: None}),)))


@pytest.mark.parametrize(
    ("field_name", "unsafe"),
    [
        ("turnover_rate", True),
        ("turnover_rate_f", -0.01),
        ("volume_ratio", "-0.1"),
        ("pe_ttm", " NaN"),
        ("pb", "not-a-number"),
        ("dv_ttm", -1),
        ("total_share", "1.00001"),
        ("float_share", -1),
        ("free_share", False),
        ("total_mv", -0.01),
        ("circ_mv", "Infinity"),
    ],
)
def test_normalizer_rejects_unsafe_or_invalid_numeric_metrics(
    field_name: str,
    unsafe: object,
) -> None:
    with pytest.raises((NormalizationError, pydantic.ValidationError)):
        normalize_tushare_daily_indicators(indicator_result((source_row(**{field_name: unsafe}),)))


@pytest.mark.parametrize("unsafe", [nan, inf, -inf])
def test_normalizer_rejects_nonfinite_metrics_after_model_bypass(unsafe: float) -> None:
    valid = indicator_result()
    result = ProviderResult.model_construct(
        provider="tushare",
        dataset=DatasetName.DAILY_INDICATOR,
        request=valid.request,
        request_fingerprint=valid.request_fingerprint,
        observed_at=OBSERVED_AT,
        source_columns=valid.source_columns,
        source_header_evidence=valid.source_header_evidence,
        rows=(source_row(pe_ttm=unsafe),),
        request_id=valid.request_id,
        source_schema_version=SOURCE_SCHEMA_VERSION,
        warnings=(),
    )

    with pytest.raises(NormalizationError, match=r"NaN|Infinity"):
        normalize_tushare_daily_indicators(result)


@pytest.mark.parametrize(
    "updates",
    [
        {"total_share": 100, "float_share": 101},
        {"float_share": 100, "free_share": 101},
        {"total_share": 100, "free_share": 101},
        {"total_mv": 100, "circ_mv": 101},
    ],
)
def test_normalizer_rejects_inconsistent_share_and_capitalization_totals(
    updates: dict[str, object],
) -> None:
    with pytest.raises(pydantic.ValidationError, match="cannot exceed"):
        normalize_tushare_daily_indicators(indicator_result((source_row(**updates),)))


@pytest.mark.parametrize(
    "symbol",
    ["600000", "sh.600000", "600000.sh", "600000.SH ", "600000.SHX"],
)
def test_normalizer_rejects_noncanonical_symbols(symbol: str) -> None:
    with pytest.raises(NormalizationError, match=r"ts_code|symbol"):
        normalize_tushare_daily_indicators(indicator_result((source_row(ts_code=symbol),)))


@pytest.mark.parametrize(
    "trade_date",
    [20260901, "2026-09-01", "20260230", "2026091"],
)
def test_normalizer_rejects_nonexact_trade_dates(trade_date: object) -> None:
    with pytest.raises(NormalizationError, match="YYYYMMDD"):
        normalize_tushare_daily_indicators(indicator_result((source_row(trade_date=trade_date),)))


def test_normalizer_requires_post_close_observation_and_aware_times() -> None:
    before_close = datetime(2026, 9, 1, 6, 59, tzinfo=UTC)
    with pytest.raises(NormalizationError, match="observed before"):
        normalize_tushare_daily_indicators(indicator_result(observed_at=before_close))

    valid = indicator_result()
    naive_result = ProviderResult.model_construct(
        provider="tushare",
        dataset=DatasetName.DAILY_INDICATOR,
        request=valid.request,
        request_fingerprint=valid.request_fingerprint,
        observed_at=datetime(2026, 9, 1, 16, 30),
        source_columns=valid.source_columns,
        source_header_evidence=valid.source_header_evidence,
        rows=valid.rows,
        request_id=valid.request_id,
        source_schema_version=SOURCE_SCHEMA_VERSION,
        warnings=(),
    )
    with pytest.raises(NormalizationError, match="timezone-aware"):
        normalize_tushare_daily_indicators(naive_result)


def test_normalizer_pins_availability_and_allows_later_ingestion() -> None:
    ingested_at = OBSERVED_AT + timedelta(minutes=2)

    record = normalize_tushare_daily_indicators(
        indicator_result(),
        ingested_at=ingested_at,
    ).records[0]

    assert record.pit.available_at == OBSERVED_AT
    assert record.pit.observed_at == OBSERVED_AT
    assert record.pit.ingested_at == ingested_at

    with pytest.raises(NormalizationError, match="timezone-aware"):
        normalize_tushare_daily_indicators(
            indicator_result(),
            ingested_at=datetime(2026, 9, 1, 16, 32),
        )


def test_duplicate_indicator_keys_fail_the_quality_gate() -> None:
    with pytest.raises(DataQualityError, match="DUPLICATE_PRIMARY_KEY"):
        normalize_tushare_daily_indicators(indicator_result((source_row(), source_row())))


def test_schema_fingerprint_matches_exact_versioned_projection() -> None:
    batch = normalize_tushare_daily_indicators(indicator_result())
    reordered = dict(reversed(tuple(source_row().items())))

    assert (
        batch.schema_fingerprint
        == normalize_tushare_daily_indicators(indicator_result((reordered,))).schema_fingerprint
    )
