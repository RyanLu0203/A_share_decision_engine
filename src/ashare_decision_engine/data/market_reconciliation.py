"""Deterministic, primary-only daily-bar cross-provider reconciliation.

This module is deliberately independent of storage, Arrow, provider clients,
clocks, and filesystems.  Tushare remains the accepted source of record;
BaoStock is only a same-scope corroborating observation.  Reconciliation never
averages, fills, or substitutes market values.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Annotated, Final, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.market_data import DailyBarRecord
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange

DAILY_BAR_RECONCILIATION_PROFILE_V1: Final = (
    "daily-bar.tushare-primary.baostock-crosscheck.primary-only.v1"
)
DAILY_BAR_RECONCILIATION_POLICY_VERSION_V1: Final = "daily-bar-reconciliation.tushare-baostock.v1"

_PRICE_ABSOLUTE_TOLERANCE_CNY_V1: Final = Decimal("0.01")
_VOLUME_ABSOLUTE_TOLERANCE_SHARES_V1: Final = Decimal("100")
_AMOUNT_ABSOLUTE_TOLERANCE_CNY_V1: Final = Decimal("1000")
_SHANGHAI: Final = ZoneInfo("Asia/Shanghai")
_SCOPE_SYMBOL: Final = re.compile(r"^\d{6}\.(?:SH|SZ)$")
_SOURCE_CONTENT_DOMAIN: Final = (
    b"ashare-decision-engine:daily-bar-reconciliation-source-content:v1\0"
)
_DIFFERENCES_DOMAIN: Final = b"ashare-decision-engine:daily-bar-reconciliation-differences:v1\0"

type DailyBarComparisonField = Literal[
    "open",
    "high",
    "low",
    "close",
    "pre_close",
    "volume_shares",
    "amount_cny",
]

_PRICE_FIELDS: Final[tuple[DailyBarComparisonField, ...]] = (
    "open",
    "high",
    "low",
    "close",
    "pre_close",
)
_COMPARISON_FIELDS: Final[tuple[DailyBarComparisonField, ...]] = (
    *_PRICE_FIELDS,
    "volume_shares",
    "amount_cny",
)


class DailyBarReconciliationPolicy(BaseModel):
    """The immutable tolerance contract for one reconciliation version."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    format_version: Literal["daily-bar-reconciliation.tushare-baostock.v1"] = (
        DAILY_BAR_RECONCILIATION_POLICY_VERSION_V1
    )
    price_absolute_tolerance_cny: Annotated[
        Decimal,
        Field(ge=Decimal("0"), allow_inf_nan=False),
    ] = _PRICE_ABSOLUTE_TOLERANCE_CNY_V1
    volume_absolute_tolerance_shares: Annotated[
        Decimal,
        Field(ge=Decimal("0"), allow_inf_nan=False),
    ] = _VOLUME_ABSOLUTE_TOLERANCE_SHARES_V1
    amount_absolute_tolerance_cny: Annotated[
        Decimal,
        Field(ge=Decimal("0"), allow_inf_nan=False),
    ] = _AMOUNT_ABSOLUTE_TOLERANCE_CNY_V1

    @field_validator(
        "price_absolute_tolerance_cny",
        "volume_absolute_tolerance_shares",
        "amount_absolute_tolerance_cny",
        mode="before",
    )
    @classmethod
    def require_explicit_decimal(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> Decimal:
        if info.mode == "json":
            canonical_by_field = {
                "price_absolute_tolerance_cny": "0.01",
                "volume_absolute_tolerance_shares": "100",
                "amount_absolute_tolerance_cny": "1000",
            }
            expected = canonical_by_field.get(info.field_name or "")
            if type(value) is not str or value != expected:
                raise ValueError(f"{info.field_name} must be its canonical decimal JSON string")
            return Decimal(value)
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError(f"{info.field_name} must be an explicit finite Decimal")
        return value

    @model_validator(mode="after")
    def require_exact_versioned_tolerances(self) -> Self:
        expected = (
            _PRICE_ABSOLUTE_TOLERANCE_CNY_V1,
            _VOLUME_ABSOLUTE_TOLERANCE_SHARES_V1,
            _AMOUNT_ABSOLUTE_TOLERANCE_CNY_V1,
        )
        actual = (
            self.price_absolute_tolerance_cny,
            self.volume_absolute_tolerance_shares,
            self.amount_absolute_tolerance_cny,
        )
        if actual != expected:
            raise ValueError("v1 reconciliation tolerances are immutable")
        return self


DAILY_BAR_RECONCILIATION_POLICY_V1: Final = DailyBarReconciliationPolicy()


class DailyBarReconciliationScope(BaseModel):
    """Exact single-session, PIT-bounded symbol scope for reconciliation."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    format_version: Literal["daily-bar-reconciliation-scope.v1"] = (
        "daily-bar-reconciliation-scope.v1"
    )
    trade_date: date
    decision_time: datetime
    symbols: Annotated[tuple[str, ...], Field(min_length=1)]

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("decision_time must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("symbols")
    @classmethod
    def canonicalize_symbols(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(type(symbol) is not str for symbol in value):
            raise ValueError("scope symbols must be explicit strings")
        if len(value) != len(set(value)):
            raise ValueError("scope symbols must be unique")
        if any(_SCOPE_SYMBOL.fullmatch(symbol) is None for symbol in value):
            raise ValueError("scope symbols are restricted to canonical SSE/SZSE equities")
        return tuple(sorted(value))

    @model_validator(mode="after")
    def require_post_close_decision(self) -> Self:
        close_time = datetime.combine(
            self.trade_date,
            time(15),
            tzinfo=_SHANGHAI,
        ).astimezone(UTC)
        if self.decision_time < close_time:
            raise ValueError("daily-bar reconciliation decision_time cannot precede market close")
        return self


class DailyBarConflictSummary(BaseModel):
    """One value conflict without persisting either source's raw values."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ)$")]
    trade_date: date
    fields: Annotated[tuple[DailyBarComparisonField, ...], Field(min_length=1)]

    @field_validator("fields")
    @classmethod
    def canonicalize_fields(
        cls,
        value: tuple[DailyBarComparisonField, ...],
    ) -> tuple[DailyBarComparisonField, ...]:
        if len(value) != len(set(value)):
            raise ValueError("conflict fields must be unique")
        allowed = set(_COMPARISON_FIELDS)
        if any(field not in allowed for field in value):
            raise ValueError("conflict fields contain an unsupported field")
        return tuple(sorted(value))

    @property
    def record_key(self) -> str:
        return _record_key(self.symbol, self.trade_date)


class DailyBarReconciliationReport(BaseModel):
    """Canonical, hashable reconciliation evidence with no raw value diffs."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    format_version: Literal["daily-bar-reconciliation-report.v1"] = (
        "daily-bar-reconciliation-report.v1"
    )
    profile_version: Literal["daily-bar.tushare-primary.baostock-crosscheck.primary-only.v1"] = (
        DAILY_BAR_RECONCILIATION_PROFILE_V1
    )
    policy: DailyBarReconciliationPolicy = DAILY_BAR_RECONCILIATION_POLICY_V1
    scope: DailyBarReconciliationScope
    primary_provider: Literal["tushare"] = "tushare"
    secondary_provider: Literal["baostock"] = "baostock"
    accepted_provider: Literal["tushare"] = "tushare"
    primary_content_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    secondary_content_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    primary_row_count: Annotated[StrictInt, Field(ge=0)]
    secondary_row_count: Annotated[StrictInt, Field(ge=0)]
    matched_row_count: Annotated[StrictInt, Field(ge=0)]
    missing_secondary_keys: tuple[str, ...] = ()
    conflicts: tuple[DailyBarConflictSummary, ...] = ()
    missing_secondary_count: Annotated[StrictInt, Field(ge=0)]
    conflict_count: Annotated[StrictInt, Field(ge=0)]
    difference_count: Annotated[StrictInt, Field(ge=0)]
    differences_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    status: QualityStatus

    @field_validator("missing_secondary_keys")
    @classmethod
    def require_canonical_missing_keys(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("missing secondary keys must be unique")
        if value != tuple(sorted(value)):
            raise ValueError("missing secondary keys must use canonical order")
        return value

    @field_validator("conflicts")
    @classmethod
    def require_canonical_conflicts(
        cls,
        value: tuple[DailyBarConflictSummary, ...],
    ) -> tuple[DailyBarConflictSummary, ...]:
        keys = tuple(item.record_key for item in value)
        if len(keys) != len(set(keys)):
            raise ValueError("conflict summaries must have unique record keys")
        if keys != tuple(sorted(keys)):
            raise ValueError("conflict summaries must use canonical record-key order")
        return value

    @model_validator(mode="after")
    def validate_derived_evidence(self) -> Self:
        if self.policy != DAILY_BAR_RECONCILIATION_POLICY_V1:
            raise ValueError("report policy must be the exact supported v1 policy")

        scope_keys = {_record_key(symbol, self.scope.trade_date) for symbol in self.scope.symbols}
        missing = set(self.missing_secondary_keys)
        conflict_keys = {conflict.record_key for conflict in self.conflicts}
        if not missing <= scope_keys:
            raise ValueError("missing secondary keys must belong to the declared scope")
        if not conflict_keys <= scope_keys:
            raise ValueError("conflict summaries must belong to the declared scope")
        if missing & conflict_keys:
            raise ValueError("one key cannot be both missing and conflicting")
        if any(conflict.trade_date != self.scope.trade_date for conflict in self.conflicts):
            raise ValueError("conflict trade_date must match the declared scope")

        expected_primary_count = len(self.scope.symbols)
        expected_secondary_count = expected_primary_count - len(missing)
        expected_matched_count = expected_secondary_count - len(conflict_keys)
        expected_difference_count = len(missing) + len(conflict_keys)
        if self.primary_row_count != expected_primary_count:
            raise ValueError("primary_row_count must exactly cover the declared scope")
        if self.secondary_row_count != expected_secondary_count:
            raise ValueError("secondary_row_count is inconsistent with missing keys")
        if self.matched_row_count != expected_matched_count:
            raise ValueError("matched_row_count is inconsistent with differences")
        if self.missing_secondary_count != len(missing):
            raise ValueError("missing_secondary_count is inconsistent with missing keys")
        if self.conflict_count != len(conflict_keys):
            raise ValueError("conflict_count is inconsistent with conflict summaries")
        if self.difference_count != expected_difference_count:
            raise ValueError("difference_count is inconsistent with differences")
        if self.differences_sha256 != _differences_sha256(
            missing_secondary_keys=self.missing_secondary_keys,
            conflicts=self.conflicts,
        ):
            raise ValueError("differences_sha256 is invalid")

        expected_status = (
            QualityStatus.RED
            if self.conflicts
            else QualityStatus.AMBER
            if self.missing_secondary_keys
            else QualityStatus.GREEN
        )
        if self.status is not expected_status:
            raise ValueError("status is inconsistent with reconciliation differences")
        return self


@dataclass(frozen=True, slots=True)
class DailyBarReconciliationResult:
    """In-memory accepted rows paired with their canonical evidence report."""

    accepted_records: tuple[DailyBarRecord, ...]
    report: DailyBarReconciliationReport

    def __post_init__(self) -> None:
        if type(self.accepted_records) is not tuple:
            raise TypeError("accepted_records must be an immutable tuple")
        if not isinstance(self.report, DailyBarReconciliationReport):
            raise TypeError("report must be a DailyBarReconciliationReport")
        if any(type(record) is not DailyBarRecord for record in self.accepted_records):
            raise TypeError("accepted_records must contain only exact DailyBarRecord values")
        expected_order = tuple(
            sorted(self.accepted_records, key=lambda record: (record.trade_date, record.symbol))
        )
        if self.accepted_records != expected_order:
            raise ValueError("accepted_records must use canonical order")
        if tuple(record.symbol for record in self.accepted_records) != self.report.scope.symbols:
            raise ValueError("accepted_records must exactly cover the report scope")
        if any(
            record.trade_date != self.report.scope.trade_date for record in self.accepted_records
        ):
            raise ValueError("accepted_records trade_date must match the report scope")
        if any(record.pit.provider != "tushare" for record in self.accepted_records):
            raise ValueError("accepted_records must remain Tushare primary records")
        if len(self.accepted_records) != self.report.primary_row_count:
            raise ValueError("accepted_records count must match primary_row_count")
        if (
            daily_bar_source_content_sha256(
                self.accepted_records,
                provider="tushare",
            )
            != self.report.primary_content_sha256
        ):
            raise ValueError("accepted_records content does not match primary_content_sha256")


def reconcile_daily_bars(
    *,
    primary_bars: Sequence[DailyBarRecord],
    secondary_bars: Sequence[DailyBarRecord],
    scope: DailyBarReconciliationScope,
    policy: DailyBarReconciliationPolicy = DAILY_BAR_RECONCILIATION_POLICY_V1,
) -> DailyBarReconciliationResult:
    """Compare exact-scope BaoStock observations while accepting only Tushare.

    Missing secondary observations are degraded corroboration (AMBER).  A value
    difference beyond the immutable v1 tolerance is a substantive conflict
    (RED).  Identical or within-tolerance observations are GREEN.  Scope,
    provider, duplicate, exchange, ingestion-run, and point-in-time violations
    are invalid evidence and therefore raise instead of becoming differences.
    """

    if not isinstance(scope, DailyBarReconciliationScope):
        raise TypeError("scope must be a DailyBarReconciliationScope")
    if not isinstance(policy, DailyBarReconciliationPolicy):
        raise TypeError("policy must be a DailyBarReconciliationPolicy")
    if policy != DAILY_BAR_RECONCILIATION_POLICY_V1:
        raise ValueError("only the exact v1 reconciliation policy is supported")

    primary = _materialize_records(primary_bars, role="primary")
    secondary = _materialize_records(secondary_bars, role="secondary")
    _validate_source_records(
        primary,
        provider="tushare",
        scope=scope,
        role="primary",
        require_exact_scope=True,
    )
    _validate_source_records(
        secondary,
        provider="baostock",
        scope=scope,
        role="secondary",
        require_exact_scope=False,
    )

    primary_by_symbol = {record.symbol: record for record in primary}
    secondary_by_symbol = {record.symbol: record for record in secondary}
    missing_keys: list[str] = []
    conflicts: list[DailyBarConflictSummary] = []
    matched_count = 0
    for symbol in scope.symbols:
        secondary_record = secondary_by_symbol.get(symbol)
        if secondary_record is None:
            missing_keys.append(_record_key(symbol, scope.trade_date))
            continue
        differing_fields = _differing_fields(
            primary_by_symbol[symbol],
            secondary_record,
            policy=policy,
        )
        if differing_fields:
            conflicts.append(
                DailyBarConflictSummary(
                    symbol=symbol,
                    trade_date=scope.trade_date,
                    fields=differing_fields,
                )
            )
        else:
            matched_count += 1

    missing = tuple(missing_keys)
    conflict_summaries = tuple(conflicts)
    status = (
        QualityStatus.RED
        if conflict_summaries
        else QualityStatus.AMBER
        if missing
        else QualityStatus.GREEN
    )
    canonical_primary = tuple(
        sorted(primary, key=lambda record: (record.trade_date, record.symbol))
    )
    report = DailyBarReconciliationReport(
        scope=scope,
        policy=policy,
        primary_content_sha256=daily_bar_source_content_sha256(
            canonical_primary,
            provider="tushare",
        ),
        secondary_content_sha256=daily_bar_source_content_sha256(
            secondary,
            provider="baostock",
        ),
        primary_row_count=len(canonical_primary),
        secondary_row_count=len(secondary),
        matched_row_count=matched_count,
        missing_secondary_keys=missing,
        conflicts=conflict_summaries,
        missing_secondary_count=len(missing),
        conflict_count=len(conflict_summaries),
        difference_count=len(missing) + len(conflict_summaries),
        differences_sha256=_differences_sha256(
            missing_secondary_keys=missing,
            conflicts=conflict_summaries,
        ),
        status=status,
    )
    return DailyBarReconciliationResult(
        accepted_records=canonical_primary,
        report=report,
    )


def daily_bar_source_content_sha256(
    records: Sequence[DailyBarRecord],
    *,
    provider: Literal["tushare", "baostock"],
) -> str:
    """Hash canonical logical records independently of input row order.

    This is a reconciliation evidence hash, not the Arrow/storage content hash.
    It includes all canonical bar and PIT lineage fields but exposes none of
    them in the report.  Storage code may bind this digest to separately
    verified source references without creating a data-to-storage dependency.
    """

    if provider not in {"tushare", "baostock"}:
        raise ValueError("provider must be tushare or baostock")
    materialized = _materialize_records(records, role=f"{provider} content")
    if any(record.pit.provider != provider for record in materialized):
        raise ValueError("source content records do not match the declared provider")
    canonical_records = tuple(
        sorted(
            materialized,
            key=lambda record: (
                record.trade_date,
                record.symbol,
                record.pit.ingestion_run_id,
                _canonical_record_json(record),
            ),
        )
    )
    envelope = {
        "algorithm": "daily-bar-reconciliation-source-content.v1",
        "dataset": "daily_bar",
        "provider": provider,
        "row_count": len(canonical_records),
        "rows": tuple(_canonical_record_value(record) for record in canonical_records),
        "schema_version": "daily_bar.v1",
    }
    return hashlib.sha256(_SOURCE_CONTENT_DOMAIN + _canonical_json_bytes(envelope)).hexdigest()


def canonical_daily_bar_reconciliation_report_bytes(
    report: DailyBarReconciliationReport,
) -> bytes:
    """Return strict canonical JSON for a validated reconciliation report."""

    if not isinstance(report, DailyBarReconciliationReport):
        raise TypeError("report must be a DailyBarReconciliationReport")
    return _canonical_json_bytes(report.model_dump(mode="json", exclude_none=False))


def daily_bar_reconciliation_report_sha256(
    report: DailyBarReconciliationReport,
) -> str:
    """Return the canonical report's lower-case SHA-256 digest."""

    return hashlib.sha256(canonical_daily_bar_reconciliation_report_bytes(report)).hexdigest()


def _materialize_records(
    records: Sequence[DailyBarRecord],
    *,
    role: str,
) -> tuple[DailyBarRecord, ...]:
    if isinstance(records, (str, bytes, bytearray)) or not isinstance(records, Sequence):
        raise TypeError(f"{role} bars must be a finite Sequence")
    materialized = tuple(records)
    if any(type(record) is not DailyBarRecord for record in materialized):
        raise TypeError(f"{role} bars must contain only exact DailyBarRecord values")
    for record in materialized:
        try:
            revalidated = DailyBarRecord.model_validate(
                record.model_dump(mode="python", exclude_none=False),
                strict=True,
            )
        except (TypeError, ValueError) as error:
            raise ValueError(f"{role} bars contain a non-canonical DailyBarRecord") from error
        if revalidated != record:
            raise ValueError(f"{role} bars contain a non-canonical DailyBarRecord")
    return materialized


def _validate_source_records(
    records: tuple[DailyBarRecord, ...],
    *,
    provider: Literal["tushare", "baostock"],
    scope: DailyBarReconciliationScope,
    role: Literal["primary", "secondary"],
    require_exact_scope: bool,
) -> None:
    scope_symbols = set(scope.symbols)
    seen_symbols: set[str] = set()
    run_ids: set[str] = set()
    for record in records:
        if record.pit.provider != provider:
            raise ValueError(f"{role} record provider must be {provider}")
        if record.exchange not in {Exchange.SSE, Exchange.SZSE}:
            raise ValueError(f"{role} records are restricted to SSE/SZSE")
        if record.trade_date != scope.trade_date:
            raise ValueError(f"{role} record trade_date is outside the declared scope")
        if record.symbol not in scope_symbols:
            raise ValueError(f"{role} record symbol is outside the declared scope")
        if record.symbol in seen_symbols:
            raise ValueError(f"{role} records contain a duplicate symbol")
        seen_symbols.add(record.symbol)
        run_ids.add(record.pit.ingestion_run_id)
        if record.pit.available_at is None:
            raise ValueError(f"{role} record has no conservative available_at")
        if not record.pit.is_available_by(scope.decision_time):
            raise ValueError(f"{role} record was unavailable at decision_time")
        if record.pit.observed_at > scope.decision_time:
            raise ValueError(f"{role} record was observed only after decision_time")
        if record.pit.ingested_at > scope.decision_time:
            raise ValueError(f"{role} record was ingested only after decision_time")
        if (
            record.pit.source_updated_at is not None
            and record.pit.source_updated_at > scope.decision_time
        ):
            raise ValueError(f"{role} record source revision postdates decision_time")

    if len(run_ids) > 1:
        raise ValueError(f"{role} records cannot mix ingestion runs")
    if require_exact_scope and seen_symbols != scope_symbols:
        raise ValueError("primary records must exactly cover the declared scope")


def _differing_fields(
    primary: DailyBarRecord,
    secondary: DailyBarRecord,
    *,
    policy: DailyBarReconciliationPolicy,
) -> tuple[DailyBarComparisonField, ...]:
    differing: list[DailyBarComparisonField] = []
    for field in _PRICE_FIELDS:
        primary_value = getattr(primary, field)
        secondary_value = getattr(secondary, field)
        if abs(primary_value - secondary_value) > policy.price_absolute_tolerance_cny:
            differing.append(field)
    if (
        abs(Decimal(primary.volume_shares) - Decimal(secondary.volume_shares))
        > policy.volume_absolute_tolerance_shares
    ):
        differing.append("volume_shares")
    if abs(primary.amount_cny - secondary.amount_cny) > policy.amount_absolute_tolerance_cny:
        differing.append("amount_cny")
    return tuple(sorted(differing))


def _differences_sha256(
    *,
    missing_secondary_keys: tuple[str, ...],
    conflicts: tuple[DailyBarConflictSummary, ...],
) -> str:
    payload = {
        "algorithm": "daily-bar-reconciliation-differences.v1",
        "conflicts": tuple(
            {
                "fields": conflict.fields,
                "record_key": conflict.record_key,
            }
            for conflict in conflicts
        ),
        "missing_secondary_keys": missing_secondary_keys,
    }
    return hashlib.sha256(_DIFFERENCES_DOMAIN + _canonical_json_bytes(payload)).hexdigest()


def _canonical_record_json(record: DailyBarRecord) -> str:
    return _canonical_json_bytes(_canonical_record_value(record)).decode("utf-8")


def _canonical_record_value(record: DailyBarRecord) -> dict[str, object]:
    pit = record.pit
    return {
        "amount_cny": _canonical_decimal(record.amount_cny),
        "close": _canonical_decimal(record.close),
        "exchange": record.exchange.value,
        "high": _canonical_decimal(record.high),
        "low": _canonical_decimal(record.low),
        "open": _canonical_decimal(record.open),
        "pit": {
            "available_at": _canonical_datetime_or_none(pit.available_at),
            "event_time": _canonical_datetime(pit.event_time),
            "ingested_at": _canonical_datetime(pit.ingested_at),
            "ingestion_run_id": pit.ingestion_run_id,
            "observed_at": _canonical_datetime(pit.observed_at),
            "provider": pit.provider,
            "revision_id": pit.revision_id,
            "source_record_id": pit.source_record_id,
            "source_updated_at": _canonical_datetime_or_none(pit.source_updated_at),
        },
        "pre_close": _canonical_decimal(record.pre_close),
        "price_adjustment": record.price_adjustment,
        "schema_version": record.schema_version,
        "symbol": record.symbol,
        "trade_date": record.trade_date.isoformat(),
        "volume_shares": str(record.volume_shares),
    }


def _canonical_decimal(value: Decimal) -> str:
    if not value.is_finite():  # defensive; DailyBarRecord already rejects this
        raise ValueError("canonical daily-bar Decimal must be finite")
    normalized = value.normalize()
    return "0" if normalized.is_zero() else format(normalized, "f")


def _canonical_datetime(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("canonical daily-bar datetime must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _canonical_datetime_or_none(value: datetime | None) -> str | None:
    return None if value is None else _canonical_datetime(value)


def _record_key(symbol: str, trade_date: date) -> str:
    return f"{symbol}|{trade_date.isoformat()}"


def _canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


__all__ = [
    "DAILY_BAR_RECONCILIATION_POLICY_V1",
    "DAILY_BAR_RECONCILIATION_POLICY_VERSION_V1",
    "DAILY_BAR_RECONCILIATION_PROFILE_V1",
    "DailyBarConflictSummary",
    "DailyBarReconciliationPolicy",
    "DailyBarReconciliationReport",
    "DailyBarReconciliationResult",
    "DailyBarReconciliationScope",
    "canonical_daily_bar_reconciliation_report_bytes",
    "daily_bar_reconciliation_report_sha256",
    "daily_bar_source_content_sha256",
    "reconcile_daily_bars",
]
