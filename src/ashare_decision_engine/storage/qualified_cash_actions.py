"""Separate V2 Parquet epoch for exhaustive source-qualified cash schedules."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import pyarrow as pa

from ashare_decision_engine.data.qualified_cash_actions import (
    QUALIFIED_CASH_SCHEMA_VERSION,
    CashPayeeScope,
    CashPaymentChannel,
    CashPaymentDateBasis,
    QualifiedCashActionRecord,
    QualifiedCashPayment,
    QualifiedCashSchedule,
    validate_qualified_cash_history,
)
from ashare_decision_engine.storage.corporate_actions import (
    _action_values_from_storage_row,
    _require_explicit_sha256,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.silver import (
    CORPORATE_ACTION_HISTORY_SPEC,
    PublishedSilverDataset,
    ReferenceDatasetSpec,
    SilverWriteContext,
    load_reference_dataset,
    publish_reference_dataset,
)

_PAYMENT_TYPE: Final = pa.struct([
    pa.field("channel", pa.string(), nullable=False),
    pa.field("payee_scope", pa.string(), nullable=False),
    pa.field("named_holders", pa.list_(pa.field("element", pa.string(), nullable=False)), nullable=False),
    pa.field("payment_date", pa.date32()),
    pa.field("date_basis", pa.string(), nullable=False),
])
_V1_SCHEMA: Final = CORPORATE_ACTION_HISTORY_SPEC.arrow_schema
_V1_TERMS: Final = _V1_SCHEMA.field("terms").type.value_type
_SCHEDULE_TYPE: Final = pa.struct([
    *_V1_SCHEMA.field("schedule").type,
    pa.field("payment_schedule_basis", pa.string(), nullable=False),
    pa.field("cash_payment_channels", pa.list_(pa.field("element", _PAYMENT_TYPE, nullable=False)), nullable=False),
])
_CASH_TERMS_TYPE: Final = pa.list_(pa.field("element", pa.struct([
    pa.field(name, _V1_TERMS.field(name).type, nullable=False)
    for name in ("term_type", "gross_cash_per_share_cny", "amount_basis", "currency")
]), nullable=False))

QUALIFIED_CASH_ACTION_HISTORY_SPEC: Final[ReferenceDatasetSpec] = replace(
    CORPORATE_ACTION_HISTORY_SPEC,
    table="qualified_cash_action_history",
    schema_version=QUALIFIED_CASH_SCHEMA_VERSION,
    normalizer_version="corporate_action_cash_qualified.normalizer.v2",
    arrow_schema=pa.schema([
        pa.field("schedule", _SCHEDULE_TYPE, nullable=False) if f.name == "schedule" else
        pa.field("terms", _CASH_TERMS_TYPE, nullable=False) if f.name == "terms" else f
        for f in _V1_SCHEMA
    ], metadata={
        **(_V1_SCHEMA.metadata or {}),
        b"canonical_schema": QUALIFIED_CASH_SCHEMA_VERSION.encode(),
        b"payment_scope": b"complete_disjoint_source_declared_payee_channels",
        b"unstated_issuer_payment_date": b"unknown_not_inferred",
    }),
)


def publish_qualified_cash_history(
    *, layout: LakeLayout, records: Iterable[QualifiedCashActionRecord], context: SilverWriteContext,
) -> PublishedSilverDataset:
    materialized = tuple(records)
    quality = validate_qualified_cash_history(materialized)
    quality.raise_for_errors()
    return publish_reference_dataset(layout=layout, spec=QUALIFIED_CASH_ACTION_HISTORY_SPEC,
        rows=tuple(r.model_dump(mode="python") for r in materialized), quality_report=quality, context=context)


def qualified_cash_from_storage_row(row: Mapping[str, object]) -> QualifiedCashActionRecord:
    values = _action_values_from_storage_row(row)
    raw = values.get("schedule")
    if not isinstance(raw, Mapping):
        raise TypeError("qualified cash schedule must be an Arrow struct mapping")
    schedule: dict[str, Any] = dict(raw)
    channels = schedule.get("cash_payment_channels")
    if not isinstance(channels, (list, tuple)):
        raise TypeError("qualified cash payment channels must be a list-like Arrow value")
    restored = []
    for item in channels:
        if not isinstance(item, Mapping):
            raise TypeError("qualified cash channel must be an Arrow struct mapping")
        fields = dict(item)
        fields["channel"] = CashPaymentChannel(fields["channel"])
        fields["payee_scope"] = CashPayeeScope(fields["payee_scope"])
        fields["date_basis"] = CashPaymentDateBasis(fields["date_basis"])
        if type(fields.get("named_holders")) not in (list, tuple):
            raise TypeError("qualified cash payees must be an explicit list-like population")
        fields["named_holders"] = tuple(fields["named_holders"])
        restored.append(QualifiedCashPayment.model_validate(fields))
    schedule["cash_payment_channels"] = tuple(restored)
    values["schedule"] = QualifiedCashSchedule.model_validate(schedule)
    return QualifiedCashActionRecord.model_validate(values)


def load_qualified_cash_history(manifest_path: Path, *, expected_manifest_sha256: str) -> tuple[QualifiedCashActionRecord, ...]:
    _require_explicit_sha256(expected_manifest_sha256)
    table = load_reference_dataset(manifest_path, QUALIFIED_CASH_ACTION_HISTORY_SPEC,
                                  expected_manifest_sha256=expected_manifest_sha256)
    records = tuple(qualified_cash_from_storage_row(row) for row in table.to_pylist())
    validate_qualified_cash_history(records).raise_for_errors()
    return records
