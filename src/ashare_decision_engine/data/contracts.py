from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime
from enum import StrEnum
from math import isfinite
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializationInfo,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

REQUEST_FINGERPRINT_FORMAT = "data-request-fingerprint.v1"
_PROVIDER_NAME_PATTERN = r"^[a-z][a-z0-9_]*$"
_REQUEST_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
_SHA256_PATTERN = r"^[0-9a-f]{64}$"


class FrozenMapping(Mapping[str, Any]):
    """Small immutable mapping that remains safe under Pydantic deep copies."""

    __slots__ = ("_data",)

    def __init__(self, values: Mapping[str, Any]) -> None:
        self._data = MappingProxyType(dict(values))

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __deepcopy__(self, _memo: dict[int, Any]) -> FrozenMapping:
        return self


def _normalize_aware_datetime(value: datetime, *, field_name: str) -> datetime:
    """Reject ambiguous timestamps and store comparable UTC values."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _freeze_json_value(value: Any, *, path: str) -> Any:
    """Copy JSON-like input into recursively immutable containers."""

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError(f"{path} must not contain NaN or Infinity")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path} mapping keys must be strings")
            frozen[key] = _freeze_json_value(item, path=f"{path}.{key}")
        return FrozenMapping(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(
            _freeze_json_value(item, path=f"{path}[{index}]") for index, item in enumerate(value)
        )
    raise ValueError(f"{path} must contain only JSON-compatible values")


def _thaw_json_value(value: Any) -> Any:
    """Return a serialization copy without exposing internal mutable state."""

    if isinstance(value, Mapping):
        return {key: _thaw_json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(_thaw_json_value(item) for item in value)
    return value


class DatasetName(StrEnum):
    SECURITY_MASTER = "security_master"
    TRADING_CALENDAR = "trading_calendar"
    DAILY_BAR = "daily_bar"
    DAILY_INDICATOR = "daily_indicator"
    ADJUSTMENT_FACTOR = "adjustment_factor"
    SUSPENSION = "suspension"
    MARKET_RULE = "market_rule"
    SECURITY_TRADING_EVENT = "security_trading_event"
    CORPORATE_ACTION = "corporate_action"
    INDUSTRY_TAXONOMY = "industry_taxonomy"
    INDUSTRY_MEMBERSHIP = "industry_membership"
    FUNDAMENTAL_PIT = "fundamental_pit"
    ANNOUNCEMENT = "announcement"
    NEWS_EVENT = "news_event"
    MACRO_SERIES = "macro_series"
    GLOBAL_MARKET = "global_market"


class SourceHeaderEvidence(StrEnum):
    """How an adapter established a provider result's source header."""

    OBSERVED = "observed"
    DECLARED_EMPTY_PROJECTION = "declared_empty_projection"


class PITMetadata(BaseModel):
    """Time and lineage fields required for every canonical record.

    `event_time` describes when the economic event occurred. `available_at`
    describes the earliest time the information was legally observable.
    `observed_at` is when this system obtained it. Missing `available_at` makes
    the record ineligible for model or backtest use until a conservative rule
    is explicitly defined for that dataset.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    event_time: datetime
    available_at: datetime | None = None
    observed_at: datetime
    ingested_at: datetime
    provider: str = Field(pattern=_PROVIDER_NAME_PATTERN)
    source_record_id: str | None = None
    source_updated_at: datetime | None = None
    revision_id: str | None = None
    ingestion_run_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=_REQUEST_ID_PATTERN,
    )

    @field_validator(
        "event_time",
        "available_at",
        "observed_at",
        "ingested_at",
        "source_updated_at",
    )
    @classmethod
    def normalize_timestamps(
        cls,
        value: datetime | None,
        info: ValidationInfo,
    ) -> datetime | None:
        if value is None:
            return None
        return _normalize_aware_datetime(value, field_name=info.field_name or "timestamp")

    @model_validator(mode="after")
    def validate_time_order(self) -> PITMetadata:
        if self.observed_at > self.ingested_at:
            raise ValueError("observed_at cannot be later than ingested_at")
        if self.available_at is not None and self.available_at > self.observed_at:
            raise ValueError("available_at cannot be later than observed_at")
        return self

    def is_available_by(self, decision_time: datetime) -> bool:
        normalized_decision_time = _normalize_aware_datetime(
            decision_time,
            field_name="decision_time",
        )
        return self.available_at is not None and self.available_at <= normalized_decision_time


class DataRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    dataset: DatasetName
    request_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=_REQUEST_ID_PATTERN,
    )
    start_date: date | None = None
    end_date: date | None = None
    symbols: tuple[str, ...] = ()
    as_of: datetime | None = None
    options: Mapping[str, Any] = Field(default_factory=dict)

    @field_validator("options", mode="after")
    @classmethod
    def freeze_options(cls, value: Mapping[str, Any]) -> Mapping[str, Any]:
        frozen = _freeze_json_value(value, path="options")
        if not isinstance(frozen, Mapping):
            raise ValueError("options must be a mapping")
        return frozen

    @field_serializer("options")
    def serialize_options(
        self,
        value: Mapping[str, Any],
        _info: SerializationInfo,
    ) -> Any:
        return _thaw_json_value(value)

    @field_validator("as_of")
    @classmethod
    def normalize_as_of(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _normalize_aware_datetime(value, field_name="as_of")

    @model_validator(mode="after")
    def validate_date_range(self) -> DataRequest:
        if (
            self.start_date is not None
            and self.end_date is not None
            and self.start_date > self.end_date
        ):
            raise ValueError("start_date cannot be later than end_date")
        return self


def canonical_request_bytes(request: DataRequest) -> bytes:
    """Serialize the material request scope for stable lineage hashing.

    ``request_id`` identifies one orchestration attempt and is deliberately
    excluded. Two retries of the same material request therefore share a
    fingerprint, while any dataset, date, symbol, as-of or option change does
    not.
    """

    payload = request.model_dump(
        mode="json",
        exclude={"request_id"},
        exclude_none=False,
    )
    # Symbol order is transport detail rather than request scope. Preserve
    # duplicate evidence (adapters may reject it) while making permutations
    # hash identically.
    payload["symbols"] = sorted(payload["symbols"])
    envelope = {
        "format_version": REQUEST_FINGERPRINT_FORMAT,
        "request": payload,
    }
    return json.dumps(
        envelope,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def request_fingerprint(request: DataRequest) -> str:
    """Return the lower-case SHA-256 of a canonical material request."""

    return hashlib.sha256(canonical_request_bytes(request)).hexdigest()


class ProviderHealth(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    provider: str = Field(pattern=_PROVIDER_NAME_PATTERN)
    healthy: bool
    checked_at: datetime
    message: str = ""

    @field_validator("checked_at")
    @classmethod
    def normalize_checked_at(cls, value: datetime) -> datetime:
        return _normalize_aware_datetime(value, field_name="checked_at")


class ProviderResult(BaseModel):
    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        extra="forbid",
        frozen=True,
        strict=True,
    )

    provider: str = Field(pattern=_PROVIDER_NAME_PATTERN)
    dataset: DatasetName
    request: DataRequest
    request_fingerprint: str = Field(pattern=_SHA256_PATTERN)
    observed_at: datetime
    source_columns: tuple[str, ...]
    source_header_evidence: SourceHeaderEvidence
    rows: tuple[Mapping[str, Any], ...]
    request_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=_REQUEST_ID_PATTERN,
    )
    source_schema_version: str | None = Field(default=None, min_length=1)
    warnings: tuple[str, ...] = ()

    @field_validator("source_columns")
    @classmethod
    def validate_source_columns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("source_columns must contain the actual source header")
        if any(not column for column in value):
            raise ValueError("source column names must be non-empty strings")
        if len(value) != len(set(value)):
            raise ValueError("source column names must be unique")
        return value

    @field_validator("rows", mode="after")
    @classmethod
    def freeze_rows(
        cls,
        value: tuple[Mapping[str, Any], ...],
    ) -> tuple[Mapping[str, Any], ...]:
        frozen_rows: list[Mapping[str, Any]] = []
        for index, row in enumerate(value):
            frozen = _freeze_json_value(row, path=f"rows[{index}]")
            if not isinstance(frozen, Mapping):
                raise ValueError(f"rows[{index}] must be a mapping")
            frozen_rows.append(frozen)
        return tuple(frozen_rows)

    @field_serializer("rows")
    def serialize_rows(
        self,
        value: tuple[Mapping[str, Any], ...],
        _info: SerializationInfo,
    ) -> Any:
        return tuple(_thaw_json_value(row) for row in value)

    @field_validator("observed_at")
    @classmethod
    def normalize_observed_at(cls, value: datetime) -> datetime:
        return _normalize_aware_datetime(value, field_name="observed_at")

    @model_validator(mode="after")
    def validate_lineage_and_source_shape(self) -> ProviderResult:
        if self.request.dataset is not self.dataset:
            raise ValueError("dataset must match request.dataset")
        if self.request.request_id != self.request_id:
            raise ValueError("request_id must match request.request_id")
        expected_fingerprint = request_fingerprint(self.request)
        if self.request_fingerprint != expected_fingerprint:
            raise ValueError("request_fingerprint does not match the canonical request")
        if (
            self.source_header_evidence is SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
            and self.rows
        ):
            raise ValueError(
                "declared-empty source header evidence is valid only for an empty batch"
            )

        expected_columns = set(self.source_columns)
        for index, row in enumerate(self.rows):
            actual_columns = set(row)
            if actual_columns != expected_columns:
                missing = sorted(expected_columns - actual_columns)
                extra = sorted(actual_columns - expected_columns)
                raise ValueError(
                    f"rows[{index}] does not match source_columns; missing={missing}, extra={extra}"
                )
        return self


@runtime_checkable
class ProviderAdapter(Protocol):
    """Narrow adapter boundary; no provider-specific dataframe escapes it."""

    name: str

    def healthcheck(self) -> ProviderHealth: ...

    def fetch(self, request: DataRequest) -> ProviderResult: ...
