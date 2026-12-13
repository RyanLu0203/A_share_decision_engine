"""Exercise a real monthly receipt and sealed Silver manifests, without external providers."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.industry_membership import IndustryMembershipRecord
from ashare_decision_engine.data.industry_taxonomy import IndustryTaxonomyNode
from ashare_decision_engine.interfaces import valuation_cli
from ashare_decision_engine.orchestration.monthly_review import build_month
from ashare_decision_engine.storage.public_research import save_research
from ashare_decision_engine.storage.reference import (
    publish_industry_membership_history,
    publish_industry_taxonomy,
)
from ashare_decision_engine.storage.research_warehouse import sync
from test_monthly_review import _EAST, _START, _build, _failed, _run
from test_research_index import pg as pg
from test_valuation_inputs import BALANCE, CASH, CONTEXT, EARLY, INCOME, _fact, _facts, _pit, _ref


@pytest.fixture
def cli(pg, monkeypatch):
    layout = pg[0]
    monkeypatch.setattr(valuation_cli, "_context", lambda root: (layout.root.parent, layout))
    return CliRunner(), layout


def test_unranked_diagnostics_and_content_addressed_replay(cli):
    runner, layout = cli
    receipt = save_research(layout, _build(_run()))
    sync(layout, receipt)
    cmd = ["valuation", "--receipt", receipt, "--as-of"]
    assert runner.invoke(app, [*cmd, "2024-03-01T00:00:11+08:00"]).exit_code == 1
    assert runner.invoke(app, [*cmd, "2025-02-01"]).exit_code == 1
    result = runner.invoke(app, [*cmd, "2025-02-01T00:00:00Z", "--limit", "1"])
    assert result.exit_code == 2, result.output
    data = json.loads(result.stdout)
    assert data["status"] == "NO_RANKING" and data["truncated"] and data["matching"] == 2
    assert data["coverage"]["bp_mrq"] == 2 and data["coverage"]["bp"] == 0
    assert data["market"]["receipt_sha256"] == receipt and not data["actionable"]
    row = data["rows"][0]
    assert row["evidence"]["pb_mrq"]["provider"] == "eastmoney_basic"
    assert row["factors"]["bp_mrq"] == "0.4" and row["ranking"] is None
    replay = ["valuation", "--replay", data["report_sha256"]]
    other = runner.invoke(app, [*replay, "--symbol", "600001.SH"])
    assert other.exit_code == 2, other.output
    view = json.loads(other.stdout)
    assert view["report_sha256"] == data["report_sha256"] and view["matching"] == 1
    assert view["coverage"] == data["coverage"] and not view["truncated"]
    Path(data["report_path"]).write_bytes(b"{}")
    assert runner.invoke(app, replay).exit_code == 1
    assert runner.invoke(app, [*cmd, "2025-02-01T00:00:00Z"]).exit_code == 1


def test_no_universe_is_archived_with_source_errors(cli):
    runner, layout = cli
    run = _run()
    run[0] = _failed(run[0])
    digest = save_research(layout, _build(run[:2]))
    sync(layout, digest)
    result = runner.invoke(
        app, ["valuation", "--scope", "2024-02", "--as-of", "2025-01-01T00:00:00Z"]
    )
    assert result.exit_code == 2, result.output
    data = json.loads(result.stdout)
    assert data["status"] == "NO_UNIVERSE" and data["rows"] == []
    assert data["sources"][0]["error"] == "TIMEOUT"
    assert data["trade_date"] is None and Path(data["report_path"]).is_file()


def _monthly(layout, symbols):
    start = datetime(2025, 5, 1, tzinfo=UTC)
    delta = start - _START
    attempts = []
    for a in _run():
        if a.provider.endswith("calendar"):
            values = {f"2025-04-{d:02}": str(int(d == 30)) for d in range(1, 31)}
        elif a.provider == "baostock_market":
            values = {"is_open": "1", **dict.fromkeys(symbols, "1")}
        else:
            values = dict.fromkeys(
                symbols, json.dumps(_EAST, sort_keys=True, separators=(",", ":"))
            )
        attempts.append(
            replace(
                a, values=values, started_at=a.started_at + delta, observed_at=a.observed_at + delta
            )
        )
    digest = save_research(
        layout, build_month("2025-04", False, start, start + timedelta(seconds=12), attempts)
    )
    assert sync(layout, digest)["created"] == [digest]


def _pins(layout, symbols):
    start = date(2025, 1, 1)
    industry = dict(
        taxonomy="CITIC",
        taxonomy_version="2025",
        level=1,
        industry_code="10",
        industry_name="industry",
        effective_from=start,
    )
    node = IndustryTaxonomyNode(**industry, pit=_pit(start, "node", EARLY))
    memberships = []
    facts = []
    for i, s in enumerate(symbols, 1):
        memberships.append(
            IndustryMembershipRecord(
                **industry,
                symbol=s,
                published_at=EARLY,
                source_document_reference="private://excluded",
                evidence_kind="historical_effective_interval",
                pit=_pit(start, s, EARLY),
            )
        )
        for kind, metric, value in (
            (BALANCE, "total_hldr_eqy_exc_min_int", i),
            (CASH, "n_cashflow_act", 11 - i),
            (INCOME, "n_income_attr_p", 11 - i),
        ):
            fact = _fact(kind, metric, value=str(value * 1000000))
            facts.append(
                fact.model_copy(
                    update={"symbol": s, "pit": _pit(fact.period_end, s + metric, EARLY)}
                )
            )
    membership = publish_industry_membership_history(
        layout=layout, records=memberships, context=CONTEXT
    )
    finance = node.model_copy(
        update={
            "industry_code": "90",
            "industry_name": "finance",
            "pit": _pit(start, "finance", EARLY),
        }
    )
    taxonomy = publish_industry_taxonomy(layout=layout, nodes=(node, finance), context=CONTEXT)
    return dict(
        fundamentals=_facts(layout, *facts).model_dump(),
        membership=_ref(layout, membership).model_dump(),
        taxonomy_nodes=_ref(layout, taxonomy).model_dump(),
        taxonomy="CITIC",
        taxonomy_version="2025",
        level=1,
        financial_industry_codes=["90"],
    )


def test_end_to_end_awards_equal_slots_per_industry_and_pins_refs(cli, tmp_path):
    runner, layout = cli
    symbols = [f"600{i:03}.SH" for i in range(1, 11)]
    _monthly(layout, symbols)
    pins = _pins(layout, symbols)
    path = tmp_path / "pins.json"
    path.write_text(json.dumps(pins))
    args = [
        "valuation",
        "--scope",
        "2025-04",
        "--as-of",
        "2025-05-02T00:00:00Z",
        "--refs",
        str(path),
    ]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    data = json.loads(result.stdout)
    assert data["coverage"]["ranked"] == 10 and data["coverage"]["ebit_ev"] == 0
    assert "private:" not in result.stdout and "sensitive-id" not in result.stdout
    assert [
        r["observation"]["symbol"] for r in data["rows"] if r["ranking"]["bp_selected"]
    ] == symbols[-2:]
    assert [
        r["observation"]["symbol"] for r in data["rows"] if r["ranking"]["blend3_selected"]
    ] == symbols[:2]
    assert data["rows"][0]["evidence"]["annual"]["profit"]["metric"] == "n_income_attr_p"
    replay = runner.invoke(app, ["valuation", "--replay", data["report_sha256"]])
    assert replay.exit_code == 0 and json.loads(replay.stdout) == data
    path.write_text(json.dumps({**pins, "financial_industry_codes": ["9"]}))
    assert runner.invoke(app, args).exit_code == 1
    pins["fundamentals"]["sha256"] = "a" * 64
    path.write_text(json.dumps(pins))
    assert runner.invoke(app, args).exit_code == 1
