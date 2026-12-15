"""Build, independently re-derive and serve a research-only single-stock archive."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.interfaces import diagnosis_commands as commands
from ashare_decision_engine.interfaces import diagnosis_service as service
from ashare_decision_engine.orchestration import diagnosis_detail as detail
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.orchestration import quality_review as qr
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.reporting import diagnosis_center as center
from ashare_decision_engine.reporting.diagnosis_demo import render
from ashare_decision_engine.reporting.diagnosis_evidence import (
    market_report,
    read_report,
    save_receipt,
)
from test_diagnosis_demo import _tape
from test_diagnosis_panel import detail_race, market_race
from test_monthly_quality import _quality_values
from test_monthly_quality import cli as cli
from test_monthly_quality import pg as pg
from test_monthly_quality import valuation as valuation
from test_observed_valuation import DAY, SYM, SYMBOLS
from test_public_research import layout as layout


def test_no_network_by_default_and_immutable_sample(layout, monkeypatch):
    monkeypatch.setattr(commands, "_context", lambda root: (layout.root.parent, layout))
    runner = CliRunner()
    for args in (
        ["market"],
        ["collect", SYM, "a" * 64],
        ["build"],
        ["build", "--sample", "--detail", "a" * 64],
        ["build", "--sample", "--panel", "a" * 64],
    ):
        assert runner.invoke(app, ["diagnose", *args]).exit_code != 0
    assert not layout.reports.exists()
    cmd = ["diagnose", "build", "--sample"]
    run = runner.invoke(app, cmd)
    assert run.exit_code == 0, (run.output, run.exception)
    info = json.loads(run.stdout)
    assert info["ready"] == info["stockCount"] > 100 and info["sample"] is True
    assert runner.invoke(app, cmd).stdout == run.stdout
    html = Path(info["html"])
    raw = html.read_text()
    assert "fetch(" not in raw and "connect-src 'none'" in raw
    ref = info["bundle"]
    assert runner.invoke(app, ["diagnose", "replay", ref]).exit_code == 0
    assert runner.invoke(app, ["diagnose", "serve", ref, "--allow-network"]).exit_code != 0
    data = center.restore(layout, ref)
    with pytest.raises(ValueError):
        render(data, session="sample")
    with pytest.raises(ValueError):
        center.refresh(layout, data, ref)
    with pytest.raises(ValueError):
        center.save_review(layout, ref, data, "DEMO", {})
    html.write_text("corrupt")
    with pytest.raises(ValueError, match="checksum"):
        center.restore(layout, ref, replay=True)
    assert runner.invoke(app, cmd).exit_code != 0
    assert html.read_text() == "corrupt"


def test_sample_imports_without_extras(tmp_path):
    program = """
import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
for dep in ("pyarrow","duckdb","httpx","baostock","psycopg","uvicorn","fastapi","lightgbm"):
    sys.modules[dep]=None
from ashare_decision_engine.reporting.diagnosis_center import build_center, compose, restore
from ashare_decision_engine.storage.layout import LakeLayout
p=Path(sys.argv[2])
layout=LakeLayout(p/"data",p/"artifacts",p/"data/state/locator")
_,ref=build_center(layout,compose(layout,sample=True))
assert restore(layout,ref.stem,replay=True)["sample"] is True
"""
    subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            str(Path(__file__).resolve().parents[1] / "src"),
            str(tmp_path),
        ],
        check=True,
        timeout=45,
    )


def test_observed_assembly_refresh_replay_and_tampering(cli, valuation, monkeypatch):
    runner, layout = cli

    def fake(jobs, *args, **kwargs):
        for job in jobs:
            now = datetime.now(UTC)
            yield QuoteAttempt(job, now, now, 1, _quality_values(job), None)

    monkeypatch.setattr(qr, "race_quotes", fake)
    monkeypatch.setattr(market, "race_quotes", market_race)
    monkeypatch.setattr(commands, "_context", lambda root: (layout.root.parent, layout))
    result = runner.invoke(
        app, ["quality", "--valuation", valuation["report_sha256"], "--fetch", "--allow-network"]
    )
    assert result.exit_code == 0, result.output
    quality = json.loads(result.stdout)["report_sha256"]
    ref = read_report(layout.reports, "monthly-quality", quality)["market"]["receipt_sha256"]
    tape = save_receipt(
        layout.reports, "diagnosis-display", _tape(market_report(layout.reports, ref), ref)
    ).stem
    run = runner.invoke(app, ["diagnose", "market", "--through", str(DAY), "--allow-network"])
    assert run.exit_code == 0, run.output
    panel = json.loads(run.stdout.splitlines()[-1])["panel"]
    days = market.load_panel(layout.reports, panel).days
    monkeypatch.setattr(detail, "race_quotes", detail_race(days))
    collect = runner.invoke(app, ["diagnose", "collect", SYM, panel, "--allow-network"])
    assert collect.exit_code == 0, collect.output
    trial = json.loads(collect.stdout.splitlines()[-1])["detail"]
    options = dict(quality=quality, tape=tape, panel=panel, reviews=[trial["sha"]])
    with pytest.raises(ValueError, match="duplicate"):
        center.compose(layout, **(options | {"reviews": options["reviews"] * 2}))
    data = center.compose(layout, **options)
    assert data["center"]["rows"][SYM]["cap"] == 12345
    assert len(data["center"]["reports"]) == len(SYMBOLS)
    _, bundle = center.build_center(layout, data)
    packet = center.save_review(layout, bundle.stem, data, SYM, trial)
    assert center.replay_review(layout, packet["receipt"]) == packet
    record = read_report(layout.reports, center.SINGLES, packet["receipt"])
    record["report"]["actionable"] = True
    fake_ref = save_receipt(layout.reports, center.SINGLES, record)
    before = list(fake_ref.parent.iterdir())
    with pytest.raises(ValueError, match="did not replay"):
        center.replay_review(layout, fake_ref.stem)
    assert list(fake_ref.parent.iterdir()) == before
    new = market.capture(layout.reports, until=DAY + timedelta(days=1), previous=panel)
    archive = center.restore(layout, bundle.stem)
    shifted = center.refresh(layout, archive, new)
    assert not shifted["center"]["details"] and archive["center"]["details"]
    _, fresh = center.build_center(layout, shifted)
    assert center.restore(layout, fresh.stem, replay=True)["center"]["panel"] == new
    with pytest.raises(ValueError, match="backwards"):
        center.refresh(layout, shifted, panel)
    with pytest.raises(ValueError):
        center.compose(layout, **(options | {"panel": new}))


def test_reuse_same_request_and_allow_explicit_refresh(monkeypatch, layout):
    blocked = Event()
    calls = []

    def collect(layout, s, days):
        calls.append(s)
        yield {"stage": "STARTED"}
        assert blocked.wait(5)
        yield {"stage": "FINAL", "detail": {"status": "PARTIAL"}}

    monkeypatch.setattr(service, "detail_events", collect)
    monkeypatch.setattr(service, "save_review", lambda *a: {"receipt": "a" * 64})
    cache = service.ReviewCache(layout, "b" * 64, {"center": {"market": {"days": []}}})
    a = cache.get("a", False)
    assert json.loads(next(a))["stage"] == "STARTED"
    b = cache.get("a", True)
    c = cache.get("c", False)
    try:
        with pytest.raises(HTTPException) as err:
            cache.get("too-many", False)
        assert err.value.status_code == 429
    finally:
        blocked.set()
    assert next(a) == list(b)[-1]
    assert len(list(c)) == 2 and calls.count("a") == 1
    assert json.loads(next(cache.get("a", False)))["stage"] == "CACHE"
    assert len(list(cache.get("a", True))) == 2 and calls.count("a") == 2
    cache.jobs["a"].expires = 0
    assert len(list(cache.get("a", False))) == 2 and calls.count("a") == 3


def test_local_only_and_sanitized_failure(layout, monkeypatch):
    url = "http://127.0.0.1:8954"
    data = center.compose(layout, sample=True)
    path = "/local/review/" + data["stocks"][0]["id"]
    with TestClient(
        service.create_center(layout, "x", data, port=8954, network=False), base_url=url
    ) as client:
        assert client.post(path).status_code == 403
        assert "fetch(" not in client.get("/").text
    with pytest.raises(ValueError):
        service.create_center(layout, "x", data, port=8954, network=True)
    data["sample"] = False
    data["center"]["through"] = str(DAY)

    def failure(*args):
        raise RuntimeError("DO_NOT_LEAK")

    monkeypatch.setattr(service, "detail_events", failure)
    with TestClient(
        service.create_center(layout, "x", data, port=8954, network=True), base_url=url
    ) as client:
        assert client.get("/", headers={"Host": "elsewhere"}).status_code == 403
        html = client.get("/")
        assert "connect-src 'self'" in html.text and html.headers["cache-control"] == "no-store"
        token = re.search(r'"session":"([A-Za-z0-9_-]+)"', html.text)[1]
        headers = {"X-Research-Session": token, "Origin": url}
        for bad in (
            {"Origin": "https://foreign"},
            {"Host": "foreign"},
            {"X-Research-Session": "bad"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            assert client.post(path, headers=headers | bad).status_code == 403
        assert client.post("/local/review/missing", headers=headers).status_code == 404
        monkeypatch.setattr(service, "last_cutoff", lambda now: DAY + timedelta(days=1))
        assert client.post(path, headers=headers).status_code == 409
        monkeypatch.setattr(service, "last_cutoff", lambda now: DAY)
        response = client.post(path, headers=headers)
        assert response.json()["stage"] == "ERROR" and "DO_NOT_LEAK" not in response.text
