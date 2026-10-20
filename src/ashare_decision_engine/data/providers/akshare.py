"""AKShare current-identity adapter with a strict non-historical boundary."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, cast

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderHealth,
    ProviderResult,
)
from ashare_decision_engine.data.providers.common import (
    Clock,
    ProviderError,
    ProviderErrorCategory,
    SourcePayloadError,
    build_provider_result,
    health_from_client,
    require_exact_options,
    require_no_historical_scope,
    source_table,
    unsupported_dataset,
    utc_now,
)

CURRENT_IDENTITY_SCOPE = "current_identity_cross_check"
_SUPPORTED_DATASETS = frozenset({DatasetName.SECURITY_MASTER})
_AKSHARE_CURRENT_IDENTITY_PROJECTION = ("code", "name")


class AKShareClient(Protocol):
    def stock_info_a_code_name(self) -> object: ...


class AKShareAdapter:
    """Fetch only the documented current six-digit code/name observation."""

    name = "akshare"

    def __init__(
        self,
        *,
        client: AKShareClient | None = None,
        clock: Clock = utc_now,
        client_factory: Callable[[], AKShareClient] | None = None,
    ) -> None:
        self._client = client
        self._clock = clock
        self._client_factory = client_factory or _default_client_factory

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
                message="AKShare endpoint is current identity cross-check only",
            )

        client = self._safe_client(request.dataset)
        try:
            payload = client.stock_info_a_code_name()
        except Exception:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.UPSTREAM_FAILURE,
                message="AKShare request failed",
            ) from None
        try:
            source = source_table(
                payload,
                declared_columns=_AKSHARE_CURRENT_IDENTITY_PROJECTION,
            )
        except SourcePayloadError:
            raise ProviderError(
                provider=self.name,
                dataset=request.dataset,
                category=ProviderErrorCategory.SOURCE_SHAPE,
                message="AKShare response is not a supported source-shaped table",
            ) from None
        return build_provider_result(
            provider=self.name,
            request=request,
            source=source,
            observed_at=self._clock(),
            source_schema_version="akshare.stock_info_a_code_name.current.source.v1",
        )

    def _safe_client(self, dataset: DatasetName) -> AKShareClient:
        try:
            return self._load_client()
        except Exception:
            raise ProviderError(
                provider=self.name,
                dataset=dataset,
                category=ProviderErrorCategory.CLIENT_UNAVAILABLE,
                message="AKShare client is unavailable",
            ) from None

    def _load_client(self) -> AKShareClient:
        if self._client is None:
            self._client = self._client_factory()
        return self._client


def _default_client_factory() -> AKShareClient:
    import akshare

    return cast(AKShareClient, akshare)


__all__ = ["CURRENT_IDENTITY_SCOPE", "AKShareAdapter", "AKShareClient"]
