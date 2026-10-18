"""PostgreSQL registry transport and explicit legacy compatibility types.

The query dialect at the registry boundary uses qmark parameters. Values always
travel separately through psycopg; SQL text is never interpolated with values.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeAlias

from ashare_decision_engine.storage.postgres import connect


class StateTransportError(RuntimeError):
    """Sanitized PostgreSQL transport/query error (no credentials or row contents)."""


class StateConstraintError(StateTransportError):
    """A PostgreSQL integrity constraint rejected the operation."""


DATABASE_ERRORS = (sqlite3.Error, StateTransportError)
INTEGRITY_ERRORS = (sqlite3.IntegrityError, StateConstraintError)


class StateRow(Sequence[Any]):
    def __init__(self, names: tuple[str, ...], values: Sequence[Any]):
        self._names = names
        self._values = tuple(int(v) if isinstance(v, Decimal) and v == v.to_integral_value()
                             else v for v in values)

    def __getitem__(self, key: Any) -> Any:
        return self._values[self._names.index(key) if isinstance(key, str) else key]

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> tuple[str, ...]:
        return self._names


def qmark_sql(query: str) -> str:
    """Translate only unquoted qmarks; support SQL quotes and comments.

    Dollar-quoted SQL belongs to the native schema API, not registry queries.
    Percent signs must be escaped even inside SQL literals for psycopg binding.
    """
    token = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*(?:\n|$)|/\*.*?\*/|\?", re.S)
    parts: list[str] = []
    position = 0
    for match in token.finditer(query):
        parts.append(query[position:match.start()].replace('%', '%%'))
        parts.append('%s' if match[0] == '?' else match[0].replace('%', '%%'))
        position = match.end()
    parts.append(query[position:].replace('%', '%%'))
    return ''.join(parts)


class StateCursor:
    def __init__(self, cursor: Any):
        self._cursor = cursor
        self._names = tuple(c.name for c in cursor.description or ())

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    def fetchone(self) -> StateRow | None:
        row = self._cursor.fetchone()
        return None if row is None else StateRow(self._names, row)

    def fetchall(self) -> list[StateRow]:
        return [StateRow(self._names, row) for row in self._cursor.fetchall()]

    def fetchmany(self, size: int = 1) -> list[StateRow]:
        return [StateRow(self._names, row) for row in self._cursor.fetchmany(size)]

    def __iter__(self) -> Iterator[StateRow]:
        while (row := self.fetchone()) is not None:
            yield row


class PostgresStateConnection:
    backend = 'postgresql'

    def __init__(self, root: Path, *, schema: str = 'state', read_only: bool = False):
        if re.fullmatch(r'state(?:_[a-z0-9_]{1,48})?', schema) is None:
            raise ValueError('invalid state schema')
        self.root, self.schema = root.resolve(), schema
        self.raw: Any = None
        try:
            self.raw = connect(self.root)
            self.raw.autocommit = True
            self.raw.execute(f'SET search_path TO "{schema}", pg_catalog')
            self.raw.execute("SET TIME ZONE 'UTC'")
            if read_only:
                self.raw.execute('SET default_transaction_read_only = on')
        except Exception:
            if self.raw is not None:
                self.raw.close()
            raise StateTransportError('PostgreSQL state connection unavailable') from None

    @property
    def in_transaction(self) -> bool:
        from psycopg.pq import TransactionStatus
        return bool(self.raw.info.transaction_status != TransactionStatus.IDLE)

    def execute(self, query: str, parameters: Sequence[Any] = ()) -> StateCursor:
        import psycopg
        try:
            return StateCursor(self.raw.execute(qmark_sql(query), tuple(parameters)))
        except psycopg.IntegrityError:
            raise StateConstraintError('PostgreSQL state constraint rejected operation') from None
        except psycopg.Error:
            raise StateTransportError('PostgreSQL state query failed') from None

    def executemany(self, query: str, parameters: Iterable[Sequence[Any]]) -> StateCursor:
        import psycopg
        try:
            cursor = self.raw.cursor()
            cursor.executemany(qmark_sql(query), parameters)
            return StateCursor(cursor)
        except psycopg.IntegrityError:
            raise StateConstraintError('PostgreSQL state constraint rejected operation') from None
        except psycopg.Error:
            raise StateTransportError('PostgreSQL state query failed') from None

    def commit(self) -> None:
        self.execute('COMMIT')

    def rollback(self) -> None:
        self.execute('ROLLBACK')

    def close(self) -> None:
        self.raw.close()


# Runtime unions also support the registry's strict isinstance boundary checks.
StateConnection: TypeAlias = sqlite3.Connection | PostgresStateConnection  # noqa: UP040
RegistryRow: TypeAlias = sqlite3.Row | StateRow  # noqa: UP040
