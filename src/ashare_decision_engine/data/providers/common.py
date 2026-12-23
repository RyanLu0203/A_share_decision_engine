"""Shared provider-adapter boundaries and source-payload handling."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from math import isnan
from numbers import Integral, Real
from typing import Any, Protocol, cast
from uuid import uuid4

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderHealth,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)

Clock = Callable[[], datetime]


class NoObservationError(ValueError):
    """A scoped query succeeded, but the publisher returned no row. Never implies zero."""


class ProviderErrorCategory(StrEnum):
    """Stable, non-secret provider failure categories."""

    UNSUPPORTED_DATASET = "unsupported_dataset"
    INVALID_REQUEST = "invalid_request"
    CLIENT_UNAVAILABLE = "client_unavailable"
    UPSTREAM_FAILURE = "upstream_failure"
    SOURCE_SHAPE = "source_shape"


class ProviderError(RuntimeError):
    """Safe adapter failure that never includes upstream exception text."""

    def __init__(
        self,
        *,
        provider: str,
        category: ProviderErrorCategory,
        message: str,
        dataset: DatasetName | None = None,
    ) -> None:
        self.provider = provider
        self.category = category
        self.dataset = dataset
        self.safe_message = message
        dataset_label = dataset.value if dataset is not None else "unknown"
        super().__init__(f"{provider}/{dataset_label}/{category.value}: {message}")


class SourcePayloadError(ValueError):
    """A provider response cannot be represented as source-shaped mappings."""


class SourceCursor(Protocol):
    fields: Sequence[str]
    error_code: object

    def next(self) -> bool: ...

    def get_row_data(self) -> Sequence[object]: ...


@dataclass(frozen=True, slots=True)
class SourceTable:
    """Materialized provider table with its independently observed header."""

    columns: tuple[str, ...]
    rows: tuple[Mapping[str, Any], ...]
    header_evidence: SourceHeaderEvidence


def unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate fields at every nesting level when decoding a provider response."""
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate provider JSON field")
    return row


def utc_now() -> datetime:
    return datetime.now(tz=UTC)


def unsupported_dataset(
    *,
    provider: str,
    request: DataRequest,
    supported: frozenset[DatasetName],
) -> None:
    if request.dataset in supported:
        return
    supported_label = ", ".join(sorted(item.value for item in supported))
    raise ProviderError(
        provider=provider,
        dataset=request.dataset,
        category=ProviderErrorCategory.UNSUPPORTED_DATASET,
        message=f"supported datasets: {supported_label}",
    )


def require_exact_options(
    *,
    provider: str,
    request: DataRequest,
    expected: frozenset[str],
) -> None:
    actual = set(request.options)
    if actual == set(expected):
        return
    raise ProviderError(
        provider=provider,
        dataset=request.dataset,
        category=ProviderErrorCategory.INVALID_REQUEST,
        message=(
            "request options must exactly match the documented adapter contract; "
            f"expected={sorted(expected)}, received={sorted(actual)}"
        ),
    )


def require_no_historical_scope(*, provider: str, request: DataRequest) -> None:
    """Reject dates/as-of/symbol filters for current-only identity endpoints."""

    if (
        request.start_date is None
        and request.end_date is None
        and request.as_of is None
        and not request.symbols
    ):
        return
    raise ProviderError(
        provider=provider,
        dataset=request.dataset,
        category=ProviderErrorCategory.INVALID_REQUEST,
        message="current identity endpoint does not support historical or symbol scope",
    )


def require_bounded_dates(*, provider: str, request: DataRequest) -> None:
    if request.start_date is not None and request.end_date is not None:
        return
    raise ProviderError(
        provider=provider,
        dataset=request.dataset,
        category=ProviderErrorCategory.INVALID_REQUEST,
        message="both start_date and end_date are required",
    )


def require_no_symbols_or_as_of(*, provider: str, request: DataRequest) -> None:
    if not request.symbols and request.as_of is None:
        return
    raise ProviderError(
        provider=provider,
        dataset=request.dataset,
        category=ProviderErrorCategory.INVALID_REQUEST,
        message="calendar requests do not accept symbols or as_of",
    )


def build_provider_result(
    *,
    provider: str,
    request: DataRequest,
    source: SourceTable,
    observed_at: datetime,
    source_schema_version: str,
) -> ProviderResult:
    """Build a frozen result and translate invalid source values safely."""

    resolved_request = request
    if resolved_request.request_id is None:
        resolved_request = resolved_request.model_copy(
            update={"request_id": f"{provider}-{uuid4().hex}"}
        )
    resolved_request_id = resolved_request.request_id
    assert resolved_request_id is not None
    try:
        return ProviderResult(
            provider=provider,
            dataset=resolved_request.dataset,
            request=resolved_request,
            request_fingerprint=request_fingerprint(resolved_request),
            observed_at=observed_at,
            source_columns=source.columns,
            source_header_evidence=source.header_evidence,
            rows=source.rows,
            request_id=resolved_request_id,
            source_schema_version=source_schema_version,
        )
    except Exception:
        raise ProviderError(
            provider=provider,
            dataset=request.dataset,
            category=ProviderErrorCategory.SOURCE_SHAPE,
            message="provider response contains unsupported values or timestamps",
        ) from None


def source_table(
    payload: object,
    *,
    declared_columns: Sequence[str] | None = None,
    nullable_columns: frozenset[str] = frozenset(),
) -> SourceTable:
    """Materialize rows plus the provider's actual column header.

    No column is renamed or discarded here. Provider-native fields must remain
    visible to the dataset normalizer's exact schema-drift gate. A declared
    projection is used only for an empty plain sequence, whose payload carries
    no header of its own. DataFrame columns and cursor fields always win.
    """

    if isinstance(payload, Sequence) and not isinstance(
        payload,
        (str, bytes, bytearray),
    ):
        rows = _mapping_rows(payload)
        if rows:
            columns = tuple(rows[0])
            header_evidence = SourceHeaderEvidence.OBSERVED
        else:
            if declared_columns is None:
                raise SourcePayloadError(
                    "empty sequence has no source header or declared projection"
                )
            columns = _column_header(declared_columns)
            header_evidence = SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        rows = _normalize_nullable_missing(
            rows,
            nullable_columns=nullable_columns,
        )
        _validate_header_rows(columns=columns, rows=rows)
        return SourceTable(
            columns=columns,
            rows=rows,
            header_evidence=header_evidence,
        )

    to_dict = getattr(payload, "to_dict", None)
    if callable(to_dict):
        raw_columns = getattr(payload, "columns", None)
        if raw_columns is None:
            raise SourcePayloadError("tabular payload did not expose source columns")
        columns = _column_header(raw_columns)
        try:
            records = to_dict(orient="records")
        except Exception as error:
            raise SourcePayloadError("tabular payload could not be materialized") from error
        if not isinstance(records, Sequence) or isinstance(
            records,
            (str, bytes, bytearray),
        ):
            raise SourcePayloadError("tabular to_dict did not return record rows")
        rows = _mapping_rows(records)
        rows = _normalize_nullable_missing(
            rows,
            nullable_columns=nullable_columns,
        )
        _validate_header_rows(columns=columns, rows=rows)
        return SourceTable(
            columns=columns,
            rows=rows,
            header_evidence=SourceHeaderEvidence.OBSERVED,
        )

    if _looks_like_cursor(payload):
        return _cursor_table(
            payload,
            nullable_columns=nullable_columns,
        )

    raise SourcePayloadError("provider response is not a supported tabular payload")


def source_rows(payload: object) -> tuple[Mapping[str, Any], ...]:
    """Compatibility helper for non-empty/header-bearing source payloads."""

    return source_table(payload).rows


def health_from_client(
    *,
    provider: str,
    clock: Clock,
    load_client: Callable[[], object],
) -> ProviderHealth:
    """Check local client construction only; deliberately perform no network probe."""

    try:
        load_client()
    except Exception:
        return ProviderHealth(
            provider=provider,
            healthy=False,
            checked_at=clock(),
            message="client unavailable; network was not probed",
        )
    return ProviderHealth(
        provider=provider,
        healthy=False,
        checked_at=clock(),
        message="client available; upstream health was not probed",
    )


def _mapping_rows(rows: Sequence[object]) -> tuple[Mapping[str, Any], ...]:
    materialized: list[Mapping[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise SourcePayloadError("provider rows must be mappings")
        if any(not isinstance(key, str) for key in row):
            raise SourcePayloadError("provider column names must be strings")
        materialized.append(dict(row))
    return tuple(materialized)


def _looks_like_cursor(payload: object) -> bool:
    return (
        hasattr(payload, "fields")
        and callable(getattr(payload, "next", None))
        and callable(getattr(payload, "get_row_data", None))
    )


def _cursor_table(
    payload: object,
    *,
    nullable_columns: frozenset[str],
) -> SourceTable:
    cursor = cast(SourceCursor, payload)
    error_code = cursor.error_code
    if error_code not in {0, "0"}:
        raise SourcePayloadError("provider cursor reported failure")
    fields = _column_header(cursor.fields)

    materialized: list[Mapping[str, Any]] = []
    try:
        while cursor.next():
            values = cursor.get_row_data()
            if not isinstance(values, Sequence) or isinstance(
                values,
                (str, bytes, bytearray),
            ):
                raise SourcePayloadError("provider cursor row is invalid")
            if len(values) != len(fields):
                raise SourcePayloadError("provider cursor row width changed")
            materialized.append(dict(zip(fields, values, strict=True)))
    except SourcePayloadError:
        raise
    except Exception as error:
        raise SourcePayloadError("provider cursor iteration failed") from error

    final_error_code = cursor.error_code
    if final_error_code not in {0, "0"}:
        raise SourcePayloadError("provider cursor failed during iteration")
    rows = tuple(materialized)
    rows = _normalize_nullable_missing(
        rows,
        nullable_columns=nullable_columns,
    )
    _validate_header_rows(columns=fields, rows=rows)
    return SourceTable(
        columns=fields,
        rows=rows,
        header_evidence=SourceHeaderEvidence.OBSERVED,
    )


def _column_header(values: Iterable[object]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes, bytearray)):
        raise SourcePayloadError("provider source columns are invalid")
    try:
        columns = tuple(values)
    except Exception as error:
        raise SourcePayloadError("provider source columns are invalid") from error
    if not columns or any(not isinstance(column, str) or not column for column in columns):
        raise SourcePayloadError("provider source columns must be non-empty strings")
    if len(columns) != len(set(columns)):
        raise SourcePayloadError("provider source columns must be unique")
    return cast(tuple[str, ...], columns)


def _validate_header_rows(
    *,
    columns: tuple[str, ...],
    rows: tuple[Mapping[str, Any], ...],
) -> None:
    expected = set(columns)
    for row in rows:
        if set(row) != expected:
            raise SourcePayloadError("provider row columns do not match source header")


def _normalize_nullable_missing(
    rows: tuple[Mapping[str, Any], ...],
    *,
    nullable_columns: frozenset[str],
) -> tuple[Mapping[str, Any], ...]:
    if any(not isinstance(column, str) or not column for column in nullable_columns):
        raise SourcePayloadError("nullable source columns must be non-empty strings")
    if not nullable_columns:
        return rows
    return tuple(
        {
            key: (None if key in nullable_columns and _is_recognized_floating_nan(value) else value)
            for key, value in row.items()
        }
        for row in rows
    )


def _is_recognized_floating_nan(value: object) -> bool:
    """Recognize Python/NumPy-style real floating NaN, never arbitrary sentinels."""

    return isinstance(value, Real) and not isinstance(value, (bool, Integral)) and isnan(value)


__all__ = [
    "Clock",
    "ProviderError",
    "ProviderErrorCategory",
    "SourcePayloadError",
    "SourceTable",
    "build_provider_result",
    "health_from_client",
    "require_bounded_dates",
    "require_exact_options",
    "require_no_historical_scope",
    "require_no_symbols_or_as_of",
    "source_rows",
    "source_table",
    "unsupported_dataset",
    "utc_now",
]
