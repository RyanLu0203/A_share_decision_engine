import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from ashare_decision_engine.cli import app, find_repo_root
from ashare_decision_engine.storage.catalog import LATEST_SCHEMA_VERSION

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


def test_base_cli_import_does_not_require_lakehouse_extras() -> None:
    script = """
import importlib.abc
import sys

class BlockPyArrow(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "pyarrow" or fullname.startswith("pyarrow."):
            raise AssertionError(f"base CLI imported optional dependency: {fullname}")
        return None

sys.meta_path.insert(0, BlockPyArrow())
import ashare_decision_engine.cli
assert not any(name == "pyarrow" or name.startswith("pyarrow.") for name in sys.modules)
"""
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src")}

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_find_repo_root_from_nested_directory() -> None:
    assert find_repo_root(ROOT / "src" / "ashare_decision_engine") == ROOT


def test_find_repo_root_rejects_unrelated_directory(tmp_path: Path) -> None:
    with pytest.raises(typer.BadParameter, match="Could not find a repository root"):
        find_repo_root(tmp_path)


@pytest.mark.parametrize("wrong_type", ["pyproject", "src"])
def test_find_repo_root_rejects_marker_paths_with_wrong_types(
    tmp_path: Path, wrong_type: str
) -> None:
    if wrong_type == "pyproject":
        (tmp_path / "pyproject.toml").mkdir()
        (tmp_path / "src").mkdir()
    else:
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        (tmp_path / "src").write_text("not a directory", encoding="utf-8")

    with pytest.raises(typer.BadParameter, match="Could not find a repository root"):
        find_repo_root(tmp_path)


def test_init_local_does_not_write_outside_a_repository(tmp_path: Path) -> None:
    result = runner.invoke(app, ["init-local", "--backend", "sqlite-legacy", "--root", str(tmp_path)])

    assert result.exit_code != 0
    assert "Could not find a repository root" in result.output
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "artifacts").exists()


def test_init_local_rejects_an_explicit_missing_config() -> None:
    result = runner.invoke(
        app,
        ["init-local", "--backend", "sqlite-legacy", "--root", str(ROOT), "--config", "configs/missing.yaml"],
    )

    assert result.exit_code != 0
    assert "Configuration file does not exist" in str(result.exception)
    assert not (ROOT / "configs/missing.yaml").exists()


def test_init_local_initializes_versioned_state_and_doctor_is_ready(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "src").mkdir()

    init_result = runner.invoke(
        app,
        [
            "init-local", "--backend", "sqlite-legacy",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
        ],
    )

    assert init_result.exit_code == 0
    init_payload = json.loads(init_result.output)
    assert init_payload["state_schema_version"] == LATEST_SCHEMA_VERSION
    assert Path(init_payload["local_paths"]["state_db"]).is_file()

    doctor_result = runner.invoke(
        app,
        [
            "doctor",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
        ],
    )

    assert doctor_result.exit_code == 0
    doctor_payload = json.loads(doctor_result.output)
    assert doctor_payload["status"] == "READY_FOR_P1"
    assert doctor_payload["network_calls"] == 0
    assert doctor_payload["state"]["missing_tables"] == []
    assert doctor_payload["state"]["schema_errors"] == []
    assert doctor_payload["state"]["integrity_errors"] == []
    assert doctor_payload["state"]["ownership_valid"] is True


@pytest.mark.parametrize("mode", [0o600, 0o644])
def test_doctor_reports_corrupt_state_without_mutating_or_crashing(tmp_path: Path, mode: int) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "src").mkdir()
    state_db = tmp_path / "data/state/decision_engine.sqlite3"
    state_db.parent.mkdir(parents=True)
    state_db.write_bytes(b"not a sqlite database")
    state_db.chmod(mode)
    original = state_db.read_bytes()

    result = runner.invoke(
        app,
        [
            "doctor",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["status"] == "P0_ACTION_REQUIRED"
    assert payload["state"]["error"].startswith("ValueError:")
    assert state_db.read_bytes() == original


def test_doctor_reports_foreign_key_integrity_failure(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "src").mkdir()
    init_result = runner.invoke(
        app,
        [
            "init-local", "--backend", "sqlite-legacy",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
        ],
    )
    assert init_result.exit_code == 0
    state_db = tmp_path / "data/state/decision_engine.sqlite3"
    with sqlite3.connect(state_db) as connection:
        connection.execute(
            """
            INSERT INTO decision_log(snapshot_id, symbol, action, reason_json, status)
            VALUES ('missing-snapshot', '600000.SH', 'WATCH', '{}', 'PROPOSED')
            """
        )

    doctor_result = runner.invoke(
        app,
        [
            "doctor",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
        ],
    )

    assert doctor_result.exit_code == 0
    payload = json.loads(doctor_result.output)
    assert payload["status"] == "P0_ACTION_REQUIRED"
    assert payload["state"]["integrity_errors"][0].startswith("foreign_key_check:")


def test_doctor_rejects_a_file_in_place_of_a_managed_directory(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "src").mkdir()
    init_result = runner.invoke(
        app,
        [
            "init-local", "--backend", "sqlite-legacy",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
        ],
    )
    assert init_result.exit_code == 0

    bronze = tmp_path / "data/bronze"
    bronze.rmdir()
    bronze.write_text("not a directory", encoding="utf-8")
    doctor_result = runner.invoke(
        app,
        [
            "doctor",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
        ],
    )

    assert doctor_result.exit_code == 0
    payload = json.loads(doctor_result.output)
    assert payload["status"] == "P0_ACTION_REQUIRED"
    assert payload["local_paths"]["bronze"]["valid_type"] is False


def test_init_local_does_not_claim_a_foreign_sqlite_database(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "src").mkdir()
    state_db = tmp_path / "data/state/decision_engine.sqlite3"
    state_db.parent.mkdir(parents=True)
    with sqlite3.connect(state_db) as connection:
        connection.execute("CREATE TABLE foreign_data(value TEXT NOT NULL)")
        connection.execute("INSERT INTO foreign_data(value) VALUES ('keep')")

    result = runner.invoke(
        app,
        [
            "init-local", "--backend", "sqlite-legacy",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
        ],
    )

    assert result.exit_code != 0
    with sqlite3.connect(state_db) as connection:
        assert connection.execute("SELECT value FROM foreign_data").fetchone()[0] == "keep"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert connection.execute("PRAGMA application_id").fetchone()[0] == 0
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'provider_runs'"
            ).fetchone()[0]
            == 0
        )


def test_daily_schedule_is_read_only_and_uses_an_explicit_civil_trigger_date() -> None:
    result = runner.invoke(
        app,
        [
            "daily-schedule",
            "--root",
            str(ROOT),
            "--eod-trigger-date",
            "2026-09-04",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["policy_version"] == "daily-operations.v1"
    assert payload["eod_trigger_date"] == "2026-09-04"
    assert payload["timezone"] == "Asia/Shanghai"
    assert payload["installed"] is False
    assert [item["stage"] for item in payload["windows"]] == [
        "eod-ingest",
        "normalize-and-validate",
        "build-features",
        "train-or-score",
        "premarket-context-and-ledger",
        "portfolio-and-policy",
        "publish-report",
        "decision-review",
    ]
    assert payload["windows"][4]["start_at"] == "2026-09-05T06:00:00+08:00"


def test_daily_commands_reject_invalid_inputs_before_creating_state(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "src").mkdir()
    request = tmp_path / "request.json"
    request.write_text('{"not":"a daily request"}', encoding="utf-8")

    request_result = runner.invoke(
        app,
        [
            "daily-run",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
            "--request",
            str(request),
        ],
    )
    schedule_result = runner.invoke(
        app,
        [
            "daily-schedule",
            "--root",
            str(tmp_path),
            "--config",
            str(ROOT / "configs/default.yaml"),
            "--eod-trigger-date",
            "2026-9-4",
        ],
    )

    assert request_result.exit_code != 0
    assert "Daily-run request is invalid" in request_result.output
    assert schedule_result.exit_code != 0
    assert "EOD trigger date is invalid" in schedule_result.output
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "artifacts").exists()
