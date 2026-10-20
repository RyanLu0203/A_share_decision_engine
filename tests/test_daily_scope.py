from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.interfaces import daily_intake_cli
from ashare_decision_engine.reporting.daily_scope import render_daily_scope_audit
from ashare_decision_engine.storage.daily_scope import inspect_daily_scope
from ashare_decision_engine.storage.decision_snapshot import DecisionSnapshotSource
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from test_daily_intake import profile
from test_decision_snapshot_storage import (
    _DECISION_TIME,
    _MARKET_DATE,
    _layout,
    _publish_real_input_closure,
)
from test_market_normalization import CASES


def inspect(layout, sources=(), **kwargs):
    values = dict(
        layout=layout,
        sources=sources,
        profile=profile(),
        decision_time=_DECISION_TIME,
        symbols=("001356.SZ", "000001.SZ"),
        code_version="synthetic.v1",
    )
    return inspect_daily_scope(**(values | kwargs))


def publish(layout, **kwargs):
    return _publish_real_input_closure(
        layout,
        market_rows={case.dataset: (dict(case.row, ts_code="000001.SZ"),) for case in CASES},
        **kwargs,
    )


def test_absent_sources_do_not_mean_zero_required_sessions_or_no_events(tmp_path):
    layout = _layout(tmp_path)
    audit = inspect(layout)
    assert len(audit.datasets) == 11 and all(
        row.state == "MISSING_SOURCE" for row in audit.datasets
    )
    assert audit.symbols == ("000001.SZ", "001356.SZ")
    assert not audit.expected_universe_attested and not audit.event_population_attested
    assert not audit.source_acceptance_granted and not audit.listing_and_suspension_adjusted
    for row in audit.dense_coverage:
        assert row.calendar_missing_dates == (_MARKET_DATE,)
        assert row.known_open_sessions == row.joint_observed_sessions == ()
    assert not layout.root.exists()


def test_partial_sources_reveal_per_symbol_coverage_without_master_or_universe(tmp_path):
    layout = _layout(tmp_path)
    sources, _ = publish(layout)
    sources = tuple(
        source for source in sources if source.dataset is not DatasetName.SECURITY_MASTER
    )
    before = {path: path.read_bytes() for path in layout.root.rglob("*") if path.is_file()}
    audit = inspect(layout, sources)
    master = next(row for row in audit.datasets if row.dataset is DatasetName.SECURITY_MASTER)
    assert master.state == "MISSING_SOURCE" and master.reference is None
    first, second = audit.dense_coverage
    assert first.known_open_sessions == first.joint_observed_sessions == (_MARKET_DATE,)
    assert second.joint_observed_sessions == () and second.missing_bar_sessions == (_MARKET_DATE,)
    assert second.missing_factor_sessions == second.missing_indicator_sessions == (_MARKET_DATE,)
    for row in audit.datasets:
        if row.symbols:
            assert row.symbols[1].eligible_history_rows == 0
    calendar = next(row for row in audit.datasets if row.dataset is DatasetName.TRADING_CALENDAR)
    assert calendar.eligible_history_rows == 6 and calendar.symbols == ()
    assert audit == inspect(layout, tuple(reversed(sources)))
    assert before == {path: path.read_bytes() for path in layout.root.rglob("*") if path.is_file()}
    text = render_daily_scope_audit(audit)
    assert "000001.SZ" in text and "001356.SZ" in text and "零事件行不证明无事件" in text


def test_known_calendar_gaps_are_separate_from_missing_market_rows(tmp_path):
    layout = _layout(tmp_path)
    sources, _ = publish(layout)
    audit = inspect(
        layout,
        sources,
        profile=replace(
            profile(), market_start_date=date(2026, 8, 31), market_end_date=date(2026, 9, 3)
        ),
    )
    row = audit.dense_coverage[0]
    assert row.calendar_missing_dates == (date(2026, 8, 31),)
    assert len(row.known_open_sessions) == 3 and len(row.joint_observed_sessions) == 1
    assert (
        row.missing_bar_sessions
        == row.missing_factor_sessions
        == row.missing_indicator_sessions
        == (date(2026, 9, 2), date(2026, 9, 3))
    )


def test_old_market_partitions_cannot_inflate_scope_coverage(tmp_path, monkeypatch):
    from test_analytics_catalog import (
        _CUTOFF,
        _bar,
        _fixture,
        _install_replay,
        _pit,
        _table,
    )

    current = _table(_bar("600000.SH", _pit(symbol="600000.SH")))
    historical = _table(_bar("600001.SH", _pit(symbol="600001.SH")))
    fixture = _fixture(current, historical_table=historical)
    _install_replay(monkeypatch, fixture)
    source = DecisionSnapshotSource(DatasetName.DAILY_BAR, fixture.binding.reference)
    audit = inspect(
        _layout(tmp_path),
        (source,),
        symbols=("600000.SH", "600001.SH"),
        decision_time=_CUTOFF,
        profile=replace(profile(), symbol_history_end_date=_CUTOFF.date()),
    )
    bar = next(row for row in audit.datasets if row.dataset is DatasetName.DAILY_BAR)
    assert bar.eligible_history_rows == 1
    assert [row.eligible_history_rows for row in bar.symbols] == [1, 0]


@pytest.mark.parametrize(
    "symbols",
    [
        (),
        ("bad",),
        ("000001.SZ", "000001.SZ"),
        ("000001.sz",),
        ("\uff10\uff10\uff10\uff10\uff10\uff11.SZ",),
    ],
)
def test_invalid_or_ambiguous_symbol_scope_is_rejected(tmp_path, symbols):
    with pytest.raises(ValueError):
        inspect(_layout(tmp_path), symbols=symbols)


@pytest.mark.parametrize(
    "override",
    [
        {"code_version": " "},
        {"decision_time": datetime(2026, 9, 3)},
        {"decision_time": datetime.now(UTC) + timedelta(days=1)},
        {"profile": replace(profile(), market_end_date=date(2026, 9, 4))},
    ],
)
def test_invalid_clocks_and_provenance_fail_closed(tmp_path, override):
    with pytest.raises(ValueError):
        inspect(_layout(tmp_path), **override)


def test_duplicate_or_outside_p3_sources_fail_before_file_reads(tmp_path):
    source = DecisionSnapshotSource(
        DatasetName.DAILY_BAR, ManifestRef(path="absent.json", sha256="a" * 64)
    )
    with pytest.raises(ValueError, match="unique P3"):
        inspect(_layout(tmp_path), (source, source))
    outside = replace(source, dataset=DatasetName.NEWS_EVENT)
    with pytest.raises(ValueError, match="unique P3"):
        inspect(_layout(tmp_path), (outside,))


def test_wrong_pin_and_future_artifact_do_not_write_a_diagnostic(tmp_path):
    layout = _layout(tmp_path)
    sources, _ = _publish_real_input_closure(
        layout, calendar_created_at=_DECISION_TIME + timedelta(seconds=1)
    )
    calendar = next(source for source in sources if source.dataset is DatasetName.TRADING_CALENDAR)
    with pytest.raises(ValueError):
        inspect(layout, (calendar,))
    corrupted = replace(
        calendar, reference=calendar.reference.model_copy(update={"sha256": "a" * 64})
    )
    with pytest.raises(ValueError):
        inspect(layout, (corrupted,))
    assert not list(layout.reports.rglob("report.json"))


def test_cli_publishes_immutable_diagnostic_and_bad_pin_produces_none(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    sources, _ = _publish_real_input_closure(layout)
    monkeypatch.setattr(daily_intake_cli, "_context", lambda root: (tmp_path, layout))
    request = tmp_path / "request.json"
    data = {
        "format_version": "daily-input-preparation-request.v1",
        "decision_time": _DECISION_TIME.isoformat(),
        "sources": [
            {"dataset": source.dataset.value, "reference": source.reference.model_dump()}
            for source in sources
        ],
        "profile": {
            key: value.isoformat() if isinstance(value, date) else value
            for key, value in asdict(profile()).items()
        },
        "code_version": "synthetic.v1",
    }
    request.write_text(json.dumps(data))
    runner = CliRunner()
    args = [
        "inspect-scope",
        "--request",
        str(request),
        "--symbol",
        "000001.SZ",
        "--symbol",
        "001356.SZ",
    ]
    result = runner.invoke(daily_intake_cli.app, args)
    assert result.exit_code == 0, result.exception
    receipt = json.loads(result.output)
    assert receipt["status"] == "DIAGNOSTIC_ONLY"
    artifacts = list(layout.reports.rglob("report.json"))
    assert (
        len(artifacts) == 1
        and hashlib.sha256(artifacts[0].read_bytes()).hexdigest() == receipt["sha256"]
    )
    assert artifacts[0].with_name("report.md").is_file()
    second = runner.invoke(daily_intake_cli.app, args)
    assert second.output == result.output
    data["sources"][0]["reference"]["sha256"] = "a" * 64
    request.write_text(json.dumps(data))
    failed = runner.invoke(daily_intake_cli.app, args)
    assert failed.exit_code == 1 and "No acceptance" in failed.output
    assert list(layout.reports.rglob("report.json")) == artifacts
    assert not layout.state_db.exists()
