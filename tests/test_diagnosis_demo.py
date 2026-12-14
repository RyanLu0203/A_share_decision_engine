"""Offline workbench acceptance tests using the same provider fixtures as the monthly CLI."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.providers.diagnosis_display import ENDPOINTS
from ashare_decision_engine.interfaces import diagnosis_cli
from ashare_decision_engine.orchestration import quality_review as qr
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.reporting.diagnosis_demo import assemble, render
from ashare_decision_engine.reporting.diagnosis_evidence import market_report, save_receipt
from ashare_decision_engine.reporting.diagnosis_snapshot import display_data, display_row
from ashare_decision_engine.storage import LakeLayout
from test_monthly_quality import _quality_values
from test_monthly_quality import cli as cli
from test_monthly_quality import pg as pg
from test_monthly_quality import valuation as valuation
from test_observed_valuation import SYMBOLS


def _data(path):
    text = Path(path).read_text()
    data = re.search(r'<script type="application/json" id="archive">(.*?)</script>', text)
    assert data
    return json.loads(data[1])


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


def test_demo_is_opt_in_portable_and_immutable(tmp_path, monkeypatch):
    layout = LakeLayout(tmp_path / "data", tmp_path / "artifacts", tmp_path / "data" / "state")
    monkeypatch.setattr(diagnosis_cli, "_context", lambda root: (tmp_path, layout))
    runner = CliRunner()
    for opts in (
        [],
        ["--quality", "../x"],
        ["--sample", "--flow", "1" * 64],
        ["--sample", "--quality", "a" * 64],
        ["--quality", "1" * 64, "--caps", "a" * 64],
    ):
        assert runner.invoke(app, ["demo", *opts]).exit_code != 0
    assert not layout.reports.exists()
    first = runner.invoke(app, ["demo", "--sample"])
    assert first.exit_code == 0, (first.exception, first.output)
    assert runner.invoke(app, ["demo", "--sample"]).stdout == first.stdout
    result = json.loads(first.stdout)
    html = Path(result["html"])
    receipt = Path(result["receipt"])
    assert html.stem == _sha(html.read_bytes()) == json.loads(receipt.read_bytes())["html_sha256"]
    assert receipt.stem == _sha(receipt.read_bytes())
    data = _data(html)
    assert data["sample"] is True and data["history"] is None
    assert all(r["id"].startswith("DEMO") for r in data["stocks"])
    assert data["execution_authorized"] is data["actionable"] is False
    assert {r["status"] for r in data["stocks"]} >= {"PASS", "FAIL"}
    html.write_bytes(b"wrong")
    assert runner.invoke(app, ["demo", "--sample"]).exit_code != 0
    assert html.read_bytes() == b"wrong"


def test_csp_and_inert_data():
    hostile = '</script><img src="https://invalid" onerror="alert(1)"><script>bad()</script>'
    raw = render({"name": hostile}).decode()
    assert hostile not in raw and raw.count("</script>") == 2
    assert "connect-src 'none'" in raw
    assert "fetch(" not in raw and "<script src=" not in raw
    script = raw.split("<script>")[-1].split("</script>")[0]
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in raw


def _tape(market, ref):
    now = datetime.now(UTC).isoformat()
    day = market["trade_date"]
    jobs = []
    for provider, endpoint in ENDPOINTS.items():
        rows = {}
        for index, s in enumerate(SYMBOLS):
            rows[s] = {"name": "样本" + str(index)}
            if provider == "baostock_names":
                rows[s]["trading"] = "1"
            else:
                rows[s]["close"] = market["indicators"][s]["close_cny"]
        jobs.append(
            {
                "provider": provider,
                "endpoint": endpoint,
                "date": day,
                "rows": rows,
                "started_at": now,
                "observed_at": now,
                "error": None,
            }
        )
    return {
        "version": "diagnosis-display.v1",
        "market_sha256": ref,
        "trade_date": day,
        "started_at": now,
        "available_at": now,
        "attempts": jobs,
        "policy_use_authorized": False,
    }


def test_observed_rebuild_rejects_tampering_and_wrong_sidecar(cli, valuation, monkeypatch):
    runner, layout = cli
    monkeypatch.setattr(diagnosis_cli, "_context", lambda root: (layout.root.parent, layout))

    def fake(jobs, *args, **kwargs):
        for job in jobs:
            now = datetime.now(UTC)
            yield QuoteAttempt(job, now, now, 1, _quality_values(job), None)

    monkeypatch.setattr(qr, "race_quotes", fake)
    result = runner.invoke(
        app, ["quality", "--valuation", valuation["report_sha256"], "--fetch", "--allow-network"]
    )
    assert result.exit_code == 0, result.output
    quality = json.loads(result.stdout)["report_sha256"]
    monkeypatch.setattr(qr, "race_quotes", lambda *a, **kw: pytest.fail("unexpected network"))
    data = assemble(layout, sample=False, quality=quality)
    assert not data["sample"] and not data["history"]
    assert all(not r["name"] and r["flags"] for r in data["stocks"])
    ref = data["refs"]["public-research"]
    m = market_report(layout.reports, ref)
    sidecar = _tape(m, ref)
    path = save_receipt(layout.reports, "diagnosis-display", sidecar)
    cmd = ["demo", "--quality", quality, "--tape", path.stem]
    build = runner.invoke(app, cmd)
    assert build.exit_code == 0, (build.output, build.exception)
    ready = _data(json.loads(build.stdout)["html"])
    assert [r["id"] for r in ready["stocks"]] == SYMBOLS
    assert all(r["status"] == "PASS" and r["score"] == 50 for r in ready["stocks"])
    assert sum(r["selected"] for r in ready["stocks"]) == 2
    assert all(not r["flags"] for r in ready["stocks"])
    assert ready["stocks"][0]["annual"][-1]["net_profit"] == 11
    for key in (
        "policy_use_authorized",
        "execution_authorized",
        "actionable",
        "historical_signal_authorized",
    ):
        assert ready[key] is False
    for change in (
        {"market_sha256": "0" * 64},
        {"attempts": sidecar["attempts"][:1]},
        {"attempts": sidecar["attempts"] * 2},
        {"available_at": "2024-01-01T00:00:00Z"},
    ):
        other = save_receipt(layout.reports, "diagnosis-display", {**sidecar, **change})
        with pytest.raises(ValueError):
            display_data(layout.reports, m, ref, other.stem)
    path.write_bytes(b"{}")
    assert runner.invoke(app, cmd).exit_code != 0
    Path(valuation["csv_path"]).write_bytes(b"oops")
    assert runner.invoke(app, cmd[:3]).exit_code != 0


def test_disagreements_are_visible_and_never_overwrite_the_snapshot():
    day = "2025-04-30"
    code = "600001.SH"
    m = {"trading_days": [day], "indicators": {code: {"close_cny": "10"}}, "indicator_sources": {}}
    names = {"name": "*ST示例", "trading": "0"}
    extra = {"name": "异名", "close": "10.01", "change": "9.5"}
    d = {"names": {code: names}, day: {code: extra}}
    row = display_row(code, m, d, "1")
    assert row["price"] == 10 and row["change"] is None and row["series"] == [None]
    assert row["name"] == "*ST示例"
    assert set(row["flags"]) == {"两源简称冲突", "月末收盘冲突", "交易状态冲突", "简称含风险标识"}
    assert display_row(code, m, {day: {code: extra}}, "0")["flags"]
    assert display_row(code, m, {}, None)["name"] is None
    assert m["indicators"][code]["close_cny"] == "10"


@pytest.mark.skipif(not shutil.which("node"), reason="Node not installed")
def test_browser_model():
    subprocess.run(
        ["node", "--test", str(Path(__file__).parent / "frontend" / "diagnosis.test.cjs")],
        check=True,
        timeout=30,
    )


def test_fixture_needs_no_market_or_storage_extras():
    import sys

    check = """
import sys
sys.path.insert(0,sys.argv[1])
for name in ("pyarrow", "psycopg", "httpx", "duckdb", "baostock", "lightgbm"):
    sys.modules[name] = None
from ashare_decision_engine.reporting.diagnosis_sample import sample
s = sample()
assert s["sample"] and len(s["stocks"]) == 160
"""
    subprocess.run(
        [sys.executable, "-c", check, str(Path(__file__).parents[1] / "src")],
        check=True,
        timeout=30,
    )


def test_arrow_exports_still_resolve():
    import ashare_decision_engine.features as features
    from ashare_decision_engine.features.adjusted_returns import ADJUSTED_DAILY_RETURN_SCHEMA

    assert set(features.__all__) <= set(dir(features))
    assert all(getattr(features, k) is not None for k in features.__all__)
    assert features.ADJUSTED_DAILY_RETURN_SCHEMA is ADJUSTED_DAILY_RETURN_SCHEMA
    with pytest.raises(AttributeError):
        _ = features.unknown_feature
