"""Strict Arrow/Polars inputs sourced from one verified market catalog.

This boundary deliberately performs no feature calculation and accepts no SQL.
It narrows one identity-registered, point-in-time catalog projection to an
explicit date/symbol scope while preserving the canonical Arrow contract.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import InitVar, dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Final, Protocol
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.compute as pc

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    MarketStorageError,
    strict_cast_market_table,
)

if TYPE_CHECKING:
    import polars as pl


_CANONICAL_SYMBOL: Final = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_VIEW_NAME: Final = re.compile(r"^market_[a-z][a-z0-9_]*$")
_MARKET_TIMEZONE: Final = ZoneInfo("Asia/Shanghai")
_MARKET_FEATURE_INPUT_FACTORY_TOKEN: Final = object()

_REGISTERED_SPECS: Final[tuple[MarketDatasetSpec, ...]] = (
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    ADJUSTMENT_FACTOR_SPEC,
    SUSPENSION_SPEC,
)
_SPEC_BY_DATASET: Final[dict[DatasetName, MarketDatasetSpec]] = {
    spec.dataset: spec for spec in _REGISTERED_SPECS
}
_VIEW_BY_DATASET: Final[dict[DatasetName, str]] = {
    DatasetName.DAILY_BAR: "market_daily_bar",
    DatasetName.DAILY_INDICATOR: "market_daily_indicator",
    DatasetName.ADJUSTMENT_FACTOR: "market_adjustment_factor",
    DatasetName.SUSPENSION: "market_suspension",
}


class MarketFeatureInputError(ValueError):
    """Raised when a catalog projection cannot form a trusted feature input."""


class MarketFeatureDependencyError(RuntimeError):
    """Raised when a requested optional feature dependency is unavailable."""


class MarketCatalogAttestation(Protocol):
    """Attestation fields required at the feature-input trust boundary."""

    @property
    def dataset(self) -> DatasetName: ...

    @property
    def canonical_schema_fingerprint(self) -> str: ...

    @property
    def commit_created_at(self) -> datetime: ...

    @property
    def decision_time(self) -> datetime: ...

    @property
    def projected_row_count(self) -> int: ...

    @property
    def effective_quality_status(self) -> QualityStatus: ...


class VerifiedMarketCatalog(Protocol):
    """Narrow structural contract consumed from ``storage.analytics_catalog``."""

    @property
    def decision_time(self) -> datetime: ...

    def attestation(self, dataset: DatasetName) -> MarketCatalogAttestation: ...

    def table_arrow(self, dataset: DatasetName) -> pa.Table: ...

    def view_name(self, dataset: DatasetName) -> str: ...


@dataclass(frozen=True, slots=True)
class MarketFeatureInput:
    """One immutable, PIT-bounded canonical market table for feature consumers.

    Instances are values returned only by :func:`load_market_feature_input`.
    Closing construction over the loader is part of the trust boundary: a
    caller must not replace the scoped table while retaining its original
    catalog attestation and requested scope.
    """

    dataset: DatasetName
    view_name: str
    decision_time: datetime
    start_date: date
    end_date: date
    symbols: tuple[str, ...] | None
    attestation: MarketCatalogAttestation
    table: pa.Table
    _factory_token: InitVar[object] = None

    def __post_init__(self, _factory_token: object) -> None:
        if _factory_token is not _MARKET_FEATURE_INPUT_FACTORY_TOKEN:
            raise MarketFeatureInputError(
                "MarketFeatureInput values must be created by load_market_feature_input()"
            )
        spec = _registered_spec(self.dataset)
        _require_date_range(self.start_date, self.end_date)
        normalized_symbols = _normalize_symbols(self.symbols)
        if normalized_symbols != self.symbols:
            raise MarketFeatureInputError("symbols must already be canonical sorted unique values")
        if not isinstance(self.view_name, str) or _VIEW_NAME.fullmatch(self.view_name) is None:
            raise MarketFeatureInputError("view_name must be a canonical market view identifier")
        if self.view_name != _VIEW_BY_DATASET[spec.dataset]:
            raise MarketFeatureInputError("view_name does not match the registered dataset")

        decision_time = _normalize_aware_time(self.decision_time, field_name="decision_time")
        object.__setattr__(self, "decision_time", decision_time)
        _require_end_not_after_decision(self.end_date, decision_time=decision_time)
        try:
            canonical = strict_cast_market_table(self.table, spec=spec)
        except (MarketStorageError, TypeError) as error:
            raise MarketFeatureInputError(
                "table does not satisfy the registered market schema"
            ) from error
        if not self.table.equals(canonical, check_metadata=True):
            raise MarketFeatureInputError("table must already use canonical deterministic order")
        _require_catalog_binding(
            self.attestation,
            dataset=self.dataset,
            spec=spec,
            decision_time=decision_time,
            projected_row_count=canonical.num_rows,
            require_exact_row_count=False,
        )
        _require_rows_in_scope(
            canonical,
            spec=spec,
            start_date=self.start_date,
            end_date=self.end_date,
            symbols=self.symbols,
            decision_time=decision_time,
        )
        object.__setattr__(self, "table", canonical)

    @property
    def row_count(self) -> int:
        """Return the number of scoped canonical rows."""

        return int(self.table.num_rows)

    @property
    def quality_status(self) -> QualityStatus:
        """Preserve the catalog's effective GREEN/AMBER status for consumers."""

        return self.attestation.effective_quality_status

    def to_polars(self) -> pl.DataFrame:
        """Convert lazily without making Polars an import-time dependency."""

        try:
            import polars as pl
        except ImportError as error:
            raise MarketFeatureDependencyError(
                "Polars is required for to_polars(); install "
                "'ashare-decision-engine[etl]'"
            ) from error

        frame = pl.from_arrow(self.table, rechunk=False)
        if not isinstance(frame, pl.DataFrame):  # pragma: no cover - defensive library boundary
            raise MarketFeatureDependencyError("Polars did not return a DataFrame for an Arrow table")
        return frame


def load_market_feature_input(
    catalog: VerifiedMarketCatalog,
    *,
    dataset: DatasetName,
    start_date: date,
    end_date: date,
    symbols: Iterable[str] | None = None,
) -> MarketFeatureInput:
    """Load one deterministic scope from a verified, PIT-filtered catalog.

    The catalog remains responsible for byte-verified replay and for constructing
    its public PIT projection. This adapter independently checks that binding,
    revalidates the exact canonical schema, and refuses any row that escapes the
    catalog decision time or the requested feature scope.
    """

    spec = _registered_spec(dataset)
    _require_date_range(start_date, end_date)
    normalized_symbols = _normalize_symbols(symbols)
    try:
        decision_time = _normalize_aware_time(
            catalog.decision_time,
            field_name="catalog.decision_time",
        )
        _require_end_not_after_decision(end_date, decision_time=decision_time)
        attestation = catalog.attestation(dataset)
        view_name = catalog.view_name(dataset)
        source = catalog.table_arrow(dataset)
    except (KeyError, LookupError) as error:
        raise MarketFeatureInputError(
            f"dataset {dataset.value!r} is not bound to the verified catalog"
        ) from error
    except AttributeError as error:
        raise MarketFeatureInputError(
            "catalog does not implement the verified market catalog contract"
        ) from error

    if not isinstance(source, pa.Table):
        raise MarketFeatureInputError("catalog table_arrow() must return a pyarrow.Table")
    _require_catalog_binding(
        attestation,
        dataset=dataset,
        spec=spec,
        decision_time=decision_time,
        projected_row_count=source.num_rows,
        require_exact_row_count=True,
    )
    if not isinstance(view_name, str) or view_name != _VIEW_BY_DATASET[dataset]:
        raise MarketFeatureInputError("catalog view is not bound to the registered dataset")

    try:
        canonical = strict_cast_market_table(source, spec=spec)
    except (MarketStorageError, TypeError) as error:
        raise MarketFeatureInputError(
            "catalog projection does not satisfy the registered market schema"
        ) from error
    scoped = _filter_scope(
        canonical,
        spec=spec,
        start_date=start_date,
        end_date=end_date,
        symbols=normalized_symbols,
    )
    return MarketFeatureInput(
        dataset=dataset,
        view_name=view_name,
        decision_time=decision_time,
        start_date=start_date,
        end_date=end_date,
        symbols=normalized_symbols,
        attestation=attestation,
        table=scoped,
        _factory_token=_MARKET_FEATURE_INPUT_FACTORY_TOKEN,
    )


def _registered_spec(dataset: DatasetName) -> MarketDatasetSpec:
    if not isinstance(dataset, DatasetName):
        raise TypeError("dataset must be a DatasetName")
    try:
        return _SPEC_BY_DATASET[dataset]
    except KeyError as error:
        raise MarketFeatureInputError(
            "dataset must be one of the identity-registered market datasets"
        ) from error


def _require_date_range(start_date: date, end_date: date) -> None:
    if type(start_date) is not date or type(end_date) is not date:
        raise TypeError("start_date and end_date must be date values")
    if start_date > end_date:
        raise MarketFeatureInputError("start_date must be on or before end_date")


def _normalize_symbols(symbols: Iterable[str] | None) -> tuple[str, ...] | None:
    if symbols is None:
        return None
    if isinstance(symbols, (str, bytes)):
        raise TypeError("symbols must be an iterable of canonical symbol strings")
    materialized = tuple(symbols)
    if any(not isinstance(symbol, str) for symbol in materialized):
        raise TypeError("symbols must contain only strings")
    if any(_CANONICAL_SYMBOL.fullmatch(symbol) is None for symbol in materialized):
        raise MarketFeatureInputError(
            "symbols must use canonical dddddd.SH/SZ/BJ format"
        )
    if len(materialized) != len(set(materialized)):
        raise MarketFeatureInputError("symbols must not contain duplicates")
    return tuple(sorted(materialized))


def _normalize_aware_time(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise MarketFeatureInputError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _require_end_not_after_decision(end_date: date, *, decision_time: datetime) -> None:
    decision_date = decision_time.astimezone(_MARKET_TIMEZONE).date()
    if end_date > decision_date:
        raise MarketFeatureInputError(
            "end_date cannot be after the catalog decision date in Asia/Shanghai"
        )


def _require_catalog_binding(
    attestation: MarketCatalogAttestation,
    *,
    dataset: DatasetName,
    spec: MarketDatasetSpec,
    decision_time: datetime,
    projected_row_count: int,
    require_exact_row_count: bool,
) -> None:
    try:
        attested_dataset = attestation.dataset
        attested_fingerprint = attestation.canonical_schema_fingerprint
        attested_decision_time = _normalize_aware_time(
            attestation.decision_time,
            field_name="attestation.decision_time",
        )
        commit_created_at = _normalize_aware_time(
            attestation.commit_created_at,
            field_name="attestation.commit_created_at",
        )
        attested_rows = attestation.projected_row_count
        effective_quality_status = attestation.effective_quality_status
    except AttributeError as error:
        raise MarketFeatureInputError("catalog returned an incomplete attestation") from error

    if attested_dataset is not dataset:
        raise MarketFeatureInputError("catalog attestation dataset does not match the request")
    if attested_fingerprint != spec.schema_fingerprint:
        raise MarketFeatureInputError("catalog attestation schema does not match the registered spec")
    if attested_decision_time != decision_time:
        raise MarketFeatureInputError("catalog and attestation decision times differ")
    if commit_created_at > decision_time:
        raise MarketFeatureInputError("catalog head was created after the decision time")
    if type(attested_rows) is not int or attested_rows < 0:
        raise MarketFeatureInputError("catalog attestation projected_row_count is invalid")
    if require_exact_row_count and attested_rows != projected_row_count:
        raise MarketFeatureInputError("catalog projection row count differs from its attestation")
    if not require_exact_row_count and attested_rows < projected_row_count:
        raise MarketFeatureInputError("scoped rows exceed the attested catalog projection")
    if not isinstance(effective_quality_status, QualityStatus) or effective_quality_status not in {
        QualityStatus.GREEN,
        QualityStatus.AMBER,
    }:
        raise MarketFeatureInputError(
            "catalog attestation effective_quality_status must be GREEN or AMBER"
        )


def _filter_scope(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
    start_date: date,
    end_date: date,
    symbols: tuple[str, ...] | None,
) -> pa.Table:
    date_values = table[spec.date_column]
    mask = pc.and_(
        pc.greater_equal(date_values, pa.scalar(start_date, type=pa.date32())),
        pc.less_equal(date_values, pa.scalar(end_date, type=pa.date32())),
    )
    if symbols is not None:
        mask = pc.and_(
            mask,
            pc.is_in(table["symbol"], value_set=pa.array(symbols, type=pa.string())),
        )
    filtered = table.filter(mask)
    try:
        return strict_cast_market_table(filtered, spec=spec)
    except MarketStorageError as error:  # pragma: no cover - canonical input is closed under filter
        raise MarketFeatureInputError("scoped table lost its canonical market schema") from error


def _require_rows_in_scope(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
    start_date: date,
    end_date: date,
    symbols: tuple[str, ...] | None,
    decision_time: datetime,
) -> None:
    allowed_symbols = None if symbols is None else frozenset(symbols)
    for index, row in enumerate(
        table.select([spec.date_column, "symbol", "pit"]).to_pylist()
    ):
        row_date = row[spec.date_column]
        symbol = row["symbol"]
        pit = row["pit"]
        if type(row_date) is not date or not start_date <= row_date <= end_date:
            raise MarketFeatureInputError(f"row {index} escapes the requested date range")
        if not isinstance(symbol, str) or (
            allowed_symbols is not None and symbol not in allowed_symbols
        ):
            raise MarketFeatureInputError(f"row {index} escapes the requested symbol scope")
        if not isinstance(pit, dict):
            raise MarketFeatureInputError(f"row {index} has an invalid PIT value")
        for field_name in ("event_time", "available_at", "observed_at", "ingested_at"):
            timestamp = pit.get(field_name)
            if not isinstance(timestamp, datetime):
                raise MarketFeatureInputError(
                    f"row {index} has no explicit PIT {field_name}"
                )
            normalized_timestamp = _normalize_aware_time(
                timestamp,
                field_name=f"row {index}.pit.{field_name}",
            )
            if normalized_timestamp > decision_time:
                raise MarketFeatureInputError(
                    f"row {index} PIT {field_name} exceeds the catalog decision time"
                )
        source_updated_at = pit.get("source_updated_at")
        if source_updated_at is not None:
            if not isinstance(source_updated_at, datetime):
                raise MarketFeatureInputError(
                    f"row {index} has an invalid PIT source_updated_at"
                )
            normalized_source_updated_at = _normalize_aware_time(
                source_updated_at,
                field_name=f"row {index}.pit.source_updated_at",
            )
            if normalized_source_updated_at > decision_time:
                raise MarketFeatureInputError(
                    f"row {index} PIT source_updated_at exceeds the catalog decision time"
                )


__all__ = [
    "MarketFeatureDependencyError",
    "MarketFeatureInput",
    "MarketFeatureInputError",
    "load_market_feature_input",
]
