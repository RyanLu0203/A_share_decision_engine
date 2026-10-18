from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime
from enum import StrEnum
from itertools import pairwise
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)

_CANONICAL_SYMBOL = re.compile(r"^(?P<code>\d{6})\.(?P<suffix>SH|SZ|BJ)$")
_MARKET_TIMEZONE = ZoneInfo("Asia/Shanghai")


class Exchange(StrEnum):
    """Canonical cash-equity exchange identifiers."""

    SSE = "SSE"
    SZSE = "SZSE"
    BSE = "BSE"


class Board(StrEnum):
    """Effective-dated A-share board classification."""

    MAIN = "MAIN"
    SME = "SME"
    STAR = "STAR"
    CHINEXT = "CHINEXT"
    BSE = "BSE"


class SecurityType(StrEnum):
    A_SHARE = "A_SHARE"


class ListingStatus(StrEnum):
    PRELISTED = "PRELISTED"
    LISTED = "LISTED"
    DELISTED = "DELISTED"


class RiskWarningStatus(StrEnum):
    """Explicit exchange risk-warning classification.

    ``STAR_ST`` denotes the literal ``*ST`` warning label. It is unrelated to
    the Shanghai ``Board.STAR`` board classification.
    """

    NORMAL = "NORMAL"
    ST = "ST"
    STAR_ST = "STAR_ST"
    OTHER_RISK_WARNING = "OTHER_RISK_WARNING"


class ProviderSymbol(BaseModel):
    """One provider's identifier for a canonical security."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Annotated[str, Field(min_length=1, pattern=r"^[a-z][a-z0-9_]*$")]
    symbol: Annotated[str, Field(min_length=1)]

    @field_validator("symbol")
    @classmethod
    def strip_symbol(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("provider symbol must not be blank")
        return stripped


class SecurityMasterRecord(BaseModel):
    """Canonical effective-dated identity and listing-state record.

    Effective intervals are half-open: ``[effective_from, effective_to)``.
    ``delist_date`` is also exclusive: it is the first date on which the
    security is no longer legally listed. Provider-specific definitions must
    be converted to this canonical meaning by their normalizer.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)

    schema_version: Literal["security_master.v1"] = "security_master.v1"
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    provider_symbols: Annotated[tuple[ProviderSymbol, ...], Field(min_length=1)]
    exchange: Exchange
    board: Board
    security_type: SecurityType = SecurityType.A_SHARE
    currency: Literal["CNY"] = "CNY"
    list_date: date
    delist_date: date | None = None
    effective_name: Annotated[str, Field(min_length=1)]
    listing_status: ListingStatus
    risk_warning_status: RiskWarningStatus
    lot_size: Annotated[StrictInt, Field(gt=0)]
    effective_from: date
    effective_to: date | None = None
    pit: PITMetadata

    @field_validator("effective_name")
    @classmethod
    def strip_effective_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("effective_name must not be blank")
        return stripped

    @field_validator("provider_symbols")
    @classmethod
    def normalize_provider_symbols(
        cls,
        value: tuple[ProviderSymbol, ...],
    ) -> tuple[ProviderSymbol, ...]:
        providers = [item.provider for item in value]
        if len(providers) != len(set(providers)):
            raise ValueError("provider_symbols must contain at most one symbol per provider")
        return tuple(sorted(value, key=lambda item: (item.provider, item.symbol)))

    @model_validator(mode="after")
    def validate_identity_and_intervals(self) -> Self:
        match = _CANONICAL_SYMBOL.fullmatch(self.symbol)
        if match is None:  # defensive; the field pattern reports the ordinary failure
            raise ValueError("symbol must use canonical dddddd.SH/SZ/BJ format")

        expected_suffix = {
            Exchange.SSE: "SH",
            Exchange.SZSE: "SZ",
            Exchange.BSE: "BJ",
        }[self.exchange]
        if match.group("suffix") != expected_suffix:
            raise ValueError("canonical symbol suffix does not match exchange")

        allowed_boards = {
            Exchange.SSE: {Board.MAIN, Board.STAR},
            Exchange.SZSE: {Board.MAIN, Board.SME, Board.CHINEXT},
            Exchange.BSE: {Board.BSE},
        }[self.exchange]
        if self.board not in allowed_boards:
            raise ValueError("board is not valid for exchange")

        if self.delist_date is not None and self.delist_date <= self.list_date:
            raise ValueError("delist_date must be later than list_date")
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be later than effective_from")

        if self.listing_status is ListingStatus.PRELISTED:
            if self.effective_to is None or self.effective_to > self.list_date:
                raise ValueError("PRELISTED interval must end no later than list_date")
        elif self.listing_status is ListingStatus.LISTED:
            if self.effective_from < self.list_date:
                raise ValueError("LISTED interval cannot start before list_date")
            if self.delist_date is not None:
                if self.effective_from >= self.delist_date:
                    raise ValueError("LISTED interval must start before delist_date")
                if self.effective_to is None or self.effective_to > self.delist_date:
                    raise ValueError("LISTED interval must end no later than delist_date")
        else:
            if self.delist_date is None:
                raise ValueError("DELISTED record requires delist_date")
            if self.effective_from < self.delist_date:
                raise ValueError("DELISTED interval cannot start before delist_date")
        return self

    @property
    def primary_key(self) -> tuple[str, date]:
        return (self.symbol, self.effective_from)

    def is_effective_on(self, session_date: date) -> bool:
        return self.effective_from <= session_date and (
            self.effective_to is None or session_date < self.effective_to
        )

    def is_legally_listed_on(self, session_date: date) -> bool:
        return self.list_date <= session_date and (
            self.delist_date is None or session_date < self.delist_date
        )


def validate_security_master_history(
    records: Iterable[SecurityMasterRecord],
) -> QualityReport:
    """Validate keys, lineage, identity consistency, and legal-period coverage."""

    materialized = tuple(records)
    issues: list[QualityIssue] = []
    seen_keys: set[tuple[str, date]] = set()
    grouped: dict[str, list[SecurityMasterRecord]] = defaultdict(list)

    if not materialized:
        issues.append(
            _issue(
                "EMPTY_DATASET",
                "security master history must contain at least one canonical record",
            )
        )

    for record in materialized:
        key = record.primary_key
        if key in seen_keys:
            issues.append(
                _issue(
                    "DUPLICATE_PRIMARY_KEY",
                    f"duplicate security master key {record.symbol}/{record.effective_from}",
                    record.symbol,
                    record.effective_from.isoformat(),
                )
            )
        seen_keys.add(key)
        grouped[record.symbol].append(record)
        if record.pit.available_at is None:
            issues.append(
                _issue(
                    "MISSING_AVAILABLE_AT",
                    f"{record.symbol} has no conservative availability timestamp",
                    record.symbol,
                    record.effective_from.isoformat(),
                )
            )

    for symbol, symbol_records in grouped.items():
        ordered = sorted(symbol_records, key=lambda item: item.effective_from)
        first = ordered[0]
        identity = (
            first.exchange,
            first.security_type,
            first.currency,
            first.list_date,
            first.delist_date,
        )
        if any(
            (
                item.exchange,
                item.security_type,
                item.currency,
                item.list_date,
                item.delist_date,
            )
            != identity
            for item in ordered[1:]
        ):
            issues.append(
                _issue(
                    "INCONSISTENT_SECURITY_IDENTITY",
                    f"{symbol} history disagrees on immutable identity or listing dates",
                    symbol,
                )
            )

        for current, following in pairwise(ordered):
            if current.effective_to is None or following.effective_from < current.effective_to:
                issues.append(
                    _issue(
                        "OVERLAPPING_EFFECTIVE_INTERVAL",
                        f"{symbol} has overlapping effective intervals",
                        symbol,
                        following.effective_from.isoformat(),
                    )
                )

        listed = [item for item in ordered if item.listing_status is ListingStatus.LISTED]
        _validate_listed_coverage(first, listed, issues)

    return QualityReport(
        dataset=DatasetName.SECURITY_MASTER,
        row_count=len(materialized),
        issues=tuple(issues),
    )


def listed_universe_at(
    records: Iterable[SecurityMasterRecord],
    decision_time: datetime,
    *,
    exchanges: Iterable[Exchange] | None = None,
) -> tuple[SecurityMasterRecord, ...]:
    """Return the legally listed PIT-safe universe, failing closed on holes.

    ST securities remain present. Suspension and strategy-specific eligibility
    filters belong to later datasets and must not rewrite legal membership.
    """

    normalized_decision_time = _require_aware_utc(decision_time)
    decision_date = normalized_decision_time.astimezone(_MARKET_TIMEZONE).date()
    materialized = tuple(records)
    quality = validate_security_master_history(materialized)
    quality.raise_for_errors()

    allowed_exchanges = set(exchanges) if exchanges is not None else set(Exchange)
    grouped: dict[str, list[SecurityMasterRecord]] = defaultdict(list)
    for record in materialized:
        if record.exchange in allowed_exchanges:
            grouped[record.symbol].append(record)

    selected: list[SecurityMasterRecord] = []
    query_issues: list[QualityIssue] = []
    for symbol, symbol_records in grouped.items():
        identity = symbol_records[0]
        if not identity.is_legally_listed_on(decision_date):
            continue
        effective = [item for item in symbol_records if item.is_effective_on(decision_date)]
        if len(effective) != 1:
            query_issues.append(
                _issue(
                    "EFFECTIVE_HISTORY_HOLE",
                    f"{symbol} has {len(effective)} effective records on {decision_date}",
                    symbol,
                    decision_date.isoformat(),
                )
            )
            continue
        record = effective[0]
        if record.listing_status is not ListingStatus.LISTED:
            query_issues.append(
                _issue(
                    "LISTING_STATUS_CONFLICT",
                    f"{symbol} is legally listed but effective status is {record.listing_status}",
                    symbol,
                    decision_date.isoformat(),
                )
            )
            continue
        if not record.pit.is_available_by(normalized_decision_time):
            query_issues.append(
                _issue(
                    "PIT_RECORD_UNAVAILABLE",
                    f"{symbol} effective record was not available by decision time",
                    symbol,
                    decision_date.isoformat(),
                )
            )
            continue
        selected.append(record)

    if query_issues:
        QualityReport(
            dataset=DatasetName.SECURITY_MASTER,
            row_count=len(materialized),
            issues=tuple(query_issues),
        ).raise_for_errors()
    return tuple(sorted(selected, key=lambda item: item.symbol))


def _validate_listed_coverage(
    identity: SecurityMasterRecord,
    listed: list[SecurityMasterRecord],
    issues: list[QualityIssue],
) -> None:
    symbol = identity.symbol
    cursor = identity.list_date
    for record in listed:
        if record.effective_from > cursor:
            issues.append(
                _issue(
                    "LISTED_HISTORY_GAP",
                    f"{symbol} listed history has a gap beginning {cursor}",
                    symbol,
                    cursor.isoformat(),
                )
            )
        if record.effective_to is None:
            cursor = date.max
            break
        if record.effective_to > cursor:
            cursor = record.effective_to

    expected_end = identity.delist_date
    incomplete = cursor != date.max if expected_end is None else cursor < expected_end
    if incomplete:
        end_label = expected_end.isoformat() if expected_end is not None else "open-ended"
        issues.append(
            _issue(
                "INCOMPLETE_LISTED_HISTORY",
                f"{symbol} listed history does not cover its {end_label} legal lifetime",
                symbol,
            )
        )


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    return value.astimezone(UTC)


def _issue(code: str, message: str, *record_key: str) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.ERROR,
        message=message,
        record_key=record_key,
    )
