from __future__ import annotations

import copy
import hashlib
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.corporate_actions import (
    CashDividendTerm,
    CorporateActionLifecycleStatus,
    CorporateActionRecord,
    CorporateActionRevisionKind,
    CorporateActionSchedule,
    StockDividendTerm,
    corporate_actions_at,
    validate_corporate_action_history,
)
from ashare_decision_engine.data.qualified_cash_actions import (
    PAYMENT_SCHEDULE_BASIS,
    QUALIFIED_CASH_SCHEMA_VERSION,
    CashPayeeScope,
    CashPaymentChannel,
    CashPaymentDateBasis,
    QualifiedCashActionRecord,
    QualifiedCashPayment,
    QualifiedCashSchedule,
    qualified_cash_actions_at,
    validate_qualified_cash_history,
)
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus
from ashare_decision_engine.orchestration.contracts import canonical_model_bytes
from ashare_decision_engine.storage.corporate_actions import load_corporate_action_history
from ashare_decision_engine.storage.manifest import ManifestIntegrityError
from ashare_decision_engine.storage.qualified_cash_actions import (
    QUALIFIED_CASH_ACTION_HISTORY_SPEC,
    load_qualified_cash_history,
    publish_qualified_cash_history,
    qualified_cash_from_storage_row,
)
from ashare_decision_engine.storage.silver import (
    CORPORATE_ACTION_HISTORY_SPEC,
    SilverStorageError,
    publish_reference_dataset,
)
from test_corporate_actions import EX_DATE, PAYMENT_DATE, RECORD_DATE, _action
from test_event_storage import _context as _event_context
from test_event_storage import _layout


def _context(**overrides):
    values = {"providers": ("fixture",), "run_ids": ("run-revision-0", "run-revision-1")}
    values.update(overrides)
    return _event_context(**values)


def _payment(*, direct=False, known=False, names=("Synthetic Direct Holder",)):
    return QualifiedCashPayment(
        channel=CashPaymentChannel.ISSUER_DIRECT
        if direct
        else CashPaymentChannel.CENTRAL_DEPOSITORY,
        payee_scope=CashPayeeScope.NAMED_ONLY if direct else CashPayeeScope.ALL_EXCEPT_NAMED,
        named_holders=names,
        payment_date=None if direct and not known else PAYMENT_DATE,
        date_basis=CashPaymentDateBasis.NOT_STATED
        if direct and not known
        else CashPaymentDateBasis.SOURCE_DECLARED,
    )


def _schedule(*, uniform=False, direct_known=False):
    channels = (
        (
            QualifiedCashPayment(
                channel=CashPaymentChannel.CENTRAL_DEPOSITORY,
                payee_scope=CashPayeeScope.ALL_ENTITLED,
                payment_date=PAYMENT_DATE,
                date_basis=CashPaymentDateBasis.SOURCE_DECLARED,
            ),
        )
        if uniform
        else (_payment(), _payment(direct=True, known=direct_known))
    )
    return QualifiedCashSchedule(
        entitlement_record_date=RECORD_DATE,
        ex_entitlement_date=EX_DATE,
        payment_schedule_basis=PAYMENT_SCHEDULE_BASIS,
        cash_payment_channels=channels,
    )


def _qualified(*, sequence=0, uniform=False, direct_known=False, **changes):
    values = _action(sequence=sequence).model_dump(mode="python")
    values.update(
        schema_version=QUALIFIED_CASH_SCHEMA_VERSION,
        schedule=_schedule(uniform=uniform, direct_known=direct_known),
    )
    values.update(changes)
    return QualifiedCashActionRecord.model_validate(values)


def test_v1_canonical_bytes_arrow_contract_and_strict_date_requirement_are_unchanged():
    assert (
        hashlib.sha256(canonical_model_bytes(_action())).hexdigest()
        == "9a4bd295cb61392eb4c5575490a36cfa4720866a82ac6ed054b29d4e861513e6"
    )
    assert (
        CORPORATE_ACTION_HISTORY_SPEC.schema_fingerprint
        == "46a2eea2d90a0aa69a4d4308b9420583967e1c448cad26d5416dd147e9486bc5"
    )
    values = _action().model_dump(mode="python")
    values["schedule"] = CorporateActionSchedule(
        entitlement_record_date=RECORD_DATE, ex_entitlement_date=EX_DATE
    )
    with pytest.raises(ValidationError, match="cash_payment_date"):
        CorporateActionRecord.model_validate(values)
    assert validate_corporate_action_history((_qualified(),)).has_errors
    with pytest.raises(DataQualityError):
        corporate_actions_at((_qualified(),), _action().pit.observed_at)


def test_unknown_issuer_date_is_preserved_without_lifecycle_or_settlement_inference():
    record = _qualified()
    assert record.lifecycle_status is CorporateActionLifecycleStatus.IMPLEMENTATION_ANNOUNCED
    assert record.schedule.cash_payment_date is None
    assert record.schedule.attested_uniform_payment_date is None
    assert record.schedule.cash_payment_channels[1].payment_date is None
    report = validate_qualified_cash_history((record,))
    assert report.status is QualityStatus.AMBER
    assert [i.code for i in report.issues] == ["corporate_action.unstated_issuer_payment_date"]
    assert qualified_cash_actions_at((record,), record.pit.observed_at + timedelta(days=800)) == (
        record,
    )
    with pytest.raises(ValidationError, match="completed_channel_payment_dates"):
        _qualified(lifecycle_status=CorporateActionLifecycleStatus.COMPLETED)


@pytest.mark.parametrize("uniform", [True, False])
def test_uniform_date_requires_all_channels_to_explicitly_declare_the_same_date(uniform):
    record = _qualified(
        uniform=uniform,
        direct_known=True,
        lifecycle_status=CorporateActionLifecycleStatus.COMPLETED,
    )
    assert record.schedule.attested_uniform_payment_date == PAYMENT_DATE
    assert record.schedule.cash_payment_date is None
    assert validate_qualified_cash_history((record,)).status is QualityStatus.GREEN


@pytest.mark.parametrize(
    "change",
    [
        "declared_without_date",
        "unknown_with_date",
        "unknown_depository",
        "direct_all",
        "depository_named",
        "empty_names",
        "duplicate_names",
        "unsorted_names",
        "blank_name",
        "control_name",
        "complement_mismatch",
        "wrong_order",
        "duplicate_channels",
        "single_complement",
        "legacy_date",
        "before_ex",
        "string_date",
        "list_names",
        "extra_field",
        "missing_scope_basis",
    ],
)
def test_invalid_or_incomplete_channel_evidence_is_rejected(change):
    value = _schedule().model_dump(mode="python")
    channels = [dict(c) for c in value["cash_payment_channels"]]
    if change == "declared_without_date":
        channels[0]["payment_date"] = None
    elif change == "unknown_with_date":
        channels[1]["payment_date"] = PAYMENT_DATE
    elif change == "unknown_depository":
        channels[0].update(payment_date=None, date_basis=CashPaymentDateBasis.NOT_STATED)
    elif change == "direct_all":
        channels[1].update(payee_scope=CashPayeeScope.ALL_ENTITLED, named_holders=())
    elif change == "depository_named":
        channels[0]["payee_scope"] = CashPayeeScope.NAMED_ONLY
    elif change == "empty_names":
        channels[1]["named_holders"] = ()
    elif change == "duplicate_names":
        channels[1]["named_holders"] *= 2
    elif change == "unsorted_names":
        channels[1]["named_holders"] = ("Z holder", "A holder")
    elif change == "blank_name":
        channels[1]["named_holders"] = (" holder ",)
    elif change == "control_name":
        channels[1]["named_holders"] = ("holder\nname",)
    elif change == "complement_mismatch":
        channels[1]["named_holders"] = ("Another Holder",)
    elif change == "wrong_order":
        channels.reverse()
    elif change == "duplicate_channels":
        channels = [channels[0], channels[0]]
    elif change == "single_complement":
        channels = channels[:1]
    elif change == "legacy_date":
        value["cash_payment_date"] = PAYMENT_DATE
    elif change == "before_ex":
        channels[0]["payment_date"] = EX_DATE - timedelta(days=1)
    elif change == "string_date":
        channels[0]["payment_date"] = str(PAYMENT_DATE)
    elif change == "list_names":
        channels[1]["named_holders"] = list(channels[1]["named_holders"])
    elif change == "extra_field":
        channels[0]["estimated_date"] = PAYMENT_DATE
    else:
        value.pop("payment_schedule_basis")
    value["cash_payment_channels"] = tuple(channels)
    with pytest.raises(ValidationError):
        QualifiedCashSchedule.model_validate(value)


def test_pit_revision_selection_is_atomic_and_future_terms_are_never_copied():
    original = _qualified()
    revised = _qualified(
        sequence=1,
        direct_known=True,
        terms=(CashDividendTerm(gross_cash_per_share_cny=Decimal("0.20")),),
    )
    assert (
        qualified_cash_actions_at(
            (revised, original), original.pit.available_at - timedelta(microseconds=1)
        )
        == ()
    )
    assert qualified_cash_actions_at((revised, original), original.pit.available_at) == (original,)
    assert qualified_cash_actions_at((original, revised), revised.pit.available_at) == (revised,)
    assert validate_qualified_cash_history((original, revised)).status is QualityStatus.GREEN
    assert original.terms[0].gross_cash_per_share_cny == Decimal("0.10")
    assert original.schedule.cash_payment_channels[1].payment_date is None
    with pytest.raises(ValueError, match="timezone-aware"):
        qualified_cash_actions_at((original,), original.pit.available_at.replace(tzinfo=None))


@pytest.mark.parametrize(
    "change",
    ["gap", "supersedes", "provider", "document", "availability", "forged", "v1", "duplicate"],
)
def test_revision_and_reconstructed_object_integrity_remain_strict(change):
    original, revised = _qualified(), _qualified(sequence=1)
    if change == "gap":
        revised = revised.model_copy(update={"revision_sequence": 3})
    elif change == "supersedes":
        revised = revised.model_copy(update={"supersedes_revision_id": "unknown"})
    elif change == "provider":
        revised = revised.model_copy(
            update={"pit": revised.pit.model_copy(update={"provider": "other"})}
        )
    elif change == "document":
        revised = revised.model_copy(update={"source_document_id": original.source_document_id})
    elif change == "availability":
        revised = revised.model_copy(
            update={"pit": revised.pit.model_copy(update={"available_at": original.announced_at})}
        )
    elif change == "forged":
        revised = revised.model_copy(
            update={"schedule": revised.schedule.model_copy(update={"cash_payment_channels": ()})}
        )
    elif change == "v1":
        revised = _action(sequence=1)
    else:
        revised = original
    assert validate_qualified_cash_history((original, revised)).has_errors
    with pytest.raises(DataQualityError):
        qualified_cash_actions_at(
            (original, revised), original.pit.observed_at + timedelta(days=800)
        )


def test_cash_only_terms_and_frozen_nested_models():
    with pytest.raises(ValidationError):
        _qualified(terms=(StockDividendTerm(shares_per_existing_share=Decimal("1")),))
    forged = _qualified(terms=(CashDividendTerm.model_construct(gross_cash_per_share_cny=0.1),))
    assert validate_qualified_cash_history((forged,)).has_errors
    record = _qualified()
    with pytest.raises(ValidationError):
        record.schedule.cash_payment_channels[1].payment_date = PAYMENT_DATE


@pytest.mark.parametrize(
    "status", [CorporateActionLifecycleStatus.PROPOSED, CorporateActionLifecycleStatus.APPROVED]
)
def test_pre_implementation_missing_schedule_is_explicit_and_does_not_pass_implemented_contract(
    status,
):
    empty = QualifiedCashSchedule(payment_schedule_basis=PAYMENT_SCHEDULE_BASIS)
    record = _qualified(schedule=empty, lifecycle_status=status)
    report = validate_qualified_cash_history((record,))
    assert report.status is QualityStatus.AMBER
    assert [i.code for i in report.issues] == ["corporate_action.incomplete_source_schedule"]
    with pytest.raises(ValidationError, match="cash_payment_channels"):
        _qualified(schedule=empty)


def test_different_explicit_channel_dates_never_collapse_to_one_payment_date():
    value = _schedule(direct_known=True).model_dump(mode="python")
    value["cash_payment_channels"][1]["payment_date"] = PAYMENT_DATE + timedelta(days=3)
    schedule = QualifiedCashSchedule.model_validate(value)
    record = _qualified(
        schedule=schedule, lifecycle_status=CorporateActionLifecycleStatus.COMPLETED
    )
    assert schedule.attested_uniform_payment_date is None
    assert validate_qualified_cash_history((record,)).status is QualityStatus.GREEN


def test_cancelled_snapshot_and_conflicting_visible_actions_keep_existing_semantics():
    original = _qualified()
    cancelled = _qualified(
        sequence=1,
        lifecycle_status=CorporateActionLifecycleStatus.CANCELLED,
        revision_kind=CorporateActionRevisionKind.CANCELLATION,
    )
    assert validate_qualified_cash_history((original, cancelled)).status is QualityStatus.GREEN
    assert qualified_cash_actions_at((original, cancelled), cancelled.pit.observed_at) == (
        cancelled,
    )
    other = _qualified(source_action_id="different-economic-action")
    with pytest.raises(DataQualityError):
        qualified_cash_actions_at((original, other), original.pit.observed_at)


def test_separate_immutable_parquet_round_trip_and_old_epoch_rejection(tmp_path):
    records = (_qualified(), _qualified(sequence=1, direct_known=True))
    layout = _layout(tmp_path)
    first = publish_qualified_cash_history(layout=layout, records=records, context=_context())
    second = publish_qualified_cash_history(
        layout=layout, records=tuple(reversed(records)), context=_context()
    )
    assert first.created and not second.created
    assert (
        load_qualified_cash_history(
            first.manifest_path, expected_manifest_sha256=first.manifest_sha256
        )
        == records
    )
    assert pq.read_schema(first.parquet_path).equals(
        QUALIFIED_CASH_ACTION_HISTORY_SPEC.arrow_schema, check_metadata=True
    )
    assert first.manifest.schema_version == QUALIFIED_CASH_SCHEMA_VERSION
    with pytest.raises(ManifestIntegrityError, match="requested dataset spec"):
        load_corporate_action_history(
            first.manifest_path, expected_manifest_sha256=first.manifest_sha256
        )
    with pytest.raises(ValueError, match="explicit lower-case"):
        load_qualified_cash_history(first.manifest_path, expected_manifest_sha256="")


@pytest.mark.parametrize(
    "change",
    ["unknown_with_date", "mismatched_holder", "legacy_date", "extra_channel", "noncash_field"],
)
def test_hash_valid_but_domain_invalid_arrow_values_fail_reconstruction(change):
    row = copy.deepcopy(_qualified().model_dump(mode="python"))
    row["schedule"] = dict(row["schedule"])
    channels = [dict(c) for c in row["schedule"]["cash_payment_channels"]]
    if change == "unknown_with_date":
        channels[1]["payment_date"] = PAYMENT_DATE
    elif change == "mismatched_holder":
        channels[1]["named_holders"] = ("Different Holder",)
    elif change == "legacy_date":
        row["schedule"]["cash_payment_date"] = PAYMENT_DATE
    elif change == "extra_channel":
        channels.append(channels[1])
    else:
        row["terms"][0]["shares_per_existing_share"] = Decimal("1")
    row["schedule"]["cash_payment_channels"] = channels
    with pytest.raises((ValidationError, ValueError)):
        qualified_cash_from_storage_row(row)


def test_parquet_bytes_tamper_and_overscale_amount_cannot_be_replayed(tmp_path):
    layout = _layout(tmp_path)
    record = _qualified()
    published = publish_qualified_cash_history(layout=layout, records=(record,), context=_context())
    published.parquet_path.write_bytes(published.parquet_path.read_bytes() + b"changed")
    with pytest.raises(ManifestIntegrityError, match="size mismatch"):
        load_qualified_cash_history(
            published.manifest_path, expected_manifest_sha256=published.manifest_sha256
        )
    precise = _qualified(
        terms=(CashDividendTerm(gross_cash_per_share_cny=Decimal("0.1234567890123456789")),)
    )
    with pytest.raises(SilverStorageError):
        publish_qualified_cash_history(
            layout=_layout(tmp_path / "other"), records=(precise,), context=_context()
        )


@pytest.mark.parametrize(
    "change", ["shadow_spec", "green_report", "provider", "run_id", "future_clock"]
)
def test_generic_silver_publication_cannot_skip_v2_domain_quality_or_lineage(tmp_path, change):
    record = _qualified()
    spec = QUALIFIED_CASH_ACTION_HISTORY_SPEC
    quality = validate_qualified_cash_history((record,))
    context = _context()
    if change == "shadow_spec":
        spec = replace(spec)
    elif change == "green_report":
        quality = quality.model_copy(update={"issues": ()})
    elif change == "provider":
        context = _context(providers=("other",))
    elif change == "run_id":
        context = _context(run_ids=("other",))
    else:
        context = _context(created_at=record.announced_at)
    layout = _layout(tmp_path)
    with pytest.raises(SilverStorageError):
        publish_reference_dataset(
            layout=layout,
            spec=spec,
            rows=(record.model_dump(mode="python"),),
            quality_report=quality,
            context=context,
        )
    assert not layout.silver.exists()


@pytest.mark.parametrize(
    "change",
    ["nested_extra", "list_names", "list_channels", "date_string", "legacy_date", "wrong_enum"],
)
def test_pre_arrow_input_guard_does_not_erase_new_channel_evidence(tmp_path, change):
    record = _qualified()
    row = copy.deepcopy(record.model_dump(mode="python"))
    if change == "nested_extra":
        row["schedule"]["cash_payment_channels"][0]["estimated"] = True
    elif change == "list_names":
        row["schedule"]["cash_payment_channels"][0]["named_holders"] = ["Synthetic Direct Holder"]
    elif change == "list_channels":
        row["schedule"]["cash_payment_channels"] = list(row["schedule"]["cash_payment_channels"])
    elif change == "date_string":
        row["schedule"]["cash_payment_channels"][0]["payment_date"] = str(PAYMENT_DATE)
    elif change == "legacy_date":
        row["schedule"]["cash_payment_date"] = PAYMENT_DATE
    else:
        row["schedule"]["cash_payment_channels"][0]["channel"] = "central_depository"
    with pytest.raises(SilverStorageError):
        publish_reference_dataset(
            layout=_layout(tmp_path),
            spec=QUALIFIED_CASH_ACTION_HISTORY_SPEC,
            rows=(row,),
            quality_report=validate_qualified_cash_history((record,)),
            context=_context(),
        )
