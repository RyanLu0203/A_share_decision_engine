from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.orchestration.daily_intake import (
    create_virtual_account,
    load_virtual_account,
    prepare_daily_inputs,
)
from ashare_decision_engine.orchestration.intake_review import review_blocked_intake
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionProjectionProfile,
    DecisionSnapshotSource,
    inspect_decision_input_source,
    load_decision_input_snapshot,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from test_decision_snapshot_storage import (
    _DECISION_TIME,
    _MARKET_DATE,
    _layout,
    _publish_real_input_closure,
)


def profile(end=_MARKET_DATE):
    return DecisionProjectionProfile(market_start_date=_MARKET_DATE, market_end_date=end,
        symbol_history_start_date=date(2023, 1, 1), symbol_history_end_date=date(2026, 9, 3),
        taxonomy="citic", taxonomy_version="2024", industry_level=1)


def prepare(layout, sources=(), universe=None, end=_MARKET_DATE, decision_time=_DECISION_TIME, account=None):
    return prepare_daily_inputs(layout=layout, settings=load_settings(), sources=tuple(sources),
        expected_universe_reference=universe, profile=profile(end), decision_time=decision_time,
        code_version="synthetic.v1", paper_account_reference=account)


def test_missing_inputs_write_red_report_without_manufacturing_p3_or_p9(tmp_path):
    layout = _layout(tmp_path)
    first = prepare(layout)
    second = prepare(layout)
    assert first == second and first["status"] == "BLOCKED"
    assert len(first["missing_datasets"]) == 11
    assert "MISSING_EXPECTED_UNIVERSE" in first["blockers"]
    assert first["decision_snapshot_reference"] is None
    report = json.loads((layout.root/first["reference"]["path"]).with_name("report.json").read_bytes())
    assert report["status"] == "FAILED" and report["failure_category"] == "CRITICAL_INPUT"
    assert report["actions"] == [] and report["portfolio"] is None
    assert not list(layout.snapshots.rglob("*.json"))
    assert not layout.state_db.exists()


def test_complete_input_set_uses_the_existing_p3_factory(tmp_path):
    layout = _layout(tmp_path)
    sources, universe = _publish_real_input_closure(layout)
    receipt = prepare(layout, sources, universe)
    assert receipt["status"] == "P3_PREPARED" and not receipt["blockers"]
    loaded = load_decision_input_snapshot(layout, ManifestRef.model_validate(receipt["decision_snapshot_reference"]))
    assert len(loaded.snapshot.datasets) == 11
    assert loaded.snapshot.decision_time == _DECISION_TIME


def test_partial_intake_replays_market_and_domain_sources_and_reports_stale(tmp_path):
    layout = _layout(tmp_path)
    all_sources, _ = _publish_real_input_closure(layout)
    selected = [source for source in all_sources if source.dataset in {DatasetName.DAILY_BAR, DatasetName.ANNOUNCEMENT}]
    receipt = prepare(layout, selected, end=date(2026, 9, 2))
    assert len(receipt["sources"]) == 2 and len(receipt["missing_datasets"]) == 9
    assert "STALE_DAILY_BAR" in receipt["blockers"]
    assert all(value["row_count"] > 0 for value in receipt["sources"])
    pin = selected[0]
    wrong = DecisionSnapshotSource(pin.dataset, ManifestRef(path=pin.reference.path, sha256="0"*64))
    with pytest.raises(ValueError):
        prepare(layout, [wrong])
    with pytest.raises(ValueError, match="unique"):
        prepare(layout, [pin, pin])


def test_source_inspection_refuses_future_artifacts(tmp_path):
    layout = _layout(tmp_path)
    sources, _ = _publish_real_input_closure(layout)
    for source in sources:
        with pytest.raises(ValueError):
            inspect_decision_input_source(layout=layout, source=source, decision_time=datetime(2020, 1, 1, tzinfo=UTC))


def test_virtual_account_has_actual_inception_without_fake_nav_history(tmp_path):
    layout = _layout(tmp_path)
    reference = create_virtual_account(layout)
    assert create_virtual_account(layout) == reference
    account = load_virtual_account(layout, reference)
    assert account["cash_cny"] == "100000" and account["holdings"] == account["nav_history"] == []
    assert not account["real_account"]
    with pytest.raises(ValueError, match="created after"):
        prepare(layout, account=reference)
    path = layout.root/reference.path
    path.write_bytes(b"{}")
    with pytest.raises(ValueError):
        load_virtual_account(layout, reference)


def test_review_before_close_waits_and_after_close_has_no_fabricated_pnl(tmp_path):
    layout = _layout(tmp_path)
    receipt = prepare(layout)
    pin = ManifestRef.model_validate(receipt["reference"])
    before = review_blocked_intake(layout, pin, clock=lambda: _DECISION_TIME+timedelta(hours=1))
    after = review_blocked_intake(layout, pin, clock=lambda: _DECISION_TIME+timedelta(hours=8))
    assert before["status"] == "WAITING_FOR_CLOSE"
    assert after["status"] == "NOT_ASSESSABLE_INPUT_GAPS"
    assert after["realized_pnl_cny"] is after["portfolio_return"] is None
    assert not after["performance_assessed"] and not after["p9_decision_produced"]
    assert before["reference"] != after["reference"]
    assert json.loads((layout.root/receipt["reference"]["path"]).read_bytes())["status"] == "BLOCKED"
    with pytest.raises(ValueError, match="precedes"):
        review_blocked_intake(layout, pin, clock=lambda: _DECISION_TIME-timedelta(seconds=1))
    report_path = (layout.root/pin.path).with_name("report.json")
    changed = json.loads(report_path.read_bytes())
    changed["warnings"] = sorted([*changed["warnings"], "INVENTED_EXTRA_WARNING"])
    report_path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="does not match"):
        review_blocked_intake(layout, pin)
    (layout.root/pin.path).with_name("report.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        review_blocked_intake(layout, pin)


def test_future_or_inverted_projection_cannot_be_published(tmp_path):
    layout = _layout(tmp_path)
    with pytest.raises(ValueError, match="future"):
        prepare(layout, decision_time=datetime.now(UTC)+timedelta(hours=1))
    with pytest.raises(ValueError, match="beyond"):
        prepare(layout, end=date(2027, 1, 1))
