from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.observed_security_master import (
    ObservedSecurityMasterRecord,
    observed_master_records_at,
)
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionSnapshotSource,
    build_decision_input_snapshot,
    load_decision_input_snapshot,
    write_decision_input_snapshot,
)
from ashare_decision_engine.storage.observed_security_master import (
    OBSERVED_SECURITY_MASTER_SPEC,
    load_observed_master_history,
    load_security_master_for_decision,
    publish_observed_master_history,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.reference import load_security_master_history
from ashare_decision_engine.storage.universe import load_expected_universe_snapshot
from ashare_decision_engine.storage.universe_artifact import write_expected_universe_artifact
from test_daily_intake import profile
from test_decision_snapshot_storage import (
    _DECISION_TIME,
    _layout,
    _pit,
    _publish_real_input_closure,
    _silver_context,
)


def source(layout):
    sources, universe = _publish_real_input_closure(layout)
    master = next(pin for pin in sources if pin.dataset is DatasetName.SECURITY_MASTER)
    canonical = load_security_master_history(
        layout.silver / master.reference.path, expected_manifest_sha256=master.reference.sha256
    )
    rows = tuple(
        ObservedSecurityMasterRecord(
            symbol=row.symbol,
            effective_from=row.effective_from,
            observed_through=_DECISION_TIME.date(),
            source_profile_sha256="a" * 64,
            record=row,
            pit=_pit(_DECISION_TIME.date()),
        )
        for row in canonical
    )
    return sources, universe, rows


def publish(layout, rows, created_at=_DECISION_TIME):
    return publish_observed_master_history(
        layout=layout, records=rows, context=_silver_context("fixture", created_at=created_at)
    )


def test_bounded_master_publication_replays_and_legacy_reader_cannot_strip_its_bound(tmp_path):
    layout = _layout(tmp_path)
    _, _, rows = source(layout)
    result = publish(layout, rows)
    loaded = load_observed_master_history(
        result.manifest_path, expected_manifest_sha256=result.manifest_sha256
    )
    assert loaded == rows
    assert result.manifest.schema_version == OBSERVED_SECURITY_MASTER_SPEC.schema_version
    assert result.manifest.max_date == _DECISION_TIME.date()
    assert load_security_master_for_decision(
        result.manifest_path,
        expected_manifest_sha256=result.manifest_sha256,
        decision_time=_DECISION_TIME,
    ) == tuple(row.record for row in rows)
    with pytest.raises(ValueError):
        load_security_master_history(
            result.manifest_path, expected_manifest_sha256=result.manifest_sha256
        )


def test_new_publication_clock_cannot_refresh_old_observations(tmp_path):
    layout = _layout(tmp_path)
    _, _, rows = source(layout)
    next_day = _DECISION_TIME + timedelta(days=1)
    result = publish(layout, rows, created_at=next_day)
    with pytest.raises(ValueError, match="stale"):
        load_security_master_for_decision(
            result.manifest_path,
            expected_manifest_sha256=result.manifest_sha256,
            decision_time=next_day,
        )
    with pytest.raises(ValueError, match="postdates"):
        load_security_master_for_decision(
            result.manifest_path,
            expected_manifest_sha256=result.manifest_sha256,
            decision_time=_DECISION_TIME,
        )


def test_observation_bound_does_not_waive_full_legal_lifetime_validation(tmp_path):
    layout = _layout(tmp_path)
    _, _, rows = source(layout)
    row = rows[0]
    finite = row.model_copy(
        update={"record": row.record.model_copy(update={"effective_to": _DECISION_TIME.date()})}
    )
    before = {path: path.read_bytes() for path in layout.root.rglob("*") if path.is_file()}
    with pytest.raises(ValueError, match=r"INCOMPLETE_LISTED_HISTORY|legal lifetime"):
        publish(layout, (finite,))
    assert before == {path: path.read_bytes() for path in layout.root.rglob("*") if path.is_file()}


def test_unavailable_and_future_observation_clocks_fail_closed(tmp_path):
    _, _, rows = source(_layout(tmp_path))
    with pytest.raises(ValueError, match="unavailable"):
        observed_master_records_at(rows, decision_time=_DECISION_TIME - timedelta(seconds=1))
    with pytest.raises(ValueError, match="aware"):
        observed_master_records_at(rows, decision_time=_DECISION_TIME.replace(tzinfo=None))
    with pytest.raises(ValueError, match="postdates"):
        ObservedSecurityMasterRecord.model_validate(
            {**rows[0].model_dump(), "observed_through": _DECISION_TIME.date() + timedelta(days=1)}
        )


def test_complete_p3_factory_and_universe_loader_enforce_the_new_master_epoch(tmp_path):
    layout = _layout(tmp_path)
    sources, _, rows = source(layout)
    result = publish(layout, rows)
    master_ref = ManifestRef(
        path=result.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=result.manifest_sha256,
    )
    calendar = next(pin for pin in sources if pin.dataset is DatasetName.TRADING_CALENDAR)
    expected = load_expected_universe_snapshot(
        security_master_manifest_path=result.manifest_path,
        security_master_manifest_sha256=result.manifest_sha256,
        calendar_manifest_path=layout.silver / calendar.reference.path,
        calendar_manifest_sha256=calendar.reference.sha256,
        decision_time=_DECISION_TIME,
        trade_date=_DECISION_TIME.date(),
    )
    universe = write_expected_universe_artifact(
        layout.silver,
        expected,
        security_master_manifest=master_ref,
        calendar_manifest=calendar.reference,
    )
    pins = tuple(
        DecisionSnapshotSource(pin.dataset, master_ref)
        if pin.dataset is DatasetName.SECURITY_MASTER
        else pin
        for pin in sources
    )
    snapshot = build_decision_input_snapshot(
        layout=layout,
        sources=pins,
        expected_universe_reference=universe.ref,
        decision_time=_DECISION_TIME,
        created_at=_DECISION_TIME + timedelta(minutes=1),
        profile=profile(),
        code_version="synthetic.v1",
        config_version="synthetic.v1",
        config_sha256="b" * 64,
    )
    binding = next(row for row in snapshot.datasets if row.dataset is DatasetName.SECURITY_MASTER)
    assert binding.schema_version == OBSERVED_SECURITY_MASTER_SPEC.schema_version
    assert binding.reader_version.endswith("observed-history.reader.v2")
    published = write_decision_input_snapshot(layout, snapshot)
    assert load_decision_input_snapshot(layout, published.reference).snapshot == snapshot
    with pytest.raises(ValueError, match="stale"):
        load_expected_universe_snapshot(
            security_master_manifest_path=result.manifest_path,
            security_master_manifest_sha256=result.manifest_sha256,
            calendar_manifest_path=layout.silver / calendar.reference.path,
            calendar_manifest_sha256=calendar.reference.sha256,
            decision_time=_DECISION_TIME + timedelta(days=1),
            trade_date=_DECISION_TIME.date() + timedelta(days=1),
        )


@pytest.mark.parametrize("mismatch", ["provider", "run_id", "created_at"])
def test_observed_master_lineage_is_checked_before_publication(tmp_path, mismatch):
    layout = _layout(tmp_path)
    _, _, rows = source(layout)
    context = _silver_context("fixture", created_at=_DECISION_TIME)
    if mismatch == "provider":
        context = replace(context, providers=("other",))
    elif mismatch == "run_id":
        context = replace(context, run_ids=("other-run",))
    else:
        context = replace(context, created_at=_DECISION_TIME - timedelta(seconds=1))
    before = {path: path.read_bytes() for path in layout.root.rglob("*") if path.is_file()}
    with pytest.raises(ValueError, match="lineage"):
        publish_observed_master_history(layout=layout, records=rows, context=context)
    assert before == {path: path.read_bytes() for path in layout.root.rglob("*") if path.is_file()}
