"""Synthetic receipt pointers in disposable PostgreSQL schemas only."""

from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest

from ashare_decision_engine.storage import state_connection, state_schema
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.research_index import IndexEntry, ResearchIndex
from ashare_decision_engine.storage.state_connection import PostgresStateConnection
from ashare_decision_engine.storage.state_locator import write_locator
from ashare_decision_engine.storage.state_migration import initialize_postgres_state

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2025, 2, 1, 8, 30, 0, 111223, tzinfo=UTC)
ENTRY = IndexEntry("a" * 64, "b" * 64, "month", "2025-01", NOW, "COMPLETE")


def _layout(path: Path) -> LakeLayout:
    return LakeLayout(path / "data", path / "artifacts", path / "data" / "state" / "locator")


@pytest.fixture
def pg(tmp_path, monkeypatch):
    if dsn := os.environ.get("CSMAR_TEST_ADMIN_DSN"):
        monkeypatch.setattr(state_connection, "connect", lambda root: psycopg.connect(dsn))
    suffix = "_test_" + uuid4().hex
    state, research = "state" + suffix, "research" + suffix
    layout = _layout(tmp_path)
    connection = PostgresStateConnection(ROOT, schema=state)
    try:
        initialize_postgres_state(layout.state_db, root=ROOT, schema=state)
        yield layout, connection, research
    finally:
        connection.raw.execute(f'DROP SCHEMA IF EXISTS "{research}" CASCADE')
        connection.raw.execute(f'DROP SCHEMA IF EXISTS "{state}" CASCADE')
        connection.close()


def _exists(connection, schema):
    return (
        connection.execute("SELECT 1 FROM pg_namespace WHERE nspname=?", (schema,)).fetchone()
        is not None
    )


def test_read_only_new_index_and_exact_retry(pg, monkeypatch):
    layout, connection, schema = pg
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("SQLite fallback"))
    index = ResearchIndex(layout)
    assert index.list_entries() == []
    with pytest.raises(ValueError, match="not registered"):
        index.get(ENTRY.receipt_sha256)
    assert not _exists(connection, schema)
    assert index.register(ENTRY)
    assert _exists(connection, schema)
    assert not index.register(
        replace(ENTRY, decision_time=NOW.astimezone(ZoneInfo("Asia/Shanghai")))
    )
    with pytest.raises(ValueError, match="conflicting"):
        index.register(replace(ENTRY, manifest_sha256="2" * 64))
    assert index.get(ENTRY.receipt_sha256) == ENTRY
    assert state_schema.schema_errors(connection) == ()
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0


def test_visible_versions_inclusive_pit_and_deterministic_ties(pg):
    layout, _, _ = pg
    index = ResearchIndex(layout)
    other = replace(ENTRY, receipt_sha256="1" * 64, manifest_sha256="2" * 64, status="PARTIAL")
    latest = replace(
        ENTRY,
        receipt_sha256="3" * 64,
        manifest_sha256="4" * 64,
        decision_time=NOW + timedelta(microseconds=1),
    )
    quote = IndexEntry("5" * 64, "6" * 64, "quote", "600000.SH@2025-01-27", NOW, "DEGRADED")
    stock = IndexEntry("7" * 64, "8" * 64, "stock", quote.scope, NOW, "UNAVAILABLE")
    for entry in [quote, latest, other, ENTRY, stock]:
        assert index.register(entry)
    assert index.list_entries(kind="month") == [latest, ENTRY, other]
    assert index.list_entries(scope=ENTRY.scope, as_of=NOW) == [ENTRY, other]
    assert index.list_entries(as_of=NOW - timedelta(microseconds=1)) == []
    assert index.list_entries(scope=quote.scope) == [stock, quote]
    assert index.list_entries(scope=quote.scope, kind="stock") == [stock]
    assert index.list_entries(scope="' OR TRUE --") == []
    with pytest.raises(ValueError):
        index.list_entries(as_of=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        index.list_entries(kind="unknown")
    with pytest.raises(ValueError):
        index.list_entries(scope="\x00")


def test_concurrent_first_writers_are_idempotent(pg):
    index = ResearchIndex(pg[0])
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(index.register, [ENTRY] * 4)) == [False, False, False, True]
    assert index.list_entries() == [ENTRY]


def test_same_cluster_has_separate_lake_roots(pg, tmp_path):
    layout, connection, _ = pg
    other = _layout(tmp_path / "another")
    write_locator(other.state_db, root=ROOT, schema=connection.schema)
    a, b = ResearchIndex(layout), ResearchIndex(other)
    assert a.register(ENTRY)
    assert b.list_entries() == []
    with pytest.raises(ValueError, match="not registered"):
        b.get(ENTRY.receipt_sha256)
    entry = replace(ENTRY, manifest_sha256="2" * 64)
    assert b.register(entry)
    assert a.list_entries() == [ENTRY] and b.list_entries() == [entry]


def test_reject_existing_unowned_schema(pg):
    layout, connection, schema = pg
    connection.raw.execute(f'CREATE SCHEMA "{schema}"')
    index = ResearchIndex(layout)
    with pytest.raises(ValueError, match="unrecognized"):
        index.register(ENTRY)
    assert not connection.execute(
        "SELECT 1 FROM pg_tables WHERE schemaname=?", (schema,)
    ).fetchone()


def test_drift_is_not_repaired_or_overwritten(pg):
    layout, connection, schema = pg
    index = ResearchIndex(layout)
    assert index.register(ENTRY)
    connection.raw.execute(f'DROP INDEX "{schema}".receipt_scope_history')
    with pytest.raises(ValueError, match="drift"):
        index.register(ENTRY)
    with pytest.raises(ValueError, match="drift"):
        index.list_entries()
    assert connection.raw.execute(f'SELECT COUNT(*) FROM "{schema}".receipt_index').fetchone() == (
        1,
    )


def test_first_transaction_rolls_back_all_ddl(pg, monkeypatch):
    layout, connection, schema = pg
    index = ResearchIndex(layout)
    with monkeypatch.context() as mp:

        def fail(*a):
            raise RuntimeError("unexpected failure")

        mp.setattr(index, "_find", fail)
        with pytest.raises(RuntimeError, match="unexpected"):
            index.register(ENTRY)
    assert not _exists(connection, schema)
    assert index.register(ENTRY)


def test_invalid_or_unavailable_postgres_never_uses_sqlite(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    index = ResearchIndex(layout)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("SQLite fallback"))
    with pytest.raises(ValueError, match="locator"):
        index.list_entries()
    assert not layout.root.exists()
    layout.state_db.parent.mkdir(parents=True)
    layout.state_db.write_bytes(b"SQLite format 3\0")
    layout.state_db.chmod(0o600)
    with pytest.raises(ValueError, match="locator"):
        index.register(ENTRY)

    def fail(root):
        raise psycopg.OperationalError("secret")

    monkeypatch.setattr(state_connection, "connect", fail)
    write_locator(layout.state_db, root=ROOT, schema="state_test_" + uuid4().hex)
    with pytest.raises(RuntimeError, match="unavailable") as caught:
        index.list_entries()
    assert "secret" not in str(caught.value)
    with pytest.raises(ValueError, match="different repository"):
        ResearchIndex(replace(layout, _repo_root=tmp_path)).register(ENTRY)


@pytest.mark.parametrize(
    "changes",
    [
        {"receipt_sha256": "bad"},
        {"manifest_sha256": "Z" * 64},
        {"decision_time": NOW.replace(tzinfo=None)},
        {"kind": "unrecognized"},
        {"scope": "2025-1"},
        {"scope": "2025-02"},
        {"kind": "stock", "scope": "600000.SH@2025-02-03"},
        {"kind": "stock", "scope": "600000.SH@20250101"},
        {"kind": "stock", "scope": "600000.SZ@2025-01-03"},
        {"kind": "quote", "scope": "600000.SH@2025-01-03"},
        {"status": "DEGRADED"},
        {"status": "BAD"},
    ],
)
def test_reject_malformed_index_metadata(changes):
    with pytest.raises(ValueError):
        replace(ENTRY, **changes)
