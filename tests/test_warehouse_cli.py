"""Local CLI state, publication and PIT selection over synthetic receipts."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.interfaces import daily_intake_cli
from ashare_decision_engine.orchestration import monthly_review, public_research, quote_intake
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.storage.public_research import save_research
from ashare_decision_engine.storage.research_index import ResearchIndex
from test_monthly_review import _build, _run
from test_research_index import pg as pg
from test_research_warehouse import _quote

_AS_OF = "2025-02-02T00:00:00+08:00"


@pytest.fixture
def cli(pg, monkeypatch):
    layout = pg[0]
    monkeypatch.setattr(daily_intake_cli, "_context", lambda root: (layout.root.parent, layout))
    return CliRunner(), layout


def test_sync_history_query_and_integrity(cli, monkeypatch):
    runner, layout = cli
    digest = save_research(layout, _build(_run()))
    registered = runner.invoke(app, ["warehouse", "sync", "--receipt", digest])
    assert registered.exit_code == 0 and json.loads(registered.stdout)["created"] == [digest]
    monkeypatch.setattr(
        "ashare_decision_engine.storage.research_warehouse._project",
        lambda *a: pytest.fail("unchanged versions must not be regenerated"),
    )
    result = runner.invoke(app, ["warehouse", "sync"])
    assert result.exit_code == 0 and json.loads(result.stdout)["unchanged"] == [digest]
    history = ["warehouse", "history", "--kind", "month", "--as-of"]
    assert (
        json.loads(runner.invoke(app, [*history, "2024-02-29T23:59:00+08:00"]).stdout)["versions"]
        == []
    )
    (version,) = json.loads(runner.invoke(app, [*history, _AS_OF]).stdout)["versions"]
    assert version["scope"] == "2024-02" and version["receipt_sha256"] == digest


def test_read_wide_and_quality_uses_registered_sources(cli):
    runner, layout = cli
    digest = save_research(layout, _build(_run()))
    assert runner.invoke(app, ["warehouse", "sync"]).exit_code == 0
    q = [
        "warehouse",
        "read",
        "monthly_values",
        "--kind",
        "month",
        "--scope",
        "2024-02",
        "--board",
        "main",
        "--limit",
        "1",
        "--as-of",
    ]
    before = runner.invoke(app, [*q, "2024-03-01T00:00:11+08:00"])
    assert before.exit_code == 1 and "no available version" in before.stderr
    result = runner.invoke(app, [*q, "2024-03-01T00:00:12+08:00"])
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["matching"] == 2 and output["truncated"] and not output["policy_use_authorized"]
    (first,) = output["rows"]
    assert first["close_cny"] == "10.000000000000" and first["pb"] is None
    assert (
        first["close_cny_provider"] == "eastmoney_basic" and "eastmoney_basic" in output["sources"]
    )
    verified = runner.invoke(app, ["warehouse", "verify", "--receipt", digest])
    (item,) = json.loads(verified.stdout)["verified"]
    assert item["quality_counts"]["EXCLUDED_SECURITY"] == 3 and item["single_source_metrics"] == 20
    assert item["row_counts"]["monthly_values"] == 4
    target = next(layout.gold.rglob("monthly_values.parquet"))
    target.write_bytes(b"edited")
    check = runner.invoke(app, ["warehouse", "verify"])
    assert check.exit_code == 1 and json.loads(check.stdout)["failed"] == [digest]
    assert runner.invoke(app, [*q, _AS_OF]).exit_code == 1


@pytest.mark.parametrize("command", ["quote", "research", "month"])
def test_optional_intake_publication_preserves_quality_status(cli, monkeypatch, command):
    runner, layout = cli

    def failed_race(providers, *args, **kwargs):
        now = datetime.now(UTC)
        for p in providers:
            yield QuoteAttempt(p, now, now, 0, {}, "TIMEOUT")

    for module in (quote_intake, public_research, monthly_review):
        monkeypatch.setattr(module, "race_quotes", failed_race)
    query = ["2024-02"] if command == "month" else ["000001.SZ", "2025-01-02"]
    result = runner.invoke(app, ["intake", command, *query, "--allow-network", "--store"])
    assert result.exit_code == 2, result.output
    start, final, stored = map(json.loads, result.stdout.splitlines())
    assert start["stage"] == "STARTED" and final["status"] == "UNAVAILABLE"
    assert stored["stage"] == "STORED" and stored["created"] == [final["receipt_sha256"]]
    assert ResearchIndex(layout).get(final["receipt_sha256"]).status == "UNAVAILABLE"


def test_no_fallback_or_credential_echo_on_storage_failure(cli, monkeypatch):
    runner, layout = cli

    def fail(*args, **kwargs):
        raise RuntimeError("secret-bearing diagnostic")

    monkeypatch.setattr(ResearchIndex, "register", fail)
    monkeypatch.setattr(monthly_review, "monthly_events", lambda *a, **k: iter([_build(_run())]))
    result = runner.invoke(app, ["intake", "month", "2024-02", "--allow-network", "--store"])
    assert result.exit_code == 1 and "secret-bearing" not in result.output
    receipt = json.loads(result.stdout)
    assert Path(receipt["receipt_path"]).is_file() and not ResearchIndex(layout).list_entries()


def test_history_queries_are_bounded_and_cutoff_is_required(cli):
    runner, layout = cli
    sha = _quote(layout)
    assert runner.invoke(app, ["warehouse", "sync"]).exit_code == 0
    query = ["warehouse", "read", "metrics", "--receipt", sha]
    assert runner.invoke(app, query).exit_code == 2
    for stamp in ("2025-02-01", "2100-01-01T00:00:00+08:00", "bad"):
        assert runner.invoke(app, [*query, "--as-of", stamp]).exit_code == 1
    full = [*query, "--as-of", _AS_OF]
    assert runner.invoke(app, [*full, "--kind", "month"]).exit_code == 2
    assert runner.invoke(app, [*full, "--limit", "10001"]).exit_code == 2
    result = runner.invoke(app, [*full, "--symbol", "000001.SZ", "--field", "close_cny"])
    assert result.exit_code == 0 and json.loads(result.stdout)["matching"] == 1
    result = runner.invoke(app, [*full, "--field", "close_cny' OR 1=1 --"])
    assert result.exit_code == 0 and json.loads(result.stdout)["matching"] == 0


def test_warehouse_import_without_vendor_http_or_etl_packages():
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
for name in ('httpx','polars','akshare','baostock','tushare','pandas'):
    sys.modules[name] = None
from ashare_decision_engine.storage.research_warehouse import sync, verify, read
from ashare_decision_engine.storage.restricted_duckdb import open_restricted_connection
with open_restricted_connection() as db:
    assert db.execute("SELECT current_setting('enable_external_access')").fetchone() == (False,)
assert 'ashare_decision_engine.data.providers.csmar' not in sys.modules
""",
        ],
        check=True,
    )
