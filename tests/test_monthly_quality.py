"""Offline end-to-end quality collection, upstream binding, tamper checks and replay."""

from __future__ import annotations

import csv
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from ashare_decision_engine.cli import app
from ashare_decision_engine.interfaces import quality_cli
from ashare_decision_engine.orchestration import annual_review as ar
from ashare_decision_engine.orchestration import quality_review as qr
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.storage.quality_review import load_review
from test_observed_valuation import DAY, SYM, SYMBOLS, _values
from test_research_index import pg as pg
from test_valuation_cli import _monthly
from test_valuation_cli import cli as cli


def _quality_values(job):
    name, year = job.split("@")
    fields = {
        "quality_income": {"revenue": "60", "cost": "30", "profit": "10", "net_profit": "11"},
        "quality_balance": {
            "assets": "100",
            "liabilities": "80",
            "equity": "10",
            "total_equity": "20",
        },
        "quality_cash": {"cfo": "10"},
        "quality_indicators": {"roic_pct": "11.2"},
    }
    data = {
        "issuer": "12345",
        "company_type": "通用",
        "period_end": f"{year}-12-31",
        "disclosed": f"{int(year) + 1}-03-01",
        "updated": f"{int(year) + 1}-03-02",
        **fields[name],
    }
    return dict.fromkeys(
        SYMBOLS, json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    )


@pytest.fixture
def valuation(cli, monkeypatch):
    runner, layout = cli
    _monthly(layout, SYMBOLS)
    monkeypatch.setattr(quality_cli, "_context", lambda root: (layout.root.parent, layout))

    def annual(providers, *args, **kwargs):
        for p in providers:
            now = datetime.now(UTC)
            yield QuoteAttempt(p, now, now, 0, _values(p, SYMBOLS), None)

    monkeypatch.setattr(ar, "race_quotes", annual)
    result = runner.invoke(
        app, ["valuation", "--scope", "2025-04", "--fetch-fy", "2024", "--allow-network"]
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


@pytest.mark.parametrize("failed", [False, True])
def test_round_trip(cli, monkeypatch, valuation, failed):
    runner, _ = cli

    def fake(jobs, symbol, day, *, timeout_seconds, fetch):
        assert len(set(jobs)) == 10 and day == DAY and timeout_seconds > 0 and fetch == qr._fetch
        for p in reversed(jobs):
            now = datetime.now(UTC)
            yield QuoteAttempt(
                p, now, now, 1, {} if failed else _quality_values(p), "TIMEOUT" if failed else None
            )

    monkeypatch.setattr(qr, "race_quotes", fake)
    args = ["quality", "--valuation", valuation["report_sha256"]]
    cmd = [*args, "--fetch", "--allow-network"]
    live = runner.invoke(app, [*cmd, "--symbol", SYM])
    assert live.exit_code == (2 if failed else 0), (live.output, live.exception)
    assert ("SOURCE_FAILED" if failed else "PROVISIONAL") in live.stderr
    assert "ARCHIVED" in live.stderr
    result = json.loads(live.stdout)
    assert len(result["sources"]) == 10 and result["matching"] == 1
    assert result["coverage"]["main_board"]["total"] == 10
    assert result["coverage"]["blend3"]["total"] == 2
    assert result["coverage"]["both"]["profitable_pass"] == (0 if failed else 2)
    assert result["rows"][0]["screen"] == ("UNKNOWN" if failed else "PASS")
    assert result["rows"][0]["score"] == (None if failed else "50")
    assert not any(
        result[k]
        for k in (
            "actionable",
            "execution_authorized",
            "historical_signal_authorized",
            "policy_use_authorized",
        )
    )
    with Path(result["csv_path"]).open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 10 and rows[0]["证券代码"] == SYM and None not in rows[0]
    assert rows[0]["三项质检"] == ("待核实" if failed else "通过")
    monkeypatch.setattr(qr, "race_quotes", lambda *a, **kw: pytest.fail("network"))
    replay = ["quality", "--replay", result["report_sha256"], "--symbol", SYM]
    assert json.loads(runner.invoke(app, replay).stdout) == result
    offline = [*args, "--symbol", SYM, "--receipt", result["quality_receipt_sha256"], "--as-of"]
    assert json.loads(runner.invoke(app, [*offline, result["as_of"]]).stdout) == result
    assert runner.invoke(app, [*offline, valuation["as_of"]]).exit_code == 1
    assert runner.invoke(app, [*offline, "2026-01-01"]).exit_code == 1
    for invalid in (
        cmd[:-1],
        [*cmd, "--as-of", result["as_of"]],
        [*replay, "--allow-network"],
        args,
        [*replay, "--valuation", valuation["report_sha256"]],
    ):
        assert runner.invoke(app, invalid).exit_code == 2
    for name in ("csv_path", "report_path", "receipt_path"):
        path = Path(result[name])
        original = path.read_bytes()
        path.write_bytes(b"{}")
        assert runner.invoke(app, replay).exit_code == 1
        path.write_bytes(original)
    Path(valuation["csv_path"]).write_bytes(b"broken")
    assert runner.invoke(app, replay).exit_code == 1


def test_schedule_identity_and_invalid_values(cli, valuation, monkeypatch):
    _, layout = cli
    now = datetime.now(UTC)

    def bad(jobs, *args, **kwargs):
        for p in jobs:
            dt = datetime.now(UTC)
            yield QuoteAttempt(p, dt, dt, 0, {SYM: "not a financial statement"}, None)

    monkeypatch.setattr(qr, "race_quotes", bad)
    review = qr.collect(layout, valuation["report_sha256"], lambda _: None)
    assert all(a.error == "INVALID_VALUES" and a.values == {} for a in review.attempts)
    from ashare_decision_engine.storage.quality_review import archive_review

    digest = archive_review(layout, review)
    with pytest.raises(ValueError):
        load_review(
            layout,
            digest,
            valuation="a" * 64,
            trade_date=DAY,
            valuation_at=now,
            as_of=review.available_at,
        )
    for change in (
        {"attempts": review.attempts[:-1]},
        {"available_at": now - timedelta(days=1)},
        {
            "attempts": (
                review.attempts[0].model_copy(update={"table": "fake"}),
                *review.attempts[1:],
            )
        },
    ):
        with pytest.raises(ValueError):
            qr.QualityReview.model_validate({**review.model_dump(), **change})


def test_fetch_dispatch(monkeypatch):
    calls = []
    monkeypatch.setattr(qr, "fetch_quality", lambda p, s, d: calls.append((p, d)))
    qr._fetch("quality_income@2022", "", DAY)
    assert calls == [("quality_income", date(2022, 12, 31))]
