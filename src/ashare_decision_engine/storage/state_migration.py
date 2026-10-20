"""Quiesced, verified SQLite-to-PostgreSQL registry cutover with a retained backup."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from ashare_decision_engine.storage import catalog
from ashare_decision_engine.storage.state_connection import PostgresStateConnection, StateConnection
from ashare_decision_engine.storage.state_locator import (
    SQLITE_HEADER,
    is_postgres_locator,
    read_locator,
    write_locator,
)
from ashare_decision_engine.storage.state_schema import initialize


def table_receipts(connection: StateConnection) -> dict[str, dict[str, Any]]:
    """Order-independent typed row hashes; preserves text/float/null distinctions."""
    receipts = {}
    for table, columns in sorted(catalog.REQUIRED_TABLE_COLUMNS.items()):
        ordered = sorted(columns)
        cursor = connection.execute(f'SELECT {",".join(ordered)} FROM "{table}"')
        hashes: list[bytes] = []
        while rows := cursor.fetchmany(1000):
            hashes.extend(hashlib.sha256(json.dumps(tuple(row), ensure_ascii=False,
                          separators=(',', ':'), allow_nan=False).encode()).digest() for row in rows)
        digest = hashlib.sha256(json.dumps(ordered).encode())
        for value in sorted(hashes):
            digest.update(value)
        receipts[table] = {'rows': len(hashes), 'sha256': digest.hexdigest()}
    return receipts


def _validate(connection: StateConnection) -> None:
    if (catalog.application_id(connection) != catalog.STATE_APPLICATION_ID
        or catalog.schema_version(connection) != catalog.LATEST_SCHEMA_VERSION):
        raise ValueError('source ownership/schema version must match operational schema 7')
    errors = (*catalog.operational_schema_errors(connection),
              *catalog.operational_integrity_errors(connection))
    if errors:
        raise ValueError('state validation failed: ' + '; '.join(errors))
    if isinstance(connection, sqlite3.Connection):
        expected_objects = {
            'table': catalog.REQUIRED_OPERATIONAL_TABLES,
            'index': catalog.REQUIRED_OPERATIONAL_INDEXES,
            'trigger': catalog.REQUIRED_OPERATIONAL_TRIGGERS,
            'view': frozenset(),
        }
        for kind, expected in expected_objects.items():
            if catalog._object_names(connection, kind) != expected:
                raise ValueError(f'unexpected SQLite {kind} objects; explicit migration review required')


def _backup(source: Path, root: Path, expected: dict[str, dict[str, Any]]) -> Path:
    directory = root / '.local' / 'state-backups'
    for parent in (root / '.local', directory):
        if parent.is_symlink():
            raise ValueError('backup directory must not be a symlink')
        parent.mkdir(mode=0o700, exist_ok=True)
        if parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o022:
            raise ValueError('backup directory must not be writable by others')
    fd, filename = tempfile.mkstemp(prefix='legacy-state-', suffix='.sqlite3', dir=directory)
    os.close(fd)
    backup = Path(filename)
    reader = sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)
    destination = sqlite3.connect(backup)
    try:
        reader.backup(destination)
        if table_receipts(destination) != expected:
            raise ValueError('consistent SQLite backup differs from locked source')
    finally:
        reader.close()
        destination.close()
    with backup.open('rb') as stream:
        os.fsync(stream.fileno())
    return backup


def migrate_state(path: Path, *, root: Path, writers_stopped: bool,
                  schema: str = 'state') -> dict[str, Any]:
    """Copy, compare, commit and atomically activate. Never overwrite conflicting PG rows.

    Stop all old writers first: SQLite locks cannot invalidate another process's
    already-open file handle across an atomic file replacement. The source lock
    excludes ordinary concurrent writes during copy, but is not a process fence.
    A failure before activation leaves the source live and the PG copy retryable.
    """
    if not writers_stopped:
        raise ValueError('stop all state writers before migration and confirm writers_stopped')
    path = path.absolute()
    if is_postgres_locator(path):
        locator = read_locator(path)
        if locator['root'] != str(root.resolve()) or locator['schema'] != schema:
            raise ValueError('existing locator points to a different PostgreSQL target')
        pg = PostgresStateConnection(root, schema=schema)
        try:
            _validate(pg)
            return dict(backend='postgresql', already_active=True, backup=locator['backup'],
                        tables=table_receipts(pg))
        finally:
            pg.close()
    with path.open('rb') as stream:
        if stream.read(16) != SQLITE_HEADER:
            raise ValueError('migration source is not SQLite')
    source = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True,
                             isolation_level=None, timeout=5)
    source.row_factory = sqlite3.Row
    source.execute('PRAGMA foreign_keys=ON')
    pg = PostgresStateConnection(root, schema=schema)
    try:
        source.execute('BEGIN IMMEDIATE')
        _validate(source)
        expected = table_receipts(source)
        backup = _backup(path, root, expected)
        initialize(pg, seed_history=False)
        with catalog.transaction(pg, immediate=True):
            actual = table_receipts(pg)
            if actual != expected:
                if any(receipt['rows'] for receipt in actual.values()):
                    raise ValueError('PostgreSQL state target differs; refusing to overwrite')
                pg.execute('SET CONSTRAINTS ALL DEFERRED')
                for table, columns in sorted(catalog.REQUIRED_TABLE_COLUMNS.items()):
                    names = ','.join(sorted(columns))
                    cursor = source.execute(f'SELECT {names} FROM "{table}"')
                    while rows := cursor.fetchmany(1000):
                        pg.executemany(f'INSERT INTO "{table}" ({names}) VALUES '
                                       f'({",".join("?" for _ in columns)})',
                                       (tuple(row) for row in rows))
                pg.execute('SET CONSTRAINTS ALL IMMEDIATE')
            _validate(pg)
            if table_receipts(pg) != expected:
                raise ValueError('PostgreSQL row parity failed; activation refused')
        # Re-check the committed target under the same cooperative writer fence.
        with catalog.transaction(pg, immediate=True):
            if table_receipts(pg) != expected:
                raise ValueError('PostgreSQL target changed before activation')
            # A quiesced SQLite checkpoint removes sidecars before replacement.
            source.commit()
            checkpoint = source.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            if checkpoint is not None and checkpoint[0] != 0:
                raise ValueError('SQLite reader/writer prevents checkpoint; stop it and retry')
            source.close()
            write_locator(path, root=root, schema=schema, backup=str(backup))
        return dict(backend='postgresql', already_active=False, backup=str(backup), tables=expected)
    finally:
        source.close()
        pg.close()


def initialize_postgres_state(path: Path, *, root: Path, schema: str = 'state') -> None:
    if path.exists() or path.is_symlink():
        if not is_postgres_locator(path):
            raise ValueError('existing SQLite state requires explicit migrate-state-postgres')
        locator = read_locator(path)
        if locator['root'] != str(root.resolve()) or locator['schema'] != schema:
            raise ValueError('existing state locator target mismatch')
    pg = PostgresStateConnection(root, schema=schema)
    try:
        initialize(pg)
        if not path.exists():
            write_locator(path, root=root, schema=schema)
    finally:
        pg.close()
