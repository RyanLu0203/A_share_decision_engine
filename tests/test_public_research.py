"""Network-free CLI, source reconciliation, disclosure clocks and immutable replay."""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.monthly_review import review_indicators
from ashare_decision_engine.data.providers.public_activity import FLOW_FIELDS, MARGIN_FIELDS
from ashare_decision_engine.data.research_review import source_groups
from ashare_decision_engine.interfaces import daily_intake_cli
from ashare_decision_engine.orchestration import monthly_review, public_research
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.public_research import (
    load_research,
    receipt_path,
    save_research,
)

DAY = date(2025, 1, 2)
SYMBOL = "000001.SZ"
BAR = {"open_cny": "10", "close_cny": "10", "high_cny": "11", "low_cny": "9"}
FULL = {**BAR, "amount_cny": "10000", "volume_shares": "1000"}
RATIOS = {"pe_ttm": "-3", "pb_mrq": "1", "ps_ttm": "1.5"}
EM = {**RATIOS, "total_market_cap_cny": "12345"}
MONTH = {**EM, "close_cny": "10"}
TS = {
    "close_cny": "10",
    "pb": "1.2",
    "turnover_pct": "2",
    "pe_ttm": "-3",
    "total_market_cap_cny": "12345",
    "ps_ttm": "1.5",
}
RESPONSES = {
    "tencent": BAR,
    "eastmoney_valuation": EM,
    "eastmoney": FULL,
    "sina": BAR,
    "baostock": FULL,
    "baostock_valuation": {**RATIOS, "pe_ttm": "-3.000001", "turnover_pct": "2"},
    "szse_margin": dict.fromkeys(MARGIN_FIELDS, "0"),
    "eastmoney_flow": dict.fromkeys(FLOW_FIELDS, "-100"),
    "chinabond": {"cn_1y_pct": "1", "cn_10y_pct": "2"},
    "us_treasury": {"us_2y_pct": "1", "us_10y_pct": "3"},
    "cninfo": {"disclosures": "[]"},
}


def obs(provider, values=None, error=None):
    now = datetime.now(UTC)
    return QuoteAttempt(provider, now, now, 11, values or {}, error)


@pytest.fixture
def layout(tmp_path, monkeypatch):
    target = LakeLayout(tmp_path / "data", tmp_path / "artifacts", tmp_path / "data/state/locator")
    monkeypatch.setattr(daily_intake_cli, "_context", lambda root: (tmp_path, target))
    return target


def test_first_valid_result_by_domain_and_late_quality_selection(monkeypatch, layout):
    steps = []

    def race(providers, symbol, day, **kwargs):
        assert set(providers) == RESPONSES.keys() and (symbol, day) == (SYMBOL, DAY)
        for name, fields in RESPONSES.items():
            steps.append(name)
            yield obs(name, fields)

    monkeypatch.setattr(public_research, "race_quotes", race)
    run = public_research.research_events(SYMBOL, DAY)
    assert next(run)["stage"] == "STARTED" and steps == []
    assert next(run)["provider"] == "tencent" and steps == ["tencent"]
    assert next(run)["provider"] == "eastmoney_valuation" and len(steps) == 2
    *others, report = run
    assert len(others) == 5 and all(a["provisional"] for a in others)
    assert report["status"] == "COMPLETE"
    assert report["fields"]["pe_ttm"]["provider"] == "baostock_valuation"
    assert report["fields"]["close_cny"]["provider"] == "baostock"
    assert report["fields"]["financing_buy_cny"]["value"] == "0"
    assert len(report["fields"]["close_cny"]["support"]) == 4
    assert report["filled"] == ["amount_cny", "turnover_pct", "volume_shares"]
    assert set(report["replaced"]) == BAR.keys() | RATIOS.keys()
    assert report["disclosures"] == [] and report["policy_use_authorized"] is False
    sha = save_research(layout, report)
    assert save_research(layout, report) == sha and load_research(layout, sha) == report
    assert "巨潮" in receipt_path(layout, sha).with_suffix(".md").read_text()


def test_partial_conflict_is_quarantined_and_not_picked_by_arrival():
    start = datetime.now(UTC)
    rows = {
        **RESPONSES,
        "baostock_valuation": {**RATIOS, "pb_mrq": "1.01"},
        "sina": {**BAR, "open_cny": "10.1"},
    }
    attempts = [obs(p, v) for p, v in rows.items()]
    for batch in [attempts, attempts[::-1]]:
        result = public_research.build_stock(SYMBOL, DAY, start, datetime.now(UTC), batch)
        assert result["status"] == "CONFLICT"
        assert not set(BAR) & result["fields"].keys()
        assert "pb_mrq" not in result["fields"] and result["fields"]["pe_ttm"]["value"] == "-3"
        assert result["conflicts"].keys() == {"pb_mrq", "open_cny"}
        assert result["conflicts"]["pb_mrq"]["baostock_valuation"] == "1.01"
        assert result["fields"]["total_market_cap_cny"]["provider"] == "eastmoney_valuation"


@pytest.mark.parametrize(
    ("provider", "bad"),
    [
        ("szse_margin", dict.fromkeys(MARGIN_FIELDS, "-1")),
        ("szse_margin", dict.fromkeys(MARGIN_FIELDS, "1.5")),
        ("cninfo", {"disclosures": "not valid"}),
        ("us_treasury", {"us_2y_pct": "1", "us_10y_pct": "1000"}),
        ("chinabond", {"cn_1y_pct": "NaN", "cn_10y_pct": "1"}),
        ("baostock_valuation", {"turnover_pct": "-1"}),
        ("eastmoney_valuation", {"total_market_cap_cny": "0"}),
        ("tencent", {**BAR, "injected": "private"}),
        ("eastmoney_flow", {"main_net_cny": "1"}),
    ],
)
def test_invalid_attempt_is_stripped_before_preview(provider, bad):
    result = public_research._validated(obs(provider, bad), DAY)
    assert result.error == "INVALID_VALUES" and not result.values


def test_disclosures_on_unfinished_shanghai_day_are_rejected():
    records = [
        {
            "id": "123456",
            "day": str(DAY),
            "url": f"https://static.cninfo.com.cn/finalpage/{DAY}/123456.PDF",
            "title": "memo",
        }
    ]
    item = obs(
        "cninfo", {"disclosures": json.dumps(records, sort_keys=True, separators=(",", ":"))}
    )
    start = datetime(2025, 1, 2, 8, tzinfo=UTC)
    assert (
        public_research._validated(replace(item, started_at=start), DAY).error == "INVALID_VALUES"
    )
    assert (
        public_research._validated(replace(item, started_at=start + timedelta(hours=8)), DAY).error
        is None
    )


@pytest.mark.parametrize(
    "case", ["duplicate", "short", "invalid", "negative", "future", "switched"]
)
def test_strict_accounting_and_clocks(case):
    start = datetime.now(UTC)
    attempts = [obs(p, v) for p, v in RESPONSES.items()]
    end = datetime.now(UTC)
    if case == "duplicate":
        attempts[-1] = attempts[0]
    elif case == "short":
        attempts.pop()
    elif case == "invalid":
        attempts[0] = obs("tencent", {}, error="private value")
    elif case == "negative":
        attempts[0] = replace(attempts[0], elapsed_ms=-1)
    elif case == "future":
        end += timedelta(days=1)
    else:
        attempts[-1] = obs("sse_margin", {}, error="TIMEOUT")
    with pytest.raises(ValueError):
        public_research.build_stock(SYMBOL, DAY, start, end, attempts)


def test_cli_failure_is_scrubbed_and_replay_requires_no_provider(layout, monkeypatch):
    def fail(providers, *args, **kwargs):
        for p in providers:
            yield obs(p, {"private": "secret"}, "secret")

    monkeypatch.setattr(public_research, "race_quotes", fail)
    runner = CliRunner()
    command = ["intake", "research", "600000.SH", str(DAY)]
    assert runner.invoke(app, command).exit_code == 2 and not layout.root.exists()
    result = runner.invoke(app, [*command, "--allow-network"])
    assert result.exit_code == 2 and "secret" not in result.stdout
    plan, report = map(json.loads, result.stdout.splitlines())
    assert set(plan["sources"]) == source_groups("600000.SH").keys()
    assert "sse_margin" in plan["sources"] and "szse_margin" not in plan["sources"]
    assert report["status"] == "UNAVAILABLE" and report["disclosures"] is None
    path = Path(report["receipt_path"])
    assert "secret" not in path.read_text() and Path(report["report_path"]).is_file()
    monkeypatch.setattr(public_research, "race_quotes", lambda *a, **kw: pytest.fail("network"))
    replay = runner.invoke(app, ["intake", "replay-research", report["receipt_sha256"]])
    assert replay.exit_code == 2 and json.loads(replay.stdout) == report
    assert runner.invoke(app, ["intake", "replay-research", "../bad"]).exit_code == 1
    assert (
        runner.invoke(
            app, ["intake", "research", SYMBOL, "2099-01-01", "--allow-network"]
        ).exit_code
        == 1
    )


def test_month_and_explicit_tushare_export_offline(layout, monkeypatch):
    def race(providers, symbol, day, **kwargs):
        if "szse_calendar" in providers:
            for p in providers:
                yield obs(p, {f"2025-01-{d:02d}": str(int(d == 27)) for d in range(1, 32)})
        else:
            assert day == date(2025, 1, 27) and set(providers) == {
                "tushare_basic",
                "eastmoney_basic",
                "baostock_market",
            }
            yield obs(
                "baostock_market", {"is_open": "1", SYMBOL: "1", "688001.SH": "1", "600001.SH": "0"}
            )
            yield obs("eastmoney_basic", {s: json.dumps(MONTH) for s in (SYMBOL, "688001.SH")})
            yield obs("tushare_basic", {s: json.dumps(TS) for s in (SYMBOL, "688001.SH")})

    monkeypatch.setattr(monthly_review, "race_quotes", race)
    runner = CliRunner()
    command = ["intake", "month", "2025-01", "--with-tushare"]
    assert runner.invoke(app, command).exit_code == 2 and not layout.root.exists()
    result = runner.invoke(app, [*command, "--allow-network"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout.splitlines()[-1])
    assert (
        report["main_board_count"] == 1
        and report["indicators_count"] == 2
        and "indicators" not in report
    )
    with Path(report["csv_path"]).open() as handle:
        (row,) = csv.DictReader(handle)
    assert row["symbol"] == SYMBOL and row["pb"] == "1.2" and row["pb_mrq"] == "1"
    assert row["close_cny_provider"] == "eastmoney_basic" and row["pb_provider"] == "tushare_basic"
    sha = report["receipt_sha256"]
    monkeypatch.setattr(monthly_review, "race_quotes", lambda *a, **kw: pytest.fail("network"))
    replay = runner.invoke(app, ["intake", "replay-research", sha])
    assert replay.exit_code == 0 and json.loads(replay.stdout) == report
    path = Path(report["receipt_path"])
    forged = json.loads(path.read_bytes())
    forged["indicator_sources"][SYMBOL]["close_cny"] = "tushare_basic"
    payload = canonical_json_bytes(forged)
    path.write_bytes(payload)
    with pytest.raises(ValueError, match="digest"):
        load_research(layout, sha)
    digest = hashlib.sha256(payload).hexdigest()
    receipt_path(layout, digest).write_bytes(payload)
    with pytest.raises(ValueError, match="did not replay"):
        load_research(layout, digest)


def test_indicator_tolerance_and_coverage():
    east = {SYMBOL: json.dumps(MONTH), "600001.SH": json.dumps(MONTH)}
    ts = {
        SYMBOL: json.dumps(
            {
                **TS,
                "pe_ttm": "-3.00005",
                "close_cny": "10.01",
                "ps_ttm": "1.500051",
                "total_market_cap_cny": "12345.5",
            }
        )
    }
    result = review_indicators({SYMBOL, "600002.SH"}, east, ts, True)
    assert result["indicator_status"] == "CONFLICT"
    assert set(result["indicator_conflicts"][SYMBOL]) == {"ps_ttm", "close_cny"}
    assert result["missing_indicators"] == ["600002.SH"] and result["extra_indicators"] == [
        "600001.SH"
    ]
    assert set(result["indicator_corroboration"][SYMBOL]) == {"pe_ttm", "total_market_cap_cny"}
    assert "600001.SH" not in result["indicators"]
    assert "close_cny" not in result["indicators"][SYMBOL]
    assert review_indicators(None, east, {}, False)["indicators"] == {}
    with pytest.raises(ValueError):
        review_indicators({SYMBOL}, east, ts, False)
