from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any, Mapping, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DatasetName(StrEnum):
    SECURITY_MASTER = "security_master"
    TRADING_CALENDAR = "trading_calendar"
    DAILY_BAR = "daily_bar"
    DAILY_INDICATOR = "daily_indicator"
    ADJUSTMENT_FACTOR = "adjustment_factor"
    SUSPENSION = "suspension"
    CORPORATE_ACTION = "corporate_action"
    INDUSTRY_MEMBERSHIP = "industry_membership"
    FUNDAMENTAL_PIT = "fundamental_pit"
    ANNOUNCEMENT = "announcement"
    NEWS_EVENT = "news_event"
    MACRO_SERIES = "macro_series"
    GLOBAL_MARKET = "global_market"


class PITMetadata(BaseModel):
    """Time and lineage fields required for every canonical record.

    `event_time` describes when the economic event occurred. `available_at`
    describes the earliest time the information was legally observable.
    `observed_at` is when this system obtained it. Missing `available_at` makes
    the record ineligible for model or backtest use until a conservative rule
    is explicitly defined for that dataset.
    """

    model_config = ConfigDict(frozen=True)

    event_time: datetime
    available_at: datetime | None = None
    observed_at: datetime
    ingested_at: datetime
    provider: str = Field(min_length=1)
    source_record_id: str | None = None
    source_updated_at: datetime | None = None
    revision_id: str | None = None
    ingestion_run_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_time_order(self) -> PITMetadata:
        if self.observed_at > self.ingested_at:
            raise ValueError("observed_at cannot be later than ingested_at")
        if self.available_at is not None and self.available_at > self.observed_at:
            raise ValueError("available_at cannot be later than observed_at")
        return self

    def is_available_by(self, decision_time: datetime) -> bool:
        return self.available_at is not None and self.available_at <= decision_time


class DataRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    dataset: DatasetName
    start_date: date | None = None
    end_date: date | None = None
    symbols: tuple[str, ...] = ()
    as_of: datetime | None = None
    options: Mapping[str, Any] = Field(default_factory=dict)


class ProviderHealth(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    healthy: bool
    checked_at: datetime
    message: str = ""


class ProviderResult(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    provider: str
    dataset: DatasetName
    observed_at: datetime
    rows: tuple[Mapping[str, Any], ...]
    request_id: str
    source_schema_version: str | None = None
    warnings: tuple[str, ...] = ()


@runtime_checkable
class ProviderAdapter(Protocol):
    """Narrow adapter boundary; no provider-specific dataframe escapes it."""

    name: str

    def healthcheck(self) -> ProviderHealth: ...

    def fetch(self, request: DataRequest) -> ProviderResult: ...
