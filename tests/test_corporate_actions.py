from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pydantic
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.corporate_actions import (
    CORPORATE_ACTION_DOCUMENT_HASH_BASIS,
    AnnouncementTimeBasis,
    CapitalizationTerm,
    CashDividendTerm,
    ConsolidationTerm,
    CorporateActionKind,
    CorporateActionLifecycleStatus,
    CorporateActionRecord,
    CorporateActionRevisionKind,
    CorporateActionSchedule,
    CorporateActionSourceAuthority,
    RightsIssueTerm,
    SplitTerm,
    StockDividendTerm,
    corporate_actions_at,
    validate_corporate_action_history,
)
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus

ANNOUNCED = datetime(2025, 4, 1, 8, tzinfo=UTC)
RECORD_DATE = date(2025, 5, 20)
EX_DATE = date(2025, 5, 21)
PAYMENT_DATE = date(2025, 5, 23)


def _pit(
    announced_at: datetime,
    revision_id: str,
    *,
    provider: str = "fixture",
    available_at: datetime | None = None,
) -> PITMetadata:
    available = available_at or announced_at + timedelta(hours=1)
    observed = max(available, announced_at) + timedelta(days=30)
    return PITMetadata(
        event_time=announced_at,
        available_at=available,
        observed_at=observed,
        ingested_at=observed + timedelta(minutes=1),
        provider=provider,
        source_record_id=f"source-row-{revision_id}",
        source_updated_at=announced_at,
        revision_id=revision_id,
        ingestion_run_id=f"run-{revision_id}",
    )


def _cash_schedule() -> CorporateActionSchedule:
    return CorporateActionSchedule(
        entitlement_record_date=RECORD_DATE,
        ex_entitlement_date=EX_DATE,
        cash_payment_date=PAYMENT_DATE,
    )


def _action(
    *,
    sequence: int = 0,
    announced_at: datetime | None = None,
    available_at: datetime | None = None,
    provider: str = "fixture",
    **overrides: Any,
) -> CorporateActionRecord:
    revision_id = str(overrides.pop("revision_id", f"revision-{sequence}"))
    announcement = announced_at or ANNOUNCED + timedelta(days=sequence * 10)
    synthetic_document_bytes = f"fixture corporate action document::{revision_id}".encode()
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "source_action_id": "source-action-1",
        "action_kind": CorporateActionKind.DISTRIBUTION,
        "lifecycle_status": CorporateActionLifecycleStatus.IMPLEMENTATION_ANNOUNCED,
        "revision_id": revision_id,
        "revision_sequence": sequence,
        "revision_kind": (
            CorporateActionRevisionKind.INITIAL
            if sequence == 0
            else CorporateActionRevisionKind.TERMS_CORRECTION
        ),
        "supersedes_revision_id": None if sequence == 0 else f"revision-{sequence - 1}",
        "announced_at": announcement,
        "announcement_time_basis": AnnouncementTimeBasis.SOURCE_TIMESTAMP,
        "source_authority": CorporateActionSourceAuthority.CNINFO,
        "source_document_id": f"cninfo:fixture-document:{revision_id}",
        "source_document_reference": f"cninfo://corporate-action/{revision_id}",
        "source_document_sha256": hashlib.sha256(synthetic_document_bytes).hexdigest(),
        "source_document_hash_basis": CORPORATE_ACTION_DOCUMENT_HASH_BASIS,
        "source_document_media_type": "application/pdf",
        "source_document_byte_size": len(synthetic_document_bytes),
        "terms": (CashDividendTerm(gross_cash_per_share_cny=Decimal("0.10")),),
        "schedule": _cash_schedule(),
        "pit": _pit(
            announcement,
            revision_id,
            provider=provider,
            available_at=available_at,
        ),
    }
    values.update(overrides)
    return CorporateActionRecord(**values)


def _rights_action(**overrides: Any) -> CorporateActionRecord:
    values: dict[str, Any] = {
        "source_action_id": "rights-1",
        "action_kind": CorporateActionKind.RIGHTS_ISSUE,
        "terms": (
            RightsIssueTerm(
                rights_per_existing_share=Decimal("0.30"),
                subscription_price_per_share_cny=Decimal("7.50"),
            ),
        ),
        "schedule": CorporateActionSchedule(
            entitlement_record_date=RECORD_DATE,
            ex_entitlement_date=EX_DATE,
            rights_subscription_start_date=EX_DATE,
            rights_subscription_end_date=EX_DATE + timedelta(days=5),
            shares_credit_date=EX_DATE + timedelta(days=10),
            shares_listing_date=EX_DATE + timedelta(days=11),
        ),
    }
    values.update(overrides)
    return _action(**values)


@pytest.mark.parametrize(
    "value",
    [1, 0.1, True, Decimal("NaN"), Decimal("Infinity"), Decimal("0")],
)
def test_numeric_terms_require_positive_finite_explicit_decimal(value: object) -> None:
    with pytest.raises(pydantic.ValidationError):
        CashDividendTerm(gross_cash_per_share_cny=value)  # type: ignore[arg-type]


def test_contract_is_strict_frozen_and_rejects_unknown_fields() -> None:
    action = _action()

    assert action.security_class == "ordinary_a_share"
    assert action.source_document_hash_basis == (
        "retrieved_authoritative_document_bytes"
    )
    with pytest.raises(pydantic.ValidationError, match="frozen"):
        action.symbol = "000001.SZ"
    with pytest.raises(pydantic.ValidationError, match="Extra inputs"):
        values = action.model_dump()
        values["special_ex_price_formula"] = "opaque"
        CorporateActionRecord.model_validate(values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_document_sha256", "A" * 64),
        ("source_document_sha256", "0" * 63),
        ("source_document_hash_basis", "url_or_metadata_envelope"),
        ("source_document_media_type", "PDF"),
        ("source_document_byte_size", 0),
        ("source_document_byte_size", True),
    ],
)
def test_source_document_evidence_is_closed_and_byte_backed(
    field: str,
    value: object,
) -> None:
    values = _action().model_dump()
    values[field] = value

    with pytest.raises(pydantic.ValidationError):
        CorporateActionRecord(**values)


@pytest.mark.parametrize(
    "source_reference",
    [
        "http://www.cninfo.com.cn/disclosure/revision-0",
        "https://evil.example/disclosure/revision-0",
        "https://www.cninfo.com.cn/#revision-0",
        "https://user:password@www.cninfo.com.cn/disclosure/revision-0",
        "https://www.cninfo.com.cn/",
        "sse://corporate-action/revision-0",
    ],
)
def test_source_document_reference_must_match_closed_authority(
    source_reference: str,
) -> None:
    with pytest.raises(pydantic.ValidationError):
        _action(source_document_reference=source_reference)


def test_document_id_namespace_must_match_closed_authority() -> None:
    assert _action().source_document_reference.startswith("cninfo:")
    with pytest.raises(pydantic.ValidationError, match="namespaced by source_authority"):
        _action(source_document_id="sse:fixture-document:revision-0")
    with pytest.raises(pydantic.ValidationError):
        _action(source_authority="fixture")


@pytest.mark.parametrize("unsupported", ["fund", "b_share", "preferred_share"])
def test_symbol_shape_cannot_substitute_for_closed_security_class(
    unsupported: str,
) -> None:
    values = _action().model_dump()
    values["security_class"] = unsupported

    with pytest.raises(pydantic.ValidationError, match="ordinary_a_share"):
        CorporateActionRecord(**values)


def test_distribution_can_hold_cash_bonus_and_capitalization_atomically() -> None:
    action = _action(
        terms=(
            CashDividendTerm(gross_cash_per_share_cny=Decimal("0.25")),
            StockDividendTerm(shares_per_existing_share=Decimal("0.10")),
            CapitalizationTerm(shares_per_existing_share=Decimal("0.20")),
        ),
        schedule=CorporateActionSchedule(
            entitlement_record_date=RECORD_DATE,
            ex_entitlement_date=EX_DATE,
            cash_payment_date=PAYMENT_DATE,
            shares_credit_date=PAYMENT_DATE,
            shares_listing_date=PAYMENT_DATE + timedelta(days=1),
        ),
    )

    assert tuple(term.term_type for term in action.terms) == (
        "cash_dividend",
        "stock_dividend",
        "capitalization",
    )
    assert action.adjustment_factor_treatment == "not_computed"
    assert action.entitlement_exclusions == "none"


def test_rights_issue_preserves_subscription_and_resulting_share_dates() -> None:
    action = _rights_action()

    term = action.terms[0]
    assert isinstance(term, RightsIssueTerm)
    assert term.rights_per_existing_share == Decimal("0.30")
    assert action.schedule.rights_subscription_end_date == EX_DATE + timedelta(days=5)
    assert action.schedule.shares_listing_date == EX_DATE + timedelta(days=11)


@pytest.mark.parametrize(
    ("kind", "term", "ratio"),
    [
        (
            CorporateActionKind.SPLIT,
            SplitTerm(post_event_shares_per_pre_event_share=Decimal("2")),
            Decimal("2"),
        ),
        (
            CorporateActionKind.CONSOLIDATION,
            ConsolidationTerm(post_event_shares_per_pre_event_share=Decimal("0.5")),
            Decimal("0.5"),
        ),
    ],
)
def test_split_and_consolidation_preserve_raw_conversion_ratio(
    kind: CorporateActionKind,
    term: SplitTerm | ConsolidationTerm,
    ratio: Decimal,
) -> None:
    action = _action(
        source_action_id=f"{kind.value}-1",
        action_kind=kind,
        terms=(term,),
        schedule=CorporateActionSchedule(
            entitlement_record_date=RECORD_DATE,
            ex_entitlement_date=EX_DATE,
            conversion_effective_date=EX_DATE,
        ),
    )

    assert action.terms[0].post_event_shares_per_pre_event_share == ratio  # type: ignore[union-attr]


def test_uniform_basis_and_no_exclusions_are_closed_literals() -> None:
    values = _action().model_dump()
    values["entitlement_exclusions"] = "repurchased_shares"

    with pytest.raises(pydantic.ValidationError, match="none"):
        CorporateActionRecord(**values)


def test_term_order_and_kind_mismatch_fail_closed() -> None:
    with pytest.raises(pydantic.ValidationError, match="canonical term_type order"):
        _action(
            terms=(
                StockDividendTerm(shares_per_existing_share=Decimal("0.1")),
                CashDividendTerm(gross_cash_per_share_cny=Decimal("0.1")),
            )
        )
    with pytest.raises(pydantic.ValidationError, match="rights_issue requires"):
        _action(action_kind=CorporateActionKind.RIGHTS_ISSUE)


def test_schedule_rejects_impossible_date_order() -> None:
    with pytest.raises(pydantic.ValidationError, match="cash_payment_date cannot precede"):
        CorporateActionSchedule(
            entitlement_record_date=RECORD_DATE,
            ex_entitlement_date=EX_DATE,
            cash_payment_date=EX_DATE - timedelta(days=1),
        )


def test_implementation_snapshot_requires_complete_source_schedule() -> None:
    with pytest.raises(pydantic.ValidationError, match="lacks source-declared schedule"):
        _action(schedule=CorporateActionSchedule())


def test_incomplete_proposal_is_valid_but_quality_is_amber() -> None:
    proposed = _action(
        lifecycle_status=CorporateActionLifecycleStatus.PROPOSED,
        schedule=CorporateActionSchedule(),
    )

    report = validate_corporate_action_history((proposed,))

    assert report.status is QualityStatus.AMBER
    assert [issue.code for issue in report.issues] == [
        "corporate_action.incomplete_source_schedule"
    ]


def test_empty_supplied_scope_is_explicit_amber_not_fabricated_data() -> None:
    report = validate_corporate_action_history(())

    assert report.status is QualityStatus.AMBER
    assert report.row_count == 0
    assert report.issues[0].code == "corporate_action.empty_dataset"


def test_source_date_uses_shanghai_end_of_day_and_next_day_availability() -> None:
    shanghai = ZoneInfo("Asia/Shanghai")
    announced = datetime(2025, 4, 1, 23, 59, 59, 999999, tzinfo=shanghai)
    available = datetime(2025, 4, 2, 0, 0, tzinfo=shanghai)

    action = _action(
        announced_at=announced,
        available_at=available,
        announcement_time_basis=AnnouncementTimeBasis.SOURCE_DATE_END_OF_DAY,
    )

    assert action.announced_at == announced.astimezone(UTC)
    assert action.pit.available_at == available.astimezone(UTC)


def test_source_date_cannot_be_made_available_early() -> None:
    shanghai = ZoneInfo("Asia/Shanghai")
    announced = datetime(2025, 4, 1, 23, 59, 59, 999999, tzinfo=shanghai)

    with pytest.raises(pydantic.ValidationError, match="next Asia/Shanghai day"):
        _action(
            announced_at=announced,
            available_at=announced,
            announcement_time_basis=AnnouncementTimeBasis.SOURCE_DATE_END_OF_DAY,
        )


def test_announcement_and_pit_event_must_be_identical() -> None:
    action = _action()
    bad_pit = action.pit.model_copy(
        update={"event_time": action.announced_at - timedelta(seconds=1)}
    )

    with pytest.raises(pydantic.ValidationError, match=r"pit\.event_time"):
        CorporateActionRecord(**(action.model_dump(exclude={"pit"}) | {"pit": bad_pit}))


def test_complete_contiguous_source_backed_revision_chain_is_green() -> None:
    original = _action()
    revised = _action(sequence=1)

    report = validate_corporate_action_history((revised, original))

    assert report.status is QualityStatus.GREEN
    assert report.row_count == 2


def test_terms_correction_preserves_lifecycle_status() -> None:
    original = _action()
    revised = _action(
        sequence=1,
        revision_kind=CorporateActionRevisionKind.TERMS_CORRECTION,
        terms=(CashDividendTerm(gross_cash_per_share_cny=Decimal("0.11")),),
    )

    assert validate_corporate_action_history((original, revised)).status is QualityStatus.GREEN


def test_terms_correction_cannot_smuggle_a_lifecycle_change() -> None:
    original = _action(lifecycle_status=CorporateActionLifecycleStatus.APPROVED)
    revised = _action(
        sequence=1,
        lifecycle_status=CorporateActionLifecycleStatus.IMPLEMENTATION_ANNOUNCED,
        revision_kind=CorporateActionRevisionKind.TERMS_CORRECTION,
    )

    report = validate_corporate_action_history((original, revised))

    assert "corporate_action.terms_correction_changed_lifecycle" in {
        issue.code for issue in report.issues
    }


def test_status_update_moves_only_forward_through_active_lifecycle() -> None:
    approved = _action(lifecycle_status=CorporateActionLifecycleStatus.APPROVED)
    implementation = _action(
        sequence=1,
        lifecycle_status=CorporateActionLifecycleStatus.IMPLEMENTATION_ANNOUNCED,
        revision_kind=CorporateActionRevisionKind.STATUS_UPDATE,
    )

    assert (
        validate_corporate_action_history((approved, implementation)).status
        is QualityStatus.GREEN
    )


@pytest.mark.parametrize(
    "next_status",
    [
        CorporateActionLifecycleStatus.IMPLEMENTATION_ANNOUNCED,
        CorporateActionLifecycleStatus.APPROVED,
        CorporateActionLifecycleStatus.PROPOSED,
    ],
)
def test_status_update_cannot_stall_or_regress(
    next_status: CorporateActionLifecycleStatus,
) -> None:
    original = _action()
    revised = _action(
        sequence=1,
        lifecycle_status=next_status,
        revision_kind=CorporateActionRevisionKind.STATUS_UPDATE,
    )

    report = validate_corporate_action_history((original, revised))

    assert "corporate_action.status_update_not_forward" in {
        issue.code for issue in report.issues
    }


def test_completed_action_cannot_regress_to_proposed() -> None:
    completed = _action(lifecycle_status=CorporateActionLifecycleStatus.COMPLETED)
    proposed = _action(
        sequence=1,
        lifecycle_status=CorporateActionLifecycleStatus.PROPOSED,
        revision_kind=CorporateActionRevisionKind.STATUS_UPDATE,
    )

    report = validate_corporate_action_history((completed, proposed))

    assert "corporate_action.status_update_not_forward" in {
        issue.code for issue in report.issues
    }


def test_duplicate_revision_and_sequence_fail_quality() -> None:
    original = _action()
    duplicate_id = original.model_copy()
    duplicate_sequence = _action(sequence=0, revision_id="another-revision")

    duplicate_key_report = validate_corporate_action_history((original, duplicate_id))
    duplicate_sequence_report = validate_corporate_action_history(
        (original, duplicate_sequence)
    )

    assert duplicate_key_report.status is QualityStatus.RED
    assert "corporate_action.duplicate_primary_key" in {
        issue.code for issue in duplicate_key_report.issues
    }
    assert "corporate_action.duplicate_revision_sequence" in {
        issue.code for issue in duplicate_sequence_report.issues
    }


@pytest.mark.parametrize(
    ("mutator", "expected_code"),
    [
        (
            lambda original, revised: (original, revised.model_copy(update={"revision_sequence": 2})),
            "corporate_action.noncontiguous_revision_sequence",
        ),
        (
            lambda original, revised: (
                original,
                revised.model_copy(update={"supersedes_revision_id": "wrong"}),
            ),
            "corporate_action.invalid_supersedes_chain",
        ),
        (
            lambda original, _revised: (
                original,
                _action(
                    sequence=1,
                    announced_at=original.announced_at - timedelta(days=1),
                ),
            ),
            "corporate_action.announcement_time_regression",
        ),
    ],
)
def test_broken_revision_chain_fails_closed(mutator: Any, expected_code: str) -> None:
    records = mutator(_action(), _action(sequence=1))
    report = validate_corporate_action_history(records)

    assert report.status is QualityStatus.RED
    assert expected_code in {issue.code for issue in report.issues}


def test_availability_must_not_regress_across_revisions() -> None:
    original = _action(available_at=ANNOUNCED + timedelta(days=9))
    revised_announcement = ANNOUNCED + timedelta(days=1)
    revised = _action(
        sequence=1,
        announced_at=revised_announcement,
        available_at=revised_announcement + timedelta(hours=1),
    )

    report = validate_corporate_action_history((original, revised))

    assert "corporate_action.availability_time_regression" in {
        issue.code for issue in report.issues
    }


def test_distinct_action_chains_may_have_different_providers() -> None:
    first = _action()
    other = _action(
        source_action_id="source-action-2",
        provider="other",
        schedule=CorporateActionSchedule(
            entitlement_record_date=RECORD_DATE + timedelta(days=10),
            ex_entitlement_date=EX_DATE + timedelta(days=10),
            cash_payment_date=PAYMENT_DATE + timedelta(days=10),
        ),
    )

    report = validate_corporate_action_history((first, other))

    assert report.status is QualityStatus.GREEN
    assert first.source_document_id == other.source_document_id
    assert len(
        corporate_actions_at((first, other), ANNOUNCED + timedelta(hours=2))
    ) == 2


def test_one_document_may_support_multiple_actions_at_the_same_source_clock() -> None:
    first = _action()
    second = _action(
        source_action_id="source-action-2",
        schedule=CorporateActionSchedule(
            entitlement_record_date=RECORD_DATE + timedelta(days=10),
            ex_entitlement_date=EX_DATE + timedelta(days=10),
            cash_payment_date=PAYMENT_DATE + timedelta(days=10),
        ),
    )

    assert first.source_document_id == second.source_document_id
    assert first.announced_at == second.announced_at
    assert first.announcement_time_basis is second.announcement_time_basis
    assert (
        validate_corporate_action_history((first, second)).status
        is QualityStatus.GREEN
    )


def test_one_action_revision_chain_cannot_change_provider() -> None:
    revised = _action(sequence=1, provider="other")

    report = validate_corporate_action_history((_action(), revised))

    assert report.status is QualityStatus.RED
    assert "corporate_action.action_provider_drift" in {
        issue.code for issue in report.issues
    }


def test_distinct_action_chains_may_have_different_source_authorities() -> None:
    other = _action(
        source_action_id="source-action-2",
        revision_id="sse-revision-0",
        source_authority=CorporateActionSourceAuthority.SSE,
        source_document_id="sse:fixture-document:sse-revision-0",
        source_document_reference="sse://corporate-action/sse-revision-0",
        schedule=CorporateActionSchedule(
            entitlement_record_date=RECORD_DATE + timedelta(days=10),
            ex_entitlement_date=EX_DATE + timedelta(days=10),
            cash_payment_date=PAYMENT_DATE + timedelta(days=10),
        ),
    )

    assert validate_corporate_action_history((_action(), other)).status is QualityStatus.GREEN


def test_one_action_revision_chain_cannot_change_source_authority() -> None:
    revised = _action(
        sequence=1,
        source_authority=CorporateActionSourceAuthority.SSE,
        source_document_id="sse:fixture-document:revision-1",
        source_document_reference="sse://corporate-action/revision-1",
    )

    report = validate_corporate_action_history((_action(), revised))

    assert "corporate_action.action_authority_drift" in {
        issue.code for issue in report.issues
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_document_sha256", "b" * 64),
        ("source_document_media_type", "text/html"),
        ("source_document_byte_size", 99_999),
        ("source_document_reference", "cninfo://corporate-action/other-reference"),
    ],
)
def test_one_source_document_id_cannot_have_conflicting_byte_evidence(
    field: str,
    value: object,
) -> None:
    values = _action(source_action_id="source-action-2").model_dump()
    values[field] = value
    conflicting = CorporateActionRecord.model_validate(values)

    report = validate_corporate_action_history((_action(), conflicting))

    assert "corporate_action.source_document_id_conflict" in {
        issue.code for issue in report.issues
    }


def test_one_source_document_id_cannot_change_announcement_timestamp() -> None:
    conflicting = _action(
        source_action_id="source-action-2",
        announced_at=ANNOUNCED + timedelta(seconds=1),
    )

    report = validate_corporate_action_history((_action(), conflicting))

    assert "corporate_action.source_document_id_conflict" in {
        issue.code for issue in report.issues
    }


def test_one_source_reference_cannot_change_document_identity() -> None:
    conflicting = _action(
        source_action_id="source-action-2",
        source_document_id="cninfo:fixture-document:alias",
    )

    report = validate_corporate_action_history((_action(), conflicting))

    assert "corporate_action.source_document_reference_conflict" in {
        issue.code for issue in report.issues
    }


def test_one_source_document_cannot_claim_two_announcement_time_bases() -> None:
    shanghai = ZoneInfo("Asia/Shanghai")
    announced = datetime(2025, 4, 1, 23, 59, 59, 999999, tzinfo=shanghai)
    available = datetime(2025, 4, 2, 0, 0, tzinfo=shanghai)
    date_only = _action(
        announced_at=announced,
        available_at=available,
        announcement_time_basis=AnnouncementTimeBasis.SOURCE_DATE_END_OF_DAY,
    )
    timestamped = _action(
        source_action_id="source-action-2",
        announced_at=announced,
        available_at=available,
        announcement_time_basis=AnnouncementTimeBasis.SOURCE_TIMESTAMP,
    )

    report = validate_corporate_action_history((date_only, timestamped))
    issue_codes = {issue.code for issue in report.issues}

    assert "corporate_action.source_document_id_conflict" in issue_codes
    assert "corporate_action.source_document_reference_conflict" in issue_codes


def test_one_document_cannot_be_reused_as_a_later_revision() -> None:
    original = _action()
    revised = _action(
        sequence=1,
        source_document_id=original.source_document_id,
        source_document_reference=original.source_document_reference,
        source_document_sha256=original.source_document_sha256,
        source_document_hash_basis=original.source_document_hash_basis,
        source_document_media_type=original.source_document_media_type,
        source_document_byte_size=original.source_document_byte_size,
    )

    report = validate_corporate_action_history((original, revised))
    issue_codes = {issue.code for issue in report.issues}

    assert report.status is QualityStatus.RED
    assert "corporate_action.reused_revision_source_document_id" in issue_codes
    assert "corporate_action.source_document_id_conflict" in issue_codes
    assert "corporate_action.source_document_reference_conflict" in issue_codes


def test_missing_source_lineage_is_reported() -> None:
    action = _action()
    missing = action.model_copy(
        update={
            "pit": action.pit.model_copy(
                update={"available_at": None, "source_record_id": None, "revision_id": None}
            )
        }
    )

    report = validate_corporate_action_history((missing,))

    assert report.status is QualityStatus.RED
    assert {issue.code for issue in report.issues} >= {
        "corporate_action.missing_available_at",
        "corporate_action.missing_source_record_id",
        "corporate_action.missing_revision_id",
    }


@pytest.mark.parametrize(
    ("tamper", "detail_code"),
    [
        (
            lambda action: action.model_copy(update={"action_kind": "rights_issue"}),
            None,
        ),
        (
            lambda action: action.model_copy(
                update={
                    "pit": action.pit.model_copy(
                        update={"event_time": action.announced_at - timedelta(days=1)}
                    )
                }
            ),
            "corporate_action.announcement_pit_clock_mismatch",
        ),
        (
            lambda action: action.model_copy(
                update={"announced_at": action.announced_at - timedelta(days=1)}
            ),
            "corporate_action.announcement_pit_clock_mismatch",
        ),
    ],
    ids=("enum", "pit", "announced_at"),
)
def test_history_defensively_revalidates_model_copy_tampering(
    tamper: Any,
    detail_code: str | None,
) -> None:
    forged = tamper(_action())

    report = validate_corporate_action_history((forged,))

    assert report.status is QualityStatus.RED
    assert "corporate_action.invalid_record" in {issue.code for issue in report.issues}
    if detail_code is not None:
        assert detail_code in {issue.code for issue in report.issues}
    with pytest.raises(DataQualityError, match=r"corporate_action\.invalid_record"):
        corporate_actions_at((forged,), ANNOUNCED + timedelta(days=30))


def test_reinstatement_requires_an_immediately_prior_cancellation() -> None:
    invalid = _action(
        sequence=1,
        revision_kind=CorporateActionRevisionKind.REINSTATEMENT,
    )

    report = validate_corporate_action_history((_action(), invalid))

    assert "corporate_action.invalid_reinstatement" in {
        issue.code for issue in report.issues
    }


def test_transition_out_of_cancelled_requires_source_declared_reinstatement() -> None:
    cancelled = _action(
        sequence=1,
        lifecycle_status=CorporateActionLifecycleStatus.CANCELLED,
        revision_kind=CorporateActionRevisionKind.CANCELLATION,
        terms=(),
        schedule=CorporateActionSchedule(),
    )
    undeclared = _action(
        sequence=2,
        revision_kind=CorporateActionRevisionKind.TERMS_CORRECTION,
    )

    report = validate_corporate_action_history((_action(), cancelled, undeclared))

    assert "corporate_action.reinstatement_not_declared" in {
        issue.code for issue in report.issues
    }


def test_source_backed_reinstatement_is_the_only_valid_exit_from_cancelled() -> None:
    cancelled = _action(
        sequence=1,
        lifecycle_status=CorporateActionLifecycleStatus.CANCELLED,
        revision_kind=CorporateActionRevisionKind.CANCELLATION,
        terms=(),
        schedule=CorporateActionSchedule(),
    )
    reinstated = _action(
        sequence=2,
        lifecycle_status=CorporateActionLifecycleStatus.APPROVED,
        revision_kind=CorporateActionRevisionKind.REINSTATEMENT,
    )

    report = validate_corporate_action_history((_action(), cancelled, reinstated))

    assert report.status is QualityStatus.GREEN


def test_resolver_switches_complete_snapshot_only_at_revision_availability() -> None:
    original = _action()
    revised = _action(
        sequence=1,
        terms=(CashDividendTerm(gross_cash_per_share_cny=Decimal("0.20")),),
        schedule=CorporateActionSchedule(
            entitlement_record_date=RECORD_DATE + timedelta(days=1),
            ex_entitlement_date=EX_DATE + timedelta(days=1),
            cash_payment_date=PAYMENT_DATE + timedelta(days=1),
        ),
    )
    at_revision = revised.pit.available_at
    assert at_revision is not None
    before_revision = at_revision - timedelta(microseconds=1)

    before = corporate_actions_at((revised, original), before_revision)
    after = corporate_actions_at((original, revised), at_revision)

    assert before == (original,)
    assert after == (revised,)
    assert before[0].terms[0].gross_cash_per_share_cny == Decimal("0.10")  # type: ignore[union-attr]
    assert before[0].schedule.entitlement_record_date == RECORD_DATE
    assert after[0].terms[0].gross_cash_per_share_cny == Decimal("0.20")  # type: ignore[union-attr]
    assert after[0].schedule.entitlement_record_date == RECORD_DATE + timedelta(days=1)


def test_resolver_returns_cancellation_and_never_falls_back_to_old_terms() -> None:
    original = _action()
    cancelled = _action(
        sequence=1,
        lifecycle_status=CorporateActionLifecycleStatus.CANCELLED,
        revision_kind=CorporateActionRevisionKind.CANCELLATION,
        terms=(),
        schedule=CorporateActionSchedule(),
    )
    cutoff = cancelled.pit.available_at
    assert cutoff is not None

    selected = corporate_actions_at((original, cancelled), cutoff)

    assert selected == (cancelled,)
    assert selected[0].lifecycle_status is CorporateActionLifecycleStatus.CANCELLED
    assert selected[0].terms == ()


def test_future_only_action_is_not_visible() -> None:
    action = _action()

    assert corporate_actions_at((action,), ANNOUNCED - timedelta(seconds=1)) == ()


def test_symbol_filter_is_exact_and_deterministic() -> None:
    shenzhen = _action(symbol="000001.SZ", source_action_id="source-action-sz")

    selected = corporate_actions_at(
        (shenzhen, _action()),
        ANNOUNCED + timedelta(hours=2),
        symbols=("000001.SZ",),
    )

    assert selected == (shenzhen,)
    with pytest.raises(ValueError, match="unique"):
        corporate_actions_at((shenzhen,), ANNOUNCED, symbols=("000001.SZ", "000001.SZ"))


def test_naive_decision_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        corporate_actions_at((_action(),), datetime(2025, 4, 2))


def test_conflicting_visible_actions_fail_instead_of_being_mixed() -> None:
    duplicate_economic_slot = _action(
        source_action_id="source-action-2",
        provider="other",
    )

    with pytest.raises(DataQualityError) as exc_info:
        corporate_actions_at(
            (_action(), duplicate_economic_slot),
            ANNOUNCED + timedelta(hours=2),
        )

    assert "corporate_action.conflicting_visible_actions" in str(exc_info.value)


def test_future_conflict_does_not_leak_before_its_availability() -> None:
    future = _action(
        source_action_id="source-action-2",
        revision_id="future-action-revision-0",
        announced_at=ANNOUNCED + timedelta(days=10),
    )

    selected = corporate_actions_at((_action(), future), ANNOUNCED + timedelta(hours=2))

    assert selected == (_action(),)


def test_cancelled_action_does_not_conflict_with_live_source_state() -> None:
    cancelled = _action(
        source_action_id="source-action-2",
        lifecycle_status=CorporateActionLifecycleStatus.CANCELLED,
        revision_sequence=1,
        revision_id="cancelled-1",
        revision_kind=CorporateActionRevisionKind.CANCELLATION,
        supersedes_revision_id="cancelled-0",
        announced_at=ANNOUNCED + timedelta(days=1),
        terms=(),
        schedule=CorporateActionSchedule(),
        pit=_pit(ANNOUNCED + timedelta(days=1), "cancelled-1"),
    )
    cancelled_original = _action(
        source_action_id="source-action-2",
        revision_id="cancelled-0",
    )
    cutoff = cancelled.pit.available_at
    assert cutoff is not None

    selected = corporate_actions_at((_action(), cancelled_original, cancelled), cutoff)

    assert {record.source_action_id for record in selected} == {
        "source-action-1",
        "source-action-2",
    }
    assert next(
        record for record in selected if record.source_action_id == "source-action-2"
    ).lifecycle_status is CorporateActionLifecycleStatus.CANCELLED


def test_resolver_result_contains_source_state_not_adjustment_or_portfolio_output() -> None:
    selected = corporate_actions_at((_rights_action(),), ANNOUNCED + timedelta(hours=2))
    serialized = selected[0].model_dump()

    assert serialized["adjustment_factor_treatment"] == "not_computed"
    assert "adjustment_factor" not in serialized
    assert "net_cash" not in serialized
    assert "position_quantity" not in serialized
