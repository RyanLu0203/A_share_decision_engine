"""Shared fail-closed primitives for provider-native reference rows."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from math import isfinite
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
)
from ashare_decision_engine.data.contracts import (
    request_fingerprint as compute_request_fingerprint,
)
from ashare_decision_engine.data.security_master import Exchange

_CANONICAL_SYMBOL = re.compile(r"^(?P<code>\d{6})\.(?P<suffix>SH|SZ|BJ)$")


class NormalizationError(ValueError):
    """A provider batch cannot be accepted under its versioned normalizer."""


class ProviderSchemaError(NormalizationError):
    """The provider identity, dataset, row shape, or column contract drifted."""


class CurrentSecurityIdentityObservation(BaseModel):
    """One current-list identity cross-check, never historical membership.

    These observations intentionally omit effective intervals. They may detect
    provider identity disagreements or support a later archived-observation
    pipeline, but cannot be converted into ``SecurityMasterRecord`` without
    separate effective-date and availability evidence.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["current_security_identity_observation.v1"] = (
        "current_security_identity_observation.v1"
    )
    observation_scope: Literal["current_identity_cross_check_only"] = (
        "current_identity_cross_check_only"
    )
    historical_membership_eligible: Literal[False] = False
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    provider_symbol: Annotated[str, Field(min_length=1)]
    exchange: Exchange
    observed_name: Annotated[str, Field(min_length=1)]
    provider_reported_list_date: date | None = None
    provider_reported_delist_date: date | None = None
    provider_reported_is_listed: StrictBool | None = None
    provider: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    observed_at: datetime
    ingested_at: datetime
    request_id: Annotated[str, Field(min_length=1)]

    @field_validator("observed_at", "ingested_at")
    @classmethod
    def normalize_timestamps(
        cls,
        value: datetime,
        info: ValidationInfo,
    ) -> datetime:
        return require_aware_utc(value, field_name=info.field_name or "timestamp")

    @model_validator(mode="after")
    def validate_observation(self) -> Self:
        match = _CANONICAL_SYMBOL.fullmatch(self.symbol)
        if match is None:  # defensive; the field pattern handles ordinary failures
            raise ValueError("symbol must be canonical")
        expected_suffix = {
            Exchange.SSE: "SH",
            Exchange.SZSE: "SZ",
            Exchange.BSE: "BJ",
        }[self.exchange]
        if match.group("suffix") != expected_suffix:
            raise ValueError("canonical symbol suffix does not match exchange")
        if self.observed_at > self.ingested_at:
            raise ValueError("observed_at cannot be later than ingested_at")
        if (
            self.provider_reported_list_date is not None
            and self.provider_reported_delist_date is not None
            and self.provider_reported_delist_date <= self.provider_reported_list_date
        ):
            raise ValueError("provider-reported delist date must follow list date")
        return self


@dataclass(frozen=True, slots=True)
class NormalizedBatch[RecordT]:
    """Immutable canonical output retaining the accepted source schema identity."""

    provider: str
    dataset: DatasetName
    request_id: str
    request: DataRequest
    request_fingerprint: str
    source_schema_version: str
    source_columns: tuple[str, ...]
    source_header_evidence: SourceHeaderEvidence
    schema_fingerprint: str
    records: tuple[RecordT, ...]

    def __post_init__(self) -> None:
        if self.request.dataset is not self.dataset:
            raise ValueError("normalized batch dataset must match request.dataset")
        if self.request.request_id != self.request_id:
            raise ValueError("normalized batch request_id must match request.request_id")
        if self.request_fingerprint != compute_request_fingerprint(self.request):
            raise ValueError("normalized batch request_fingerprint is invalid")
        if not self.source_schema_version:
            raise ValueError("normalized batch source_schema_version must not be blank")
        if not self.source_columns or len(self.source_columns) != len(set(self.source_columns)):
            raise ValueError("normalized batch source_columns must be non-empty and unique")
        if not isinstance(self.source_header_evidence, SourceHeaderEvidence):
            raise ValueError("normalized batch source_header_evidence must be explicit")
        if (
            self.source_header_evidence is SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
            and self.records
        ):
            raise ValueError(
                "declared-empty source header evidence cannot produce non-empty records"
            )
        expected_schema_fingerprint = schema_fingerprint(
            provider=self.provider,
            dataset=self.dataset,
            source_schema_version=self.source_schema_version,
            columns=self.source_columns,
        )
        if self.schema_fingerprint != expected_schema_fingerprint:
            raise ValueError("normalized batch schema_fingerprint is invalid")

    @classmethod
    def from_provider_result(
        cls,
        result: ProviderResult,
        *,
        schema_fingerprint: str,
        records: tuple[RecordT, ...],
    ) -> NormalizedBatch[RecordT]:
        source_schema_version = result.source_schema_version
        if source_schema_version is None:
            raise ValueError("validated source_schema_version must not be None")
        return cls(
            provider=result.provider,
            dataset=result.dataset,
            request_id=result.request_id,
            request=result.request,
            request_fingerprint=result.request_fingerprint,
            source_schema_version=source_schema_version,
            source_columns=result.source_columns,
            source_header_evidence=result.source_header_evidence,
            schema_fingerprint=schema_fingerprint,
            records=records,
        )


def validate_source_batch(
    result: ProviderResult,
    *,
    provider: str,
    dataset: DatasetName,
    source_schema_version: str,
    columns: frozenset[str],
    nullable_columns: frozenset[str] = frozenset(),
    allow_empty: bool = False,
) -> str:
    """Validate a source-shaped batch and return its deterministic fingerprint.

    Columns are deliberately an exact set. Adding a nullable provider column is
    still schema drift and requires an explicit normalizer-version decision.
    Documented nulls are accepted only for explicitly named conditional fields.
    """

    if result.provider != provider:
        raise ProviderSchemaError(f"expected provider {provider!r}, received {result.provider!r}")
    if result.dataset is not dataset:
        raise ProviderSchemaError(
            f"expected dataset {dataset.value!r}, received {result.dataset.value!r}"
        )
    _validate_request_lineage(result)
    if result.source_schema_version != source_schema_version:
        raise ProviderSchemaError(
            "expected source_schema_version "
            f"{source_schema_version!r}, received {result.source_schema_version!r}"
        )
    if not isinstance(result.source_header_evidence, SourceHeaderEvidence):
        raise ProviderSchemaError("source_header_evidence must be explicit")
    if (
        result.source_header_evidence is SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        and result.rows
    ):
        raise ProviderSchemaError(
            "declared-empty source header evidence cannot accompany source rows"
        )

    expected = set(columns)
    if not set(nullable_columns) <= expected:
        raise ValueError("nullable_columns must be a subset of columns")
    actual_header = set(result.source_columns)
    if actual_header != expected:
        missing = sorted(expected - actual_header)
        extra = sorted(actual_header - expected)
        raise ProviderSchemaError(
            f"source header differs from the accepted schema; missing={missing}, extra={extra}"
        )
    if allow_empty and dataset is not DatasetName.SUSPENSION:
        raise ValueError("only the suspension normalizer may allow an empty source batch")
    if not result.rows and not allow_empty:
        raise ProviderSchemaError("provider batch must contain at least one row")

    for index, row in enumerate(result.rows):
        actual = set(row)
        if actual != expected:
            missing = sorted(expected - actual)
            extra = sorted(actual - expected)
            raise ProviderSchemaError(
                f"row {index} columns differ from the accepted schema; "
                f"missing={missing}, extra={extra}"
            )
        for key, value in row.items():
            if value is None and key in nullable_columns:
                continue
            _reject_unsafe_value(value, path=f"rows[{index}].{key}")

    return schema_fingerprint(
        provider=provider,
        dataset=dataset,
        source_schema_version=source_schema_version,
        columns=columns,
    )


def schema_fingerprint(
    *,
    provider: str,
    dataset: DatasetName,
    source_schema_version: str,
    columns: Sequence[str] | frozenset[str],
) -> str:
    """Hash a canonical provider/dataset/version/column-set representation."""

    payload = json.dumps(
        {
            "columns": sorted(columns),
            "dataset": dataset.value,
            "provider": provider,
            "source_schema_version": source_schema_version,
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    return sha256(payload).hexdigest()


def _validate_request_lineage(result: ProviderResult) -> None:
    try:
        request = result.request
        fingerprint = result.request_fingerprint
    except AttributeError as error:
        raise ProviderSchemaError("provider result is missing canonical request lineage") from error
    if not isinstance(request, DataRequest):
        raise ProviderSchemaError("provider result request must be a canonical DataRequest")
    if request.dataset is not result.dataset:
        raise ProviderSchemaError("provider result dataset does not match request scope")
    if request.request_id != result.request_id:
        raise ProviderSchemaError("provider result request_id does not match request scope")
    if fingerprint != compute_request_fingerprint(request):
        raise ProviderSchemaError("provider result request_fingerprint is invalid")


def require_aware_utc(value: datetime, *, field_name: str) -> datetime:
    """Reject implicit wall-clock timestamps and return an equivalent UTC value."""

    if not isinstance(value, datetime):
        raise NormalizationError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise NormalizationError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def parse_compact_date(value: object, *, field_name: str) -> date:
    """Parse one exact provider ``YYYYMMDD`` value without coercion."""

    if not isinstance(value, str) or len(value) != 8 or not value.isascii():
        raise NormalizationError(f"{field_name} must be an exact YYYYMMDD string")
    if not value.isdigit():
        raise NormalizationError(f"{field_name} must be an exact YYYYMMDD string")
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError as error:
        raise NormalizationError(f"{field_name} is not a valid YYYYMMDD date") from error


def parse_iso_date(value: object, *, field_name: str) -> date:
    """Parse one exact provider ``YYYY-MM-DD`` value without coercion."""

    if not isinstance(value, str) or len(value) != 10 or not value.isascii():
        raise NormalizationError(f"{field_name} must be an exact YYYY-MM-DD string")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise NormalizationError(f"{field_name} is not a valid YYYY-MM-DD date") from error
    if parsed.isoformat() != value:
        raise NormalizationError(f"{field_name} must be an exact YYYY-MM-DD string")
    return parsed


def parse_optional_iso_date(value: object, *, field_name: str) -> date | None:
    """Treat BaoStock's documented empty-string date as explicitly unavailable."""

    if value == "":
        return None
    return parse_iso_date(value, field_name=field_name)


def parse_binary_flag(value: object, *, field_name: str) -> bool:
    """Map only provider-documented ``0``/``1`` values; never truth-test values."""

    if type(value) is int:  # bool is intentionally rejected despite being an int subclass
        if value == 0:
            return False
        if value == 1:
            return True
    elif isinstance(value, str):
        if value == "0":
            return False
        if value == "1":
            return True
    raise NormalizationError(f"{field_name} must be exactly 0, 1, '0', or '1'")


def parse_nonempty_text(value: object, *, field_name: str) -> str:
    """Normalize surrounding display whitespace while rejecting non-text values."""

    if not isinstance(value, str):
        raise NormalizationError(f"{field_name} must be a string")
    normalized = value.strip()
    if not normalized:
        raise NormalizationError(f"{field_name} must not be blank")
    return normalized


def require_unique(values: Sequence[str], *, field_name: str) -> None:
    """Reject duplicate identifiers rather than silently selecting one."""

    if len(values) != len(set(values)):
        raise NormalizationError(f"{field_name} must be unique within one batch")


def _reject_unsafe_value(value: object, *, path: str) -> None:
    if value is None:
        raise NormalizationError(f"{path} must not be null")
    if isinstance(value, float) and not isfinite(value):
        raise NormalizationError(f"{path} must not be NaN or Infinity")
    if isinstance(value, datetime):
        require_aware_utc(value, field_name=path)
        return
    if isinstance(value, Mapping):
        for key, nested in value.items():
            _reject_unsafe_value(nested, path=f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, nested in enumerate(value):
            _reject_unsafe_value(nested, path=f"{path}[{index}]")


__all__ = [
    "CurrentSecurityIdentityObservation",
    "NormalizationError",
    "NormalizedBatch",
    "ProviderSchemaError",
    "parse_binary_flag",
    "parse_compact_date",
    "parse_iso_date",
    "parse_nonempty_text",
    "parse_optional_iso_date",
    "require_aware_utc",
    "require_unique",
    "schema_fingerprint",
    "validate_source_batch",
]
