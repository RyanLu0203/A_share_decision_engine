"""Tushare request adapter with lazy SDK loading and explicit projections."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import date, datetime
from functools import partial
from typing import Any, Never, Protocol, cast, overload

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderHealth,
    ProviderResult,
)
from ashare_decision_engine.data.fundamentals import StatementType
from ashare_decision_engine.data.providers.common import (
    Clock,
    ProviderError,
    ProviderErrorCategory,
    SourcePayloadError,
    SourceTable,
    build_provider_result,
    health_from_client,
    require_bounded_dates,
    require_exact_options,
    require_no_symbols_or_as_of,
    source_table,
    unsupported_dataset,
    utc_now,
)

TUSHARE_TRADE_CAL_FIELDS = "exchange,cal_date,is_open,pretrade_date"
TUSHARE_DAILY_FIELDS = "ts_code,trade_date,open,high,low,close,pre_close,vol,amount"
TUSHARE_DAILY_INDICATOR_FIELDS = (
    "ts_code,trade_date,turnover_rate,turnover_rate_f,volume_ratio,"
    "pe_ttm,pb,ps_ttm,dv_ttm,total_share,float_share,free_share,total_mv,circ_mv"
)
TUSHARE_ADJUSTMENT_FACTOR_FIELDS = "ts_code,trade_date,adj_factor"
TUSHARE_SUSPENSION_FIELDS = "ts_code,trade_date,suspend_timing,suspend_type"
TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS = (
    "ts_code",
    "ann_date",
    "f_ann_date",
    "end_date",
    "report_type",
    "comp_type",
    "end_type",
    "update_flag",
)
_SUPPORTED_DATASETS = frozenset(
    {
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.DAILY_BAR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.FUNDAMENTAL_PIT,
        DatasetName.SUSPENSION,
        DatasetName.TRADING_CALENDAR,
    }
)
_SUPPORTED_CALENDAR_EXCHANGES = frozenset({"SSE", "SZSE"})
_TUSHARE_A_SHARE_SYMBOL = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_TUSHARE_DAILY_DOCUMENTED_ROW_LIMIT = 6_000
_TUSHARE_DAILY_BASIC_DOCUMENTED_ROW_LIMIT = 6_000
_TUSHARE_DAILY_INDICATOR_NULLABLE_COLUMNS = frozenset(TUSHARE_DAILY_INDICATOR_FIELDS.split(",")) - {
    "ts_code",
    "trade_date",
}
_TUSHARE_SUSPENSION_NULLABLE_COLUMNS = frozenset({"suspend_timing"})
_TUSHARE_FUNDAMENTAL_OPTION_KEYS = frozenset(
    {
        "statement_type",
        "report_type",
        "comp_type",
        "metric_dictionary_version",
        "metric_dictionary_fingerprint",
    }
)
_TUSHARE_FUNDAMENTAL_REPORT_TYPES = frozenset({"1", "6"})
_TUSHARE_COMPANY_TYPES = frozenset({"1", "2", "3", "4"})
_TUSHARE_SOURCE_FIELD = re.compile(r"^[a-z][a-z0-9_]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class TushareFundamentalMetricResolver(Protocol):
    """Narrow projection contract supplied by a versioned metric dictionary."""

    @property
    def dictionary_version(self) -> str: ...

    @property
    def fingerprint(self) -> str: ...

    def source_fields_for(
        self,
        statement_type: StatementType,
        comp_type: str,
    ) -> tuple[str, ...]: ...


class TushareClient(Protocol):
    def trade_cal(
        self,
        *,
        exchange: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object: ...

    @overload
    def daily(
        self,
        *,
        ts_code: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object: ...

    @overload
    def daily(
        self,
        *,
        trade_date: str,
        fields: str,
    ) -> object: ...

    @overload
    def daily_basic(
        self,
        *,
        ts_code: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object: ...

    @overload
    def daily_basic(
        self,
        *,
        trade_date: str,
        fields: str,
    ) -> object: ...

    @overload
    def adj_factor(
        self,
        *,
        ts_code: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object: ...

    @overload
    def adj_factor(
        self,
        *,
        trade_date: str,
        fields: str,
    ) -> object: ...

    @overload
    def suspend_d(
        self,
        *,
        ts_code: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object: ...

    @overload
    def suspend_d(
        self,
        *,
        trade_date: str,
        fields: str,
    ) -> object: ...

    def balancesheet(
        self,
        *,
        ts_code: str,
        start_date: str,
        end_date: str,
        report_type: str,
        comp_type: str,
        fields: str,
    ) -> object: ...

    def income(
        self,
        *,
        ts_code: str,
        start_date: str,
        end_date: str,
        report_type: str,
        comp_type: str,
        fields: str,
    ) -> object: ...

    def cashflow(
        self,
        *,
        ts_code: str,
        start_date: str,
        end_date: str,
        report_type: str,
        comp_type: str,
        fields: str,
    ) -> object: ...


class TushareAdapter:
    """Translate narrow canonical requests into version-pinned Tushare calls."""

    name = "tushare"

    def __init__(
        self,
        *,
        client: TushareClient | None = None,
        token: str | None = None,
        clock: Clock = utc_now,
        client_factory: Callable[[str], TushareClient] | None = None,
        fundamental_metric_resolver: TushareFundamentalMetricResolver | None = None,
    ) -> None:
        self._client = client
        self._token = token if token else None
        self._clock = clock
        self._client_factory = client_factory or _default_client_factory
        self._fundamental_metric_resolver = fundamental_metric_resolver

    def healthcheck(self) -> ProviderHealth:
        return health_from_client(
            provider=self.name,
            clock=self._clock,
            load_client=self._load_client,
        )

    def fetch(self, request: DataRequest) -> ProviderResult:
        unsupported_dataset(
            provider=self.name,
            request=request,
            supported=_SUPPORTED_DATASETS,
        )
        if request.dataset is DatasetName.DAILY_BAR:
            return self._fetch_daily_bars(request)
        if request.dataset is DatasetName.DAILY_INDICATOR:
            return self._fetch_daily_indicators(request)
        if request.dataset is DatasetName.ADJUSTMENT_FACTOR:
            return self._fetch_adjustment_factors(request)
        if request.dataset is DatasetName.FUNDAMENTAL_PIT:
            return self._fetch_fundamental_statement(request)
        if request.dataset is DatasetName.SUSPENSION:
            return self._fetch_suspensions(request)
        return self._fetch_calendar(request)

    def _fetch_fundamental_statement(self, request: DataRequest) -> ProviderResult:
        require_bounded_dates(provider=self.name, request=request)
        require_exact_options(
            provider=self.name,
            request=request,
            expected=_TUSHARE_FUNDAMENTAL_OPTION_KEYS,
        )
        if request.as_of is not None:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="Tushare financial statements do not accept as_of",
            )
        symbol = _validated_fundamental_symbol(request)
        statement_type, report_type, comp_type, metric_fields = self._fundamental_request_profile(
            request
        )
        columns = (*TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS, *metric_fields)
        fields = ",".join(columns)
        start_date = request.start_date
        end_date = request.end_date
        assert start_date is not None
        assert end_date is not None
        source_start_date = start_date.strftime("%Y%m%d")
        source_end_date = end_date.strftime("%Y%m%d")
        endpoint: str
        source_schema_version: str
        if statement_type is StatementType.BALANCE_SHEET:
            endpoint = "balancesheet"
            source_schema_version = "tushare.balancesheet.source.v1"
        elif statement_type is StatementType.INCOME_STATEMENT:
            endpoint = "income"
            source_schema_version = "tushare.income.source.v1"
        else:
            endpoint = "cashflow"
            source_schema_version = "tushare.cashflow.source.v1"

        source = self._fetch_table(
            dataset=request.dataset,
            declared_columns=columns,
            nullable_columns=frozenset(metric_fields),
            call=partial(
                _call_fundamental_endpoint,
                statement_type=statement_type,
                symbol=symbol,
                start_date=source_start_date,
                end_date=source_end_date,
                report_type=report_type,
                comp_type=comp_type,
                fields=fields,
            ),
        )
        _validate_fundamental_response_scope(
            source,
            request=request,
            endpoint=endpoint,
            expected_columns=columns,
            report_type=report_type,
            comp_type=comp_type,
        )
        return build_provider_result(
            provider=self.name,
            request=request,
            source=source,
            observed_at=self._clock(),
            source_schema_version=source_schema_version,
        )

    def _fundamental_request_profile(
        self,
        request: DataRequest,
    ) -> tuple[StatementType, str, str, tuple[str, ...]]:
        resolver = self._fundamental_metric_resolver
        if resolver is None:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="a versioned fundamental metric resolver is required",
            )

        raw_statement_type = request.options["statement_type"]
        raw_report_type = request.options["report_type"]
        raw_comp_type = request.options["comp_type"]
        requested_dictionary_version = request.options["metric_dictionary_version"]
        requested_dictionary_fingerprint = request.options["metric_dictionary_fingerprint"]
        if not isinstance(raw_statement_type, str):
            _raise_invalid_fundamental_request(
                request,
                "statement_type must be an exact canonical string",
            )
        try:
            statement_type = StatementType(raw_statement_type)
        except ValueError:
            _raise_invalid_fundamental_request(
                request,
                "statement_type is not a supported canonical financial statement",
            )
        if not isinstance(raw_report_type, str) or (
            raw_report_type not in _TUSHARE_FUNDAMENTAL_REPORT_TYPES
        ):
            _raise_invalid_fundamental_request(
                request,
                "report_type must be exactly '1' or '6'",
            )
        if not isinstance(raw_comp_type, str) or raw_comp_type not in _TUSHARE_COMPANY_TYPES:
            _raise_invalid_fundamental_request(
                request,
                "comp_type must be exactly '1', '2', '3', or '4'",
            )

        try:
            dictionary_version = resolver.dictionary_version
            dictionary_fingerprint = resolver.fingerprint
        except Exception:
            _raise_invalid_fundamental_request(
                request,
                "fundamental metric resolver identity is unavailable",
            )
        if (
            not isinstance(dictionary_version, str)
            or not dictionary_version.strip()
            or requested_dictionary_version != dictionary_version
        ):
            _raise_invalid_fundamental_request(
                request,
                "metric_dictionary_version does not match the injected resolver",
            )
        if (
            not isinstance(dictionary_fingerprint, str)
            or _SHA256.fullmatch(dictionary_fingerprint) is None
            or requested_dictionary_fingerprint != dictionary_fingerprint
        ):
            _raise_invalid_fundamental_request(
                request,
                "metric_dictionary_fingerprint does not match the injected resolver",
            )
        try:
            source_fields = resolver.source_fields_for(statement_type, raw_comp_type)
        except Exception:
            _raise_invalid_fundamental_request(
                request,
                "fundamental metric projection is unavailable for the requested profile",
            )
        metric_fields = _validated_fundamental_metric_fields(
            source_fields,
            request=request,
        )
        return statement_type, raw_report_type, raw_comp_type, metric_fields

    def _fetch_calendar(self, request: DataRequest) -> ProviderResult:
        require_bounded_dates(provider=self.name, request=request)
        require_no_symbols_or_as_of(provider=self.name, request=request)
        require_exact_options(
            provider=self.name,
            request=request,
            expected=frozenset({"exchange"}),
        )
        exchange = request.options["exchange"]
        if not isinstance(exchange, str) or exchange not in _SUPPORTED_CALENDAR_EXCHANGES:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="Tushare trade_cal supports only explicit SSE or SZSE",
            )

        start_date = request.start_date
        end_date = request.end_date
        assert start_date is not None
        assert end_date is not None
        source = self._fetch_table(
            dataset=request.dataset,
            declared_columns=tuple(TUSHARE_TRADE_CAL_FIELDS.split(",")),
            call=lambda client: client.trade_cal(
                exchange=exchange,
                start_date=start_date.strftime("%Y%m%d"),
                end_date=end_date.strftime("%Y%m%d"),
                fields=TUSHARE_TRADE_CAL_FIELDS,
            ),
        )
        _validate_calendar_response_scope(source.rows, request=request)
        return build_provider_result(
            provider=self.name,
            request=request,
            source=source,
            observed_at=self._clock(),
            source_schema_version="tushare.trade_cal.source.v1",
        )

    def _fetch_daily_indicators(self, request: DataRequest) -> ProviderResult:
        require_bounded_dates(provider=self.name, request=request)
        require_exact_options(
            provider=self.name,
            request=request,
            expected=frozenset(),
        )
        if request.as_of is not None:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="Tushare daily_basic does not accept as_of",
            )
        symbol = _validated_single_symbol(
            request,
            endpoint="daily_basic",
        )
        start_date = request.start_date
        end_date = request.end_date
        assert start_date is not None
        assert end_date is not None
        natural_days = (end_date - start_date).days + 1
        if symbol is not None and natural_days > _TUSHARE_DAILY_BASIC_DOCUMENTED_ROW_LIMIT:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message=(
                    "Tushare daily_basic single-symbol span may exceed the documented "
                    "6000-row response limit"
                ),
            )
        if symbol is None:
            if start_date != end_date:
                raise ProviderError(
                    provider=self.name,
                    dataset=request.dataset,
                    category=ProviderErrorCategory.INVALID_REQUEST,
                    message=(
                        "Tushare daily_basic without ts_code requires one exact "
                        "trade_date; multi-day full-market requests must be "
                        "partitioned by day"
                    ),
                )
            source = self._fetch_table(
                dataset=request.dataset,
                declared_columns=tuple(TUSHARE_DAILY_INDICATOR_FIELDS.split(",")),
                nullable_columns=_TUSHARE_DAILY_INDICATOR_NULLABLE_COLUMNS,
                call=lambda client: client.daily_basic(
                    trade_date=start_date.strftime("%Y%m%d"),
                    fields=TUSHARE_DAILY_INDICATOR_FIELDS,
                ),
            )
        else:
            source = self._fetch_table(
                dataset=request.dataset,
                declared_columns=tuple(TUSHARE_DAILY_INDICATOR_FIELDS.split(",")),
                nullable_columns=_TUSHARE_DAILY_INDICATOR_NULLABLE_COLUMNS,
                call=lambda client: client.daily_basic(
                    ts_code=symbol,
                    start_date=start_date.strftime("%Y%m%d"),
                    end_date=end_date.strftime("%Y%m%d"),
                    fields=TUSHARE_DAILY_INDICATOR_FIELDS,
                ),
            )
        _validate_market_response_scope(
            source.rows,
            request=request,
            endpoint="daily_basic",
        )
        if len(source.rows) >= _TUSHARE_DAILY_BASIC_DOCUMENTED_ROW_LIMIT:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.SOURCE_SHAPE,
                message=(
                    "Tushare daily_basic reached the documented 6000-row response "
                    "limit; batch completeness cannot be established"
                ),
            )
        return build_provider_result(
            provider=self.name,
            request=request,
            source=source,
            observed_at=self._clock(),
            source_schema_version="tushare.daily_basic.source.v1",
        )

    def _fetch_daily_bars(self, request: DataRequest) -> ProviderResult:
        require_bounded_dates(provider=self.name, request=request)
        require_exact_options(
            provider=self.name,
            request=request,
            expected=frozenset(),
        )
        if request.as_of is not None:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="Tushare daily does not accept as_of",
            )
        symbol = _validated_single_symbol(
            request,
            endpoint="daily",
        )
        start_date = request.start_date
        end_date = request.end_date
        assert start_date is not None
        assert end_date is not None
        natural_days = (end_date - start_date).days + 1
        if symbol is not None and natural_days > _TUSHARE_DAILY_DOCUMENTED_ROW_LIMIT:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message=(
                    "Tushare daily single-symbol span may exceed the documented "
                    "6000-row response limit"
                ),
            )
        if symbol is None:
            if start_date != end_date:
                raise ProviderError(
                    provider=self.name,
                    dataset=request.dataset,
                    category=ProviderErrorCategory.INVALID_REQUEST,
                    message=(
                        "Tushare daily without ts_code requires one exact trade_date; "
                        "multi-day full-market requests must be partitioned by day"
                    ),
                )
            source = self._fetch_table(
                dataset=request.dataset,
                declared_columns=tuple(TUSHARE_DAILY_FIELDS.split(",")),
                call=lambda client: client.daily(
                    trade_date=start_date.strftime("%Y%m%d"),
                    fields=TUSHARE_DAILY_FIELDS,
                ),
            )
        else:
            source = self._fetch_table(
                dataset=request.dataset,
                declared_columns=tuple(TUSHARE_DAILY_FIELDS.split(",")),
                call=lambda client: client.daily(
                    ts_code=symbol,
                    start_date=start_date.strftime("%Y%m%d"),
                    end_date=end_date.strftime("%Y%m%d"),
                    fields=TUSHARE_DAILY_FIELDS,
                ),
            )
        _validate_market_response_scope(
            source.rows,
            request=request,
            endpoint="daily",
        )
        if len(source.rows) >= _TUSHARE_DAILY_DOCUMENTED_ROW_LIMIT:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.SOURCE_SHAPE,
                message=(
                    "Tushare daily reached the documented 6000-row response limit; "
                    "batch completeness cannot be established"
                ),
            )
        return build_provider_result(
            provider=self.name,
            request=request,
            source=source,
            observed_at=self._clock(),
            source_schema_version="tushare.daily.unadjusted.source.v1",
        )

    def _fetch_adjustment_factors(self, request: DataRequest) -> ProviderResult:
        require_bounded_dates(provider=self.name, request=request)
        require_exact_options(
            provider=self.name,
            request=request,
            expected=frozenset(),
        )
        if request.as_of is not None:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="Tushare adj_factor does not accept as_of",
            )
        symbol = _validated_single_symbol(
            request,
            endpoint="adj_factor",
        )
        start_date = request.start_date
        end_date = request.end_date
        assert start_date is not None
        assert end_date is not None
        if symbol is None:
            if start_date != end_date:
                raise ProviderError(
                    provider=self.name,
                    dataset=request.dataset,
                    category=ProviderErrorCategory.INVALID_REQUEST,
                    message=(
                        "Tushare adj_factor without ts_code requires one exact "
                        "trade_date; multi-day full-market requests must be "
                        "partitioned by day"
                    ),
                )
            source = self._fetch_table(
                dataset=request.dataset,
                declared_columns=tuple(TUSHARE_ADJUSTMENT_FACTOR_FIELDS.split(",")),
                call=lambda client: client.adj_factor(
                    trade_date=start_date.strftime("%Y%m%d"),
                    fields=TUSHARE_ADJUSTMENT_FACTOR_FIELDS,
                ),
            )
        else:
            source = self._fetch_table(
                dataset=request.dataset,
                declared_columns=tuple(TUSHARE_ADJUSTMENT_FACTOR_FIELDS.split(",")),
                call=lambda client: client.adj_factor(
                    ts_code=symbol,
                    start_date=start_date.strftime("%Y%m%d"),
                    end_date=end_date.strftime("%Y%m%d"),
                    fields=TUSHARE_ADJUSTMENT_FACTOR_FIELDS,
                ),
            )
        _validate_market_response_scope(
            source.rows,
            request=request,
            endpoint="adj_factor",
        )
        return build_provider_result(
            provider=self.name,
            request=request,
            source=source,
            observed_at=self._clock(),
            source_schema_version="tushare.adj_factor.source.v1",
        )

    def _fetch_suspensions(self, request: DataRequest) -> ProviderResult:
        require_bounded_dates(provider=self.name, request=request)
        require_exact_options(
            provider=self.name,
            request=request,
            expected=frozenset(),
        )
        if request.as_of is not None:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="Tushare suspend_d does not accept as_of",
            )
        symbol = _validated_single_symbol(
            request,
            endpoint="suspend_d",
        )
        start_date = request.start_date
        end_date = request.end_date
        assert start_date is not None
        assert end_date is not None
        if symbol is None:
            if start_date != end_date:
                raise ProviderError(
                    provider=self.name,
                    dataset=request.dataset,
                    category=ProviderErrorCategory.INVALID_REQUEST,
                    message=(
                        "Tushare suspend_d without ts_code requires one exact "
                        "trade_date; multi-day full-market requests must be "
                        "partitioned by day"
                    ),
                )
            source = self._fetch_table(
                dataset=request.dataset,
                declared_columns=tuple(TUSHARE_SUSPENSION_FIELDS.split(",")),
                nullable_columns=_TUSHARE_SUSPENSION_NULLABLE_COLUMNS,
                call=lambda client: client.suspend_d(
                    trade_date=start_date.strftime("%Y%m%d"),
                    fields=TUSHARE_SUSPENSION_FIELDS,
                ),
            )
        else:
            source = self._fetch_table(
                dataset=request.dataset,
                declared_columns=tuple(TUSHARE_SUSPENSION_FIELDS.split(",")),
                nullable_columns=_TUSHARE_SUSPENSION_NULLABLE_COLUMNS,
                call=lambda client: client.suspend_d(
                    ts_code=symbol,
                    start_date=start_date.strftime("%Y%m%d"),
                    end_date=end_date.strftime("%Y%m%d"),
                    fields=TUSHARE_SUSPENSION_FIELDS,
                ),
            )
        _validate_market_response_scope(
            source.rows,
            request=request,
            endpoint="suspend_d",
        )
        return build_provider_result(
            provider=self.name,
            request=request,
            source=source,
            observed_at=self._clock(),
            source_schema_version="tushare.suspend_d.source.v1",
        )

    def _fetch_table(
        self,
        *,
        dataset: DatasetName,
        declared_columns: tuple[str, ...],
        nullable_columns: frozenset[str] = frozenset(),
        call: Callable[[TushareClient], object],
    ) -> SourceTable:
        client = self._safe_client(dataset)
        try:
            payload = call(client)
        except Exception:
            raise ProviderError(
                provider=self.name,
                dataset=dataset,
                category=ProviderErrorCategory.UPSTREAM_FAILURE,
                message="Tushare request failed",
            ) from None
        try:
            return source_table(
                payload,
                declared_columns=declared_columns,
                nullable_columns=nullable_columns,
            )
        except SourcePayloadError:
            raise ProviderError(
                provider=self.name,
                dataset=dataset,
                category=ProviderErrorCategory.SOURCE_SHAPE,
                message="Tushare response is not a supported source-shaped table",
            ) from None

    def _safe_client(self, dataset: DatasetName) -> TushareClient:
        try:
            return self._load_client()
        except Exception:
            raise ProviderError(
                provider=self.name,
                dataset=dataset,
                category=ProviderErrorCategory.CLIENT_UNAVAILABLE,
                message="Tushare client is unavailable",
            ) from None

    def _load_client(self) -> TushareClient:
        if self._client is not None:
            return self._client
        if self._token is None:
            raise RuntimeError("Tushare token was not configured")
        self._client = self._client_factory(self._token)
        return self._client


def _call_fundamental_endpoint(
    client: TushareClient,
    *,
    statement_type: StatementType,
    symbol: str,
    start_date: str,
    end_date: str,
    report_type: str,
    comp_type: str,
    fields: str,
) -> object:
    if statement_type is StatementType.BALANCE_SHEET:
        return client.balancesheet(
            ts_code=symbol,
            start_date=start_date,
            end_date=end_date,
            report_type=report_type,
            comp_type=comp_type,
            fields=fields,
        )
    if statement_type is StatementType.INCOME_STATEMENT:
        return client.income(
            ts_code=symbol,
            start_date=start_date,
            end_date=end_date,
            report_type=report_type,
            comp_type=comp_type,
            fields=fields,
        )
    return client.cashflow(
        ts_code=symbol,
        start_date=start_date,
        end_date=end_date,
        report_type=report_type,
        comp_type=comp_type,
        fields=fields,
    )


def _default_client_factory(token: str) -> TushareClient:
    import tushare

    return cast(TushareClient, tushare.pro_api(token))


def _validated_single_symbol(
    request: DataRequest,
    *,
    endpoint: str,
) -> str | None:
    if len(request.symbols) > 1:
        raise ProviderError(
            provider=TushareAdapter.name,
            dataset=request.dataset,
            category=ProviderErrorCategory.INVALID_REQUEST,
            message=(
                f"Tushare {endpoint} no longer accepts multiple ts_code values; "
                "request one symbol or one full-market trade_date"
            ),
        )
    if not request.symbols:
        return None

    symbol = request.symbols[0]
    if _TUSHARE_A_SHARE_SYMBOL.fullmatch(symbol) is None:
        raise ProviderError(
            provider=TushareAdapter.name,
            dataset=request.dataset,
            category=ProviderErrorCategory.INVALID_REQUEST,
            message=(f"Tushare {endpoint} symbols must use exact dddddd.SH/SZ/BJ form"),
        )

    return symbol


def _validated_fundamental_symbol(request: DataRequest) -> str:
    if len(request.symbols) != 1:
        _raise_invalid_fundamental_request(
            request,
            "Tushare financial statements require exactly one symbol",
        )
    symbol = request.symbols[0]
    if _TUSHARE_A_SHARE_SYMBOL.fullmatch(symbol) is None:
        _raise_invalid_fundamental_request(
            request,
            "Tushare financial statement symbols must use exact dddddd.SH/SZ/BJ form",
        )
    return symbol


def _validated_fundamental_metric_fields(
    fields: object,
    *,
    request: DataRequest,
) -> tuple[str, ...]:
    if type(fields) is not tuple or not fields or any(type(field) is not str for field in fields):
        _raise_invalid_fundamental_request(
            request,
            "fundamental metric projection must be a non-empty tuple of fields",
        )
    metric_fields = cast(tuple[str, ...], fields)
    if len(metric_fields) != len(set(metric_fields)):
        _raise_invalid_fundamental_request(
            request,
            "fundamental metric projection must not contain duplicate fields",
        )
    if any(_TUSHARE_SOURCE_FIELD.fullmatch(field) is None for field in metric_fields):
        _raise_invalid_fundamental_request(
            request,
            "fundamental metric projection contains an invalid source field",
        )
    if set(metric_fields).intersection(TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS):
        _raise_invalid_fundamental_request(
            request,
            "fundamental metric projection must not repeat identity fields",
        )
    return tuple(sorted(metric_fields))


def _validate_market_response_scope(
    rows: tuple[Mapping[str, Any], ...],
    *,
    request: DataRequest,
    endpoint: str,
) -> None:
    """Reject provider rows that escape the exact requested symbol/date scope."""

    start_date = request.start_date
    end_date = request.end_date
    assert start_date is not None
    assert end_date is not None
    requested_symbol = request.symbols[0] if request.symbols else None
    for row in rows:
        symbol = row.get("ts_code")
        source_date = row.get("trade_date")
        if (
            not isinstance(symbol, str)
            or _TUSHARE_A_SHARE_SYMBOL.fullmatch(symbol) is None
            or not isinstance(source_date, str)
            or len(source_date) != 8
            or not source_date.isascii()
            or not source_date.isdigit()
        ):
            _raise_source_scope_error(request=request, endpoint=endpoint)
        try:
            parsed_date = datetime.strptime(source_date, "%Y%m%d").date()
        except ValueError:
            _raise_source_scope_error(request=request, endpoint=endpoint)
        if requested_symbol is not None and symbol != requested_symbol:
            _raise_source_scope_error(request=request, endpoint=endpoint)
        if not start_date <= parsed_date <= end_date:
            _raise_source_scope_error(request=request, endpoint=endpoint)


def _validate_fundamental_response_scope(
    source: SourceTable,
    *,
    request: DataRequest,
    endpoint: str,
    expected_columns: tuple[str, ...],
    report_type: str,
    comp_type: str,
) -> None:
    """Bind every financial row to the exact symbol and announcement query."""

    if set(source.columns) != set(expected_columns):
        _raise_fundamental_source_scope_error(request=request, endpoint=endpoint)
    start_date = request.start_date
    end_date = request.end_date
    assert start_date is not None
    assert end_date is not None
    requested_symbol = request.symbols[0]
    for row in source.rows:
        symbol = row.get("ts_code")
        if symbol != requested_symbol:
            _raise_fundamental_source_scope_error(request=request, endpoint=endpoint)
        announcement_date = _parse_tushare_source_date(row.get("ann_date"))
        actual_announcement_date = _parse_tushare_source_date(row.get("f_ann_date"))
        period_end = _parse_tushare_source_date(row.get("end_date"))
        if (
            announcement_date is None
            or actual_announcement_date is None
            or period_end is None
            or not start_date <= announcement_date <= end_date
            or (period_end.month, period_end.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}
            or row.get("report_type") != report_type
            or row.get("comp_type") != comp_type
            or row.get("update_flag") not in {"0", "1"}
            or not isinstance(row.get("end_type"), str)
            or not row["end_type"]
        ):
            _raise_fundamental_source_scope_error(request=request, endpoint=endpoint)


def _parse_tushare_source_date(value: object) -> date | None:
    if not isinstance(value, str) or len(value) != 8 or not value.isascii() or not value.isdigit():
        return None
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        return None


def _validate_calendar_response_scope(
    rows: tuple[Mapping[str, Any], ...],
    *,
    request: DataRequest,
) -> None:
    """Bind calendar rows to the requested exchange and closed date range."""

    start_date = request.start_date
    end_date = request.end_date
    requested_exchange = request.options["exchange"]
    assert start_date is not None
    assert end_date is not None
    assert isinstance(requested_exchange, str)
    for row in rows:
        source_exchange = row.get("exchange")
        source_date = row.get("cal_date")
        if (
            source_exchange != requested_exchange
            or not isinstance(source_date, str)
            or len(source_date) != 8
            or not source_date.isascii()
            or not source_date.isdigit()
        ):
            _raise_calendar_scope_error(request=request)
        try:
            parsed_date = datetime.strptime(source_date, "%Y%m%d").date()
        except ValueError:
            _raise_calendar_scope_error(request=request)
        if not start_date <= parsed_date <= end_date:
            _raise_calendar_scope_error(request=request)


def _raise_calendar_scope_error(*, request: DataRequest) -> Never:
    raise ProviderError(
        provider=TushareAdapter.name,
        dataset=request.dataset,
        category=ProviderErrorCategory.SOURCE_SHAPE,
        message="Tushare trade_cal response is outside the requested exchange/date scope",
    )


def _raise_source_scope_error(*, request: DataRequest, endpoint: str) -> Never:
    raise ProviderError(
        provider=TushareAdapter.name,
        dataset=request.dataset,
        category=ProviderErrorCategory.SOURCE_SHAPE,
        message=(f"Tushare {endpoint} response is outside the requested symbol/date scope"),
    )


def _raise_invalid_fundamental_request(
    request: DataRequest,
    message: str,
) -> Never:
    raise ProviderError(
        provider=TushareAdapter.name,
        dataset=request.dataset,
        category=ProviderErrorCategory.INVALID_REQUEST,
        message=message,
    )


def _raise_fundamental_source_scope_error(
    *,
    request: DataRequest,
    endpoint: str,
) -> Never:
    raise ProviderError(
        provider=TushareAdapter.name,
        dataset=request.dataset,
        category=ProviderErrorCategory.SOURCE_SHAPE,
        message=(
            f"Tushare {endpoint} response is outside the exact requested financial-statement scope"
        ),
    )


__all__ = [
    "TUSHARE_ADJUSTMENT_FACTOR_FIELDS",
    "TUSHARE_DAILY_FIELDS",
    "TUSHARE_DAILY_INDICATOR_FIELDS",
    "TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS",
    "TUSHARE_SUSPENSION_FIELDS",
    "TUSHARE_TRADE_CAL_FIELDS",
    "TushareAdapter",
    "TushareClient",
    "TushareFundamentalMetricResolver",
]
