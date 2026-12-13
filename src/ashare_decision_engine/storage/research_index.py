"""Local PostgreSQL index of immutable public research receipts and manifests.

The research schema is separate from accepted state v7 datasets and watermarks.
Only an explicit registration may initialize it. Readers always run read-only.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.quote_review import check_scope
from ashare_decision_engine.storage import state_schema
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256
from ashare_decision_engine.storage.catalog import transaction
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.state_connection import PostgresStateConnection
from ashare_decision_engine.storage.state_locator import read_locator

_FORMAT = "public-research-index.v1"
_COLUMNS = "receipt_sha256, manifest_sha256, kind, scope, decision_time, status"
_DDL = (
    """CREATE TABLE research_index_metadata (
        singleton boolean PRIMARY KEY CHECK (singleton),
        format text NOT NULL, fingerprint text NOT NULL
    )""",
    """CREATE TABLE receipt_index (
        workspace text NOT NULL CHECK (workspace ~ '^[0-9a-f]{64}$'),
        receipt_sha256 text COLLATE "C" NOT NULL CHECK (receipt_sha256 ~ '^[0-9a-f]{64}$'),
        manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
        kind text NOT NULL CHECK (kind IN ('month', 'stock', 'quote')),
        scope text NOT NULL,
        decision_time timestamptz NOT NULL CHECK (isfinite(decision_time)),
        status text NOT NULL,
        PRIMARY KEY (workspace, receipt_sha256),
        CHECK (CASE WHEN kind = 'month' THEN scope ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'
                    ELSE scope ~ '^[0-9]{6}[.](SH|SZ)@[0-9]{4}-[0-9]{2}-[0-9]{2}$' END),
        CHECK (status IN ('PARTIAL','CONFLICT','UNAVAILABLE') OR
               (kind = 'quote' AND status IN ('RECONCILED','DEGRADED')) OR
               (kind <> 'quote' AND status = 'COMPLETE'))
    )""",
    """CREATE INDEX receipt_scope_history ON receipt_index
       (workspace, kind, scope, decision_time DESC, receipt_sha256 DESC)""",
)


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("an explicit research clock with UTC offset is required")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class IndexEntry:
    receipt_sha256: str
    manifest_sha256: str
    kind: str
    scope: str
    decision_time: datetime
    status: str

    def __post_init__(self) -> None:
        require_sha256(self.receipt_sha256, field_name="receipt")
        require_sha256(self.manifest_sha256, field_name="manifest")
        timestamp = _utc(self.decision_time)
        object.__setattr__(self, "decision_time", timestamp)
        if self.kind not in ("month", "stock", "quote") or type(self.scope) is not str:
            raise ValueError("invalid research kind or scope")
        success = ("RECONCILED", "DEGRADED") if self.kind == "quote" else ("COMPLETE",)
        if self.status not in (*success, "PARTIAL", "CONFLICT", "UNAVAILABLE"):
            raise ValueError("invalid research status")
        if self.kind == "month":
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", self.scope):
                raise ValueError("invalid research month")
            first = date.fromisoformat(self.scope + "-01")
            if first >= timestamp.astimezone(ZoneInfo("Asia/Shanghai")).date().replace(day=1):
                raise ValueError("research month must have ended")
        else:
            symbol, _, day = self.scope.partition("@")
            session = date.fromisoformat(day)
            if session.isoformat() != day:
                raise ValueError("invalid research session")
            check_scope(symbol, session, timestamp)


def _fingerprint(connection: PostgresStateConnection) -> str:
    digest = state_schema.structure_hash(connection)
    return hashlib.sha256("\n".join((*_DDL, digest)).encode()).hexdigest()


def _open_schema(connection: PostgresStateConnection, *, write: bool) -> bool:
    if state_schema.schema_errors(connection):
        raise ValueError("invalid PostgreSQL state schema")
    # PostgresStateConnection validates the state identifier before use. This
    # private connection is closed after one transaction, including on error.
    schema = "research" + connection.schema.removeprefix("state")
    if write:
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (f"ashare.{schema}",)
        )
    owner = connection.execute(
        "SELECT pg_get_userbyid(nspowner) = current_user FROM pg_namespace WHERE nspname=?",
        (schema,),
    ).fetchone()
    if owner is None:
        if not write:
            return False
        connection.execute(f'CREATE SCHEMA "{schema}"')
    elif not owner[0]:
        raise ValueError("foreign PostgreSQL research schema")
    connection.schema = schema
    connection.execute(f'SET LOCAL search_path TO "{schema}", pg_catalog')
    if owner is None:
        for statement in _DDL:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO research_index_metadata VALUES (true, ?, ?)",
            (_FORMAT, _fingerprint(connection)),
        )
    else:
        if state_schema.table_names(connection) != {"research_index_metadata", "receipt_index"}:
            raise ValueError("unrecognized PostgreSQL research schema")
        marker = connection.execute(
            "SELECT format, fingerprint FROM research_index_metadata WHERE singleton"
        ).fetchone()
        if marker is None or tuple(marker) != (_FORMAT, _fingerprint(connection)):
            raise ValueError("PostgreSQL research index schema drift")
    return True


class ResearchIndex:
    """Keep all versions for a scope. Never silently rebind a registered receipt."""

    def __init__(self, layout: LakeLayout):
        self._layout = layout
        self._workspace = hashlib.sha256(str(layout.root).encode()).hexdigest()

    @contextmanager
    def _session(self, *, write: bool = False) -> Iterator[PostgresStateConnection | None]:
        try:
            locator = read_locator(self._layout.state_db)
        except (OSError, ValueError, RecursionError):
            raise ValueError("valid local PostgreSQL state locator required") from None
        root = Path(locator["root"])
        if self._layout._repo_root is not None and root != self._layout._repo_root:
            raise ValueError("PostgreSQL locator belongs to a different repository")
        with (
            closing(
                PostgresStateConnection(root, schema=locator["schema"], read_only=not write)
            ) as connection,
            transaction(connection),
        ):
            yield connection if _open_schema(connection, write=write) else None

    def _find(self, connection: PostgresStateConnection, receipt_sha256: str) -> IndexEntry | None:
        row = connection.execute(
            f"SELECT {_COLUMNS} FROM receipt_index WHERE workspace=? AND receipt_sha256=?",
            (self._workspace, receipt_sha256),
        ).fetchone()
        return IndexEntry(*row) if row else None

    def register(self, entry: IndexEntry) -> bool:
        """Publish a verified artifact pointer last. A byte-identical retry returns False."""
        if type(entry) is not IndexEntry:
            raise ValueError("invalid research index entry")
        with self._session(write=True) as connection:
            if connection is None:
                raise RuntimeError("research index initialization failed")
            previous = self._find(connection, entry.receipt_sha256)
            if previous is not None:
                if previous != entry:
                    raise ValueError("conflicting research receipt registration")
                return False
            connection.execute(
                f"INSERT INTO receipt_index (workspace, {_COLUMNS}) VALUES (?,?,?,?,?,?,?)",
                (self._workspace, *astuple(entry)),
            )
            return True

    def get(self, receipt_sha256: str) -> IndexEntry:
        require_sha256(receipt_sha256, field_name="receipt")
        with self._session() as connection:
            entry = self._find(connection, receipt_sha256) if connection else None
            if entry is None:
                raise ValueError("research receipt not registered")
            return entry

    def list_entries(
        self, *, as_of: datetime | None = None, kind: str | None = None, scope: str | None = None
    ) -> list[IndexEntry]:
        """List metadata newest first. The cutoff is inclusive of the review decision time."""
        filters = ["workspace=?"]
        params: list[str | datetime] = [self._workspace]
        if as_of is not None:
            filters.append("decision_time<=?")
            params.append(_utc(as_of))
        if kind is not None:
            if kind not in ("month", "quote", "stock"):
                raise ValueError("invalid research kind")
            filters.append("kind=?")
            params.append(kind)
        if scope is not None:
            if type(scope) is not str or "\x00" in scope:
                raise ValueError("invalid research scope")
            filters.append("scope=?")
            params.append(scope)
        with self._session() as connection:
            if connection is None:
                return []
            rows = connection.execute(
                f"SELECT {_COLUMNS} FROM receipt_index WHERE {' AND '.join(filters)} "
                "ORDER BY decision_time DESC, receipt_sha256 DESC",
                params,
            )
            return [IndexEntry(*row) for row in rows]
