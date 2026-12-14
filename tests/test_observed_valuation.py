"""Synthetic monthly→annual→industry comparisons, including replay and partial failures."""

from __future__ import annotations

import csv
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from ashare_decision_engine.cli import app
from ashare_decision_engine.features.observed_valuation import project_observed
from ashare_decision_engine.orchestration import annual_review as ar
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.storage.annual_review import archive_review, load_review
from test_research_index import pg as pg
from test_valuation_cli import _monthly
from test_valuation_cli import cli as cli

DAY = date(2025, 4, 30)
FY = date(2024, 12, 31)
SYM = "600001.SH"
SYMBOLS = [f"600{i:03}.SH" for i in range(1, 11)]
NOW = datetime(2025, 5, 2, tzinfo=UTC)
TRADE = "b" * 64
PROFIT = "eastmoney_fy_profit"
SECOND = "eastmoney_check_profit"


def _values(provider, symbols, **updates):
    if provider == ar.INDUSTRY:
        base = {"code": "C15", "name": "饮料", "update_date": "2025-04-28"}
    else:
        detail = provider.startswith("eastmoney_fy_")
        base = {
            "issuer": "12345",
            "company_type": "通用" if detail else None,
            "period_end": "2024-12-31",
            "updated": "2025-03-01" if detail else None,
            "disclosed": "2025-03-01",
            "amount": "10",
        }
    return dict.fromkeys(
        symbols,
        json.dumps({**base, **updates}, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
    )


def _review(*, changes=None, errors=(), reverse=False):
    observations = []
    for p in sorted(ar.ENDPOINTS, reverse=reverse):
        values = {} if p in errors else _values(p, [SYM], **(changes or {}).get(p, {}))
        attempt = QuoteAttempt(p, NOW, NOW, 0, values, "TIMEOUT" if p in errors else None)
        observations.append(ar._observe(attempt, DAY, FY, lambda event: None))
    return ar.Review(
        market_receipt=TRADE,
        trade_date=DAY,
        period_end=FY,
        started_at=NOW,
        available_at=NOW,
        attempts=tuple(observations),
    )


def _project(**kwargs):
    return project_observed(_review(**kwargs), "a" * 64, {SYM})


def test_priority_is_independent_of_latency_and_missing_does_not_become_zero():
    left = _project()
    assert left.annual == _project(reverse=True).annual
    bundle = left.annual[SYM]
    assert bundle.equity == bundle.profit == bundle.cfo == 10
    assert bundle.evidence["profit"]["provider"] == PROFIT
    assert bundle.evidence["profit"]["status"] == "SAME_VENDOR_MATCH"
    assert not left.metadata["independent_statement_verification"]
    filled = _project(errors=(PROFIT,)).annual[SYM]
    assert filled.evidence["profit"]["status"] == "SUMMARY_ONLY" and filled.profit == 10
    assert _project(errors=("eastmoney_fy_equity",)).annual[SYM].equity is None
    assert (
        _project(changes={SECOND: {"amount": "0"}, PROFIT: {"amount": "0"}}).annual[SYM].profit == 0
    )
    assert _project(errors=(SECOND,)).annual[SYM].evidence["profit"]["status"] == "DETAIL_ONLY"


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({SECOND: {"amount": "11"}}, "CONFLICT"),
        ({PROFIT: {"issuer": "654321"}}, "IDENTITY_CONFLICT"),
        ({PROFIT: {"company_type": "证券"}}, "IDENTITY_CONFLICT"),
        ({PROFIT: {"updated": "2025-05-01"}}, "UNCONFIRMED_DETAIL_DATE"),
        ({PROFIT: {"updated": "2025-04-30"}}, "UNCONFIRMED_DETAIL_DATE"),
        ({PROFIT: {"updated": None}}, "UNCONFIRMED_DETAIL_DATE"),
        ({PROFIT: {"disclosed": "2025-04-01"}}, "UNCONFIRMED_DETAIL_DATE"),
    ],
)
def test_conflicts_and_later_updates_cannot_be_filled(changes, reason):
    annual = _project(changes=changes).annual[SYM]
    assert annual.profit is None and annual.evidence["profit"]["status"] == reason


def test_weekly_snapshot_finance_and_missing_industry():
    assert not _project(changes={ar.INDUSTRY: {"update_date": "2025-04-20"}}).industries
    assert not _project(errors=(ar.INDUSTRY,)).industries
    assert not _project(changes={ar.INDUSTRY: {"name": None, "code": None}}).industries
    assert "J66" in _project(changes={ar.INDUSTRY: {"code": "J66"}}).excluded_industries
    details = {p: {"company_type": "银行"} for p in ar.ENDPOINTS if p.startswith("eastmoney_fy_")}
    assert (
        _project(changes=details).annual[SYM].evidence["equity"]["status"] == "FINANCIAL_STATEMENT"
    )


def test_clock_receipt_binding_and_tamper_detection(cli):
    _, layout = cli
    layout.root.mkdir(parents=True, exist_ok=True)
    sha = archive_review(layout, _review())
    args = {"market_receipt": TRADE, "trade_date": DAY, "market_available": NOW, "as_of": NOW}
    assert load_review(layout, sha, **args) == _review()
    for updates in (
        {"market_receipt": "9" * 64},
        {"as_of": NOW - timedelta(seconds=1)},
        {"market_available": NOW + timedelta(seconds=1)},
        {"trade_date": date(2025, 4, 29)},
    ):
        with pytest.raises(ValueError):
            load_review(layout, sha, **{**args, **updates})
    (layout.reports / "annual-research" / f"{sha}.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="digest"):
        load_review(layout, sha, **args)


def test_invalid_attempt_is_withheld_and_raw_payload_not_emitted():
    events = []
    r = ar._observe(
        QuoteAttempt(PROFIT, NOW, NOW, 1, {SYM: "private bad response"}, None),
        DAY,
        FY,
        events.append,
    )
    assert r.error == "INVALID_VALUES" and not r.values and "private" not in str(events)
    review = _review()
    with pytest.raises(ValueError):
        ar.Review.model_validate({**review.model_dump(), "attempts": review.attempts[:-1]})
    with pytest.raises(ValueError):
        ar.Review.model_validate(
            {**review.model_dump(), "available_at": NOW - timedelta(seconds=1)}
        )


@pytest.mark.parametrize("failed", [False, True])
def test_six_tasks_are_pinned_before_fetch_and_offline_replay_never_fetches(
    cli, monkeypatch, failed
):
    runner, layout = cli
    _monthly(layout, SYMBOLS)

    def fake(providers, period, day, *, fetch, timeout_seconds):
        assert set(providers) == set(ar.ENDPOINTS) and day == DAY and period == "2024-12-31"
        assert timeout_seconds > 0 and fetch == ar._fetch
        for p in providers:
            now = datetime.now(UTC)
            yield QuoteAttempt(
                p, now, now, 0, {} if failed else _values(p, SYMBOLS), "TIMEOUT" if failed else None
            )

    monkeypatch.setattr(ar, "race_quotes", fake)
    cmd = ["valuation", "--scope", "2025-04", "--fetch-fy", "2024", "--allow-network"]
    run = runner.invoke(app, cmd)
    assert run.exit_code == (2 if failed else 0), (run.output, run.exception)
    data = json.loads(run.stdout)
    assert data["coverage"]["ranked"] == (0 if failed else 10)
    assert not data["historical_signal_authorized"] and data["silver"] is None
    assert Path(data["public_receipt_path"]).is_file()
    assert "SAVED" in run.stderr and ("SOURCE_FAILED" if failed else "PROVISIONAL") in run.stderr
    with Path(data["csv_path"]).open(encoding="utf-8-sig") as f:
        csv_rows = list(csv.DictReader(f))
        assert len(csv_rows) == 10 and csv_rows[0]["证券代码"] == SYM
        assert csv_rows[0]["三项前20%"] == ("" if failed else "是")
    monkeypatch.setattr(ar, "race_quotes", lambda *a, **k: pytest.fail("network"))
    replay = runner.invoke(app, ["valuation", "--replay", data["report_sha256"]])
    assert replay.exit_code == run.exit_code and json.loads(replay.stdout) == data
    args = [
        "valuation",
        "--receipt",
        data["market"]["receipt_sha256"],
        "--public-receipt",
        data["public_inputs"]["receipt_sha256"],
        "--as-of",
        data["as_of"],
    ]
    assert json.loads(runner.invoke(app, args).stdout) == data
    assert runner.invoke(app, [*args[:-1], "2025-05-02T00:00:00Z"]).exit_code == 1
    for invalid in (
        cmd[:-1],
        [*cmd, "--as-of", data["as_of"]],
        [*args, "--allow-network"],
        [*args, "--refs", "bad"],
    ):
        assert runner.invoke(app, invalid).exit_code == 2

    Path(data["csv_path"]).write_bytes(b"changed")
    assert runner.invoke(app, ["valuation", "--replay", data["report_sha256"]]).exit_code == 1


def test_dispatch_dates_and_year_gate(monkeypatch):
    from ashare_decision_engine.data.providers import annual_statements, industry_snapshot

    calls = []

    def reader(p, symbol, day):
        calls.append((p, day))
        return {}

    monkeypatch.setattr(annual_statements, "fetch_annual", reader)
    monkeypatch.setattr(industry_snapshot, "fetch_industry", reader)
    ar._fetch(PROFIT, FY.isoformat(), DAY)
    ar._fetch(ar.INDUSTRY, FY.isoformat(), DAY)
    assert calls == [(PROFIT, FY), (ar.INDUSTRY, DAY)]
    with pytest.raises(ValueError):
        ar.check_period(DAY, date(2025, 12, 31))
