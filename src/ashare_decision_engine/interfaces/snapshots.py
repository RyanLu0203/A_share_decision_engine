"""Read-only journal lookup and byte-validated persisted views. No factories/providers."""

import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager

from ashare_decision_engine.storage._decision_snapshot_io import resolve_existing_root
from ashare_decision_engine.storage.catalog import connect_state_database
from ashare_decision_engine.storage.daily_decision import (
    LoadedDailyDecisionSnapshot,
    load_daily_decision_snapshot,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.state_connection import StateConnection, StateTransportError


class SnapshotUnavailable(ValueError):
    """No trusted presentation is possible for a journal entry."""


class SnapshotReader:
    def __init__(self, layout: LakeLayout):
        self.layout = layout

    @contextmanager
    def _connection(self) -> Iterator[StateConnection]:
        path = self.layout.state_db
        resolve_existing_root(path.parent)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise SnapshotUnavailable("journal is not a regular file")
        connection = connect_state_database(path, read_only=True)
        try:
            yield connection
        finally:
            connection.close()

    def _load(self, row: tuple[object, ...]) -> LoadedDailyDecisionSnapshot:
        reference = ManifestRef(path=str(row[1]), sha256=str(row[2]))
        loaded = load_daily_decision_snapshot(self.layout, reference)
        if loaded.manifest.run_id != row[0]:
            raise SnapshotUnavailable("journal identity differs from immutable bundle")
        return loaded

    def history(self, *, limit: int, offset: int) -> tuple[LoadedDailyDecisionSnapshot, ...]:
        if not 1 <= limit <= 50 or not 0 <= offset <= 100_000:
            raise ValueError("pagination outside bounds")
        if not self.layout.state_db.exists() and not self.layout.state_db.is_symlink():
            return ()
        try:
            with self._connection() as connection:
                rows = connection.execute(
                    "SELECT run_id, output_manifest_path, output_manifest_hash FROM daily_runs "
                    "WHERE status IN ('SUCCESS','DEGRADED','FAILED') "
                    "ORDER BY decision_time DESC, run_id DESC LIMIT ? OFFSET ?", (limit, offset),
                ).fetchall()
            return tuple(self._load(tuple(row)) for row in rows)
        except (OSError, sqlite3.Error, StateTransportError, TypeError, ValueError) as error:
            raise SnapshotUnavailable("journal or persisted snapshot failed validation") from error

    def get(self, run_id: str) -> LoadedDailyDecisionSnapshot | None:
        if re.fullmatch(r"[0-9a-f]{64}", run_id) is None:
            raise ValueError("invalid run identity")
        if not self.layout.state_db.exists() and not self.layout.state_db.is_symlink():
            return None
        try:
            with self._connection() as connection:
                row = connection.execute(
                    "SELECT run_id, output_manifest_path, output_manifest_hash FROM daily_runs "
                    "WHERE run_id=? AND status IN ('SUCCESS','DEGRADED','FAILED')", (run_id,),
                ).fetchone()
            return None if row is None else self._load(tuple(row))
        except (OSError, sqlite3.Error, StateTransportError, TypeError, ValueError) as error:
            raise SnapshotUnavailable("journal or persisted snapshot failed validation") from error
