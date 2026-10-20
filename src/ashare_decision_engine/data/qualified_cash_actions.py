"""V2 cash snapshots with source-declared, exhaustive payee-channel schedules.

V1 remains uniform-payment-only. This epoch preserves unknown issuer-direct
dates from a complete source; it never creates settlement, tax or authority.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from enum import StrEnum
from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from ashare_decision_engine.data.corporate_actions import (
    CashDividendTerm,
    CorporateActionKind,
    CorporateActionLifecycleStatus,
    CorporateActionSchedule,
    _actions_at,
    _CorporateActionRecord,
    _issue,
    _issue_sort_key,
    _revalidate_action_record,
    _validate_action_history,
)
from ashare_decision_engine.data.quality import QualityReport, QualitySeverity

QUALIFIED_CASH_SCHEMA_VERSION: Final = "corporate_action_cash_qualified.v2"
PAYMENT_SCHEDULE_BASIS: Final = "complete_source_declared_payee_partition.v1"


class CashPaymentChannel(StrEnum):
    CENTRAL_DEPOSITORY = "central_depository"
    ISSUER_DIRECT = "issuer_direct"


class CashPayeeScope(StrEnum):
    ALL_ENTITLED = "all_entitled_holders"
    ALL_EXCEPT_NAMED = "all_entitled_except_named_holders"
    NAMED_ONLY = "named_holders_only"


class CashPaymentDateBasis(StrEnum):
    SOURCE_DECLARED = "source_declared_date"
    NOT_STATED = "not_stated_in_complete_source"


class QualifiedCashPayment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, validate_default=True)

    channel: CashPaymentChannel
    payee_scope: CashPayeeScope
    named_holders: tuple[str, ...] = ()
    payment_date: date | None
    date_basis: CashPaymentDateBasis

    @model_validator(mode="after")
    def validate_payment(self) -> Self:
        if (self.named_holders != tuple(sorted(set(self.named_holders)))
            or any(not name or name != name.strip() or len(name) > 256
                   or any(ord(c) < 32 for c in name) for name in self.named_holders)):
            raise ValueError("named payees must be sorted, unique, nonblank legal names")
        if (self.payee_scope is CashPayeeScope.ALL_ENTITLED) != (not self.named_holders):
            raise ValueError("named payee scope requires an explicit nonempty holder population")
        if (self.payment_date is None) != (self.date_basis is CashPaymentDateBasis.NOT_STATED):
            raise ValueError("payment date and source date basis disagree")
        if self.channel is CashPaymentChannel.CENTRAL_DEPOSITORY:
            if (self.payee_scope is CashPayeeScope.NAMED_ONLY
                or self.date_basis is not CashPaymentDateBasis.SOURCE_DECLARED):
                raise ValueError("depository channel requires a declared date and whole/complement scope")
        elif self.payee_scope is not CashPayeeScope.NAMED_ONLY:
            raise ValueError("issuer-direct channel requires the exact named payee population")
        return self


class QualifiedCashSchedule(CorporateActionSchedule):
    payment_schedule_basis: Literal["complete_source_declared_payee_partition.v1"]
    cash_payment_channels: tuple[QualifiedCashPayment, ...] = ()

    @model_validator(mode="after")
    def validate_channel_partition(self) -> Self:
        if self.cash_payment_date is not None:
            raise ValueError("v2 uses channel dates; a universal legacy payment date is forbidden")
        channels = self.cash_payment_channels
        if not channels:
            return self
        if len(channels) > 2 or channels[0].channel is not CashPaymentChannel.CENTRAL_DEPOSITORY:
            raise ValueError("canonical payment partition starts with one depository channel")
        if len(channels) == 1:
            if channels[0].payee_scope is not CashPayeeScope.ALL_ENTITLED:
                raise ValueError("single payment channel must cover all entitled holders")
        elif (channels[0].payee_scope is not CashPayeeScope.ALL_EXCEPT_NAMED
              or channels[1].channel is not CashPaymentChannel.ISSUER_DIRECT
              or channels[1].payee_scope is not CashPayeeScope.NAMED_ONLY
              or channels[0].named_holders != channels[1].named_holders):
            raise ValueError("payment scopes must be exhaustive, disjoint and source-identical")
        if any(self.ex_entitlement_date is not None and channel.payment_date is not None
               and channel.payment_date < self.ex_entitlement_date for channel in channels):
            raise ValueError("a channel payment date cannot precede the ex-entitlement date")
        return self

    @property
    def attested_uniform_payment_date(self) -> date | None:
        dates = {channel.payment_date for channel in self.cash_payment_channels}
        return next(iter(dates)) if len(dates) == 1 and None not in dates else None


class QualifiedCashActionRecord(_CorporateActionRecord):
    """An atomic cash-only action revision; unknown dates do not change lifecycle."""

    schema_version: Literal["corporate_action_cash_qualified.v2"] = QUALIFIED_CASH_SCHEMA_VERSION
    action_kind: Literal[CorporateActionKind.DISTRIBUTION] = CorporateActionKind.DISTRIBUTION
    terms: tuple[CashDividendTerm, ...]
    schedule: QualifiedCashSchedule

    def _missing_implementation_fields(self, term_types: tuple[str, ...]) -> tuple[str, ...]:
        required = {"entitlement_record_date": self.schedule.entitlement_record_date,
                    "ex_entitlement_date": self.schedule.ex_entitlement_date}
        missing = [name for name, value in required.items() if value is None]
        if "cash_dividend" in term_types:
            if not self.schedule.cash_payment_channels:
                missing.append("cash_payment_channels")
            if (self.lifecycle_status is CorporateActionLifecycleStatus.COMPLETED
                and any(c.payment_date is None for c in self.schedule.cash_payment_channels)):
                missing.append("completed_channel_payment_dates")
        return tuple(missing)

    @model_validator(mode="after")
    def validate_cash_only(self) -> Self:
        if not self.terms and self.schedule.cash_payment_channels:
            raise ValueError("payment channels require a cash-dividend term")
        return self


def validate_qualified_cash_history(records: Iterable[QualifiedCashActionRecord]) -> QualityReport:
    materialized = tuple(records)
    report = _validate_action_history(materialized, QualifiedCashActionRecord)
    if report.has_errors:
        return report
    latest: dict[tuple[str, str], QualifiedCashActionRecord] = {}
    for candidate in materialized:
        record, _ = _revalidate_action_record(candidate, QualifiedCashActionRecord)
        assert record is not None
        previous = latest.get(record.action_key)
        if previous is None or record.revision_sequence > previous.revision_sequence:
            latest[record.action_key] = record
    issues = list(report.issues)
    for record in latest.values():
        if record.lifecycle_status is CorporateActionLifecycleStatus.CANCELLED:
            continue
        if any(c.date_basis is CashPaymentDateBasis.NOT_STATED for c in record.schedule.cash_payment_channels):
            issues.append(_issue("corporate_action.unstated_issuer_payment_date", QualitySeverity.WARNING,
                "complete source omits a named issuer-direct payment date; no settlement may be inferred",
                *record.primary_key))
    return report.model_copy(update={"issues": tuple(sorted(issues, key=_issue_sort_key))})


def qualified_cash_actions_at(
    records: Iterable[QualifiedCashActionRecord], decision_time: datetime, *, symbols: Iterable[str] | None = None,
) -> tuple[QualifiedCashActionRecord, ...]:
    materialized = tuple(records)
    validate_qualified_cash_history(materialized).raise_for_errors()
    return _actions_at(materialized, decision_time, symbols=symbols, model_type=QualifiedCashActionRecord)
