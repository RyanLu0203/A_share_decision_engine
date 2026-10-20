from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ashare_decision_engine.config import load_settings
from ashare_decision_engine.interfaces.api import create_app
from ashare_decision_engine.orchestration.contracts import DailyRunMode, DailyRunRequest
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from test_daily_operations import _cash_only_ledger, _clock, run_daily
from test_decision_snapshot_storage import _layout


def test_empty_api_is_read_only_and_does_not_create_state(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    with TestClient(create_app(layout), base_url="http://localhost") as client:
        assert client.get("/api/runs").json()["items"] == []
        assert client.get("/api/runs/" + "a" * 64).status_code == 404
        assert client.get("/api/runs/bad").status_code == 422
        assert client.get("/api/runs?limit=51").status_code == 422
        assert client.get("/api/runs?offset=-1").status_code == 422
        assert client.post("/api/runs").status_code == 405
        assert client.get("/api/runs", headers={"Host": "evil.example"}).status_code == 400
        assert client.get("/api/runs", headers={"Origin": "https://evil.example"}).status_code == 403
        page = client.get("/")
        assert page.status_code == 200 and "只读快照" in page.text
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert client.get("/assets/app.js").status_code == 200
        assert client.get("/assets/app.css").status_code == 200
        assert client.get("/openapi.json").status_code == 200
    assert not layout.root.exists()


def test_red_snapshot_download_integrity_and_no_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    settings = load_settings(Path(__file__).resolve().parents[1] / "configs/default.yaml")
    decision_time = datetime(2026, 9, 3, tzinfo=UTC)
    request = DailyRunRequest(mode=DailyRunMode.HISTORICAL_DRY_RUN, decision_time=decision_time,
        code_version="git.api-test", decision_snapshot_reference=ManifestRef(path="snapshots/missing.json", sha256="a"*64),
        portfolio=_cash_only_ledger(decision_time=decision_time, as_of_date=date(2026, 9, 2)))
    start = decision_time + timedelta(days=1)
    execution = run_daily(request, layout=layout, settings=settings, clock=_clock(start, start+timedelta(seconds=1)))
    loaded = execution.replayed.loaded
    before = layout.state_db.read_bytes()
    # A GET must not call the replay runner or the decision factory.
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("GET evaluated investment logic")
    monkeypatch.setattr("ashare_decision_engine.orchestration.daily.replay_daily_decision_snapshot", forbidden)
    with TestClient(create_app(layout), base_url="http://localhost") as client:
        items = client.get("/api/runs").json()["items"]
        assert len(items) == 1 and items[0]["report"]["operational_health"] == "RED"
        path = "/api/runs/" + loaded.manifest.run_id
        view = client.get(path).json()
        assert view["report"] == loaded.report.model_dump(mode="json")
        assert view["actionable"] is False
        download = client.get(path + "/report")
        assert download.json() == view["report"]
        assert "attachment" in download.headers["content-disposition"]
        assert layout.state_db.read_bytes() == before
        (loaded.path.parent / "report.json").write_bytes(b"tampered")
        assert client.get(path).status_code == 503
        assert client.get("/api/runs").status_code == 503


def test_symlink_journal_rejected(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    layout.state_db.parent.mkdir(parents=True)
    layout.state_db.symlink_to(tmp_path / "not-a-journal")
    with TestClient(create_app(layout), base_url="http://localhost") as client:
        assert client.get("/api/runs").status_code == 503
