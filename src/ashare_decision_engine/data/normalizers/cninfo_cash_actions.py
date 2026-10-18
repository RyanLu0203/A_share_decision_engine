"""Atomic qualified cash snapshots from the closed observed source bundle."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal

from ashare_decision_engine.data.contracts import PITMetadata, ProviderResult
from ashare_decision_engine.data.corporate_actions import (
    AnnouncementTimeBasis,
    CashDividendTerm,
    CorporateActionLifecycleStatus,
    CorporateActionRevisionKind,
    CorporateActionSourceAuthority,
)
from ashare_decision_engine.data.providers.cninfo import SHANGHAI
from ashare_decision_engine.data.qualified_cash_actions import (
    PAYMENT_SCHEDULE_BASIS,
    CashPayeeScope,
    CashPaymentChannel,
    CashPaymentDateBasis,
    QualifiedCashActionRecord,
    QualifiedCashPayment,
    QualifiedCashSchedule,
    validate_qualified_cash_history,
)

NORMALIZER = "cninfo.first-observed-qualified-cash.v1"


def normalize_observed_cash(
    result: ProviderResult, *, normalized_at: datetime
) -> tuple[QualifiedCashActionRecord, ...]:
    """Consume adapter-neutral rows, retaining the conservative bundle clock.

    Sequence zero denotes the first observed complete implementation snapshot,
    not the first historical authored version. Plan IDs are source-supplied
    action anchors; governance-only documents never become inferred revisions.
    """
    from ashare_decision_engine.data.providers.cninfo_cash_snapshots import source_result

    if source_result(result.request.model_dump(mode="json")["options"]) != result:
        raise ValueError("qualified cash provider result differs from exact bundle replay")
    if normalized_at.tzinfo is None or normalized_at.utcoffset() is None:
        raise ValueError("cash normalization requires an aware actual clock")
    normalized_at = normalized_at.astimezone(UTC)
    if not result.observed_at <= normalized_at <= datetime.now(UTC):
        raise ValueError("cash normalization precedes observation or is future")
    records = []
    for row in result.rows:
        names = tuple(row["issuer_direct_payees"])
        channels = [
            QualifiedCashPayment(
                channel=CashPaymentChannel.CENTRAL_DEPOSITORY,
                payee_scope=CashPayeeScope.ALL_EXCEPT_NAMED
                if names
                else CashPayeeScope.ALL_ENTITLED,
                named_holders=names,
                payment_date=date.fromisoformat(row["clearing_cash_payment_date"]),
                date_basis=CashPaymentDateBasis.SOURCE_DECLARED,
            )
        ]
        if names:
            channels.append(
                QualifiedCashPayment(
                    channel=CashPaymentChannel.ISSUER_DIRECT,
                    payee_scope=CashPayeeScope.NAMED_ONLY,
                    named_holders=names,
                    payment_date=None,
                    date_basis=CashPaymentDateBasis.NOT_STATED,
                )
            )
        published = datetime.combine(
            date.fromisoformat(row["publication_date"]), time.max, SHANGHAI
        ).astimezone(UTC)
        revision = f"cninfo-observed-{row['source_notice_id']}-{row['document_sha256']}"
        records.append(
            QualifiedCashActionRecord(
                symbol=row["symbol"],
                source_action_id=f"cninfo:{row['source_plan_id']}",
                lifecycle_status=CorporateActionLifecycleStatus.IMPLEMENTATION_ANNOUNCED,
                revision_id=revision,
                revision_sequence=0,
                revision_kind=CorporateActionRevisionKind.INITIAL,
                announced_at=published,
                announcement_time_basis=AnnouncementTimeBasis.SOURCE_DATE_END_OF_DAY,
                source_authority=CorporateActionSourceAuthority.CNINFO,
                source_document_id=f"cninfo:{row['source_notice_id']}",
                source_document_reference=row["source_url"],
                source_document_sha256=row["document_sha256"],
                source_document_media_type="application/pdf",
                source_document_byte_size=row["source_document_byte_size"],
                terms=(
                    CashDividendTerm(
                        gross_cash_per_share_cny=Decimal(row["gross_cash_per_existing_share_cny"])
                    ),
                ),
                schedule=QualifiedCashSchedule(
                    payment_schedule_basis=PAYMENT_SCHEDULE_BASIS,
                    entitlement_record_date=date.fromisoformat(row["record_date"]),
                    ex_entitlement_date=date.fromisoformat(row["ex_date"]),
                    cash_payment_channels=tuple(channels),
                ),
                pit=PITMetadata(
                    event_time=published,
                    available_at=result.observed_at,
                    observed_at=result.observed_at,
                    ingested_at=normalized_at,
                    provider=result.provider,
                    source_record_id=row["source_notice_id"],
                    source_updated_at=None,
                    revision_id=revision,
                    ingestion_run_id=result.request_id,
                ),
            )
        )
    output = tuple(records)
    validate_qualified_cash_history(output).raise_for_errors()
    return output
