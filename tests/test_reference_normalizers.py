from __future__ import annotations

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
    BAOSTOCK_DAILY_COLUMNS,
    BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
    CurrentSecurityIdentityObservation,
    NormalizationError,
    ProviderSchemaError,
    normalize_akshare_current_identities,
    normalize_akshare_symbol,
    normalize_baostock_current_identities,
    normalize_baostock_daily_bars,
    normalize_baostock_symbol,
    normalize_baostock_trade_dates,
    normalize_tushare_symbol,
    normalize_tushare_trade_calendar,
    schema_fingerprint,
)
from ashare_decision_engine.data.providers import BAOSTOCK_DAILY_FIELDS
from ashare_decision_engine.data.quality import DataQualityError
from ashare_decision_engine.data.security_master import Exchange

OBSERVED_AT = datetime(2026, 9, 1, 12, tzinfo=UTC)
_DEFAULT_SOURCE_SCHEMA_VERSION = object()
_SOURCE_SCHEMA_VERSION_BY_ENDPOINT = {
    ("tushare", DatasetName.TRADING_CALENDAR): "tushare.trade_cal.source.v1",
    (
        "akshare",
        DatasetName.SECURITY_MASTER,
    ): "akshare.stock_info_a_code_name.current.source.v1",
    (
        "baostock",
        DatasetName.TRADING_CALENDAR,
    ): "baostock.query_trade_dates.source.v1",
    (
        "baostock",
        DatasetName.SECURITY_MASTER,
    ): "baostock.query_stock_basic.current.source.v1",
    (
        "baostock",
        DatasetName.DAILY_BAR,
    ): BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
}
_SOURCE_COLUMNS_BY_ENDPOINT = {
    ("tushare", DatasetName.TRADING_CALENDAR): (
        "exchange",
        "cal_date",
        "is_open",
        "pretrade_date",
    ),
    ("akshare", DatasetName.SECURITY_MASTER): ("code", "name"),
    ("baostock", DatasetName.TRADING_CALENDAR): (
        "calendar_date",
        "is_trading_day",
    ),
    ("baostock", DatasetName.SECURITY_MASTER): (
        "code",
        "code_name",
        "ipoDate",
        "outDate",
        "type",
        "status",
    ),
    ("baostock", DatasetName.DAILY_BAR): tuple(BAOSTOCK_DAILY_FIELDS.split(",")),
}


def provider_result(
    provider: str,
    dataset: DatasetName,
    rows: tuple[dict[str, Any], ...],
    *,
    observed_at: datetime = OBSERVED_AT,
    source_schema_version: object = _DEFAULT_SOURCE_SCHEMA_VERSION,
) -> ProviderResult:
    if source_schema_version is _DEFAULT_SOURCE_SCHEMA_VERSION:
        normalized_source_schema_version = _SOURCE_SCHEMA_VERSION_BY_ENDPOINT.get(
            (provider, dataset),
            "fixture.source.v1",
        )
    elif source_schema_version is None or isinstance(source_schema_version, str):
        normalized_source_schema_version = source_schema_version
    else:  # defensive test-helper boundary
        raise TypeError("source_schema_version must be a string or None")
    request_id = f"{provider}-request"
    request = DataRequest(dataset=dataset, request_id=request_id)
    source_columns = (
        tuple(rows[0])
        if rows
        else _SOURCE_COLUMNS_BY_ENDPOINT.get((provider, dataset), ("fixture",))
    )
    return ProviderResult(
        provider=provider,
        dataset=dataset,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=source_columns,
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=rows,
        request_id=request_id,
        source_schema_version=normalized_source_schema_version,
    )


def tushare_calendar_result(
    rows: tuple[dict[str, Any], ...] | None = None,
) -> ProviderResult:
    actual_rows = rows or (
        {
            "exchange": "SSE",
            "cal_date": "20260904",
            "is_open": 1,
            "pretrade_date": "20260903",
        },
        {
            "exchange": "SSE",
            "cal_date": "20260905",
            "is_open": "0",
            "pretrade_date": "20260904",
        },
        {
            "exchange": "SSE",
            "cal_date": "20260907",
            "is_open": "1",
            "pretrade_date": "20260904",
        },
    )
    return provider_result("tushare", DatasetName.TRADING_CALENDAR, actual_rows)


def baostock_calendar_result() -> ProviderResult:
    return provider_result(
        "baostock",
        DatasetName.TRADING_CALENDAR,
        (
            {"calendar_date": "2026-09-04", "is_trading_day": "1"},
            {"calendar_date": "2026-09-05", "is_trading_day": "0"},
            {"calendar_date": "2026-09-07", "is_trading_day": 1},
        ),
    )


def baostock_daily_request(
    *,
    symbols: tuple[str, ...] = ("600000.SH",),
    start_date: date | None = date(2026, 9, 1),
    end_date: date | None = date(2026, 9, 2),
    as_of: datetime | None = None,
    options: dict[str, object] | None = None,
) -> DataRequest:
    return DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id="baostock-daily-normalizer:001",
        start_date=start_date,
        end_date=end_date,
        symbols=symbols,
        as_of=as_of,
        options=({"frequency": "d", "adjustflag": "3"} if options is None else options),
    )


def baostock_daily_row(**updates: object) -> dict[str, object]:
    row: dict[str, object] = {
        "date": "2026-09-01",
        "code": "sh.600000",
        "open": "10.10",
        "high": "10.80",
        "low": "9.90",
        "close": "10.50",
        "preclose": "10.00",
        "volume": "100000",
        "amount": "1040000.00",
        "adjustflag": "3",
        "tradestatus": "1",
    }
    row.update(updates)
    return row


def baostock_daily_result(
    rows: tuple[dict[str, object], ...] | None = None,
    *,
    request: DataRequest | None = None,
    observed_at: datetime = OBSERVED_AT,
) -> ProviderResult:
    actual_rows = (baostock_daily_row(),) if rows is None else rows
    actual_request = baostock_daily_request() if request is None else request
    request_id = actual_request.request_id
    assert request_id is not None
    return ProviderResult(
        provider="baostock",
        dataset=DatasetName.DAILY_BAR,
        request=actual_request,
        request_fingerprint=request_fingerprint(actual_request),
        observed_at=observed_at,
        source_columns=(
            tuple(actual_rows[0]) if actual_rows else tuple(BAOSTOCK_DAILY_FIELDS.split(","))
        ),
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if actual_rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=actual_rows,
        request_id=request_id,
        source_schema_version=BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
    )


@pytest.mark.parametrize(
    "provider_symbol, exchange, expected",
    [
        ("000001.SZ", Exchange.SZSE, "000001.SZ"),
        ("600000.SH", Exchange.SSE, "600000.SH"),
        ("920000.BJ", Exchange.BSE, "920000.BJ"),
    ],
)
def test_tushare_symbol_requires_matching_explicit_exchange(
    provider_symbol: str,
    exchange: Exchange,
    expected: str,
) -> None:
    assert normalize_tushare_symbol(provider_symbol, exchange) == expected


@pytest.mark.parametrize(
    "provider_symbol, exchange",
    [
        ("000001.SZ", Exchange.SSE),
        ("000001", Exchange.SZSE),
        ("000001.sz", Exchange.SZSE),
        ("000001.SZ ", Exchange.SZSE),
    ],
)
def test_tushare_symbol_rejects_mismatch_or_coercion(
    provider_symbol: str,
    exchange: Exchange,
) -> None:
    with pytest.raises(NormalizationError):
        normalize_tushare_symbol(provider_symbol, exchange)


def test_baostock_and_akshare_symbols_are_explicit() -> None:
    assert normalize_baostock_symbol("sh.600000") == ("600000.SH", Exchange.SSE)
    assert normalize_baostock_symbol("sz.000001") == ("000001.SZ", Exchange.SZSE)
    assert normalize_akshare_symbol("600000", Exchange.SSE) == "600000.SH"
    assert normalize_akshare_symbol("600000", Exchange.BSE) == "600000.BJ"

    with pytest.raises(NormalizationError, match="exact sh"):
        normalize_baostock_symbol("SH.600000")
    with pytest.raises(NormalizationError, match="six-digit"):
        normalize_akshare_symbol(600000, Exchange.SSE)
    with pytest.raises(NormalizationError, match="explicit Exchange"):
        normalize_akshare_symbol("600000", "SSE")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("canonical_symbol", "provider_symbol", "exchange"),
    [
        ("600000.SH", "sh.600000", Exchange.SSE),
        ("000001.SZ", "sz.000001", Exchange.SZSE),
    ],
)
def test_baostock_daily_normalizes_documented_units_and_conservative_pit(
    canonical_symbol: str,
    provider_symbol: str,
    exchange: Exchange,
) -> None:
    result = baostock_daily_result(
        (baostock_daily_row(code=provider_symbol),),
        request=baostock_daily_request(symbols=(canonical_symbol,)),
    )

    batch = normalize_baostock_daily_bars(result)
    record = batch.records[0]

    assert record.symbol == canonical_symbol
    assert record.exchange is exchange
    assert record.trade_date == date(2026, 9, 1)
    assert record.open == Decimal("10.10")
    assert record.high == Decimal("10.80")
    assert record.low == Decimal("9.90")
    assert record.close == Decimal("10.50")
    assert record.pre_close == Decimal("10.00")
    assert record.volume_shares == 100_000
    assert record.amount_cny == Decimal("1040000.00")
    assert record.price_adjustment == "unadjusted"
    assert record.pit.event_time == datetime(2026, 9, 1, 7, tzinfo=UTC)
    assert record.pit.available_at == OBSERVED_AT
    assert record.pit.observed_at == OBSERVED_AT
    assert record.pit.ingested_at == OBSERVED_AT
    assert record.pit.provider == "baostock"


def test_baostock_daily_accepts_multi_symbol_scope_and_sorts_canonical_rows() -> None:
    result = baostock_daily_result(
        (
            baostock_daily_row(code="sh.600000"),
            baostock_daily_row(code="sz.000001"),
        ),
        request=baostock_daily_request(symbols=("000001.SZ", "600000.SH")),
    )

    batch = normalize_baostock_daily_bars(result)

    assert tuple((record.symbol, record.exchange) for record in batch.records) == (
        ("000001.SZ", Exchange.SZSE),
        ("600000.SH", Exchange.SSE),
    )


@pytest.mark.parametrize(
    "data_request",
    [
        baostock_daily_request(symbols=()),
        baostock_daily_request(symbols=("600000.SH", "000001.SZ")),
        baostock_daily_request(symbols=("600000.SH", "600000.SH")),
        baostock_daily_request(symbols=("920000.BJ",)),
        baostock_daily_request(symbols=("600000.sh",)),
        baostock_daily_request(start_date=None),
        baostock_daily_request(end_date=None),
        baostock_daily_request(as_of=OBSERVED_AT),
        baostock_daily_request(options={}),
        baostock_daily_request(options={"frequency": "d", "adjustflag": "3", "extra": "drift"}),
        baostock_daily_request(options={"frequency": "5", "adjustflag": "3"}),
        baostock_daily_request(options={"frequency": "d", "adjustflag": "1"}),
    ],
)
def test_baostock_daily_normalizer_rejects_non_exact_request_scope(
    data_request: DataRequest,
) -> None:
    with pytest.raises(NormalizationError, match="BaoStock daily request"):
        normalize_baostock_daily_bars(baostock_daily_result(request=data_request))


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (baostock_daily_row(code="sz.000001"), "symbol scope"),
        (baostock_daily_row(date="2026-08-31"), "date scope"),
        (baostock_daily_row(adjustflag="1"), "adjustflag"),
        (baostock_daily_row(adjustflag=3), "adjustflag"),
        (baostock_daily_row(tradestatus="0"), "tradestatus"),
        (baostock_daily_row(tradestatus=1), "tradestatus"),
    ],
)
def test_baostock_daily_normalizer_rechecks_row_scope_and_trade_state(
    row: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(NormalizationError, match=message):
        normalize_baostock_daily_bars(baostock_daily_result((row,)))


@pytest.mark.parametrize(
    ("field_name", "unsafe"),
    [
        ("open", 10.1),
        ("high", True),
        ("low", " 9.90"),
        ("close", "1e1"),
        ("preclose", "NaN"),
        ("volume", "100000.0"),
        ("volume", -1),
        ("amount", "Infinity"),
        ("amount", "-1"),
    ],
)
def test_baostock_daily_normalizer_rejects_non_native_numeric_scalars(
    field_name: str,
    unsafe: object,
) -> None:
    with pytest.raises((NormalizationError, pydantic.ValidationError)):
        normalize_baostock_daily_bars(
            baostock_daily_result((baostock_daily_row(**{field_name: unsafe}),))
        )


@pytest.mark.parametrize(
    "source_columns",
    [
        tuple(column for column in BAOSTOCK_DAILY_FIELDS.split(",") if column != "amount"),
        (*BAOSTOCK_DAILY_FIELDS.split(","), "unexpected"),
    ],
)
def test_baostock_daily_normalizer_rejects_source_header_drift(
    source_columns: tuple[str, ...],
) -> None:
    result = baostock_daily_result().model_copy(update={"source_columns": source_columns})

    with pytest.raises(ProviderSchemaError, match="source header"):
        normalize_baostock_daily_bars(result)


def test_baostock_daily_normalizer_accepts_exact_declared_empty_projection() -> None:
    result = baostock_daily_result(())

    batch = normalize_baostock_daily_bars(result)

    assert batch.records == ()
    assert batch.source_columns == tuple(BAOSTOCK_DAILY_FIELDS.split(","))
    assert batch.source_header_evidence is SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (
            baostock_daily_result(()).model_copy(
                update={
                    "source_columns": tuple(
                        column for column in BAOSTOCK_DAILY_FIELDS.split(",") if column != "amount"
                    )
                }
            ),
            "source header",
        ),
        (
            baostock_daily_result(()).model_copy(
                update={"source_header_evidence": SourceHeaderEvidence.OBSERVED}
            ),
            "at least one row",
        ),
        (
            baostock_daily_result().model_copy(
                update={"source_header_evidence": (SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION)}
            ),
            "cannot accompany source rows",
        ),
    ],
)
def test_baostock_daily_normalizer_rejects_forged_empty_evidence(
    result: ProviderResult,
    message: str,
) -> None:
    with pytest.raises(ProviderSchemaError, match=message):
        normalize_baostock_daily_bars(result)


def test_baostock_daily_normalizer_rejects_duplicate_batches() -> None:

    with pytest.raises(DataQualityError, match="DUPLICATE_PRIMARY_KEY"):
        normalize_baostock_daily_bars(
            baostock_daily_result((baostock_daily_row(), baostock_daily_row()))
        )


def test_baostock_daily_normalizer_enforces_pit_order() -> None:
    with pytest.raises(NormalizationError, match="observed before"):
        normalize_baostock_daily_bars(
            baostock_daily_result(observed_at=datetime(2026, 9, 1, 6, 59, tzinfo=UTC))
        )

    with pytest.raises(NormalizationError, match="timezone-aware"):
        normalize_baostock_daily_bars(
            baostock_daily_result(),
            ingested_at=datetime(2026, 9, 1, 12),
        )

    with pytest.raises(pydantic.ValidationError, match="observed_at cannot be later"):
        normalize_baostock_daily_bars(
            baostock_daily_result(),
            ingested_at=datetime(2026, 9, 1, 11, 59, tzinfo=UTC),
        )


def test_baostock_daily_schema_matches_exact_requested_projection() -> None:
    batch = normalize_baostock_daily_bars(baostock_daily_result())
    reordered = baostock_daily_result((dict(reversed(tuple(baostock_daily_row().items()))),))

    assert set(BAOSTOCK_DAILY_COLUMNS) == set(BAOSTOCK_DAILY_FIELDS.split(","))
    assert batch.schema_fingerprint == normalize_baostock_daily_bars(reordered).schema_fingerprint


def test_tushare_calendar_derives_links_and_defaults_availability_to_observation() -> None:
    batch = normalize_tushare_trade_calendar(tushare_calendar_result())

    assert batch.provider == "tushare"
    assert batch.dataset is DatasetName.TRADING_CALENDAR
    assert len(batch.schema_fingerprint) == 64
    assert tuple(record.session_date for record in batch.records) == (
        date(2026, 9, 4),
        date(2026, 9, 5),
        date(2026, 9, 7),
    )
    assert batch.records[0].next_open_session == date(2026, 9, 7)
    assert batch.records[1].previous_open_session == date(2026, 9, 4)
    assert batch.records[1].next_open_session == date(2026, 9, 7)
    assert batch.records[2].previous_open_session == date(2026, 9, 4)
    assert batch.records[0].pit.available_at == OBSERVED_AT
    assert batch.records[0].pit.observed_at == OBSERVED_AT
    assert batch.records[0].pit.event_time == datetime(2026, 9, 3, 16, tzinfo=UTC)


def test_tushare_calendar_rejects_undocumented_bse_exchange() -> None:
    result = tushare_calendar_result(
        (
            {
                "exchange": "BSE",
                "cal_date": "20260904",
                "is_open": 1,
                "pretrade_date": "20260903",
            },
        )
    )

    with pytest.raises(NormalizationError, match="calendar exchange"):
        normalize_tushare_trade_calendar(result)


def test_schema_fingerprint_is_stable_across_row_and_column_order() -> None:
    original = tushare_calendar_result()
    reversed_rows = tuple(
        {
            "pretrade_date": row["pretrade_date"],
            "is_open": row["is_open"],
            "cal_date": row["cal_date"],
            "exchange": row["exchange"],
        }
        for row in reversed(original.model_dump()["rows"])
    )
    reordered = provider_result(
        "tushare",
        DatasetName.TRADING_CALENDAR,
        reversed_rows,
    )

    assert (
        normalize_tushare_trade_calendar(original).schema_fingerprint
        == normalize_tushare_trade_calendar(reordered).schema_fingerprint
    )


def test_schema_fingerprint_changes_when_only_source_version_changes() -> None:
    common = {
        "provider": "tushare",
        "dataset": DatasetName.TRADING_CALENDAR,
        "columns": frozenset({"exchange", "cal_date", "is_open", "pretrade_date"}),
    }

    version_one = schema_fingerprint(
        source_schema_version="tushare.trade_cal.source.v1",
        **common,
    )
    version_two = schema_fingerprint(
        source_schema_version="tushare.trade_cal.source.v2",
        **common,
    )

    assert version_one != version_two


def test_source_version_is_checked_before_row_shape() -> None:
    drifted = provider_result(
        "tushare",
        DatasetName.TRADING_CALENDAR,
        ({"unexpected": "column"},),
        source_schema_version="tushare.trade_cal.source.v2",
    )

    with pytest.raises(ProviderSchemaError, match="source_schema_version"):
        normalize_tushare_trade_calendar(drifted)


@pytest.mark.parametrize("source_schema_version", [None, "unexpected.source.v2"])
@pytest.mark.parametrize(
    ("result", "normalizer"),
    [
        (
            tushare_calendar_result(),
            lambda result: normalize_tushare_trade_calendar(result),
        ),
        (
            provider_result(
                "akshare",
                DatasetName.SECURITY_MASTER,
                ({"code": "600000", "name": "浦发银行"},),
            ),
            lambda result: normalize_akshare_current_identities(
                result,
                exchange_by_code={"600000": Exchange.SSE},
            ),
        ),
        (
            baostock_calendar_result(),
            lambda result: normalize_baostock_trade_dates(
                result,
                exchange=Exchange.SSE,
            ),
        ),
        (
            provider_result(
                "baostock",
                DatasetName.SECURITY_MASTER,
                (
                    {
                        "code": "sh.600000",
                        "code_name": "浦发银行",
                        "ipoDate": "1999-11-10",
                        "outDate": "",
                        "type": "1",
                        "status": "1",
                    },
                ),
            ),
            lambda result: normalize_baostock_current_identities(result),
        ),
        (
            baostock_daily_result(),
            lambda result: normalize_baostock_daily_bars(result),
        ),
    ],
)
def test_reference_normalizers_require_exact_source_schema_version(
    result: ProviderResult,
    normalizer: Any,
    source_schema_version: str | None,
) -> None:
    mismatched = result.model_copy(update={"source_schema_version": source_schema_version})

    with pytest.raises(ProviderSchemaError, match="source_schema_version"):
        normalizer(mismatched)


@pytest.mark.parametrize(
    "result, message",
    [
        (
            provider_result(
                "akshare",
                DatasetName.TRADING_CALENDAR,
                (
                    {
                        "exchange": "SSE",
                        "cal_date": "20260904",
                        "is_open": 1,
                        "pretrade_date": "20260903",
                    },
                ),
            ),
            "expected provider",
        ),
        (
            provider_result(
                "tushare",
                DatasetName.SECURITY_MASTER,
                (
                    {
                        "exchange": "SSE",
                        "cal_date": "20260904",
                        "is_open": 1,
                        "pretrade_date": "20260903",
                    },
                ),
            ),
            "expected dataset",
        ),
        (
            provider_result(
                "tushare",
                DatasetName.TRADING_CALENDAR,
                ({"exchange": "SSE", "cal_date": "20260904", "is_open": 1},),
            ),
            "missing=",
        ),
        (
            provider_result(
                "tushare",
                DatasetName.TRADING_CALENDAR,
                (
                    {
                        "exchange": "SSE",
                        "cal_date": "20260904",
                        "is_open": 1,
                        "pretrade_date": "20260903",
                        "unexpected": "drift",
                    },
                ),
            ),
            "extra=",
        ),
        (
            provider_result("tushare", DatasetName.TRADING_CALENDAR, ()),
            "at least one row",
        ),
    ],
)
def test_calendar_rejects_wrong_boundary_schema_and_empty_batches(
    result: ProviderResult,
    message: str,
) -> None:
    with pytest.raises(ProviderSchemaError, match=message):
        normalize_tushare_trade_calendar(result)


@pytest.mark.parametrize("bad_flag", [True, False, 2, -1, "true", " 1", 1.0])
def test_calendar_flags_are_never_truthy_coerced(bad_flag: object) -> None:
    result = tushare_calendar_result(
        (
            {
                "exchange": "SSE",
                "cal_date": "20260904",
                "is_open": bad_flag,
                "pretrade_date": "20260903",
            },
        )
    )

    with pytest.raises(NormalizationError, match="exactly"):
        normalize_tushare_trade_calendar(result)


@pytest.mark.parametrize("bad_date", [20260904, "2026-09-04", "20260230", "2026094"])
def test_tushare_calendar_dates_are_exact_and_valid(bad_date: object) -> None:
    result = tushare_calendar_result(
        (
            {
                "exchange": "SSE",
                "cal_date": bad_date,
                "is_open": 1,
                "pretrade_date": "20260903",
            },
        )
    )

    with pytest.raises(NormalizationError, match="YYYYMMDD"):
        normalize_tushare_trade_calendar(result)


@pytest.mark.parametrize("unsafe", [None, nan, inf, -inf])
def test_source_rows_reject_null_and_non_finite_values(unsafe: object) -> None:
    valid = tushare_calendar_result()
    result = ProviderResult.model_construct(
        provider="tushare",
        dataset=DatasetName.TRADING_CALENDAR,
        request=valid.request,
        request_fingerprint=valid.request_fingerprint,
        observed_at=OBSERVED_AT,
        source_columns=valid.source_columns,
        source_header_evidence=valid.source_header_evidence,
        rows=(
            {
                "exchange": "SSE",
                "cal_date": "20260904",
                "is_open": unsafe,
                "pretrade_date": "20260903",
            },
        ),
        request_id=valid.request_id,
        source_schema_version="tushare.trade_cal.source.v1",
        warnings=(),
    )

    with pytest.raises(NormalizationError, match=r"null|NaN|Infinity"):
        normalize_tushare_trade_calendar(result)


def test_naive_timestamps_are_rejected_even_when_model_validation_was_bypassed() -> None:
    valid = tushare_calendar_result()
    result = ProviderResult.model_construct(
        provider="tushare",
        dataset=DatasetName.TRADING_CALENDAR,
        request=valid.request,
        request_fingerprint=valid.request_fingerprint,
        observed_at=datetime(2026, 9, 1, 12),
        source_columns=valid.source_columns,
        source_header_evidence=valid.source_header_evidence,
        rows=valid.rows,
        request_id=valid.request_id,
        source_schema_version="tushare.trade_cal.source.v1",
        warnings=(),
    )

    with pytest.raises(NormalizationError, match="timezone-aware"):
        normalize_tushare_trade_calendar(result)
    with pytest.raises(NormalizationError, match="timezone-aware"):
        normalize_tushare_trade_calendar(
            tushare_calendar_result(),
            available_at=datetime(2026, 8, 1),
        )


def test_baostock_calendar_requires_exchange_and_derives_links() -> None:
    batch = normalize_baostock_trade_dates(
        baostock_calendar_result(),
        exchange=Exchange.SSE,
        available_at=datetime(2026, 8, 1, tzinfo=UTC),
    )

    assert tuple(record.exchange for record in batch.records) == (Exchange.SSE,) * 3
    assert batch.records[1].previous_open_session == date(2026, 9, 4)
    assert batch.records[1].next_open_session == date(2026, 9, 7)
    assert batch.records[0].pit.available_at == datetime(2026, 8, 1, tzinfo=UTC)
    with pytest.raises(NormalizationError, match="exchange must be explicit"):
        normalize_baostock_trade_dates(
            baostock_calendar_result(),
            exchange="SZSE",  # type: ignore[arg-type]
        )
    for unsupported_exchange in (Exchange.SZSE, Exchange.BSE):
        with pytest.raises(NormalizationError, match="only for SSE"):
            normalize_baostock_trade_dates(
                baostock_calendar_result(),
                exchange=unsupported_exchange,
            )


def test_akshare_current_identity_requires_exact_exchange_bindings() -> None:
    result = provider_result(
        "akshare",
        DatasetName.SECURITY_MASTER,
        (
            {"code": "600000", "name": "浦发银行"},
            {"code": "920000", "name": "北交示例"},
        ),
    )
    batch = normalize_akshare_current_identities(
        result,
        exchange_by_code={"600000": Exchange.SSE, "920000": Exchange.BSE},
    )

    assert tuple(record.symbol for record in batch.records) == (
        "600000.SH",
        "920000.BJ",
    )
    assert all(
        record.observation_scope == "current_identity_cross_check_only"
        and record.historical_membership_eligible is False
        for record in batch.records
    )
    with pytest.raises(NormalizationError, match="exactly cover"):
        normalize_akshare_current_identities(
            result,
            exchange_by_code={"600000": Exchange.SSE},
        )
    with pytest.raises(NormalizationError, match="extra"):
        normalize_akshare_current_identities(
            result,
            exchange_by_code={
                "600000": Exchange.SSE,
                "920000": Exchange.BSE,
                "000001": Exchange.SZSE,
            },
        )


def test_baostock_current_identity_is_frozen_current_only_evidence() -> None:
    result = provider_result(
        "baostock",
        DatasetName.SECURITY_MASTER,
        (
            {
                "code": "sh.600000",
                "code_name": " 浦发银行 ",
                "ipoDate": "1999-11-10",
                "outDate": "",
                "type": "1",
                "status": "1",
            },
            {
                "code": "sz.000001",
                "code_name": "平安银行",
                "ipoDate": "1991-04-03",
                "outDate": "2026-08-31",
                "type": 1,
                "status": 0,
            },
        ),
    )
    batch = normalize_baostock_current_identities(result)

    assert tuple(record.symbol for record in batch.records) == (
        "000001.SZ",
        "600000.SH",
    )
    listed = next(record for record in batch.records if record.symbol == "600000.SH")
    assert listed.observed_name == "浦发银行"
    assert listed.provider_reported_list_date == date(1999, 11, 10)
    assert listed.provider_reported_delist_date is None
    assert listed.provider_reported_is_listed is True
    assert listed.historical_membership_eligible is False
    assert "effective_from" not in CurrentSecurityIdentityObservation.model_fields

    with pytest.raises(pydantic.ValidationError, match="frozen"):
        listed.observed_name = "changed"


@pytest.mark.parametrize(
    "field, value, message",
    [
        ("code", "600000", "exact sh"),
        ("ipoDate", "19991110", "YYYY-MM-DD"),
        ("type", "2", "stock type 1"),
        ("status", "listed", "exactly"),
    ],
)
def test_baostock_current_identity_rejects_invalid_provider_semantics(
    field: str,
    value: object,
    message: str,
) -> None:
    row: dict[str, object] = {
        "code": "sh.600000",
        "code_name": "浦发银行",
        "ipoDate": "1999-11-10",
        "outDate": "",
        "type": "1",
        "status": "1",
    }
    row[field] = value
    result = provider_result(
        "baostock",
        DatasetName.SECURITY_MASTER,
        (row,),
    )

    with pytest.raises((NormalizationError, pydantic.ValidationError), match=message):
        normalize_baostock_current_identities(result)


def test_current_observation_model_rejects_historical_fields() -> None:
    with pytest.raises(pydantic.ValidationError, match="Extra inputs"):
        CurrentSecurityIdentityObservation(
            symbol="600000.SH",
            provider_symbol="600000",
            exchange=Exchange.SSE,
            observed_name="浦发银行",
            provider="akshare",
            observed_at=OBSERVED_AT,
            ingested_at=OBSERVED_AT,
            request_id="request",
            effective_from=date(1999, 11, 10),  # type: ignore[call-arg]
        )
