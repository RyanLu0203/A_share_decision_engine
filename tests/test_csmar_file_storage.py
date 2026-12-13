"""PostgreSQL file import and replay against disposable databases and synthetic CSVs."""

from __future__ import annotations

import hashlib
import json

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data import csmar_file
from ashare_decision_engine.storage import postgres
from ashare_decision_engine.storage.csmar import import_csv
from ashare_decision_engine.storage.csmar_file import import_file, replay_file
from test_csmar import csv_bytes, native
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database

SZ = native(Markettype="4")
SH = native(Stkcd="600001", Markettype="1")
B = native(Stkcd="201001", Markettype="8")
LATER = native(Trddt="2025-01-03", Markettype="4")


def csv_file(tmp_path, *rows):
    path = tmp_path / "synthetic.csv"
    path.write_bytes(b"\xef\xbb\xbf" + csv_bytes(rows))
    return path


def counts(db):
    return db.execute(
        """SELECT (SELECT count(*) FROM csmar.daily_file),
                  (SELECT count(*) FROM csmar.daily_file_part),
                  (SELECT count(*) FROM csmar.import_batch),
                  (SELECT count(*) FROM csmar.daily_observation)"""
    ).fetchone()


def test_replay_original_including_mixed_b_only_and_a_only_parts(db, tmp_path, monkeypatch):
    monkeypatch.setattr(csmar_file, "MAX_PART_ROWS", 2)
    path = csv_file(tmp_path, SZ, B, B, B, SH, LATER)
    path.write_bytes(path.read_bytes().rstrip(b"\r\n"))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    result = import_file(db, path)
    assert result["source_sha256"] == sha
    assert result["source_row_count"] == 6
    assert result["excluded_b_share_count"] == 3
    assert result["a_share_row_count"] == 3
    assert result["symbol_count"] == result["trade_date_count"] == 2
    assert result["start_date"] == "2025-01-02"
    assert result["end_date"] == "2025-01-03"
    assert result["replay_verified"] and result["policy_use_authorized"] is False
    assert result == import_file(db, path)
    assert counts(db) == (1, 3, 2, 3)
    path.unlink()
    assert replay_file(db, sha) == result
    assert db.execute(
        "SELECT batch_id IS NULL, original_bytes IS NULL FROM csmar.daily_file_part ORDER BY part_no"
    ).fetchall() == [(False, False), (True, False), (False, True)]


def test_reuse_and_correction_leave_old_file_replayable(db, tmp_path, monkeypatch):
    monkeypatch.setattr(csmar_file, "MAX_PART_ROWS", 1)
    batch = import_csv(db, csv_file(tmp_path, SZ))
    original = import_file(db, csv_file(tmp_path, SZ, SH))
    revised = import_file(db, csv_file(tmp_path, SZ, {**SH, "Clsprc": "10.20"}))
    assert original["source_sha256"] != revised["source_sha256"]
    assert counts(db) == (2, 4, 3, 3)
    assert db.execute(
        "SELECT count(*) FROM csmar.daily_file_part WHERE batch_id = %s", (batch["batch_id"],)
    ).fetchone() == (2,)
    assert replay_file(db, original["source_sha256"]) == original


def test_replay_checks_byte_based_boundaries_and_clock_zone(db, tmp_path, monkeypatch):
    path = csv_file(tmp_path, SZ, B, SH)
    limit = len(path.read_bytes().splitlines(keepends=True)[0]) + len(
        csv_bytes([SZ]).splitlines(keepends=True)[1]
    )
    monkeypatch.setattr(csmar_file, "MAX_PART_BYTES", limit)
    receipt = import_file(db, path)
    assert receipt["part_count"] == 3
    db.execute("SET LOCAL TIME ZONE 'Asia/Shanghai'")
    assert replay_file(db, receipt["source_sha256"]) == receipt
    monkeypatch.setattr(csmar_file, "MAX_PART_BYTES", limit * 2)
    with pytest.raises(ValueError, match="noncanonical"):
        replay_file(db, receipt["source_sha256"])


@pytest.mark.parametrize(
    "rows",
    [
        (B, B),
        (SZ, SH, SZ),
        (SZ, SH, {**SZ, "Clsprc": "10.25"}),
        (SZ, {**SH, "Markettype": "4"}),
        (SZ, {**SH, "Loprc": ""}),
        (SZ, {**SH, "Trddt": "2999-01-01"}),
    ],
)
def test_reject_whole_file_without_touching_existing_batches(db, tmp_path, monkeypatch, rows):
    monkeypatch.setattr(csmar_file, "MAX_PART_ROWS", 1)
    before = import_file(db, csv_file(tmp_path, LATER))
    with pytest.raises(ValueError):
        import_file(db, csv_file(tmp_path, *rows))
    assert counts(db) == (1, 1, 1, 1)
    assert replay_file(db, before["source_sha256"]) == before


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE csmar.daily_file SET row_count=row_count+1",
        "UPDATE csmar.daily_file SET observed_at='2999-01-01'",
        "UPDATE csmar.daily_file SET observed_at='2020-01-01'",
        "UPDATE csmar.daily_file SET observed_at=clock_timestamp()",
        "UPDATE csmar.import_batch SET observed_at=observed_at - INTERVAL '1 second'",
        "UPDATE csmar.daily_file SET manifest_sha256=repeat('0', 64)",
        "UPDATE csmar.daily_file_part SET batch_id=NULL WHERE part_no=0",
        "UPDATE csmar.daily_file_part SET part_no=4 WHERE part_no=1",
        "UPDATE csmar.daily_observation SET close_cny=10.20",
        "DELETE FROM csmar.daily_file_part WHERE part_no=1",
    ],
)
def test_replay_does_not_repair_tampering(db, tmp_path, monkeypatch, statement):
    monkeypatch.setattr(csmar_file, "MAX_PART_ROWS", 2)
    path = csv_file(tmp_path, SZ, B, SH)
    receipt = import_file(db, path)
    db.execute(statement)
    with pytest.raises(ValueError):
        replay_file(db, receipt["source_sha256"])
    with pytest.raises(ValueError):
        import_file(db, path)


def test_changed_exclusion_fails_source_digest(db, tmp_path):
    receipt = import_file(db, csv_file(tmp_path, SZ, B))
    changed = csv_file(tmp_path, SZ, {**B, "Stkcd": "200002"}).read_bytes()
    db.execute("UPDATE csmar.daily_file_part SET original_bytes=%s", (changed,))
    with pytest.raises(ValueError, match="hash"):
        replay_file(db, receipt["source_sha256"])


def test_missing_symlink_and_byte_budget(db, tmp_path, monkeypatch):
    path = csv_file(tmp_path, SZ)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="symbolic link"):
        import_file(db, link)
    monkeypatch.setattr(csmar_file, "MAX_FILE_BYTES", 8)
    with pytest.raises(ValueError, match="byte budget"):
        import_file(db, path)
    with pytest.raises(ValueError, match="not found"):
        replay_file(db, "0" * 64)
    assert counts(db) == (0, 0, 0, 0)


@pytest.fixture
def cli_db(postgres_database, monkeypatch):
    import psycopg

    dsn, root, name = postgres_database
    original = postgres.connect

    def connect(_root):
        return psycopg.connect(dsn, dbname=name) if dsn else original(root, database=name)

    monkeypatch.setattr(postgres, "connect", connect)
    yield
    # The CLI owns its transactions. Clean up only this module's disposable database.
    with connect(root) as connection:
        connection.execute(
            "TRUNCATE csmar.daily_file_part, csmar.daily_file, "
            "csmar.daily_observation, csmar.import_batch"
        )


def test_cli_committed_read_only_replay_and_safe_errors(cli_db, tmp_path):
    runner = CliRunner()
    path = csv_file(tmp_path, SZ, B)
    imported = runner.invoke(app, ["csmar", "import-file", "--file", str(path)])
    assert imported.exit_code == 0
    receipt = json.loads(imported.stdout)
    verified = runner.invoke(app, ["csmar", "replay-file", receipt["source_sha256"]])
    assert verified.exit_code == 0 and json.loads(verified.stdout) == receipt
    path.write_bytes(b"private-string")
    for args in (["import-file", "--file", str(path)], ["replay-file", "private-string"]):
        error = runner.invoke(app, ["csmar", *args])
        assert error.exit_code == 1 and "private-string" not in error.output
