"""Offline orchestration, source visibility and verified replay of public quote receipts."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.providers.public_quotes import ENDPOINTS
from ashare_decision_engine.data.quote_review import PRIORITY
from ashare_decision_engine.orchestration import quote_intake
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.quote_review import load_review, save_review

BAR = {"open_cny": "10", "high_cny": "11", "low_cny": "9", "close_cny": "10.1"}
FULL = {**BAR, "amount_cny": "100000", "volume_shares": "10000"}
DAY = date(2025, 1, 2)
SYMBOL = "000001.SZ"


def observation(source, values=None, error=None):
    now = datetime.now(UTC)
    return QuoteAttempt(source, now, now, 1, values or {}, error)


@pytest.fixture
def layout(tmp_path):
    return LakeLayout(tmp_path / "data", tmp_path / "artifacts", tmp_path / "data/state/locator")


def test_preview_does_not_wait_for_comparison(monkeypatch, layout):
    completed = []

    def race(providers, symbol, day, **kwargs):
        assert providers == PRIORITY and symbol == SYMBOL and day == DAY
        yield observation("tencent", BAR)
        completed.append("slower")
        yield observation("eastmoney", FULL)
        yield observation("baostock", FULL)
        yield observation("sina", BAR)

    monkeypatch.setattr(quote_intake, "race_quotes", race)
    events = quote_intake.quote_events(SYMBOL, DAY)
    assert next(events)["sources"] == ENDPOINTS
    preview = next(events)
    assert preview["stage"] == "PREVIEW" and preview["provider"] == "tencent"
    assert preview["policy_use_authorized"] is False and completed == []
    (final,) = events
    assert completed and final["status"] == "RECONCILED"
    assert final["filled"] == ["amount_cny", "volume_shares"]
    assert set(final["replaced"]) == set(BAR)
    assert final["fields"]["close_cny"]["provider"] == "baostock"
    assert set(final["fields"]["volume_shares"]["support"]) == {"baostock", "eastmoney"}
    assert [a["provider"] for a in final["attempts"]] == ["tencent", "eastmoney", "baostock", "sina"]
    assert "sz000001" in final["attempts"][-1]["endpoint"]
    sha, path = save_review(layout, final)
    assert path.is_file() and save_review(layout, final) == (sha, path)
    text = path.with_suffix(".md").read_text()
    assert all(item in text for item in ("首个有效来源为腾讯", "东方财富", "补全", "BaoStock", sha))
    assert load_review(layout, sha) == final


def test_invalid_fast_result_is_never_shown_or_stored(monkeypatch):
    def race(*args, **kwargs):
        yield observation("tencent", {**BAR, "secret": "sensitive"})
        yield observation("baostock", FULL)
        yield observation("eastmoney", error="TIMEOUT")
        yield observation("sina", BAR)

    monkeypatch.setattr(quote_intake, "race_quotes", race)
    _, preview, report = quote_intake.quote_events(SYMBOL, DAY)
    assert preview["provider"] == "baostock"
    assert "sensitive" not in json.dumps(report)
    assert report["status"] == "DEGRADED"
    assert [a["error"] for a in report["attempts"]] == ["INVALID_VALUES", None, "TIMEOUT", None]


def test_price_conflict_withdraws_the_whole_preview(monkeypatch):
    from ashare_decision_engine.reporting.quote_review import render_review

    def race(*args, **kwargs):
        yield observation("tencent", BAR)
        yield observation("baostock", {**FULL, "open_cny": "10.02"})
        yield observation("eastmoney", error="FETCH_FAILED")
        yield observation("sina", error="TIMEOUT")

    monkeypatch.setattr(quote_intake, "race_quotes", race)
    _, _, report = quote_intake.quote_events(SYMBOL, DAY)
    assert report["status"] == "CONFLICT"
    assert set(report["withheld"]) == set(BAR)
    assert set(report["conflicts"]["open_cny"]) == {"tencent", "baostock"}
    assert "冲突隔离" in render_review(report, "0" * 64)


def test_receipt_hash_and_rebuilt_selection_must_both_match(monkeypatch, layout):
    def race(*args, **kwargs):
        for source in PRIORITY:
            yield observation(source, BAR)

    monkeypatch.setattr(quote_intake, "race_quotes", race)
    _, _, report = quote_intake.quote_events(SYMBOL, DAY)
    assert report["status"] == "PARTIAL"
    sha, path = save_review(layout, report)
    content = canonical_json_bytes({**report, "status": "RECONCILED"})
    path.write_bytes(content)
    with pytest.raises(ValueError, match="digest"):
        load_review(layout, sha)
    altered = hashlib.sha256(content).hexdigest()
    path.with_name(altered + ".json").write_bytes(content)
    with pytest.raises(ValueError, match="did not replay"):
        load_review(layout, altered)


def test_review_rejects_incomplete_sources_and_backdated_clocks():
    start = datetime.now(UTC)
    attempts = [observation(p, BAR) for p in PRIORITY]
    with pytest.raises(ValueError, match="incomplete"):
        quote_intake.build_review(SYMBOL, DAY, start, datetime.now(UTC), attempts[:-1])
    with pytest.raises(ValueError, match="invalid"):
        quote_intake.build_review(SYMBOL, DAY, start, start - timedelta(days=1), attempts)
    with pytest.raises(ValueError, match="future"):
        quote_intake.build_review(SYMBOL, DAY, start, start + timedelta(days=1), attempts)


def test_cli_without_providers_keeps_a_replayable_failure_report(tmp_path, monkeypatch):
    from ashare_decision_engine.interfaces import daily_intake_cli

    def fail(*args, **kwargs):
        for source in PRIORITY:
            yield observation(source, error="MISSING_DEPENDENCY")

    layout = LakeLayout(tmp_path / "data", tmp_path / "artifacts", tmp_path / "data/state/locator")
    monkeypatch.setattr(daily_intake_cli, "_context", lambda root: (tmp_path, layout))
    monkeypatch.setattr(quote_intake, "race_quotes", fail)
    runner = CliRunner()
    command = ["intake", "quote", SYMBOL, DAY.isoformat()]
    refused = runner.invoke(app, command)
    assert refused.exit_code == 2 and not layout.root.exists()
    result = runner.invoke(app, [*command, "--allow-network"])
    assert result.exit_code == 2
    plan, report = list(map(json.loads, result.stdout.splitlines()))
    assert plan["stage"] == "STARTED" and plan["sources"] == ENDPOINTS
    assert report["status"] == "UNAVAILABLE" and report["fields"] == {}
    assert len(report["attempts"]) == 4
    assert Path(report.pop("receipt_path")).is_file()
    assert "缺少依赖" in Path(report.pop("report_path")).read_text()

    monkeypatch.setattr(quote_intake, "race_quotes", lambda *a, **k: pytest.fail("network"))
    replay = runner.invoke(app, ["intake", "replay-quote", report["receipt_sha256"]])
    assert replay.exit_code == 2 and json.loads(replay.stdout) == report
    assert runner.invoke(app, ["intake", "replay-quote", "../bad"]).exit_code == 1
    assert (
        runner.invoke(
            app, ["intake", "quote", "UNKNOWN", "2099-01-01", "--allow-network"]
        ).exit_code
        == 1
    )


def test_quote_import_without_dashboard_database_or_market_sdks():
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
for module in ('pyarrow', 'duckdb', 'psycopg', 'akshare', 'baostock', 'tushare'):
    sys.modules[module] = None
from ashare_decision_engine.storage.quote_review import load_review
from ashare_decision_engine.reporting.quote_review import render_review
assert 'ashare_decision_engine.data.providers.csmar' not in sys.modules
""",
        ],
        check=True,
    )


def test_legacy_quote_receipts_do_not_require_a_retroactive_sina_attempt(layout):
    from ashare_decision_engine.data.quote_review import LEGACY_POLICY, LEGACY_PRIORITY

    start = datetime.now(UTC)
    rows = [observation(p, BAR) for p in LEGACY_PRIORITY]
    report = quote_intake.build_review(
        SYMBOL, DAY, start, datetime.now(UTC), rows, policy=LEGACY_POLICY
    )
    sha, _ = save_review(layout, report)
    assert "sina" not in report["sources"] and load_review(layout, sha) == report
    with pytest.raises(ValueError, match="unrecognized"):
        quote_intake.build_review(SYMBOL, DAY, start, datetime.now(UTC), rows, policy="unknown")
