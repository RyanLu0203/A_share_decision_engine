"""Narrow BaoStock adapters with lazy SDK loading and safe sessions."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import date
from typing import Any, Protocol, cast

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderHealth,
    ProviderResult,
    SourceHeaderEvidence,
)
from ashare_decision_engine.data.providers.akshare import CURRENT_IDENTITY_SCOPE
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
    require_no_historical_scope,
    require_no_symbols_or_as_of,
    source_table,
    unsupported_dataset,
    utc_now,
)

_SUPPORTED_DATASETS = frozenset(
    {
        DatasetName.SECURITY_MASTER,
        DatasetName.TRADING_CALENDAR,
        DatasetName.DAILY_BAR,
    }
)
_DOCUMENTED_CALENDAR_EXCHANGE = "SSE"
_BAOSTOCK_CALENDAR_PROJECTION = ("calendar_date", "is_trading_day")
_BAOSTOCK_CURRENT_IDENTITY_PROJECTION = (
    "code",
    "code_name",
    "ipoDate",
    "outDate",
    "type",
    "status",
)
_BAOSTOCK_DAILY_PROJECTION = (
    "date",
    "code",
    "open",
    "high",
    "low",
    "close",
    "preclose",
    "volume",
    "amount",
    "adjustflag",
    "tradestatus",
)
BAOSTOCK_DAILY_FIELDS = ",".join(_BAOSTOCK_DAILY_PROJECTION)
_BAOSTOCK_DAILY_FREQUENCY = "d"
_BAOSTOCK_UNADJUSTED_FLAG = "3"
_CANONICAL_DAILY_SYMBOL = re.compile(r"^(?P<code>\d{6})\.(?P<suffix>SH|SZ)$")
_PROVIDER_PREFIX_BY_SUFFIX = {"SH": "sh", "SZ": "sz"}


class BaoStockClient(Protocol):
    def query_trade_dates(self, *, start_date: str, end_date: str) -> object: ...

    def query_stock_basic(self) -> object: ...

    def query_history_k_data_plus(
        self,
        *,
        code: str,
        fields: str,
        start_date: str,
        end_date: str,
        frequency: str,
        adjustflag: str,
    ) -> object: ...


class BaoStockAdapter:
    """Fetch accepted BaoStock reference and unadjusted daily-bar rows."""

    name = "baostock"

    def __init__(
        self,
        *,
        client: BaoStockClient | None = None,
        clock: Clock = utc_now,
        client_factory: Callable[[], BaoStockClient] | None = None,
    ) -> None:
        self._client = client
        self._clock = clock
        self._client_factory = client_factory or _default_client_factory
        self._manage_default_session = client is None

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
        if request.dataset is DatasetName.TRADING_CALENDAR:
            return self._fetch_calendar(request)
        if request.dataset is DatasetName.DAILY_BAR:
            return self._fetch_daily_bars(request)
        return self._fetch_current_identities(request)

    def _fetch_calendar(self, request: DataRequest) -> ProviderResult:
        require_bounded_dates(provider=self.name, request=request)
        require_no_symbols_or_as_of(provider=self.name, request=request)
        require_exact_options(
            provider=self.name,
            request=request,
            expected=frozenset({"exchange"}),
        )
        if request.options["exchange"] != _DOCUMENTED_CALENDAR_EXCHANGE:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="BaoStock query_trade_dates is accepted only for documented SSE scope",
            )
        start_date = request.start_date
        end_date = request.end_date
        assert start_date is not None
        assert end_date is not None
        source = self._fetch_table(
            dataset=request.dataset,
            declared_columns=_BAOSTOCK_CALENDAR_PROJECTION,
            call=lambda client: client.query_trade_dates(
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
            ),
        )
        _validate_calendar_response_scope(
            rows=source.rows,
            start_date=start_date,
            end_date=end_date,
            dataset=request.dataset,
        )
        return build_provider_result(
            provider=self.name,
            request=request,
            source=source,
            observed_at=self._clock(),
            source_schema_version="baostock.query_trade_dates.source.v1",
        )

    def _fetch_current_identities(self, request: DataRequest) -> ProviderResult:
        require_no_historical_scope(provider=self.name, request=request)
        require_exact_options(
            provider=self.name,
            request=request,
            expected=frozenset({"scope"}),
        )
        if request.options["scope"] != CURRENT_IDENTITY_SCOPE:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="BaoStock stock_basic is current identity cross-check only",
            )
        source = self._fetch_table(
            dataset=request.dataset,
            declared_columns=_BAOSTOCK_CURRENT_IDENTITY_PROJECTION,
            call=lambda client: client.query_stock_basic(),
        )
        return build_provider_result(
            provider=self.name,
            request=request,
            source=source,
            observed_at=self._clock(),
            source_schema_version="baostock.query_stock_basic.current.source.v1",
        )

    def _fetch_daily_bars(self, request: DataRequest) -> ProviderResult:
        """Fetch one bounded SSE/SZSE symbol with no price adjustment."""

        require_bounded_dates(provider=self.name, request=request)
        require_exact_options(
            provider=self.name,
            request=request,
            expected=frozenset({"frequency", "adjustflag"}),
        )
        if request.as_of is not None:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="BaoStock daily history does not accept as_of",
            )
        if (
            request.options["frequency"] != _BAOSTOCK_DAILY_FREQUENCY
            or request.options["adjustflag"] != _BAOSTOCK_UNADJUSTED_FLAG
        ):
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message=(
                    "BaoStock daily history accepts only frequency='d' and "
                    "adjustflag='3' (unadjusted)"
                ),
            )
        provider_symbols = _validated_daily_symbols(request)
        start_date = request.start_date
        end_date = request.end_date
        assert start_date is not None
        assert end_date is not None
        sources: list[SourceTable] = []
        for provider_symbol in provider_symbols:
            source = self._fetch_table(
                dataset=request.dataset,
                declared_columns=_BAOSTOCK_DAILY_PROJECTION,
                call=_daily_history_call(
                    provider_symbol=provider_symbol,
                    start_date=start_date,
                    end_date=end_date,
                ),
            )
            _require_daily_source_projection(source, dataset=request.dataset)
            _validate_daily_response_scope(
                rows=source.rows,
                provider_symbol=provider_symbol,
                start_date=start_date,
                end_date=end_date,
                dataset=request.dataset,
            )
            sources.append(source)
        merged_source = _merge_daily_sources(sources)
        return build_provider_result(
            provider=self.name,
            request=request,
            source=merged_source,
            observed_at=self._clock(),
            source_schema_version=("baostock.query_history_k_data_plus.daily.unadjusted.source.v1"),
        )

    def _fetch_table(
        self,
        *,
        dataset: DatasetName,
        declared_columns: tuple[str, ...],
        call: Callable[[BaoStockClient], object],
    ) -> SourceTable:
        client = self._safe_client(dataset)
        session_open = False
        try:
            if self._manage_default_session:
                _login(client)
                session_open = True
            payload = call(client)
            return source_table(payload, declared_columns=declared_columns)
        except SourcePayloadError:
            raise ProviderError(
                provider=self.name,
                dataset=dataset,
                category=ProviderErrorCategory.SOURCE_SHAPE,
                message="BaoStock response is not a supported source-shaped table",
            ) from None
        except ProviderError:
            raise
        except Exception:
            raise ProviderError(
                provider=self.name,
                dataset=dataset,
                category=ProviderErrorCategory.UPSTREAM_FAILURE,
                message="BaoStock request failed",
            ) from None
        finally:
            if session_open:
                _logout(client)

    def _safe_client(self, dataset: DatasetName) -> BaoStockClient:
        try:
            return self._load_client()
        except Exception:
            raise ProviderError(
                provider=self.name,
                dataset=dataset,
                category=ProviderErrorCategory.CLIENT_UNAVAILABLE,
                message="BaoStock client is unavailable",
            ) from None

    def _load_client(self) -> BaoStockClient:
        if self._client is None:
            self._client = self._client_factory()
        return self._client


def _login(client: BaoStockClient) -> None:
    login = getattr(client, "login", None)
    if not callable(login):
        raise RuntimeError("BaoStock client has no login function")
    result = login()
    if getattr(result, "error_code", None) not in {0, "0"}:
        raise RuntimeError("BaoStock login failed")


def _logout(client: BaoStockClient) -> None:
    logout = getattr(client, "logout", None)
    if callable(logout):
        with suppress(Exception):
            logout()


def _default_client_factory() -> BaoStockClient:
    import baostock

    return cast(BaoStockClient, baostock)


def _validate_calendar_response_scope(
    *,
    rows: tuple[Mapping[str, Any], ...],
    start_date: date,
    end_date: date,
    dataset: DatasetName,
) -> None:
    """Fail closed when BaoStock returns malformed or out-of-scope dates."""

    for row in rows:
        raw_date = row.get("calendar_date")
        try:
            if not isinstance(raw_date, str):
                raise ValueError
            parsed_date = date.fromisoformat(raw_date)
            if raw_date != parsed_date.isoformat():
                raise ValueError
        except ValueError:
            raise ProviderError(
                provider=BaoStockAdapter.name,
                dataset=dataset,
                category=ProviderErrorCategory.SOURCE_SHAPE,
                message="BaoStock calendar response contains an invalid calendar_date",
            ) from None
        if not start_date <= parsed_date <= end_date:
            raise ProviderError(
                provider=BaoStockAdapter.name,
                dataset=dataset,
                category=ProviderErrorCategory.SOURCE_SHAPE,
                message="BaoStock calendar response falls outside the requested date range",
            )


def _validated_daily_symbols(request: DataRequest) -> tuple[str, ...]:
    if not request.symbols:
        raise ProviderError(
            provider=BaoStockAdapter.name,
            dataset=request.dataset,
            category=ProviderErrorCategory.INVALID_REQUEST,
            message="BaoStock daily history requires non-empty SSE/SZSE symbols",
        )
    if request.symbols != tuple(sorted(set(request.symbols))):
        raise ProviderError(
            provider=BaoStockAdapter.name,
            dataset=request.dataset,
            category=ProviderErrorCategory.INVALID_REQUEST,
            message="BaoStock daily symbols must be sorted and unique",
        )
    provider_symbols: list[str] = []
    for symbol in request.symbols:
        match = _CANONICAL_DAILY_SYMBOL.fullmatch(symbol)
        if match is None:
            raise ProviderError(
                provider=BaoStockAdapter.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.INVALID_REQUEST,
                message="BaoStock daily symbols must use exact dddddd.SH or dddddd.SZ form",
            )
        provider_symbols.append(
            f"{_PROVIDER_PREFIX_BY_SUFFIX[match.group('suffix')]}.{match.group('code')}"
        )
    return tuple(provider_symbols)


def _daily_history_call(
    *,
    provider_symbol: str,
    start_date: date,
    end_date: date,
) -> Callable[[BaoStockClient], object]:
    def call(client: BaoStockClient) -> object:
        return client.query_history_k_data_plus(
            code=provider_symbol,
            fields=BAOSTOCK_DAILY_FIELDS,
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
            frequency=_BAOSTOCK_DAILY_FREQUENCY,
            adjustflag=_BAOSTOCK_UNADJUSTED_FLAG,
        )

    return call


def _require_daily_source_projection(source: SourceTable, *, dataset: DatasetName) -> None:
    if source.columns != _BAOSTOCK_DAILY_PROJECTION:
        raise ProviderError(
            provider=BaoStockAdapter.name,
            dataset=dataset,
            category=ProviderErrorCategory.SOURCE_SHAPE,
            message="BaoStock daily response header differs from the requested projection",
        )


def _merge_daily_sources(sources: list[SourceTable]) -> SourceTable:
    rows = tuple(row for source in sources for row in source.rows)
    header_evidence = (
        SourceHeaderEvidence.OBSERVED
        if any(source.header_evidence is SourceHeaderEvidence.OBSERVED for source in sources)
        else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
    )
    return SourceTable(
        columns=_BAOSTOCK_DAILY_PROJECTION,
        rows=rows,
        header_evidence=header_evidence,
    )


def _validate_daily_response_scope(
    *,
    rows: tuple[Mapping[str, Any], ...],
    provider_symbol: str,
    start_date: date,
    end_date: date,
    dataset: DatasetName,
) -> None:
    """Reject rows that do not attest the requested symbol/date/adjustment."""

    for row in rows:
        raw_date = row.get("date")
        try:
            if not isinstance(raw_date, str):
                raise ValueError
            parsed_date = date.fromisoformat(raw_date)
            if raw_date != parsed_date.isoformat():
                raise ValueError
        except ValueError:
            raise ProviderError(
                provider=BaoStockAdapter.name,
                dataset=dataset,
                category=ProviderErrorCategory.SOURCE_SHAPE,
                message="BaoStock daily response contains an invalid date",
            ) from None
        if (
            row.get("code") != provider_symbol
            or not start_date <= parsed_date <= end_date
            or row.get("adjustflag") != _BAOSTOCK_UNADJUSTED_FLAG
        ):
            raise ProviderError(
                provider=BaoStockAdapter.name,
                dataset=dataset,
                category=ProviderErrorCategory.SOURCE_SHAPE,
                message=(
                    "BaoStock daily response falls outside the requested "
                    "symbol/date/unadjusted scope"
                ),
            )


__all__ = ["BAOSTOCK_DAILY_FIELDS", "BaoStockAdapter", "BaoStockClient"]
