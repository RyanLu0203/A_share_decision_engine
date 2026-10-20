from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.decision_snapshot import P3_DATASET_READER_VERSIONS
from ashare_decision_engine.data.qualified_cash_actions import (
    QUALIFIED_CASH_SCHEMA_VERSION,
    CashPayeeScope,
    CashPaymentChannel,
    CashPaymentDateBasis,
    QualifiedCashActionRecord,
    QualifiedCashPayment,
    QualifiedCashSchedule,
)
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionSnapshotSource,
    inspect_decision_input_source,
    load_decision_input_snapshot,
    write_decision_input_snapshot,
)
from ashare_decision_engine.storage.qualified_cash_actions import publish_qualified_cash_history
from test_decision_snapshot_storage import (
    _DECISION_TIME,
    _build_snapshot,
    _layout,
    _publish_real_input_closure,
    _silver_reference,
)
from test_event_storage import _cash_action
from test_event_storage import _context as context


def qualified(symbol="600000.SH"):
    old = _cash_action(symbol=symbol)
    names = ("Synthetic Issuer Direct Holder",)
    schedule = QualifiedCashSchedule(
        payment_schedule_basis="complete_source_declared_payee_partition.v1",
        entitlement_record_date=old.schedule.entitlement_record_date,
        ex_entitlement_date=old.schedule.ex_entitlement_date,
        cash_payment_channels=(
            QualifiedCashPayment(
                channel=CashPaymentChannel.CENTRAL_DEPOSITORY,
                payee_scope=CashPayeeScope.ALL_EXCEPT_NAMED,
                named_holders=names,
                payment_date=old.schedule.cash_payment_date,
                date_basis=CashPaymentDateBasis.SOURCE_DECLARED,
            ),
            QualifiedCashPayment(
                channel=CashPaymentChannel.ISSUER_DIRECT,
                payee_scope=CashPayeeScope.NAMED_ONLY,
                named_holders=names,
                payment_date=None,
                date_basis=CashPaymentDateBasis.NOT_STATED,
            ),
        ),
    )
    values = old.model_dump(mode="python")
    values.update(schema_version=QUALIFIED_CASH_SCHEMA_VERSION, schedule=schedule)
    return QualifiedCashActionRecord.model_validate(values)


@pytest.mark.parametrize("symbol,expected_count", [("600000.SH", 1), ("000002.SZ", 0)])
def test_full_eleven_input_factory_replays_explicit_qualified_epoch_and_empty_projection(
    tmp_path, symbol, expected_count
):
    layout = _layout(tmp_path)
    sources, universe = _publish_real_input_closure(layout)
    records = (qualified(symbol),)
    published = publish_qualified_cash_history(
        layout=layout,
        records=records,
        context=context(created_at=datetime(2026, 9, 2, 11, tzinfo=UTC)),
    )
    source = DecisionSnapshotSource(
        DatasetName.CORPORATE_ACTION, _silver_reference(layout, published)
    )
    inspection = inspect_decision_input_source(
        layout=layout, source=source, decision_time=_DECISION_TIME
    )
    assert inspection.row_count == 1 and inspection.quality_status.value == "amber"
    sources = tuple(source if s.dataset is DatasetName.CORPORATE_ACTION else s for s in sources)
    snapshot = _build_snapshot(layout, sources, universe)
    assert len(snapshot.datasets) == 11
    binding = next(b for b in snapshot.datasets if b.dataset is DatasetName.CORPORATE_ACTION)
    assert binding.schema_version == QUALIFIED_CASH_SCHEMA_VERSION
    assert binding.reader_version.endswith("qualified-cash.reader.v2")
    assert binding.projection.resolver_version.endswith("qualified-cash.resolver.v2")
    saved = write_decision_input_snapshot(layout, snapshot)
    loaded = load_decision_input_snapshot(layout, saved.reference)
    projection = next(
        p for p in loaded.replay.projections if p.dataset is DatasetName.CORPORATE_ACTION
    )
    assert projection.schema_version == QUALIFIED_CASH_SCHEMA_VERSION
    assert projection.row_count == expected_count
    projection.require_storage_attestation()
    if expected_count:
        assert projection.rows == records
        assert projection.rows[0].schedule.cash_payment_channels[1].payment_date is None
    # Re-labeling a v2 binding with the old reader must not become a v1 replay.
    changed = snapshot.model_dump(mode="json")
    next(b for b in changed["datasets"] if b["dataset"] == "corporate_action")["reader_version"] = (
        P3_DATASET_READER_VERSIONS[DatasetName.CORPORATE_ACTION]
    )
    with pytest.raises(ValidationError, match="reader_version"):
        type(snapshot).model_validate_json(json.dumps(changed), strict=True)


def test_v1_factory_keeps_v1_schema_and_reader(tmp_path):
    layout = _layout(tmp_path)
    sources, universe = _publish_real_input_closure(layout)
    snapshot = _build_snapshot(layout, sources, universe)
    binding = next(b for b in snapshot.datasets if b.dataset is DatasetName.CORPORATE_ACTION)
    assert binding.schema_version == "corporate_action_pit.v1"
    assert binding.reader_version == P3_DATASET_READER_VERSIONS[DatasetName.CORPORATE_ACTION]
    saved = write_decision_input_snapshot(layout, snapshot)
    projection = next(
        p for p in saved.replay.projections if p.dataset is DatasetName.CORPORATE_ACTION
    )
    assert projection.schema_version == "corporate_action_pit.v1"
    projection.require_storage_attestation()
