from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime

import pydantic
import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderAdapter,
    SourceHeaderEvidence,
)
from ashare_decision_engine.data.normalizers import normalize_tushare_trade_calendar
from ashare_decision_engine.data.providers import (
    BAOSTOCK_DAILY_FIELDS,
    CURRENT_IDENTITY_SCOPE,
    TUSHARE_TRADE_CAL_FIELDS,
    AKShareAdapter,
    BaoStockAdapter,
    ProviderError,
    ProviderErrorCategory,
    TushareAdapter,
)

NOW = datetime(2026, 9, 2, 1, 30, tzinfo=UTC)


class FakeFrame:
    def __init__(
        self,
        rows: list[dict[str, object]],
        *,
        columns: tuple[str, ...] | None = None,
    ) -> None:
        self.rows = rows
        self.columns = columns if columns is not None else tuple(rows[0])

    def to_dict(self, *, orient: str) -> list[dict[str, object]]:
        assert orient == "records"
        return [dict(row) for row in self.rows]


class FakeTushareClient:
    def __init__(
        self,
        payload: object,
        *,
        failure: Exception | None = None,
    ) -> None:
        self.payload = payload
        self.failure = failure
        self.calls: list[dict[str, str]] = []

    def trade_cal(
        self,
        *,
        exchange: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object:
        self.calls.append(
            {
                "exchange": exchange,
                "start_date": start_date,
                "end_date": end_date,
                "fields": fields,
            }
        )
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
        raise AssertionError("reference-adapter tests must not call daily")

    def adj_factor(
        self,
        *,
        fields: str,
        ts_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object:
        raise AssertionError("reference-adapter tests must not call adj_factor")

    def suspend_d(
        self,
        *,
        fields: str,
        ts_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object:
        raise AssertionError("reference-adapter tests must not call suspend_d")


class FakeAKShareClient:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.calls = 0

    def stock_info_a_code_name(self) -> object:
        self.calls += 1
        return self.payload


class FakeCursor:
    def __init__(
        self,
        *,
        fields: list[str],
        rows: list[list[object]],
        error_code: str = "0",
        error_msg: str = "",
    ) -> None:
        self.fields = fields
        self.rows = rows
        self.error_code = error_code
        self.error_msg = error_msg
        self._index = -1

    def next(self) -> bool:
        self._index += 1
        return self._index < len(self.rows)

    def get_row_data(self) -> list[object]:
        return list(self.rows[self._index])


class FakeBaoStockClient:
    def __init__(
        self,
        *,
        calendar_payload: object | None = None,
        identity_payload: object | None = None,
        daily_payload: object | None = None,
        daily_payloads: Mapping[str, object] | None = None,
        daily_failures: Mapping[str, Exception] | None = None,
    ) -> None:
        self.calendar_payload = calendar_payload
        self.identity_payload = identity_payload
        self.daily_payload = daily_payload
        self.daily_payloads = daily_payloads
        self.daily_failures = daily_failures or {}
        self.calendar_calls: list[dict[str, str]] = []
        self.daily_calls: list[dict[str, str]] = []
        self.identity_calls = 0
        self.login_calls = 0
        self.logout_calls = 0

    def query_trade_dates(self, *, start_date: str, end_date: str) -> object:
        self.calendar_calls.append({"start_date": start_date, "end_date": end_date})
        return self.calendar_payload

    def query_stock_basic(self) -> object:
        self.identity_calls += 1
        return self.identity_payload

    def query_history_k_data_plus(
        self,
        *,
        code: str,
        fields: str,
        start_date: str,
        end_date: str,
        frequency: str,
        adjustflag: str,
    ) -> object:
        self.daily_calls.append(
            {
                "code": code,
                "fields": fields,
                "start_date": start_date,
                "end_date": end_date,
                "frequency": frequency,
                "adjustflag": adjustflag,
            }
        )
        failure = self.daily_failures.get(code)
        if failure is not None:
            raise failure
        if self.daily_payloads is not None:
            return self.daily_payloads[code]
        return self.daily_payload

    def login(self) -> object:
        self.login_calls += 1
        return type("LoginResult", (), {"error_code": "0"})()

    def logout(self) -> None:
        self.logout_calls += 1


def calendar_request(
    *,
    exchange: str = "SSE",
    request_id: str | None = None,
) -> DataRequest:
    return DataRequest(
        dataset=DatasetName.TRADING_CALENDAR,
        request_id=request_id,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 2),
        options={"exchange": exchange},
    )


def current_identity_request() -> DataRequest:
    return DataRequest(
        dataset=DatasetName.SECURITY_MASTER,
        options={"scope": CURRENT_IDENTITY_SCOPE},
    )


def baostock_daily_request(
    *,
    symbols: tuple[str, ...] = ("600000.SH",),
    start_date: date | None = date(2026, 9, 1),
    end_date: date | None = date(2026, 9, 2),
    as_of: datetime | None = None,
    options: Mapping[str, object] | None = None,
) -> DataRequest:
    return DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id="baostock-daily:001",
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


def test_adapters_satisfy_provider_protocol_without_fetching() -> None:
    adapters = (
        TushareAdapter(client=FakeTushareClient([])),
        AKShareAdapter(client=FakeAKShareClient([])),
        BaoStockAdapter(client=FakeBaoStockClient()),
    )

    assert all(isinstance(adapter, ProviderAdapter) for adapter in adapters)


@pytest.mark.parametrize("exchange", ["SSE", "SZSE"])
def test_tushare_calendar_translates_explicit_fields_and_preserves_rows(
    exchange: str,
) -> None:
    source_row = {
        "exchange": exchange,
        "cal_date": "20260901",
        "is_open": 1,
        "pretrade_date": "20260831",
    }
    client = FakeTushareClient(FakeFrame([source_row]))
    adapter = TushareAdapter(client=client, clock=lambda: NOW)

    result = adapter.fetch(calendar_request(exchange=exchange))

    assert client.calls == [
        {
            "exchange": exchange,
            "start_date": "20260901",
            "end_date": "20260902",
            "fields": TUSHARE_TRADE_CAL_FIELDS,
        }
    ]
    assert result.provider == "tushare"
    assert result.dataset is DatasetName.TRADING_CALENDAR
    assert result.observed_at == NOW
    assert dict(result.rows[0]) == source_row
    assert result.source_columns == tuple(TUSHARE_TRADE_CAL_FIELDS.split(","))
    assert result.source_header_evidence is SourceHeaderEvidence.OBSERVED
    assert result.source_schema_version == "tushare.trade_cal.source.v1"


def test_tushare_adapter_does_not_hide_upstream_schema_drift() -> None:
    source_row = {
        "exchange": "SSE",
        "cal_date": "20260901",
        "is_open": 1,
        "pretrade_date": "20260831",
        "new_provider_column": "visible-to-normalizer",
    }
    adapter = TushareAdapter(
        client=FakeTushareClient([source_row]),
        clock=lambda: NOW,
    )

    result = adapter.fetch(calendar_request())

    assert dict(result.rows[0]) == source_row


@pytest.mark.parametrize(
    "source_row",
    [
        {
            "exchange": "SZSE",
            "cal_date": "20260901",
            "is_open": 1,
            "pretrade_date": "20260831",
        },
        {
            "exchange": "SSE",
            "cal_date": "20260831",
            "is_open": 1,
            "pretrade_date": "20260830",
        },
        {
            "exchange": "SSE",
            "is_open": 1,
            "pretrade_date": "20260831",
        },
        {
            "exchange": "SSE",
            "cal_date": "20260230",
            "is_open": 1,
            "pretrade_date": "20260227",
        },
    ],
)
def test_tushare_calendar_rejects_rows_outside_requested_scope(
    source_row: dict[str, object],
) -> None:
    adapter = TushareAdapter(
        client=FakeTushareClient([source_row]),
        clock=lambda: NOW,
    )

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(calendar_request(exchange="SSE"))

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "exchange/date scope" in str(captured.value)


def test_tushare_calendar_allows_pretrade_date_before_requested_range() -> None:
    source_row = {
        "exchange": "SSE",
        "cal_date": "20260901",
        "is_open": 1,
        "pretrade_date": "20200101",
    }
    adapter = TushareAdapter(
        client=FakeTushareClient([source_row]),
        clock=lambda: NOW,
    )

    result = adapter.fetch(calendar_request(exchange="SSE"))

    assert dict(result.rows[0]) == source_row


def test_adapter_preserves_or_generates_request_id() -> None:
    client = FakeTushareClient(
        [
            {
                "exchange": "SSE",
                "cal_date": "20260901",
                "is_open": 1,
                "pretrade_date": "20260831",
            }
        ]
    )
    adapter = TushareAdapter(client=client, clock=lambda: NOW)

    coordinated = adapter.fetch(calendar_request(request_id="provider-run:20260902.001"))
    generated = adapter.fetch(calendar_request())

    assert coordinated.request_id == "provider-run:20260902.001"
    assert generated.request_id.startswith("tushare-")
    assert generated.request_id != coordinated.request_id
    canonical = normalize_tushare_trade_calendar(coordinated)
    assert canonical.records[0].pit.ingestion_run_id == coordinated.request_id


@pytest.mark.parametrize(
    "request_id",
    ["", " contains-space", "slash/not-allowed", "中", "x" * 129],
)
def test_data_request_rejects_unsafe_request_ids(request_id: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        DataRequest(
            dataset=DatasetName.TRADING_CALENDAR,
            request_id=request_id,
        )


def test_tushare_bse_and_unsupported_datasets_fail_before_client_call() -> None:
    client = FakeTushareClient([])
    adapter = TushareAdapter(client=client, clock=lambda: NOW)

    with pytest.raises(ProviderError) as bse_error:
        adapter.fetch(calendar_request(exchange="BSE"))
    with pytest.raises(ProviderError) as dataset_error:
        adapter.fetch(current_identity_request())

    assert bse_error.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert dataset_error.value.category is ProviderErrorCategory.UNSUPPORTED_DATASET
    assert client.calls == []


@pytest.mark.parametrize(
    "data_request",
    [
        DataRequest(
            dataset=DatasetName.TRADING_CALENDAR,
            start_date=date(2026, 9, 1),
            options={"exchange": "SSE"},
        ),
        DataRequest(
            dataset=DatasetName.TRADING_CALENDAR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 2),
            symbols=("600000.SH",),
            options={"exchange": "SSE"},
        ),
        DataRequest(
            dataset=DatasetName.TRADING_CALENDAR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 2),
            options={"exchange": "SSE", "token": "do-not-log-this"},
        ),
    ],
)
def test_tushare_rejects_unbounded_or_unsupported_request_shape(
    data_request: DataRequest,
) -> None:
    client = FakeTushareClient([])
    adapter = TushareAdapter(client=client, clock=lambda: NOW)

    with pytest.raises(ProviderError) as error:
        adapter.fetch(data_request)

    assert error.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert "do-not-log-this" not in str(error.value)
    assert client.calls == []


def test_akshare_fetch_is_current_only_and_source_shaped() -> None:
    source_rows: list[dict[str, object]] = [
        {"code": "600000", "name": "浦发银行"},
        {"code": "920000", "name": "北交示例"},
    ]
    client = FakeAKShareClient(FakeFrame(source_rows))
    adapter = AKShareAdapter(client=client, clock=lambda: NOW)

    result = adapter.fetch(current_identity_request())

    assert client.calls == 1
    assert tuple(dict(row) for row in result.rows) == tuple(source_rows)
    assert result.source_schema_version == ("akshare.stock_info_a_code_name.current.source.v1")


def test_dataframe_header_row_mismatch_is_a_safe_source_shape_failure() -> None:
    frame = FakeFrame(
        [{"code": "600000", "name": "浦发银行"}],
        columns=("code", "unexpected"),
    )
    adapter = AKShareAdapter(client=FakeAKShareClient(frame), clock=lambda: NOW)

    with pytest.raises(ProviderError) as captured:
        adapter.fetch(current_identity_request())

    assert captured.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert captured.value.__cause__ is None


@pytest.mark.parametrize(
    "data_request",
    [
        DataRequest(
            dataset=DatasetName.SECURITY_MASTER,
            as_of=NOW,
            options={"scope": CURRENT_IDENTITY_SCOPE},
        ),
        DataRequest(
            dataset=DatasetName.SECURITY_MASTER,
            start_date=date(2020, 1, 1),
            end_date=date(2020, 1, 2),
            options={"scope": CURRENT_IDENTITY_SCOPE},
        ),
        DataRequest(
            dataset=DatasetName.SECURITY_MASTER,
            options={"scope": "historical_security_master"},
        ),
    ],
)
def test_akshare_never_masquerades_current_snapshot_as_history(
    data_request: DataRequest,
) -> None:
    client = FakeAKShareClient([])
    adapter = AKShareAdapter(client=client, clock=lambda: NOW)

    with pytest.raises(ProviderError) as error:
        adapter.fetch(data_request)

    assert error.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.calls == 0


def test_baostock_calendar_materializes_cursor_and_uses_iso_dates() -> None:
    cursor = FakeCursor(
        fields=["calendar_date", "is_trading_day"],
        rows=[["2026-09-01", "1"], ["2026-09-02", "1"]],
    )
    client = FakeBaoStockClient(calendar_payload=cursor)
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    result = adapter.fetch(calendar_request())

    assert client.calendar_calls == [{"start_date": "2026-09-01", "end_date": "2026-09-02"}]
    assert client.login_calls == 0
    assert tuple(dict(row) for row in result.rows) == (
        {"calendar_date": "2026-09-01", "is_trading_day": "1"},
        {"calendar_date": "2026-09-02", "is_trading_day": "1"},
    )
    assert result.source_schema_version == "baostock.query_trade_dates.source.v1"
    assert result.source_columns == ("calendar_date", "is_trading_day")
    assert result.source_header_evidence is SourceHeaderEvidence.OBSERVED


def test_empty_cursor_retains_observed_header_evidence() -> None:
    cursor = FakeCursor(
        fields=["calendar_date", "is_trading_day"],
        rows=[],
    )
    adapter = BaoStockAdapter(
        client=FakeBaoStockClient(calendar_payload=cursor),
        clock=lambda: NOW,
    )

    result = adapter.fetch(calendar_request())

    assert result.rows == ()
    assert result.source_columns == ("calendar_date", "is_trading_day")
    assert result.source_header_evidence is SourceHeaderEvidence.OBSERVED


@pytest.mark.parametrize("exchange", ["SZSE", "BSE", "", "sse"])
def test_baostock_calendar_rejects_undocumented_exchange_scope(
    exchange: str,
) -> None:
    client = FakeBaoStockClient(calendar_payload=[])
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    with pytest.raises(ProviderError) as error:
        adapter.fetch(calendar_request(exchange=exchange))

    assert error.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.calendar_calls == []


@pytest.mark.parametrize(
    "source_row",
    [
        {"calendar_date": "2026-09-03", "is_trading_day": "1"},
        {"calendar_date": "20260901", "is_trading_day": "1"},
        {"calendar_date": "upstream-secret-value", "is_trading_day": "1"},
        {"is_trading_day": "1"},
    ],
)
def test_baostock_calendar_rejects_malformed_or_out_of_scope_response(
    source_row: dict[str, str],
) -> None:
    cursor = FakeCursor(
        fields=list(source_row),
        rows=[list(source_row.values())],
    )
    client = FakeBaoStockClient(calendar_payload=cursor)
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    with pytest.raises(ProviderError) as error:
        adapter.fetch(calendar_request())

    assert error.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "upstream-secret-value" not in str(error.value)
    assert error.value.__cause__ is None


@pytest.mark.parametrize(
    ("canonical_symbol", "provider_symbol"),
    [("600000.SH", "sh.600000"), ("000001.SZ", "sz.000001")],
)
def test_baostock_daily_uses_exact_unadjusted_projection_and_scope(
    canonical_symbol: str,
    provider_symbol: str,
) -> None:
    row = baostock_daily_row(code=provider_symbol)
    cursor = FakeCursor(
        fields=BAOSTOCK_DAILY_FIELDS.split(","),
        rows=[[row[field] for field in BAOSTOCK_DAILY_FIELDS.split(",")]],
    )
    client = FakeBaoStockClient(daily_payload=cursor)
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    result = adapter.fetch(baostock_daily_request(symbols=(canonical_symbol,)))

    assert client.daily_calls == [
        {
            "code": provider_symbol,
            "fields": BAOSTOCK_DAILY_FIELDS,
            "start_date": "2026-09-01",
            "end_date": "2026-09-02",
            "frequency": "d",
            "adjustflag": "3",
        }
    ]
    assert result.request_id == "baostock-daily:001"
    assert result.source_columns == tuple(BAOSTOCK_DAILY_FIELDS.split(","))
    assert result.source_schema_version == (
        "baostock.query_history_k_data_plus.daily.unadjusted.source.v1"
    )
    assert dict(result.rows[0]) == row


def test_baostock_daily_merges_sorted_multi_symbol_calls_atomically() -> None:
    fields = BAOSTOCK_DAILY_FIELDS.split(",")
    sz_rows = [
        baostock_daily_row(code="sz.000001", date="2026-09-02"),
        baostock_daily_row(code="sz.000001", date="2026-09-01"),
    ]
    sh_rows = [baostock_daily_row(code="sh.600000", date="2026-09-01")]
    client = FakeBaoStockClient(
        daily_payloads={
            "sz.000001": FakeCursor(
                fields=fields,
                rows=[[row[field] for field in fields] for row in sz_rows],
            ),
            "sh.600000": FakeCursor(
                fields=fields,
                rows=[[row[field] for field in fields] for row in sh_rows],
            ),
        }
    )
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    result = adapter.fetch(baostock_daily_request(symbols=("000001.SZ", "600000.SH")))

    assert [call["code"] for call in client.daily_calls] == ["sz.000001", "sh.600000"]
    assert tuple((row["code"], row["date"]) for row in result.rows) == (
        ("sz.000001", "2026-09-02"),
        ("sz.000001", "2026-09-01"),
        ("sh.600000", "2026-09-01"),
    )
    assert result.source_header_evidence is SourceHeaderEvidence.OBSERVED


def test_baostock_daily_partial_failure_returns_no_merged_result() -> None:
    fields = BAOSTOCK_DAILY_FIELDS.split(",")
    secret = "upstream-secret-on-second-symbol"
    client = FakeBaoStockClient(
        daily_payloads={
            "sz.000001": FakeCursor(
                fields=fields,
                rows=[[baostock_daily_row(code="sz.000001")[field] for field in fields]],
            )
        },
        daily_failures={"sh.600000": RuntimeError(secret)},
    )
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    with pytest.raises(ProviderError) as error:
        adapter.fetch(baostock_daily_request(symbols=("000001.SZ", "600000.SH")))

    assert error.value.category is ProviderErrorCategory.UPSTREAM_FAILURE
    assert [call["code"] for call in client.daily_calls] == ["sz.000001", "sh.600000"]
    assert secret not in str(error.value)
    assert error.value.__cause__ is None


def test_baostock_daily_rejects_cross_symbol_row_from_one_call() -> None:
    fields = BAOSTOCK_DAILY_FIELDS.split(",")
    wrong_row = baostock_daily_row(code="sh.600000")
    client = FakeBaoStockClient(
        daily_payloads={
            "sz.000001": FakeCursor(
                fields=fields,
                rows=[[wrong_row[field] for field in fields]],
            ),
        }
    )
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    with pytest.raises(ProviderError) as error:
        adapter.fetch(baostock_daily_request(symbols=("000001.SZ", "600000.SH")))

    assert error.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert [call["code"] for call in client.daily_calls] == ["sz.000001"]


@pytest.mark.parametrize(
    "data_request",
    [
        baostock_daily_request(symbols=()),
        baostock_daily_request(symbols=("600000.SH", "000001.SZ")),
        baostock_daily_request(symbols=("600000.SH", "600000.SH")),
        baostock_daily_request(symbols=("920000.BJ",)),
        baostock_daily_request(symbols=("600000.sh",)),
        baostock_daily_request(symbols=("sh.600000",)),
        baostock_daily_request(start_date=None),
        baostock_daily_request(end_date=None),
        baostock_daily_request(as_of=NOW),
        baostock_daily_request(options={}),
        baostock_daily_request(options={"frequency": "d", "adjustflag": "3", "extra": "drift"}),
        baostock_daily_request(options={"frequency": "5", "adjustflag": "3"}),
        baostock_daily_request(options={"frequency": "d", "adjustflag": "1"}),
        baostock_daily_request(options={"frequency": "d", "adjustflag": 3}),
    ],
)
def test_baostock_daily_rejects_non_exact_or_unbounded_requests(
    data_request: DataRequest,
) -> None:
    client = FakeBaoStockClient(daily_payload=[])
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    with pytest.raises(ProviderError) as error:
        adapter.fetch(data_request)

    assert error.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.daily_calls == []


@pytest.mark.parametrize(
    "source_row",
    [
        baostock_daily_row(code="sz.000001"),
        baostock_daily_row(date="2026-08-31"),
        baostock_daily_row(date="20260901"),
        baostock_daily_row(adjustflag="1"),
        {key: value for key, value in baostock_daily_row().items() if key != "date"},
        {key: value for key, value in baostock_daily_row().items() if key != "code"},
        {
            **baostock_daily_row(),
            "code": "upstream-secret-value",
        },
    ],
)
def test_baostock_daily_rejects_response_outside_requested_scope(
    source_row: dict[str, object],
) -> None:
    cursor = FakeCursor(
        fields=list(source_row),
        rows=[list(source_row.values())],
    )
    client = FakeBaoStockClient(daily_payload=cursor)
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    with pytest.raises(ProviderError) as error:
        adapter.fetch(baostock_daily_request())

    assert error.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "upstream-secret-value" not in str(error.value)
    assert error.value.__cause__ is None


def test_baostock_stock_basic_is_current_only() -> None:
    cursor = FakeCursor(
        fields=["code", "code_name", "ipoDate", "outDate", "type", "status"],
        rows=[["sh.600000", "浦发银行", "1999-11-10", "", "1", "1"]],
    )
    client = FakeBaoStockClient(identity_payload=cursor)
    adapter = BaoStockAdapter(client=client, clock=lambda: NOW)

    result = adapter.fetch(current_identity_request())

    assert client.identity_calls == 1
    assert dict(result.rows[0]) == {
        "code": "sh.600000",
        "code_name": "浦发银行",
        "ipoDate": "1999-11-10",
        "outDate": "",
        "type": "1",
        "status": "1",
    }
    historical = current_identity_request().model_copy(update={"as_of": NOW})
    with pytest.raises(ProviderError, match="current identity"):
        adapter.fetch(historical)
    assert client.identity_calls == 1


def test_default_baostock_client_uses_bounded_login_logout_session() -> None:
    cursor = FakeCursor(
        fields=["calendar_date", "is_trading_day"],
        rows=[["2026-09-01", "1"]],
    )
    client = FakeBaoStockClient(calendar_payload=cursor)
    factory_calls = 0

    def factory() -> FakeBaoStockClient:
        nonlocal factory_calls
        factory_calls += 1
        return client

    adapter = BaoStockAdapter(client_factory=factory, clock=lambda: NOW)
    assert factory_calls == 0

    adapter.fetch(calendar_request())

    assert factory_calls == 1
    assert client.login_calls == 1
    assert client.logout_calls == 1


def test_healthcheck_is_conservative_and_never_probes_upstream() -> None:
    client = FakeAKShareClient([])
    adapter = AKShareAdapter(client=client, clock=lambda: NOW)

    health = adapter.healthcheck()

    assert health.healthy is False
    assert health.checked_at == NOW
    assert "not probed" in health.message
    assert client.calls == 0


def test_client_loading_is_lazy_and_health_errors_are_secret_safe() -> None:
    factory_calls = 0

    def failing_factory() -> FakeAKShareClient:
        nonlocal factory_calls
        factory_calls += 1
        raise RuntimeError("upstream-secret-credential")

    adapter = AKShareAdapter(client_factory=failing_factory, clock=lambda: NOW)
    assert factory_calls == 0

    health = adapter.healthcheck()

    assert factory_calls == 1
    assert health.healthy is False
    assert "upstream-secret-credential" not in health.message


def test_upstream_exception_becomes_secret_safe_provider_error() -> None:
    client = FakeTushareClient(
        [],
        failure=RuntimeError("token=upstream-secret-token"),
    )
    adapter = TushareAdapter(
        client=client,
        token="constructor-secret-token",
        clock=lambda: NOW,
    )

    with pytest.raises(ProviderError) as error:
        adapter.fetch(calendar_request())

    assert error.value.category is ProviderErrorCategory.UPSTREAM_FAILURE
    assert "secret-token" not in str(error.value)
    assert error.value.__cause__ is None
    assert "constructor-secret-token" not in repr(adapter)


def test_invalid_cursor_error_is_safe_source_shape_failure() -> None:
    cursor = FakeCursor(
        fields=["calendar_date", "is_trading_day"],
        rows=[],
        error_code="1001",
        error_msg="token=cursor-secret-token",
    )
    adapter = BaoStockAdapter(
        client=FakeBaoStockClient(calendar_payload=cursor),
        clock=lambda: NOW,
    )

    with pytest.raises(ProviderError) as error:
        adapter.fetch(calendar_request())

    assert error.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "cursor-secret-token" not in str(error.value)
    assert error.value.__cause__ is None


def test_provider_result_rejects_unsafe_source_values_as_safe_error() -> None:
    adapter = AKShareAdapter(
        client=FakeAKShareClient([{"code": "600000", "name": float("nan")}]),
        clock=lambda: NOW,
    )

    with pytest.raises(ProviderError) as error:
        adapter.fetch(current_identity_request())

    assert error.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "nan" not in str(error.value).lower()


def test_sequence_payload_requires_mapping_rows() -> None:
    adapter = AKShareAdapter(client=FakeAKShareClient([["600000", "浦发银行"]]))

    with pytest.raises(ProviderError) as error:
        adapter.fetch(current_identity_request())

    assert error.value.category is ProviderErrorCategory.SOURCE_SHAPE


def test_source_mapping_keys_remain_provider_native() -> None:
    source: Mapping[str, object] = {"code": "600000", "name": "浦发银行"}
    adapter = AKShareAdapter(
        client=FakeAKShareClient([source]),
        clock=lambda: NOW,
    )

    result = adapter.fetch(current_identity_request())

    assert set(result.rows[0]) == {"code", "name"}
