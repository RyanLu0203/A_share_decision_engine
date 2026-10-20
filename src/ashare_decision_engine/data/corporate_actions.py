"""Source-backed, point-in-time corporate-action snapshots and pure resolution.

This module preserves what one accepted source said about an action at a given
decision time.  It deliberately does *not* compute adjustment factors, net tax,
share entitlements, cash ledger entries, cost-basis changes, or portfolio
mutations.  A downstream execution policy must separately validate the exact
market rules and holdings to which a resolved snapshot would apply.

Every revision is a complete action snapshot rather than a patch.  Resolution
therefore switches one action atomically and never combines old terms or dates
with a newer status.  Differentiated entitlements, excluded-share populations,
and special ex-price formulae are outside v1 and fail closed at model parsing.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Final, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)

CORPORATE_ACTION_SCHEMA_VERSION: Final[Literal["corporate_action_pit.v1"]] = (
    "corporate_action_pit.v1"
)
CORPORATE_ACTION_EVIDENCE_KIND: Final[Literal["full_action_snapshot"]] = (
    "full_action_snapshot"
)
CORPORATE_ACTION_DOCUMENT_HASH_BASIS: Final[
    Literal["retrieved_authoritative_document_bytes"]
] = "retrieved_authoritative_document_bytes"

_ZERO = Decimal("0")
_ONE = Decimal("1")
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_TERM_ORDER = {
    "cash_dividend": 0,
    "stock_dividend": 1,
    "capitalization": 2,
    "rights_issue": 3,
    "split": 4,
    "consolidation": 5,
}
_ACTIVE_LIFECYCLE_ORDER = {
    "proposed": 0,
    "approved": 1,
    "implementation_announced": 2,
    "completed": 3,
}
_SOURCE_DOCUMENT_ID = re.compile(
    r"^(?:sse|szse|bse|cninfo):[A-Za-z0-9][A-Za-z0-9._:/-]{0,190}$"
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_TYPE = re.compile(r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$")


class CorporateActionKind(StrEnum):
    """Atomic source event families supported without inventing terms."""

    DISTRIBUTION = "distribution"
    RIGHTS_ISSUE = "rights_issue"
    SPLIT = "split"
    CONSOLIDATION = "consolidation"


class CorporateActionLifecycleStatus(StrEnum):
    """Source-asserted lifecycle label; it grants no execution authority."""

    PROPOSED = "proposed"
    APPROVED = "approved"
    IMPLEMENTATION_ANNOUNCED = "implementation_announced"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class CorporateActionRevisionKind(StrEnum):
    """Source-backed reason why a complete snapshot supersedes its predecessor."""

    INITIAL = "initial"
    STATUS_UPDATE = "status_update"
    TERMS_CORRECTION = "terms_correction"
    CANCELLATION = "cancellation"
    REINSTATEMENT = "reinstatement"


class AnnouncementTimeBasis(StrEnum):
    """Evidence supporting the normalized announcement timestamp."""

    SOURCE_TIMESTAMP = "source_timestamp"
    SOURCE_DATE_END_OF_DAY = "source_date_end_of_day"


class CorporateActionSourceAuthority(StrEnum):
    """Closed authoritative venues admitted by the corporate-action schema."""

    SSE = "sse"
    SZSE = "szse"
    BSE = "bse"
    CNINFO = "cninfo"


_AUTHORITY_HOST_SUFFIXES: Final[
    dict[CorporateActionSourceAuthority, tuple[str, ...]]
] = {
    CorporateActionSourceAuthority.SSE: ("sse.com.cn",),
    CorporateActionSourceAuthority.SZSE: ("szse.cn",),
    CorporateActionSourceAuthority.BSE: ("bse.cn",),
    CorporateActionSourceAuthority.CNINFO: ("cninfo.com.cn",),
}


class CashDividendTerm(BaseModel):
    """Uniform gross cash declared per entitled existing share, before tax."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    term_type: Literal["cash_dividend"] = "cash_dividend"
    gross_cash_per_share_cny: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
    amount_basis: Literal["gross_pre_tax"] = "gross_pre_tax"
    currency: Literal["CNY"] = "CNY"

    @field_validator("gross_cash_per_share_cny", mode="before")
    @classmethod
    def require_decimal(cls, value: object, info: ValidationInfo) -> Decimal:
        return _require_positive_decimal(value, field_name=info.field_name or "cash amount")


class StockDividendTerm(BaseModel):
    """Uniform bonus/stock-dividend shares per entitled existing share."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    term_type: Literal["stock_dividend"] = "stock_dividend"
    shares_per_existing_share: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]

    @field_validator("shares_per_existing_share", mode="before")
    @classmethod
    def require_decimal(cls, value: object, info: ValidationInfo) -> Decimal:
        return _require_positive_decimal(value, field_name=info.field_name or "share ratio")


class CapitalizationTerm(BaseModel):
    """Uniform capital-reserve conversion shares per entitled existing share."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    term_type: Literal["capitalization"] = "capitalization"
    shares_per_existing_share: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]

    @field_validator("shares_per_existing_share", mode="before")
    @classmethod
    def require_decimal(cls, value: object, info: ValidationInfo) -> Decimal:
        return _require_positive_decimal(value, field_name=info.field_name or "share ratio")


class RightsIssueTerm(BaseModel):
    """Uniform subscription right and gross CNY price per subscribed share."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    term_type: Literal["rights_issue"] = "rights_issue"
    rights_per_existing_share: Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
    subscription_price_per_share_cny: Annotated[
        Decimal,
        Field(gt=_ZERO, allow_inf_nan=False),
    ]
    currency: Literal["CNY"] = "CNY"

    @field_validator(
        "rights_per_existing_share",
        "subscription_price_per_share_cny",
        mode="before",
    )
    @classmethod
    def require_decimals(cls, value: object, info: ValidationInfo) -> Decimal:
        return _require_positive_decimal(value, field_name=info.field_name or "rights term")


class SplitTerm(BaseModel):
    """Post-event shares per pre-event share for a true split."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    term_type: Literal["split"] = "split"
    post_event_shares_per_pre_event_share: Annotated[
        Decimal,
        Field(gt=_ONE, allow_inf_nan=False),
    ]

    @field_validator("post_event_shares_per_pre_event_share", mode="before")
    @classmethod
    def require_decimal(cls, value: object, info: ValidationInfo) -> Decimal:
        normalized = _require_positive_decimal(
            value,
            field_name=info.field_name or "split ratio",
        )
        if normalized <= _ONE:
            raise ValueError("split ratio must be greater than one")
        return normalized


class ConsolidationTerm(BaseModel):
    """Post-event shares per pre-event share for a consolidation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    term_type: Literal["consolidation"] = "consolidation"
    post_event_shares_per_pre_event_share: Annotated[
        Decimal,
        Field(gt=_ZERO, lt=_ONE, allow_inf_nan=False),
    ]

    @field_validator("post_event_shares_per_pre_event_share", mode="before")
    @classmethod
    def require_decimal(cls, value: object, info: ValidationInfo) -> Decimal:
        normalized = _require_positive_decimal(
            value,
            field_name=info.field_name or "consolidation ratio",
        )
        if normalized >= _ONE:
            raise ValueError("consolidation ratio must be less than one")
        return normalized


type CorporateActionTerm = Annotated[
    CashDividendTerm
    | StockDividendTerm
    | CapitalizationTerm
    | RightsIssueTerm
    | SplitTerm
    | ConsolidationTerm,
    Field(discriminator="term_type"),
]


class CorporateActionSchedule(BaseModel):
    """Source-declared calendar dates; no trading or settlement rule is inferred."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    entitlement_record_date: date | None = None
    ex_entitlement_date: date | None = None
    cash_payment_date: date | None = None
    shares_credit_date: date | None = None
    shares_listing_date: date | None = None
    rights_subscription_start_date: date | None = None
    rights_subscription_end_date: date | None = None
    conversion_effective_date: date | None = None

    @model_validator(mode="after")
    def validate_chronology(self) -> Self:
        _require_not_after(
            self.entitlement_record_date,
            self.ex_entitlement_date,
            "entitlement_record_date cannot be later than ex_entitlement_date",
        )
        _require_not_after(
            self.ex_entitlement_date,
            self.cash_payment_date,
            "cash_payment_date cannot precede ex_entitlement_date",
        )
        _require_not_after(
            self.ex_entitlement_date,
            self.shares_credit_date,
            "shares_credit_date cannot precede ex_entitlement_date",
        )
        _require_not_after(
            self.shares_credit_date,
            self.shares_listing_date,
            "shares_listing_date cannot precede shares_credit_date",
        )
        _require_not_after(
            self.rights_subscription_start_date,
            self.rights_subscription_end_date,
            "rights subscription end cannot precede its start",
        )
        _require_not_after(
            self.entitlement_record_date,
            self.rights_subscription_start_date,
            "rights subscription cannot start before entitlement record date",
        )
        _require_not_after(
            self.ex_entitlement_date,
            self.rights_subscription_start_date,
            "rights subscription cannot start before ex-entitlement date",
        )
        _require_not_after(
            self.entitlement_record_date,
            self.conversion_effective_date,
            "conversion cannot precede entitlement record date",
        )
        _require_not_after(
            self.ex_entitlement_date,
            self.conversion_effective_date,
            "conversion cannot precede ex-entitlement date",
        )
        return self


class _CorporateActionRecord(BaseModel):
    """One complete source-backed revision of an economic action.

    ``source_action_id`` must be a stable identifier supplied by the selected
    source.  V1 accepts only uniform terms with no entitlement exclusions and
    never computes an adjustment factor from them.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    schema_version: str
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    security_class: Literal["ordinary_a_share"] = "ordinary_a_share"
    source_action_id: Annotated[str, Field(min_length=1, max_length=256)]
    action_kind: CorporateActionKind
    lifecycle_status: CorporateActionLifecycleStatus
    revision_id: Annotated[str, Field(min_length=1, max_length=256)]
    revision_sequence: Annotated[StrictInt, Field(ge=0, le=2_147_483_647)]
    revision_kind: CorporateActionRevisionKind
    supersedes_revision_id: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    announced_at: datetime
    announcement_time_basis: AnnouncementTimeBasis
    source_authority: CorporateActionSourceAuthority
    source_document_id: Annotated[
        str,
        Field(min_length=1, max_length=256, pattern=_SOURCE_DOCUMENT_ID.pattern),
    ]
    source_document_reference: Annotated[str, Field(min_length=1, max_length=2048)]
    source_document_sha256: Annotated[str, Field(pattern=_SHA256.pattern)]
    source_document_hash_basis: Literal["retrieved_authoritative_document_bytes"] = (
        CORPORATE_ACTION_DOCUMENT_HASH_BASIS
    )
    source_document_media_type: Annotated[str, Field(pattern=_MEDIA_TYPE.pattern)]
    source_document_byte_size: Annotated[StrictInt, Field(gt=0)]
    evidence_kind: Literal["full_action_snapshot"] = CORPORATE_ACTION_EVIDENCE_KIND
    term_application_basis: Literal["uniform_per_entitled_existing_share"] = (
        "uniform_per_entitled_existing_share"
    )
    entitlement_exclusions: Literal["none"] = "none"
    adjustment_factor_treatment: Literal["not_computed"] = "not_computed"
    terms: tuple[CorporateActionTerm, ...]
    schedule: CorporateActionSchedule
    pit: PITMetadata

    @field_validator(
        "source_action_id",
        "revision_id",
        "supersedes_revision_id",
        "source_document_id",
        "source_document_reference",
        "source_document_media_type",
        mode="before",
    )
    @classmethod
    def strip_nonblank_text(cls, value: Any, info: ValidationInfo) -> Any:
        if value is None or not isinstance(value, str):
            return value
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{info.field_name} must not be blank")
        return stripped

    @field_validator("announced_at")
    @classmethod
    def normalize_announced_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("announced_at must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        if not self.source_document_id.startswith(f"{self.source_authority.value}:"):
            raise ValueError("source_document_id must be namespaced by source_authority")
        _validate_authoritative_reference(
            self.source_document_reference,
            authority=self.source_authority,
        )

        if self.revision_sequence == 0:
            if self.revision_kind is not CorporateActionRevisionKind.INITIAL:
                raise ValueError("revision sequence zero requires revision_kind=initial")
            if self.supersedes_revision_id is not None:
                raise ValueError("revision sequence zero cannot supersede another revision")
            if self.lifecycle_status is CorporateActionLifecycleStatus.CANCELLED:
                raise ValueError("an initial snapshot cannot be a cancellation")
        else:
            if self.revision_kind is CorporateActionRevisionKind.INITIAL:
                raise ValueError("a later revision cannot have revision_kind=initial")
            if self.supersedes_revision_id is None:
                raise ValueError("a later revision requires supersedes_revision_id")

        if self.revision_kind is CorporateActionRevisionKind.CANCELLATION:
            if self.lifecycle_status is not CorporateActionLifecycleStatus.CANCELLED:
                raise ValueError("revision_kind=cancellation requires lifecycle_status=cancelled")
        elif self.lifecycle_status is CorporateActionLifecycleStatus.CANCELLED:
            raise ValueError("lifecycle_status=cancelled requires revision_kind=cancellation")
        if (
            self.revision_kind is CorporateActionRevisionKind.REINSTATEMENT
            and self.lifecycle_status is CorporateActionLifecycleStatus.CANCELLED
        ):
            raise ValueError("a reinstatement cannot remain cancelled")

        term_types = tuple(term.term_type for term in self.terms)
        if len(term_types) != len(set(term_types)):
            raise ValueError("a full action snapshot cannot repeat a term type")
        if term_types != tuple(sorted(term_types, key=_TERM_ORDER.__getitem__)):
            raise ValueError("terms must follow canonical term_type order")
        if (
            self.lifecycle_status is not CorporateActionLifecycleStatus.CANCELLED
            and not self.terms
        ):
            raise ValueError("a non-cancelled action requires at least one complete term")
        self._validate_kind_and_schedule(term_types)

        if self.pit.revision_id != self.revision_id:
            raise ValueError("top-level revision_id must equal pit.revision_id")
        if self.pit.event_time != self.announced_at:
            raise ValueError("pit.event_time must equal the source announcement timestamp")
        if self.announced_at > self.pit.observed_at:
            raise ValueError("announced_at cannot be later than pit.observed_at")
        if self.pit.available_at is not None and self.announced_at > self.pit.available_at:
            raise ValueError("announced_at cannot be later than pit.available_at")
        if (
            self.pit.available_at is not None
            and self.pit.source_updated_at is not None
            and self.pit.source_updated_at > self.pit.available_at
        ):
            raise ValueError("pit.source_updated_at cannot be later than pit.available_at")

        if self.announcement_time_basis is AnnouncementTimeBasis.SOURCE_DATE_END_OF_DAY:
            local_announcement = self.announced_at.astimezone(_SHANGHAI)
            if local_announcement.timetz().replace(tzinfo=None) != time.max:
                raise ValueError(
                    "source_date_end_of_day requires announced_at at exact "
                    "Asia/Shanghai end of day"
                )
            next_local_midnight = datetime.combine(
                local_announcement.date() + timedelta(days=1),
                time.min,
                tzinfo=_SHANGHAI,
            ).astimezone(UTC)
            if (
                self.pit.available_at is not None
                and self.pit.available_at < next_local_midnight
            ):
                raise ValueError(
                    "source_date_end_of_day availability cannot precede the next "
                    "Asia/Shanghai day"
                )
        return self

    def _validate_kind_and_schedule(self, term_types: tuple[str, ...]) -> None:
        if self.lifecycle_status is CorporateActionLifecycleStatus.CANCELLED and not term_types:
            expected_types: set[str] = set()
        elif self.action_kind is CorporateActionKind.DISTRIBUTION:
            expected_types = {"cash_dividend", "stock_dividend", "capitalization"}
            if not set(term_types) <= expected_types:
                raise ValueError("distribution accepts only cash/stock/capitalization terms")
        elif self.action_kind is CorporateActionKind.RIGHTS_ISSUE:
            expected_types = {"rights_issue"}
            if set(term_types) != expected_types:
                raise ValueError("rights_issue requires exactly one rights_issue term")
        elif self.action_kind is CorporateActionKind.SPLIT:
            expected_types = {"split"}
            if set(term_types) != expected_types:
                raise ValueError("split requires exactly one split term")
        else:
            expected_types = {"consolidation"}
            if set(term_types) != expected_types:
                raise ValueError("consolidation requires exactly one consolidation term")

        schedule = self.schedule
        has_share_distribution = bool(
            {"stock_dividend", "capitalization"}.intersection(term_types)
        )
        if "cash_dividend" not in term_types and schedule.cash_payment_date is not None:
            raise ValueError("cash_payment_date requires a cash_dividend term")
        if self.action_kind is CorporateActionKind.DISTRIBUTION:
            if any(
                value is not None
                for value in (
                    schedule.rights_subscription_start_date,
                    schedule.rights_subscription_end_date,
                    schedule.conversion_effective_date,
                )
            ):
                raise ValueError("distribution contains an incompatible schedule field")
            if not has_share_distribution and any(
                value is not None
                for value in (schedule.shares_credit_date, schedule.shares_listing_date)
            ):
                raise ValueError(
                    "share credit/listing dates require stock or capitalization terms"
                )
        elif self.action_kind is CorporateActionKind.RIGHTS_ISSUE:
            if schedule.cash_payment_date is not None or schedule.conversion_effective_date is not None:
                raise ValueError("rights_issue contains an incompatible schedule field")
        else:
            if any(
                value is not None
                for value in (
                    schedule.cash_payment_date,
                    schedule.rights_subscription_start_date,
                    schedule.rights_subscription_end_date,
                )
            ):
                raise ValueError("split/consolidation contains an incompatible schedule field")

        if self.lifecycle_status in {
            CorporateActionLifecycleStatus.IMPLEMENTATION_ANNOUNCED,
            CorporateActionLifecycleStatus.COMPLETED,
        }:
            missing = self._missing_implementation_fields(term_types)
            if missing:
                raise ValueError(
                    "implementation/completed snapshot lacks source-declared schedule: "
                    + ", ".join(missing)
                )

    def _missing_implementation_fields(self, term_types: tuple[str, ...]) -> tuple[str, ...]:
        return _missing_implementation_schedule(self.action_kind, term_types, self.schedule)

    @property
    def action_key(self) -> tuple[str, str]:
        return (self.symbol, self.source_action_id)

    @property
    def primary_key(self) -> tuple[str, str, str]:
        return (*self.action_key, self.revision_id)


class CorporateActionRecord(_CorporateActionRecord):
    """V1 atomic snapshot with the original uniform-payment schedule contract."""

    schema_version: Literal["corporate_action_pit.v1"] = CORPORATE_ACTION_SCHEMA_VERSION


def validate_corporate_action_history(
    records: Iterable[CorporateActionRecord],
) -> QualityReport:
    """Validate complete revision chains without selecting or merging actions."""
    return _validate_action_history(records, CorporateActionRecord)


def _validate_action_history(
    records: Iterable[_CorporateActionRecord], model_type: type[_CorporateActionRecord],
) -> QualityReport:

    materialized = tuple(records)
    issues: list[QualityIssue] = []
    if not materialized:
        issues.append(
            _issue(
                "corporate_action.empty_dataset",
                QualitySeverity.WARNING,
                "corporate action history is empty for the supplied scope",
            )
        )

    canonical_records: list[_CorporateActionRecord] = []
    for candidate in materialized:
        canonical, validation_issues = _revalidate_action_record(candidate, model_type)
        issues.extend(validation_issues)
        if canonical is not None:
            canonical_records.append(canonical)

    by_primary_key: dict[tuple[str, str, str], list[_CorporateActionRecord]] = defaultdict(list)
    by_action: dict[tuple[str, str], list[_CorporateActionRecord]] = defaultdict(list)
    by_document_id: dict[str, list[_CorporateActionRecord]] = defaultdict(list)
    by_document_reference: dict[str, list[_CorporateActionRecord]] = defaultdict(list)
    for record in canonical_records:
        by_primary_key[record.primary_key].append(record)
        by_action[record.action_key].append(record)
        by_document_id[record.source_document_id].append(record)
        by_document_reference[record.source_document_reference].append(record)
        record_key = _record_key(record)
        if record.pit.available_at is None:
            issues.append(
                _issue(
                    "corporate_action.missing_available_at",
                    QualitySeverity.ERROR,
                    "corporate action has no conservative availability timestamp",
                    *record_key,
                )
            )
        if not _is_nonblank(record.pit.source_record_id):
            issues.append(
                _issue(
                    "corporate_action.missing_source_record_id",
                    QualitySeverity.ERROR,
                    "corporate action requires a nonblank source_record_id",
                    *record_key,
                )
            )
        if not _is_nonblank(record.pit.revision_id):
            issues.append(
                _issue(
                    "corporate_action.missing_revision_id",
                    QualitySeverity.ERROR,
                    "corporate action requires a nonblank PIT revision_id",
                    *record_key,
                )
            )

    for primary_key in sorted(by_primary_key):
        if len(by_primary_key[primary_key]) > 1:
            issues.append(
                _issue(
                    "corporate_action.duplicate_primary_key",
                    QualitySeverity.ERROR,
                    "duplicate corporate-action revision primary key",
                    *primary_key,
                )
            )

    for document_id in sorted(by_document_id):
        records_for_document = by_document_id[document_id]
        if len({_document_id_evidence(record) for record in records_for_document}) > 1:
            issues.append(
                _issue(
                    "corporate_action.source_document_id_conflict",
                    QualitySeverity.ERROR,
                    "one source_document_id has conflicting authority, byte, or "
                    "announcement-clock evidence",
                    document_id,
                )
            )

    for reference in sorted(by_document_reference):
        records_for_reference = by_document_reference[reference]
        if len({_document_reference_evidence(record) for record in records_for_reference}) > 1:
            issues.append(
                _issue(
                    "corporate_action.source_document_reference_conflict",
                    QualitySeverity.ERROR,
                    "one source document reference has conflicting identity, authority, byte, "
                    "or announcement-clock evidence",
                    reference,
                )
            )

    for action_key in sorted(by_action):
        revisions = sorted(by_action[action_key], key=_revision_sort_key)
        issues.extend(_validate_revision_chain(action_key, revisions))
        latest = revisions[-1]
        if (
            latest.lifecycle_status
            in {
                CorporateActionLifecycleStatus.PROPOSED,
                CorporateActionLifecycleStatus.APPROVED,
            }
            and latest._missing_implementation_fields(tuple(term.term_type for term in latest.terms))
        ):
            issues.append(
                _issue(
                    "corporate_action.incomplete_source_schedule",
                    QualitySeverity.WARNING,
                    "latest source snapshot does not yet contain a complete event schedule",
                    latest.symbol,
                    latest.source_action_id,
                    latest.revision_id,
                )
            )

    return QualityReport(
        dataset=DatasetName.CORPORATE_ACTION,
        row_count=len(materialized),
        issues=tuple(sorted(issues, key=_issue_sort_key)),
    )


def corporate_actions_at(
    records: Iterable[CorporateActionRecord],
    decision_time: datetime,
    *,
    symbols: Iterable[str] | None = None,
) -> tuple[CorporateActionRecord, ...]:
    """Return each action's highest complete source snapshot visible at a PIT cutoff.

    Cancelled snapshots are intentionally retained.  Future revisions are not
    consulted for selection, and no terms are copied between revisions.  The
    result is historical source state only; it is not a portfolio instruction.
    """

    return _actions_at(records, decision_time, symbols=symbols, model_type=CorporateActionRecord)


def _actions_at[RecordT: _CorporateActionRecord](
    records: Iterable[RecordT], decision_time: datetime, *, symbols: Iterable[str] | None,
    model_type: type[RecordT],
) -> tuple[RecordT, ...]:
    normalized_decision_time = _require_aware_utc(decision_time)
    normalized_symbols = _materialize_symbols(symbols)
    materialized = tuple(records)
    _validate_action_history(materialized, model_type).raise_for_errors()
    reconstructed: list[RecordT] = []
    for record in materialized:
        canonical, validation_issues = _revalidate_action_record(record, model_type)
        if canonical is None or validation_issues:
            raise AssertionError("validated corporate-action records failed reconstruction")
        reconstructed.append(canonical)
    canonical_records = tuple(reconstructed)

    symbol_set = set(normalized_symbols) if normalized_symbols is not None else None
    by_action: dict[tuple[str, str], list[RecordT]] = defaultdict(list)
    for record in canonical_records:
        if symbol_set is None or record.symbol in symbol_set:
            by_action[record.action_key].append(record)

    selected: list[RecordT] = []
    for action_key in sorted(by_action):
        eligible = tuple(
            record
            for record in by_action[action_key]
            if record.announced_at <= normalized_decision_time
            and record.pit.is_available_by(normalized_decision_time)
        )
        if not eligible:
            continue
        selected.append(max(eligible, key=lambda item: item.revision_sequence))

    conflict_issues = _selected_action_conflicts(selected)
    if conflict_issues:
        QualityReport(
            dataset=DatasetName.CORPORATE_ACTION,
            row_count=len(materialized),
            issues=conflict_issues,
        ).raise_for_errors()

    return tuple(sorted(selected, key=_selected_sort_key))


def _validate_revision_chain(
    action_key: tuple[str, str],
    revisions: Sequence[_CorporateActionRecord],
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    sequences = tuple(record.revision_sequence for record in revisions)
    if len(sequences) != len(set(sequences)):
        issues.append(
            _issue(
                "corporate_action.duplicate_revision_sequence",
                QualitySeverity.ERROR,
                "one action has duplicate revision_sequence values",
                *action_key,
            )
        )
    expected_sequences = tuple(range(len(revisions)))
    if sequences != expected_sequences:
        issues.append(
            _issue(
                "corporate_action.noncontiguous_revision_sequence",
                QualitySeverity.ERROR,
                "revision_sequence must start at zero and remain contiguous",
                *action_key,
            )
        )

    kinds = {record.action_kind for record in revisions}
    if len(kinds) > 1:
        issues.append(
            _issue(
                "corporate_action.action_kind_changed",
                QualitySeverity.ERROR,
                "one source_action_id cannot change action_kind across revisions",
                *action_key,
            )
        )

    providers = tuple(sorted({record.pit.provider for record in revisions}))
    if len(providers) > 1:
        issues.append(
            _issue(
                "corporate_action.action_provider_drift",
                QualitySeverity.ERROR,
                "one source_action_id revision chain cannot change provider",
                *action_key,
                *providers,
            )
        )

    authorities = tuple(sorted({record.source_authority for record in revisions}))
    if len(authorities) > 1:
        issues.append(
            _issue(
                "corporate_action.action_authority_drift",
                QualitySeverity.ERROR,
                "one source_action_id revision chain cannot change source authority",
                *action_key,
                *(authority.value for authority in authorities),
            )
        )

    source_document_ids = tuple(record.source_document_id for record in revisions)
    if len(source_document_ids) != len(set(source_document_ids)):
        issues.append(
            _issue(
                "corporate_action.reused_revision_source_document_id",
                QualitySeverity.ERROR,
                "each revision in one source action must cite a distinct source document",
                *action_key,
            )
        )

    for index, record in enumerate(revisions):
        if index == 0:
            if (
                record.revision_sequence != 0
                or record.revision_kind is not CorporateActionRevisionKind.INITIAL
                or record.supersedes_revision_id is not None
            ):
                issues.append(
                    _issue(
                        "corporate_action.invalid_initial_revision",
                        QualitySeverity.ERROR,
                        "the first revision must be source-backed sequence zero/initial",
                        *_record_key(record),
                    )
                )
            continue

        previous = revisions[index - 1]
        if record.supersedes_revision_id != previous.revision_id:
            issues.append(
                _issue(
                    "corporate_action.invalid_supersedes_chain",
                    QualitySeverity.ERROR,
                    "each revision must supersede the immediately prior revision_id",
                    *_record_key(record),
                )
            )
        if record.announced_at < previous.announced_at:
            issues.append(
                _issue(
                    "corporate_action.announcement_time_regression",
                    QualitySeverity.ERROR,
                    "announcement timestamps cannot move backward across revisions",
                    *_record_key(record),
                )
            )
        if (
            previous.pit.available_at is not None
            and record.pit.available_at is not None
            and record.pit.available_at < previous.pit.available_at
        ):
            issues.append(
                _issue(
                    "corporate_action.availability_time_regression",
                    QualitySeverity.ERROR,
                    "availability timestamps cannot move backward across revisions",
                    *_record_key(record),
                )
            )
        if (
            previous.lifecycle_status is CorporateActionLifecycleStatus.CANCELLED
            and record.lifecycle_status is not CorporateActionLifecycleStatus.CANCELLED
            and record.revision_kind is not CorporateActionRevisionKind.REINSTATEMENT
        ):
            issues.append(
                _issue(
                    "corporate_action.reinstatement_not_declared",
                    QualitySeverity.ERROR,
                    "a source-backed transition out of cancelled must be a reinstatement",
                    *_record_key(record),
                )
            )
        if (
            record.revision_kind is CorporateActionRevisionKind.REINSTATEMENT
            and previous.lifecycle_status is not CorporateActionLifecycleStatus.CANCELLED
        ):
            issues.append(
                _issue(
                    "corporate_action.invalid_reinstatement",
                    QualitySeverity.ERROR,
                    "reinstatement requires an immediately prior cancelled snapshot",
                    *_record_key(record),
                )
            )
        if (
            record.revision_kind is CorporateActionRevisionKind.TERMS_CORRECTION
            and record.lifecycle_status is not previous.lifecycle_status
        ):
            issues.append(
                _issue(
                    "corporate_action.terms_correction_changed_lifecycle",
                    QualitySeverity.ERROR,
                    "terms_correction must preserve the prior lifecycle status",
                    *_record_key(record),
                )
            )
        if (
            record.revision_kind is CorporateActionRevisionKind.STATUS_UPDATE
            and (
                previous.lifecycle_status is CorporateActionLifecycleStatus.CANCELLED
                or record.lifecycle_status is CorporateActionLifecycleStatus.CANCELLED
                or _ACTIVE_LIFECYCLE_ORDER[record.lifecycle_status.value]
                <= _ACTIVE_LIFECYCLE_ORDER[previous.lifecycle_status.value]
            )
        ):
            issues.append(
                _issue(
                    "corporate_action.status_update_not_forward",
                    QualitySeverity.ERROR,
                    "status_update must move strictly forward through the active lifecycle",
                    *_record_key(record),
                )
            )
    return issues


def _selected_action_conflicts(
    selected: Iterable[_CorporateActionRecord],
) -> tuple[QualityIssue, ...]:
    slots: dict[tuple[str, str, date], list[_CorporateActionRecord]] = defaultdict(list)
    for record in selected:
        if record.lifecycle_status is CorporateActionLifecycleStatus.CANCELLED:
            continue
        for term in record.terms:
            anchor = _term_event_anchor(record, term.term_type)
            if anchor is not None:
                slots[(record.symbol, term.term_type, anchor)].append(record)

    issues: list[QualityIssue] = []
    for slot in sorted(slots):
        action_ids = tuple(sorted({record.source_action_id for record in slots[slot]}))
        if len(action_ids) > 1:
            issues.append(
                _issue(
                    "corporate_action.conflicting_visible_actions",
                    QualitySeverity.ERROR,
                    "multiple visible source actions claim the same symbol/term/event slot",
                    slot[0],
                    slot[1],
                    slot[2].isoformat(),
                    *action_ids,
                )
            )
    return tuple(issues)


def _term_event_anchor(record: _CorporateActionRecord, term_type: str) -> date | None:
    if term_type in {"cash_dividend", "stock_dividend", "capitalization", "rights_issue"}:
        return record.schedule.ex_entitlement_date
    return record.schedule.conversion_effective_date


def _missing_implementation_schedule(
    action_kind: CorporateActionKind,
    term_types: tuple[str, ...],
    schedule: CorporateActionSchedule,
) -> tuple[str, ...]:
    required: dict[str, date | None] = {
        "entitlement_record_date": schedule.entitlement_record_date,
        "ex_entitlement_date": schedule.ex_entitlement_date,
    }
    if action_kind is CorporateActionKind.DISTRIBUTION:
        if "cash_dividend" in term_types:
            required["cash_payment_date"] = schedule.cash_payment_date
        if {"stock_dividend", "capitalization"}.intersection(term_types):
            required["shares_credit_date"] = schedule.shares_credit_date
            required["shares_listing_date"] = schedule.shares_listing_date
    elif action_kind is CorporateActionKind.RIGHTS_ISSUE:
        required["rights_subscription_start_date"] = schedule.rights_subscription_start_date
        required["rights_subscription_end_date"] = schedule.rights_subscription_end_date
        required["shares_credit_date"] = schedule.shares_credit_date
        required["shares_listing_date"] = schedule.shares_listing_date
    else:
        required["conversion_effective_date"] = schedule.conversion_effective_date
    return tuple(name for name, value in required.items() if value is None)


def _materialize_symbols(symbols: Iterable[str] | None) -> tuple[str, ...] | None:
    if symbols is None:
        return None
    if isinstance(symbols, (str, bytes)):
        raise ValueError("symbols must be an iterable of canonical symbols, not text")
    materialized = tuple(symbols)
    if len(materialized) != len(set(materialized)):
        raise ValueError("symbols must be unique")
    for symbol in materialized:
        if not isinstance(symbol, str):
            raise ValueError("symbols must contain strings")
        if not _is_canonical_symbol(symbol):
            raise ValueError(f"invalid canonical symbol: {symbol!r}")
    return tuple(sorted(materialized))


def _defensively_revalidate_record(
    candidate: object,
) -> tuple[CorporateActionRecord | None, tuple[QualityIssue, ...]]:
    return _revalidate_action_record(candidate, CorporateActionRecord)


def _revalidate_action_record[RecordT: _CorporateActionRecord](
    candidate: object, model_type: type[RecordT],
) -> tuple[RecordT | None, tuple[QualityIssue, ...]]:
    record_key = _defensive_record_key(candidate, model_type)
    if type(candidate) is not model_type or not isinstance(candidate, _CorporateActionRecord):
        return None, (
            _issue(
                "corporate_action.invalid_record",
                QualitySeverity.ERROR,
                "corporate-action history contains a non-canonical record object",
                *record_key,
            ),
        )
    try:
        canonical = model_type.model_validate(
            candidate.model_dump(mode="python", warnings=False)
        )
    except (ValidationError, TypeError, ValueError):
        detailed_issues = _defensive_lineage_issues(candidate, record_key=record_key)
        return None, (
            *detailed_issues,
            _issue(
                "corporate_action.invalid_record",
                QualitySeverity.ERROR,
                "corporate-action record failed defensive canonical validation",
                *record_key,
            ),
        )
    return canonical, ()


def _defensive_lineage_issues(
    candidate: _CorporateActionRecord,
    *,
    record_key: tuple[str, str, str],
) -> tuple[QualityIssue, ...]:
    pit = candidate.pit
    if type(pit) is not PITMetadata:
        return ()
    issues: list[QualityIssue] = []
    if pit.available_at is None:
        issues.append(
            _issue(
                "corporate_action.missing_available_at",
                QualitySeverity.ERROR,
                "corporate action has no conservative availability timestamp",
                *record_key,
            )
        )
    if not _is_nonblank(pit.source_record_id):
        issues.append(
            _issue(
                "corporate_action.missing_source_record_id",
                QualitySeverity.ERROR,
                "corporate action requires a nonblank source_record_id",
                *record_key,
            )
        )
    if not _is_nonblank(pit.revision_id):
        issues.append(
            _issue(
                "corporate_action.missing_revision_id",
                QualitySeverity.ERROR,
                "corporate action requires a nonblank PIT revision_id",
                *record_key,
            )
        )
    if (
        type(candidate.announced_at) is datetime
        and type(pit.event_time) is datetime
        and candidate.announced_at != pit.event_time
    ):
        issues.append(
            _issue(
                "corporate_action.announcement_pit_clock_mismatch",
                QualitySeverity.ERROR,
                "announced_at must equal the PIT disclosure event timestamp",
                *record_key,
            )
        )
    return tuple(issues)


def _defensive_record_key(
    candidate: object, model_type: type[_CorporateActionRecord] = CorporateActionRecord,
) -> tuple[str, str, str]:
    if type(candidate) is not model_type or not isinstance(candidate, _CorporateActionRecord):
        return ("<invalid>", "<invalid>", "<invalid>")
    return (
        candidate.symbol if type(candidate.symbol) is str else "<invalid>",
        (
            candidate.source_action_id
            if type(candidate.source_action_id) is str
            else "<invalid>"
        ),
        candidate.revision_id if type(candidate.revision_id) is str else "<invalid>",
    )


def _is_canonical_symbol(symbol: str) -> bool:
    return len(symbol) == 9 and symbol[:6].isdigit() and symbol[6:] in {".SH", ".SZ", ".BJ"}


def _selected_sort_key(record: _CorporateActionRecord) -> tuple[str, str]:
    return record.action_key


def _revision_sort_key(record: _CorporateActionRecord) -> tuple[int, datetime, str]:
    return (record.revision_sequence, record.announced_at, record.revision_id)


def _record_key(record: _CorporateActionRecord) -> tuple[str, str, str]:
    return (record.symbol, record.source_action_id, record.revision_id)


def _document_id_evidence(
    record: _CorporateActionRecord,
) -> tuple[
    CorporateActionSourceAuthority,
    str,
    str,
    str,
    str,
    int,
    datetime,
    AnnouncementTimeBasis,
]:
    return (
        record.source_authority,
        record.source_document_reference,
        record.source_document_sha256,
        record.source_document_hash_basis,
        record.source_document_media_type,
        record.source_document_byte_size,
        record.announced_at,
        record.announcement_time_basis,
    )


def _document_reference_evidence(
    record: _CorporateActionRecord,
) -> tuple[
    CorporateActionSourceAuthority,
    str,
    str,
    str,
    str,
    int,
    datetime,
    AnnouncementTimeBasis,
]:
    return (
        record.source_authority,
        record.source_document_id,
        record.source_document_sha256,
        record.source_document_hash_basis,
        record.source_document_media_type,
        record.source_document_byte_size,
        record.announced_at,
        record.announcement_time_basis,
    )


def _validate_authoritative_reference(
    reference: str,
    *,
    authority: CorporateActionSourceAuthority,
) -> None:
    if any(character.isspace() for character in reference):
        raise ValueError("source_document_reference must not contain whitespace")
    parsed = urlsplit(reference)
    if parsed.fragment:
        raise ValueError("source_document_reference must not contain a fragment")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("source_document_reference must not contain credentials")

    if parsed.scheme == authority.value:
        if not parsed.netloc and not parsed.path:
            raise ValueError("source_document_reference native reference is incomplete")
        return
    if parsed.scheme != "https":
        raise ValueError(
            "source_document_reference must use HTTPS or the matching "
            "authority-native scheme"
        )
    hostname = parsed.hostname
    if hostname is None:
        raise ValueError("source_document_reference must contain an authoritative hostname")
    allowed_suffixes = _AUTHORITY_HOST_SUFFIXES[authority]
    if not any(
        hostname == suffix or hostname.endswith(f".{suffix}")
        for suffix in allowed_suffixes
    ):
        raise ValueError("source_document_reference does not match source_authority")
    if not parsed.path or parsed.path == "/":
        raise ValueError("source_document_reference must identify a source object")


def _issue_sort_key(issue: QualityIssue) -> tuple[str, tuple[str, ...], str]:
    return (issue.code, issue.record_key, issue.message)


def _issue(
    code: str,
    severity: QualitySeverity,
    message: str,
    *record_key: str,
) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=severity,
        message=message,
        record_key=record_key,
    )


def _require_positive_decimal(value: object, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{field_name} must be an explicit Decimal")
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite")
    if value <= _ZERO:
        raise ValueError(f"{field_name} must be positive")
    return value


def _require_not_after(
    earlier: date | None,
    later: date | None,
    message: str,
) -> None:
    if earlier is not None and later is not None and earlier > later:
        raise ValueError(message)


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    return value.astimezone(UTC)


def _is_nonblank(value: str | None) -> bool:
    return value is not None and bool(value.strip())


__all__ = [
    "CORPORATE_ACTION_DOCUMENT_HASH_BASIS",
    "CORPORATE_ACTION_EVIDENCE_KIND",
    "CORPORATE_ACTION_SCHEMA_VERSION",
    "AnnouncementTimeBasis",
    "CapitalizationTerm",
    "CashDividendTerm",
    "ConsolidationTerm",
    "CorporateActionKind",
    "CorporateActionLifecycleStatus",
    "CorporateActionRecord",
    "CorporateActionRevisionKind",
    "CorporateActionSchedule",
    "CorporateActionTerm",
    "RightsIssueTerm",
    "SplitTerm",
    "StockDividendTerm",
    "corporate_actions_at",
    "validate_corporate_action_history",
]
