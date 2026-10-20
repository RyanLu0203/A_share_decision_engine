"""Native PostgreSQL operational schema, validation and drift detection."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from ashare_decision_engine.storage.state_connection import PostgresStateConnection
from ashare_decision_engine.storage.state_schema_contract import TABLE_DDL

UTC_FUNCTION = r"""
CREATE FUNCTION state_valid_utc(v text) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
BEGIN
    IF v !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$'
       OR substring(v, 1, 4) = '0000'
       OR substring(v, 12, 2) > '23'
       OR substring(v, 18, 2) > '59' THEN RETURN false; END IF;
    RETURN to_char(v::timestamp, 'YYYY-MM-DD"T"HH24:MI:SS') = substring(v, 1, 19);
EXCEPTION WHEN OTHERS THEN RETURN false;
END
$$
"""
INSTANT_FUNCTION = """
CREATE FUNCTION state_utc_instant(v text) RETURNS timestamp
LANGUAGE sql IMMUTABLE STRICT AS $$ SELECT v::timestamp $$
"""
META_DDL = """
CREATE TABLE state_backend_metadata (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    application_id bigint NOT NULL,
    schema_version integer NOT NULL,
    contract_hash text NOT NULL,
    structure_hash text NOT NULL
)
"""


def validation_rules(table: str) -> tuple[str, ...]:
    # Shared domain metadata, not SQLite DDL or an in-memory SQLite database.
    from ashare_decision_engine.storage import catalog as c

    rules: list[str] = []

    def add(column: str, nullable: bool, expression: str) -> None:
        rules.append(f'("{column}" IS NULL OR ({expression}))' if nullable else expression)

    for column, nullable in c._UTC_TIMESTAMP_COLUMNS.get(table, ()):
        add(column, nullable, f'state_valid_utc("{column}")')
    for column, nullable in c._NONNEGATIVE_INTEGER_COLUMNS.get(table, ()):
        add(column, nullable, f'"{column}" >= 0')
    for column, nullable in c._POSITIVE_INTEGER_COLUMNS.get(table, ()):
        add(column, nullable, f'"{column}" > 0')
    for column, nullable, lower, upper in c._FINITE_REAL_COLUMNS.get(table, ()):
        add(column, nullable, f'"{column}" BETWEEN {lower} AND {upper}')
    for column, nullable in c._NONEMPTY_TEXT_COLUMNS.get(table, ()):
        add(column, nullable, f'length("{column}") > 0')
    for column, nullable in c._SHA256_TEXT_COLUMNS.get(table, ()):
        add(column, nullable, f'"{column}" ~ \'^[0-9a-f]{{64}}$\'')
    for column, nullable, allowed in c._ENUM_TEXT_COLUMNS.get(table, ()):
        values = ', '.join(c._sql_text_literal(value) for value in allowed)
        add(column, nullable, f'"{column}" IN ({values})')
    # PG has exact microsecond comparisons; do not retain SQLite Julian rounding.
    rules.extend(rule.replace('julianday(', 'state_utc_instant(')
                 for rule in c._cross_field_validation_rules(table, None))
    return tuple(rules)


def ddl_statements() -> tuple[str, ...]:
    from ashare_decision_engine.storage import catalog as c

    checks = tuple(
        f'ALTER TABLE "{table}" ADD CONSTRAINT "{table}_canonical_values" '
        f'CHECK (({" AND ".join(f"({rule})" for rule in validation_rules(table))}) IS TRUE)'
        for table in sorted(c.REQUIRED_OPERATIONAL_TABLES) if validation_rules(table)
    )
    indexes = tuple(
        f'CREATE INDEX "{name}" ON "{table}" (' + ', '.join(f'"{col}"' for col in cols) + ')'
        for name, (table, cols) in sorted(c._REQUIRED_OPERATIONAL_INDEX_DEFINITIONS.items())
    )
    return (UTC_FUNCTION, INSTANT_FUNCTION, *TABLE_DDL, *checks, *indexes, META_DDL)


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':'),
                                     default=str).encode()).hexdigest()


def structure_hash(connection: PostgresStateConnection) -> str:
    """Capture columns/defaults, checks/FKs, indexes, functions, triggers and RLS.

    Stored baseline is bound to this code's DDL hash. This detects accidental
    schema drift; database-owner/admin tampering is outside this local boundary.
    """
    queries = (
        "SELECT c.relname,c.relkind,c.relrowsecurity,c.relforcerowsecurity,"
        "pg_get_userbyid(c.relowner),c.relacl::text FROM pg_class c JOIN pg_namespace n "
        "ON n.oid=c.relnamespace WHERE n.nspname=? ORDER BY c.relname",
        "SELECT c.relname,a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,"
        "a.attidentity,a.attgenerated,pg_get_expr(d.adbin,d.adrelid) FROM pg_attribute a "
        "JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum "
        "WHERE n.nspname=? AND a.attnum>0 AND NOT a.attisdropped ORDER BY c.relname,a.attnum",
        "SELECT c.relname,k.conname,k.convalidated,pg_get_constraintdef(k.oid) "
        "FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n "
        "ON n.oid=c.relnamespace WHERE n.nspname=? ORDER BY c.relname,k.conname",
        "SELECT c.relname,i.indisvalid,i.indisready,pg_get_indexdef(i.indexrelid) "
        "FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_namespace n "
        "ON n.oid=c.relnamespace WHERE n.nspname=? ORDER BY c.relname",
        "SELECT p.proname,pg_get_functiondef(p.oid) FROM pg_proc p JOIN pg_namespace n "
        "ON n.oid=p.pronamespace WHERE n.nspname=? ORDER BY p.proname",
        "SELECT c.relname,k.conname,t.tgtype,t.tgenabled,t.tgisinternal,"
        "CASE WHEN t.tgisinternal THEN NULL ELSE pg_get_triggerdef(t.oid) END FROM pg_trigger t "
        "JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "LEFT JOIN pg_constraint k ON k.oid=t.tgconstraint "
        "WHERE n.nspname=? ORDER BY c.relname,k.conname,t.tgtype,t.tgenabled,t.tgisinternal,6",
    )
    return _hash([list(map(tuple, connection.execute(q, (connection.schema,)).fetchall()))
                  for q in queries])


def table_names(connection: PostgresStateConnection) -> frozenset[str]:
    return frozenset(str(row[0]) for row in connection.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname=?", (connection.schema,)))


def metadata(connection: PostgresStateConnection) -> tuple[int, int, str, str]:
    row = connection.execute('SELECT application_id,schema_version,contract_hash,structure_hash '
                             'FROM state_backend_metadata WHERE singleton').fetchone()
    if row is None:
        raise ValueError('PostgreSQL state ownership marker missing')
    return int(row[0]), int(row[1]), str(row[2]), str(row[3])


def schema_errors(connection: PostgresStateConnection) -> tuple[str, ...]:
    from ashare_decision_engine.storage.catalog import LATEST_SCHEMA_VERSION, STATE_APPLICATION_ID

    application, version, contract, structure = metadata(connection)
    errors = []
    if application != STATE_APPLICATION_ID or version != LATEST_SCHEMA_VERSION:
        errors.append('PostgreSQL state ownership/version mismatch')
    if contract != _hash(ddl_statements()):
        errors.append('PostgreSQL state contract differs from installed code')
    if structure != structure_hash(connection):
        errors.append('PostgreSQL state schema drift detected')
    return tuple(errors)


def initialize(connection: PostgresStateConnection, *, seed_history: bool = True) -> int:
    from ashare_decision_engine.storage.catalog import (
        LATEST_SCHEMA_VERSION,
        STATE_APPLICATION_ID,
        StateDatabaseIntegrityError,
        StateDatabaseOwnershipError,
        transaction,
    )

    with transaction(connection, immediate=True):
        exists = connection.execute('SELECT 1 FROM pg_namespace WHERE nspname=?',
                                    (connection.schema,)).fetchone()
        if exists:
            if 'state_backend_metadata' not in table_names(connection):
                raise StateDatabaseOwnershipError('refusing to claim an existing PostgreSQL schema')
            errors = schema_errors(connection)
            if errors:
                raise StateDatabaseIntegrityError('; '.join(errors))
            return LATEST_SCHEMA_VERSION
        connection.raw.execute(f'CREATE SCHEMA "{connection.schema}"')
        for statement in ddl_statements():
            connection.raw.execute(statement)
        connection.execute('INSERT INTO state_backend_metadata VALUES (true,?,?,?,?)',
                           (STATE_APPLICATION_ID, LATEST_SCHEMA_VERSION,
                            _hash(ddl_statements()), structure_hash(connection)))
        if seed_history:
            connection.execute('INSERT INTO schema_migrations VALUES (?,?,?)',
                               (LATEST_SCHEMA_VERSION, 'native PostgreSQL schema 7',
                                datetime.now(UTC).isoformat().replace('+00:00', 'Z')))
    return LATEST_SCHEMA_VERSION


def integrity_errors(connection: PostgresStateConnection) -> tuple[str, ...]:
    """Logical row/FK verification, not a physical PostgreSQL page audit."""
    from ashare_decision_engine.storage.catalog import REQUIRED_OPERATIONAL_TABLES

    errors: list[str] = []
    for table in sorted(REQUIRED_OPERATIONAL_TABLES):
        rules = validation_rules(table)
        if rules and connection.execute(
            f'SELECT 1 FROM "{table}" WHERE ({" AND ".join(rules)}) IS NOT TRUE LIMIT 1'
        ).fetchone():
            errors.append(f'canonical value violation in {table}')
    foreign_keys = connection.execute(
        "SELECT child.relname,ca.attname,parent.relname,pa.attname FROM pg_constraint k "
        "JOIN pg_class child ON child.oid=k.conrelid "
        "JOIN pg_namespace n ON n.oid=child.relnamespace "
        "JOIN pg_class parent ON parent.oid=k.confrelid "
        "JOIN pg_attribute ca ON ca.attrelid=child.oid AND ca.attnum=k.conkey[1] "
        "JOIN pg_attribute pa ON pa.attrelid=parent.oid AND pa.attnum=k.confkey[1] "
        "WHERE n.nspname=? AND k.contype='f'", (connection.schema,))
    for child, column, parent, referenced in foreign_keys:
        if connection.execute(
            f'SELECT 1 FROM "{child}" c WHERE c."{column}" IS NOT NULL AND NOT EXISTS '
            f'(SELECT 1 FROM "{parent}" p WHERE p."{referenced}"=c."{column}") LIMIT 1'
        ).fetchone():
            errors.append(f'foreign key violation in {child}.{column}')
    return tuple(errors)
