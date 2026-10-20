from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Final

from ashare_decision_engine.storage.state_connection import (
    DATABASE_ERRORS,
    PostgresStateConnection,
    StateConnection,
)

# ASCII "ASDE". SQLite application_id prevents this project from claiming an
# unrelated database that happens to be configured as storage.state_db.
STATE_APPLICATION_ID: Final = 0x41534445
LATEST_SCHEMA_VERSION: Final = 7

REQUIRED_TABLE_COLUMNS: Final[dict[str, frozenset[str]]] = {
    "schema_migrations": frozenset({"version", "name", "applied_at"}),
    "provider_runs": frozenset(
        {
            "run_id",
            "provider",
            "dataset",
            "request_hash",
            "started_at",
            "ended_at",
            "status",
            "expected_rows",
            "received_rows",
            "accepted_rows",
            "rejected_rows",
            "schema_fingerprint",
            "warning_count",
            "error_category",
            "code_commit",
            "config_hash",
        }
    ),
    "watermarks": frozenset(
        {
            "dataset",
            "last_successful_event_date",
            "last_dataset_version",
            "last_run_id",
            "updated_at",
        }
    ),
    "dataset_versions": frozenset(
        {
            "dataset_version",
            "dataset",
            "manifest_path",
            "manifest_hash",
            "created_at",
            "row_count",
            "min_event_time",
            "max_event_time",
            "quality_status",
        }
    ),
    "snapshot_registry": frozenset(
        {
            "snapshot_id",
            "decision_time",
            "manifest_path",
            "manifest_hash",
            "code_commit",
            "config_hash",
            "policy_version",
            "model_version",
            "status",
            "supersedes_snapshot_id",
        }
    ),
    "portfolio_positions": frozenset(
        {
            "portfolio_id",
            "symbol",
            "quantity",
            "average_cost",
            "acquired_at",
            "source",
            "effective_from",
            "effective_to",
        }
    ),
    "cash_ledger": frozenset(
        {"portfolio_id", "event_id", "event_time", "amount", "event_type", "note"}
    ),
    "watchlist": frozenset(
        {"symbol", "effective_from", "effective_to", "thesis", "invalidation", "tags"}
    ),
    "decision_log": frozenset(
        {
            "snapshot_id",
            "symbol",
            "action",
            "prior_action",
            "score",
            "probability",
            "target_weight_low",
            "target_weight_high",
            "reason_json",
            "status",
        }
    ),
    "manual_overrides": frozenset(
        {
            "override_id",
            "effective_from",
            "effective_to",
            "scope",
            "value_json",
            "reason",
            "created_at",
        }
    ),
    "normalization_failures": frozenset(
        {
            "run_id",
            "manifest_path",
            "manifest_hash",
            "normalizer_version",
            "failure_kind",
        }
    ),
    "daily_runs": frozenset(
        {
            "run_id",
            "idempotency_key",
            "portfolio_id",
            "decision_time",
            "operations_version",
            "code_commit",
            "config_hash",
            "mode",
            "status",
            "operational_health",
            "started_at",
            "ended_at",
            "attempt_count",
            "warning_count",
            "failure_category",
            "output_manifest_path",
            "output_manifest_hash",
        }
    ),
    "daily_job_attempts": frozenset(
        {
            "run_id",
            "job_name",
            "attempt_no",
            "status",
            "started_at",
            "ended_at",
            "warning_count",
            "failure_category",
            "output_manifest_path",
            "output_manifest_hash",
        }
    ),
    "daily_decision_registry": frozenset(
        {
            "snapshot_id",
            "run_id",
            "decision_time",
            "portfolio_id",
            "input_snapshot_id",
            "decision_id",
            "manifest_path",
            "manifest_hash",
            "code_commit",
            "config_hash",
            "portfolio_policy_version",
            "action_policy_version",
            "operational_health",
            "decision_readiness",
            "registered_at",
            "previous_snapshot_id",
        }
    ),
    "paper_decision_reviews": frozenset(
        {
            "review_id",
            "snapshot_id",
            "status",
            "reviewed_at",
            "registered_at",
            "manifest_path",
            "manifest_hash",
            "warning_count",
            "failure_category",
        }
    ),
}
REQUIRED_OPERATIONAL_TABLES: Final[frozenset[str]] = frozenset(REQUIRED_TABLE_COLUMNS)
_REQUIRED_OPERATIONAL_INDEX_DEFINITIONS: Final[dict[str, tuple[str, tuple[str, ...]]]] = {
    "idx_provider_runs_dataset_started": (
        "provider_runs",
        ("dataset", "started_at"),
    ),
    "idx_dataset_versions_dataset_created": (
        "dataset_versions",
        ("dataset", "created_at"),
    ),
    "idx_snapshot_registry_decision_time": (
        "snapshot_registry",
        ("decision_time",),
    ),
    "idx_portfolio_positions_effective": (
        "portfolio_positions",
        ("portfolio_id", "effective_from", "effective_to"),
    ),
    "idx_watchlist_effective": (
        "watchlist",
        ("symbol", "effective_from", "effective_to"),
    ),
    "idx_decision_log_symbol": (
        "decision_log",
        ("symbol", "snapshot_id"),
    ),
    "idx_daily_runs_portfolio_decision_time": (
        "daily_runs",
        ("portfolio_id", "decision_time"),
    ),
    "idx_daily_runs_status_started": (
        "daily_runs",
        ("status", "started_at"),
    ),
    "idx_daily_job_attempts_status_started": (
        "daily_job_attempts",
        ("status", "started_at"),
    ),
    "idx_daily_decision_registry_portfolio_decision_time": (
        "daily_decision_registry",
        ("portfolio_id", "decision_time"),
    ),
    "idx_daily_decision_registry_decision_id": (
        "daily_decision_registry",
        ("decision_id",),
    ),
    "idx_paper_decision_reviews_snapshot_reviewed": (
        "paper_decision_reviews",
        ("snapshot_id", "reviewed_at"),
    ),
}
REQUIRED_OPERATIONAL_INDEXES: Final[frozenset[str]] = frozenset(
    _REQUIRED_OPERATIONAL_INDEX_DEFINITIONS
)

_V1_TABLE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "schema_migrations",
        "provider_runs",
        "watermarks",
        "dataset_versions",
        "snapshot_registry",
    }
)
_V1_TABLE_COLUMNS: Final[dict[str, frozenset[str]]] = {
    name: REQUIRED_TABLE_COLUMNS[name] for name in _V1_TABLE_NAMES
}
_V1_INDEX_DEFINITIONS: Final[dict[str, tuple[str, tuple[str, ...]]]] = {
    name: _REQUIRED_OPERATIONAL_INDEX_DEFINITIONS[name]
    for name in (
        "idx_provider_runs_dataset_started",
        "idx_dataset_versions_dataset_created",
        "idx_snapshot_registry_decision_time",
    )
}

# Each tuple is (column, nullable). Timestamps in mutable state are canonical
# UTC ISO-8601 values ending in ``Z``; date-only watermarks are intentionally
# excluded from this contract.
_UTC_TIMESTAMP_COLUMNS: Final[dict[str, tuple[tuple[str, bool], ...]]] = {
    "schema_migrations": (("applied_at", False),),
    "provider_runs": (("started_at", False), ("ended_at", True)),
    "dataset_versions": (
        ("created_at", False),
        ("min_event_time", True),
        ("max_event_time", True),
    ),
    "watermarks": (("updated_at", False),),
    "snapshot_registry": (("decision_time", False),),
    "portfolio_positions": (
        ("acquired_at", False),
        ("effective_from", False),
        ("effective_to", True),
    ),
    "cash_ledger": (("event_time", False),),
    "watchlist": (("effective_from", False), ("effective_to", True)),
    "manual_overrides": (
        ("effective_from", False),
        ("effective_to", True),
        ("created_at", False),
    ),
    "daily_runs": (
        ("decision_time", False),
        ("started_at", False),
        ("ended_at", True),
    ),
    "daily_job_attempts": (("started_at", False), ("ended_at", True)),
    "daily_decision_registry": (
        ("decision_time", False),
        ("registered_at", False),
    ),
    "paper_decision_reviews": (
        ("reviewed_at", False),
        ("registered_at", False),
    ),
}

# Each tuple is (column, nullable). SQLite affinity alone does not prevent a
# REAL value such as 1.5 from being stored in an INTEGER column.
_NONNEGATIVE_INTEGER_COLUMNS: Final[dict[str, tuple[tuple[str, bool], ...]]] = {
    "provider_runs": (
        ("expected_rows", True),
        ("received_rows", True),
        ("accepted_rows", True),
        ("rejected_rows", True),
        ("warning_count", False),
    ),
    "dataset_versions": (("row_count", False),),
    "portfolio_positions": (("quantity", False),),
    "daily_runs": (("attempt_count", False), ("warning_count", False)),
    "daily_job_attempts": (("warning_count", False),),
    "paper_decision_reviews": (("warning_count", False),),
}

# Each tuple is (column, nullable). Attempt ordinals start at one; unlike
# nonnegative counters, zero never identifies an actual execution attempt.
_POSITIVE_INTEGER_COLUMNS: Final[dict[str, tuple[tuple[str, bool], ...]]] = {
    "daily_job_attempts": (("attempt_no", False),),
}

# Each tuple is (column, nullable, lower bound, upper bound). Explicit finite
# bounds reject NaN/Infinity and non-numeric storage classes at the DB edge.
_FINITE_REAL_COLUMNS: Final[dict[str, tuple[tuple[str, bool, str, str], ...]]] = {
    "portfolio_positions": (("average_cost", False, "0", "1.7976931348623157e308"),),
    "cash_ledger": (
        (
            "amount",
            False,
            "-1.7976931348623157e308",
            "1.7976931348623157e308",
        ),
    ),
    "decision_log": (
        (
            "score",
            True,
            "-1.7976931348623157e308",
            "1.7976931348623157e308",
        ),
        ("probability", True, "0", "1"),
        ("target_weight_low", True, "0", "1"),
        ("target_weight_high", True, "0", "1"),
    ),
}

_NONEMPTY_TEXT_COLUMNS: Final[dict[str, tuple[tuple[str, bool], ...]]] = {
    "normalization_failures": (
        ("run_id", False),
        ("manifest_path", False),
        ("manifest_hash", False),
        ("normalizer_version", False),
        ("failure_kind", False),
    ),
    "daily_runs": (
        ("run_id", False),
        ("portfolio_id", False),
        ("operations_version", False),
        ("code_commit", False),
        ("failure_category", True),
        ("output_manifest_path", True),
    ),
    "daily_job_attempts": (
        ("run_id", False),
        ("failure_category", True),
        ("output_manifest_path", True),
    ),
    "daily_decision_registry": (
        ("run_id", False),
        ("portfolio_id", False),
        ("manifest_path", False),
        ("code_commit", False),
        ("portfolio_policy_version", False),
        ("action_policy_version", False),
    ),
    "paper_decision_reviews": (
        ("manifest_path", True),
        ("failure_category", True),
    ),
}

# SHA-256 identities and references remain exact lowercase hexadecimal TEXT.
# SQLite numeric affinity must never coerce a replay identity into a number.
_SHA256_TEXT_COLUMNS: Final[dict[str, tuple[tuple[str, bool], ...]]] = {
    "daily_runs": (
        ("idempotency_key", False),
        ("config_hash", False),
        ("output_manifest_hash", True),
    ),
    "daily_job_attempts": (("output_manifest_hash", True),),
    "daily_decision_registry": (
        ("snapshot_id", False),
        ("input_snapshot_id", False),
        ("decision_id", False),
        ("manifest_hash", False),
        ("config_hash", False),
        ("previous_snapshot_id", True),
    ),
    "paper_decision_reviews": (
        ("review_id", False),
        ("snapshot_id", False),
        ("manifest_hash", True),
    ),
}

# Each tuple is (column, nullable, allowed values). These enums are persisted
# control-plane state, so spelling drift must fail at the SQLite boundary.
_ENUM_TEXT_COLUMNS: Final[dict[str, tuple[tuple[str, bool, tuple[str, ...]], ...]]] = {
    "daily_runs": (
        ("mode", False, ("HISTORICAL_DRY_RUN", "LIVE_PAPER")),
        ("status", False, ("PENDING", "RUNNING", "SUCCESS", "DEGRADED", "FAILED")),
        ("operational_health", True, ("GREEN", "AMBER", "ORANGE", "RED")),
    ),
    "daily_job_attempts": (
        (
            "job_name",
            False,
            (
                "eod-ingest",
                "normalize-and-validate",
                "build-features",
                "train-or-score",
                "premarket-context-and-ledger",
                "portfolio-and-policy",
                "publish-report",
                "decision-review",
            ),
        ),
        ("status", False, ("RUNNING", "SUCCESS", "DEGRADED", "FAILED")),
    ),
    "daily_decision_registry": (
        ("operational_health", False, ("GREEN", "AMBER", "ORANGE")),
        ("decision_readiness", False, ("RESEARCH_ONLY_DEGRADED",)),
    ),
    "paper_decision_reviews": (("status", False, ("COMPLETE", "DEGRADED", "FAILED")),),
}

# Freeze the historical migration scopes: adding a later table to a validation
# map must not make an earlier migration query a table that does not yet exist.
_V5_VALIDATED_TABLES: Final[frozenset[str]] = frozenset(
    {
        "schema_migrations",
        "provider_runs",
        "watermarks",
        "dataset_versions",
        "snapshot_registry",
        "portfolio_positions",
        "cash_ledger",
        "watchlist",
        "decision_log",
        "manual_overrides",
    }
)
_V6_VALIDATED_TABLES: Final[frozenset[str]] = frozenset(
    {*_V5_VALIDATED_TABLES, "normalization_failures"}
)
_VALIDATED_TABLES: Final[frozenset[str]] = frozenset(
    _UTC_TIMESTAMP_COLUMNS
    | _NONNEGATIVE_INTEGER_COLUMNS
    | _POSITIVE_INTEGER_COLUMNS
    | _FINITE_REAL_COLUMNS
    | _NONEMPTY_TEXT_COLUMNS
    | _SHA256_TEXT_COLUMNS
    | _ENUM_TEXT_COLUMNS
)
REQUIRED_OPERATIONAL_TRIGGERS: Final[frozenset[str]] = frozenset(
    f"validate_{table_name}_{operation}"
    for table_name in _VALIDATED_TABLES
    for operation in ("insert", "update")
)


class UnsupportedSchemaVersionError(RuntimeError):
    """Raised when a database was created by a newer application version."""


class ActiveTransactionError(RuntimeError):
    """Raised when an explicit transaction would unexpectedly be nested."""


class StateDatabaseIntegrityError(RuntimeError):
    """Raised when the declared state schema is incomplete or corrupted."""


class StateDatabaseOwnershipError(RuntimeError):
    """Raised when a configured path points to a database owned by another app."""


@dataclass(frozen=True)
class _ColumnSignature:
    name: str
    declared_type: str
    not_null: bool
    default: str | None
    primary_key_ordinal: int
    hidden: int


@dataclass(frozen=True)
class _ForeignKeySignature:
    referenced_table: str
    from_columns: tuple[str, ...]
    to_columns: tuple[str | None, ...]
    on_update: str
    on_delete: str
    match: str


@dataclass(frozen=True)
class _AutomaticIndexSignature:
    origin: str
    unique: bool
    partial: bool
    key_columns: tuple[tuple[int, str | None, bool, str], ...]


@dataclass(frozen=True)
class TableSignature:
    """Structured SQLite table contract derived from migration DDL."""

    columns: tuple[_ColumnSignature, ...]
    foreign_keys: tuple[_ForeignKeySignature, ...]
    automatic_indexes: tuple[_AutomaticIndexSignature, ...]
    without_rowid: bool
    strict: bool


_SCHEMA_V1_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS provider_runs (
        run_id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        dataset TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        status TEXT NOT NULL,
        expected_rows INTEGER CHECK (expected_rows IS NULL OR expected_rows >= 0),
        received_rows INTEGER CHECK (received_rows IS NULL OR received_rows >= 0),
        accepted_rows INTEGER CHECK (accepted_rows IS NULL OR accepted_rows >= 0),
        rejected_rows INTEGER CHECK (rejected_rows IS NULL OR rejected_rows >= 0),
        schema_fingerprint TEXT,
        warning_count INTEGER NOT NULL DEFAULT 0 CHECK (warning_count >= 0),
        error_category TEXT,
        code_commit TEXT NOT NULL,
        config_hash TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dataset_versions (
        dataset_version TEXT PRIMARY KEY,
        dataset TEXT NOT NULL,
        manifest_path TEXT NOT NULL,
        manifest_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        row_count INTEGER NOT NULL CHECK (row_count >= 0),
        min_event_time TEXT,
        max_event_time TEXT,
        quality_status TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS watermarks (
        dataset TEXT PRIMARY KEY,
        last_successful_event_date TEXT,
        last_dataset_version TEXT REFERENCES dataset_versions(dataset_version),
        last_run_id TEXT REFERENCES provider_runs(run_id),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS snapshot_registry (
        snapshot_id TEXT PRIMARY KEY,
        decision_time TEXT NOT NULL,
        manifest_path TEXT NOT NULL,
        manifest_hash TEXT NOT NULL,
        code_commit TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        policy_version TEXT NOT NULL,
        model_version TEXT,
        status TEXT NOT NULL,
        supersedes_snapshot_id TEXT REFERENCES snapshot_registry(snapshot_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_provider_runs_dataset_started
    ON provider_runs(dataset, started_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_dataset_versions_dataset_created
    ON dataset_versions(dataset, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_snapshot_registry_decision_time
    ON snapshot_registry(decision_time)
    """,
)

_SCHEMA_V2_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS portfolio_positions (
        portfolio_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity >= 0),
        average_cost REAL NOT NULL CHECK (average_cost >= 0),
        acquired_at TEXT NOT NULL,
        source TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        PRIMARY KEY (portfolio_id, symbol, effective_from),
        CHECK (julianday(acquired_at) IS NOT NULL),
        CHECK (julianday(effective_from) IS NOT NULL),
        CHECK (effective_to IS NULL OR julianday(effective_to) IS NOT NULL),
        CHECK (
            effective_to IS NULL
            OR julianday(effective_to) > julianday(effective_from)
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cash_ledger (
        portfolio_id TEXT NOT NULL,
        event_id TEXT PRIMARY KEY,
        event_time TEXT NOT NULL,
        amount REAL NOT NULL,
        event_type TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        CHECK (julianday(event_time) IS NOT NULL)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS watchlist (
        symbol TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        thesis TEXT NOT NULL DEFAULT '',
        invalidation TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY (symbol, effective_from),
        CHECK (julianday(effective_from) IS NOT NULL),
        CHECK (effective_to IS NULL OR julianday(effective_to) IS NOT NULL),
        CHECK (
            effective_to IS NULL
            OR julianday(effective_to) > julianday(effective_from)
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS decision_log (
        snapshot_id TEXT NOT NULL REFERENCES snapshot_registry(snapshot_id),
        symbol TEXT NOT NULL,
        action TEXT NOT NULL,
        prior_action TEXT,
        score REAL,
        probability REAL CHECK (probability IS NULL OR probability BETWEEN 0 AND 1),
        target_weight_low REAL CHECK (
            target_weight_low IS NULL OR target_weight_low BETWEEN 0 AND 1
        ),
        target_weight_high REAL CHECK (
            target_weight_high IS NULL OR target_weight_high BETWEEN 0 AND 1
        ),
        reason_json TEXT NOT NULL,
        status TEXT NOT NULL,
        PRIMARY KEY (snapshot_id, symbol),
        CHECK (
            target_weight_low IS NULL
            OR target_weight_high IS NULL
            OR target_weight_low <= target_weight_high
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS manual_overrides (
        override_id TEXT PRIMARY KEY,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        scope TEXT NOT NULL,
        value_json TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL,
        CHECK (julianday(effective_from) IS NOT NULL),
        CHECK (effective_to IS NULL OR julianday(effective_to) IS NOT NULL),
        CHECK (julianday(created_at) IS NOT NULL),
        CHECK (
            effective_to IS NULL
            OR julianday(effective_to) > julianday(effective_from)
        )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_portfolio_positions_effective
    ON portfolio_positions(portfolio_id, effective_from, effective_to)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_watchlist_effective
    ON watchlist(symbol, effective_from, effective_to)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_decision_log_symbol
    ON decision_log(symbol, snapshot_id)
    """,
)

_SCHEMA_V3_BASE_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE portfolio_positions_v3 (
        portfolio_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (
            typeof(quantity) = 'integer' AND quantity >= 0
        ),
        average_cost REAL NOT NULL CHECK (
            typeof(average_cost) IN ('integer', 'real')
            AND average_cost >= 0
            AND average_cost <= 1.7976931348623157e308
        ),
        acquired_at TEXT NOT NULL,
        source TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        PRIMARY KEY (portfolio_id, symbol, effective_from),
        CHECK (julianday(acquired_at) IS NOT NULL),
        CHECK (julianday(effective_from) IS NOT NULL),
        CHECK (effective_to IS NULL OR julianday(effective_to) IS NOT NULL),
        CHECK (
            effective_to IS NULL
            OR julianday(effective_to) > julianday(effective_from)
        )
    )
    """,
    """
    INSERT INTO portfolio_positions_v3(
        portfolio_id, symbol, quantity, average_cost, acquired_at,
        source, effective_from, effective_to
    )
    SELECT
        portfolio_id, symbol, quantity, average_cost, acquired_at,
        source, effective_from, effective_to
    FROM portfolio_positions
    """,
    "DROP TABLE portfolio_positions",
    "ALTER TABLE portfolio_positions_v3 RENAME TO portfolio_positions",
    """
    CREATE INDEX idx_portfolio_positions_effective
    ON portfolio_positions(portfolio_id, effective_from, effective_to)
    """,
)


def _column_ref(row_ref: str | None, column_name: str) -> str:
    quoted_column = f'"{column_name}"'
    return quoted_column if row_ref is None else f"{row_ref}.{quoted_column}"


def _canonical_utc_sql(value: str) -> str:
    fractional_digits = f"substr({value}, 21, length({value}) - 21)"
    return f"""(
        typeof({value}) = 'text'
        AND substr({value}, 11, 1) = 'T'
        AND substr({value}, -1, 1) = 'Z'
        AND substr({value}, 1, 4) BETWEEN '0001' AND '9999'
        AND substr({value}, 12, 2) BETWEEN '00' AND '23'
        AND julianday({value}) IS NOT NULL
        AND substr({value}, 1, 19) = strftime('%Y-%m-%dT%H:%M:%S', {value})
        AND (
            length({value}) = 20
            OR (
                length({value}) BETWEEN 22 AND 27
                AND substr({value}, 20, 1) = '.'
                AND {fractional_digits} NOT GLOB '*[^0-9]*'
            )
        )
    )"""


def _nullable_rule(sql: str, value: str, nullable: bool) -> str:
    return f"({value} IS NULL OR {sql})" if nullable else sql


def _utc_sort_key_sql(value: str) -> str:
    """Return a fixed-width key for exact ordering of canonical UTC values."""

    fractional_digits = f"substr({value}, 21, length({value}) - 21)"
    padded_fraction = (
        f"CASE WHEN length({value}) = 20 THEN '000000' "
        f"ELSE substr({fractional_digits} || '000000', 1, 6) END"
    )
    return f"(substr({value}, 1, 19) || '.' || {padded_fraction})"


def _sql_text_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _cross_field_validation_rules(
    table_name: str,
    row_ref: str | None,
) -> tuple[str, ...]:
    rules: list[str] = []
    if table_name in {"portfolio_positions", "watchlist", "manual_overrides"}:
        effective_from = _column_ref(row_ref, "effective_from")
        effective_to = _column_ref(row_ref, "effective_to")
        rules.append(
            f"({effective_to} IS NULL OR julianday({effective_to}) > julianday({effective_from}))"
        )
    if table_name == "decision_log":
        target_weight_low = _column_ref(row_ref, "target_weight_low")
        target_weight_high = _column_ref(row_ref, "target_weight_high")
        rules.append(
            f"({target_weight_low} IS NULL OR {target_weight_high} IS NULL "
            f"OR {target_weight_low} <= {target_weight_high})"
        )
    if table_name == "daily_runs":
        status = _column_ref(row_ref, "status")
        health = _column_ref(row_ref, "operational_health")
        started_at = _column_ref(row_ref, "started_at")
        ended_at = _column_ref(row_ref, "ended_at")
        attempt_count = _column_ref(row_ref, "attempt_count")
        failure_category = _column_ref(row_ref, "failure_category")
        output_path = _column_ref(row_ref, "output_manifest_path")
        output_hash = _column_ref(row_ref, "output_manifest_hash")
        rules.extend(
            (
                f"(({status} IN ('PENDING', 'RUNNING') AND {ended_at} IS NULL) OR "
                f"({status} IN ('SUCCESS', 'DEGRADED', 'FAILED') "
                f"AND {ended_at} IS NOT NULL))",
                f"({ended_at} IS NULL OR "
                f"{_utc_sort_key_sql(ended_at)} >= {_utc_sort_key_sql(started_at)})",
                f"(({output_path} IS NULL AND {output_hash} IS NULL) OR "
                f"({output_path} IS NOT NULL AND {output_hash} IS NOT NULL))",
                f"({status} NOT IN ('PENDING', 'RUNNING') OR {output_path} IS NULL)",
                f"({status} NOT IN ('SUCCESS', 'DEGRADED', 'FAILED') OR {output_path} IS NOT NULL)",
                f"({status} != 'FAILED' OR {failure_category} IS NOT NULL)",
                f"({failure_category} IS NULL OR {status} IN ('DEGRADED', 'FAILED'))",
                f"(({status} IN ('PENDING', 'RUNNING') AND {health} IS NULL) OR "
                f"({status} = 'SUCCESS' AND {health} = 'GREEN') OR "
                f"({status} = 'DEGRADED' AND {health} IN ('AMBER', 'ORANGE')) OR "
                f"({status} = 'FAILED' AND {health} = 'RED'))",
                f"(({status} = 'PENDING' AND {attempt_count} = 0) OR "
                f"({status} != 'PENDING' AND {attempt_count} > 0))",
            )
        )
    if table_name == "daily_job_attempts":
        job_name = _column_ref(row_ref, "job_name")
        status = _column_ref(row_ref, "status")
        started_at = _column_ref(row_ref, "started_at")
        ended_at = _column_ref(row_ref, "ended_at")
        failure_category = _column_ref(row_ref, "failure_category")
        output_path = _column_ref(row_ref, "output_manifest_path")
        output_hash = _column_ref(row_ref, "output_manifest_hash")
        rules.extend(
            (
                f"(({status} = 'RUNNING' AND {ended_at} IS NULL) OR "
                f"({status} != 'RUNNING' AND {ended_at} IS NOT NULL))",
                f"({ended_at} IS NULL OR "
                f"{_utc_sort_key_sql(ended_at)} >= {_utc_sort_key_sql(started_at)})",
                f"(({output_path} IS NULL AND {output_hash} IS NULL) OR "
                f"({output_path} IS NOT NULL AND {output_hash} IS NOT NULL))",
                f"({status} != 'RUNNING' OR {output_path} IS NULL)",
                f"({output_path} IS NULL OR {job_name} = 'publish-report')",
                f"({job_name} != 'publish-report' OR "
                f"{status} NOT IN ('SUCCESS', 'DEGRADED') OR {output_path} IS NOT NULL)",
                f"({status} != 'FAILED' OR {failure_category} IS NOT NULL)",
                f"({failure_category} IS NULL OR {status} IN ('DEGRADED', 'FAILED'))",
            )
        )
    if table_name == "daily_decision_registry":
        snapshot_id = _column_ref(row_ref, "snapshot_id")
        decision_time = _column_ref(row_ref, "decision_time")
        registered_at = _column_ref(row_ref, "registered_at")
        previous_snapshot_id = _column_ref(row_ref, "previous_snapshot_id")
        rules.extend(
            (
                f"({_utc_sort_key_sql(registered_at)} >= {_utc_sort_key_sql(decision_time)})",
                f"({previous_snapshot_id} IS NULL OR {previous_snapshot_id} != {snapshot_id})",
            )
        )
    if table_name == "paper_decision_reviews":
        status = _column_ref(row_ref, "status")
        reviewed_at = _column_ref(row_ref, "reviewed_at")
        registered_at = _column_ref(row_ref, "registered_at")
        failure_category = _column_ref(row_ref, "failure_category")
        manifest_path = _column_ref(row_ref, "manifest_path")
        manifest_hash = _column_ref(row_ref, "manifest_hash")
        rules.extend(
            (
                f"({_utc_sort_key_sql(registered_at)} >= {_utc_sort_key_sql(reviewed_at)})",
                f"(({manifest_path} IS NULL AND {manifest_hash} IS NULL) OR "
                f"({manifest_path} IS NOT NULL AND {manifest_hash} IS NOT NULL))",
                f"({status} = 'FAILED' OR {manifest_path} IS NOT NULL)",
                f"({status} != 'FAILED' OR {failure_category} IS NOT NULL)",
                f"({failure_category} IS NULL OR {status} IN ('DEGRADED', 'FAILED'))",
            )
        )
    return tuple(rules)


def _table_validation_sql(
    table_name: str,
    row_ref: str | None,
    *,
    include_cross_field_rules: bool = True,
) -> str:
    rules: list[str] = []
    for column_name, nullable in _UTC_TIMESTAMP_COLUMNS.get(table_name, ()):
        value = _column_ref(row_ref, column_name)
        rules.append(_nullable_rule(_canonical_utc_sql(value), value, nullable))

    for column_name, nullable in _NONNEGATIVE_INTEGER_COLUMNS.get(table_name, ()):
        value = _column_ref(row_ref, column_name)
        rule = f"(typeof({value}) = 'integer' AND {value} >= 0)"
        rules.append(_nullable_rule(rule, value, nullable))

    for column_name, nullable in _POSITIVE_INTEGER_COLUMNS.get(table_name, ()):
        value = _column_ref(row_ref, column_name)
        rule = f"(typeof({value}) = 'integer' AND {value} > 0)"
        rules.append(_nullable_rule(rule, value, nullable))

    for column_name, nullable, lower, upper in _FINITE_REAL_COLUMNS.get(table_name, ()):
        value = _column_ref(row_ref, column_name)
        rule = (
            f"(typeof({value}) IN ('integer', 'real') "
            f"AND {value} >= {lower} AND {value} <= {upper})"
        )
        rules.append(_nullable_rule(rule, value, nullable))

    for column_name, nullable in _NONEMPTY_TEXT_COLUMNS.get(table_name, ()):
        value = _column_ref(row_ref, column_name)
        rule = f"(typeof({value}) = 'text' AND length({value}) > 0)"
        rules.append(_nullable_rule(rule, value, nullable))

    for column_name, nullable in _SHA256_TEXT_COLUMNS.get(table_name, ()):
        value = _column_ref(row_ref, column_name)
        rule = (
            f"(typeof({value}) = 'text' AND length({value}) = 64 "
            f"AND {value} NOT GLOB '*[^0-9a-f]*')"
        )
        rules.append(_nullable_rule(rule, value, nullable))

    for column_name, nullable, allowed_values in _ENUM_TEXT_COLUMNS.get(table_name, ()):
        value = _column_ref(row_ref, column_name)
        values_sql = ", ".join(_sql_text_literal(item) for item in allowed_values)
        rule = f"(typeof({value}) = 'text' AND {value} IN ({values_sql}))"
        rules.append(_nullable_rule(rule, value, nullable))

    if include_cross_field_rules:
        rules.extend(_cross_field_validation_rules(table_name, row_ref))

    if not rules:
        raise RuntimeError(f"no state validation rules configured for {table_name}")
    return " AND ".join(f"({rule})" for rule in rules)


def _validated_columns(table_name: str) -> tuple[str, ...]:
    columns = {column_name for column_name, _ in _UTC_TIMESTAMP_COLUMNS.get(table_name, ())}
    columns.update(
        column_name for column_name, _ in _NONNEGATIVE_INTEGER_COLUMNS.get(table_name, ())
    )
    columns.update(column_name for column_name, _ in _POSITIVE_INTEGER_COLUMNS.get(table_name, ()))
    columns.update(column_name for column_name, _, _, _ in _FINITE_REAL_COLUMNS.get(table_name, ()))
    columns.update(column_name for column_name, _ in _NONEMPTY_TEXT_COLUMNS.get(table_name, ()))
    columns.update(column_name for column_name, _ in _SHA256_TEXT_COLUMNS.get(table_name, ()))
    columns.update(column_name for column_name, _, _ in _ENUM_TEXT_COLUMNS.get(table_name, ()))
    return tuple(sorted(columns))


def _validation_trigger_statements(
    *,
    include_cross_field_rules: bool = True,
    table_names: frozenset[str] | None = None,
) -> tuple[str, ...]:
    statements: list[str] = []
    validated_tables = _VALIDATED_TABLES if table_names is None else table_names
    for table_name in sorted(validated_tables):
        valid_new_row = _table_validation_sql(
            table_name,
            "NEW",
            include_cross_field_rules=include_cross_field_rules,
        )
        columns = ", ".join(f'"{name}"' for name in _validated_columns(table_name))
        message = f"{table_name} violates canonical state value constraints"
        statements.extend(
            (
                f"""
                CREATE TRIGGER IF NOT EXISTS validate_{table_name}_insert
                BEFORE INSERT ON "{table_name}"
                FOR EACH ROW WHEN NOT ({valid_new_row})
                BEGIN
                    SELECT RAISE(ABORT, '{message}');
                END
                """,
                f"""
                CREATE TRIGGER IF NOT EXISTS validate_{table_name}_update
                BEFORE UPDATE OF {columns} ON "{table_name}"
                FOR EACH ROW WHEN NOT ({valid_new_row})
                BEGIN
                    SELECT RAISE(ABORT, '{message}');
                END
                """,
            )
        )
    return tuple(statements)


def _normalize_schema_sql(sql: str) -> str:
    """Normalize SQLite's persisted DDL without weakening its definition."""

    # sqlite_master removes IF NOT EXISTS while retaining the rest of the
    # submitted trigger statement. Whitespace is not semantically relevant to
    # this generated DDL, so collapse it after accounting for that rewrite.
    without_idempotency_clause = re.sub(
        r"\bIF\s+NOT\s+EXISTS\b",
        "",
        sql.strip().rstrip(";"),
        flags=re.IGNORECASE,
    )
    return " ".join(without_idempotency_clause.split())


def _validation_trigger_definitions() -> dict[str, str]:
    definitions: dict[str, str] = {}
    for statement in _validation_trigger_statements():
        match = re.search(
            r"\bCREATE\s+TRIGGER(?:\s+IF\s+NOT\s+EXISTS)?\s+([^\s]+)",
            statement,
            flags=re.IGNORECASE,
        )
        if match is None:
            raise RuntimeError("generated validation trigger has no name")
        trigger_name = match.group(1).strip('"`[]')
        definitions[trigger_name] = _normalize_schema_sql(statement)
    return definitions


_REQUIRED_OPERATIONAL_TRIGGER_DEFINITIONS: Final[dict[str, str]] = _validation_trigger_definitions()


_SCHEMA_V3_STATEMENTS: Final[tuple[str, ...]] = (
    _SCHEMA_V3_BASE_STATEMENTS
    + _validation_trigger_statements(
        include_cross_field_rules=False,
        table_names=_V5_VALIDATED_TABLES,
    )
)
_SCHEMA_V4_STATEMENTS: Final[tuple[str, ...]] = tuple(
    f'DROP TRIGGER IF EXISTS "{trigger_name}"'
    for trigger_name in sorted(
        f"validate_{table_name}_{operation}"
        for table_name in _V5_VALIDATED_TABLES
        for operation in ("insert", "update")
    )
) + _validation_trigger_statements(
    include_cross_field_rules=False,
    table_names=_V5_VALIDATED_TABLES,
)
_SCHEMA_V5_STATEMENTS: Final[tuple[str, ...]] = tuple(
    f'DROP TRIGGER IF EXISTS "{trigger_name}"'
    for trigger_name in sorted(
        f"validate_{table_name}_{operation}"
        for table_name in _V5_VALIDATED_TABLES
        for operation in ("insert", "update")
    )
) + _validation_trigger_statements(table_names=_V5_VALIDATED_TABLES)

_SCHEMA_V6_TABLE_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS normalization_failures (
        run_id TEXT PRIMARY KEY REFERENCES provider_runs(run_id),
        manifest_path TEXT NOT NULL,
        manifest_hash TEXT NOT NULL,
        normalizer_version TEXT NOT NULL,
        failure_kind TEXT NOT NULL,
        UNIQUE (manifest_path, manifest_hash),
        CHECK (typeof(run_id) = 'text' AND length(run_id) > 0),
        CHECK (typeof(manifest_path) = 'text' AND length(manifest_path) > 0),
        CHECK (typeof(manifest_hash) = 'text' AND length(manifest_hash) > 0),
        CHECK (typeof(normalizer_version) = 'text' AND length(normalizer_version) > 0),
        CHECK (typeof(failure_kind) = 'text' AND length(failure_kind) > 0)
    )
    """,
)
_SCHEMA_V6_TRIGGER_STATEMENTS: Final[tuple[str, ...]] = _validation_trigger_statements(
    table_names=frozenset({"normalization_failures"})
)

_V7_TABLE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "daily_runs",
        "daily_job_attempts",
        "daily_decision_registry",
        "paper_decision_reviews",
    }
)
_SCHEMA_V7_TABLE_STATEMENTS: Final[tuple[str, ...]] = (
    f"""
    CREATE TABLE IF NOT EXISTS daily_runs (
        run_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        portfolio_id TEXT NOT NULL,
        decision_time TEXT NOT NULL,
        operations_version TEXT NOT NULL,
        code_commit TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        mode TEXT NOT NULL,
        status TEXT NOT NULL,
        operational_health TEXT,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        warning_count INTEGER NOT NULL DEFAULT 0,
        failure_category TEXT,
        output_manifest_path TEXT,
        output_manifest_hash TEXT,
        CHECK ({_table_validation_sql("daily_runs", None)})
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS daily_job_attempts (
        run_id TEXT NOT NULL REFERENCES daily_runs(run_id),
        job_name TEXT NOT NULL,
        attempt_no INTEGER NOT NULL,
        status TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        warning_count INTEGER NOT NULL DEFAULT 0,
        failure_category TEXT,
        output_manifest_path TEXT,
        output_manifest_hash TEXT,
        PRIMARY KEY (run_id, job_name, attempt_no),
        CHECK ({_table_validation_sql("daily_job_attempts", None)})
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS daily_decision_registry (
        snapshot_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL UNIQUE REFERENCES daily_runs(run_id),
        decision_time TEXT NOT NULL,
        portfolio_id TEXT NOT NULL,
        input_snapshot_id TEXT NOT NULL REFERENCES snapshot_registry(snapshot_id),
        decision_id TEXT NOT NULL,
        manifest_path TEXT NOT NULL,
        manifest_hash TEXT NOT NULL,
        code_commit TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        portfolio_policy_version TEXT NOT NULL,
        action_policy_version TEXT NOT NULL,
        operational_health TEXT NOT NULL,
        decision_readiness TEXT NOT NULL,
        registered_at TEXT NOT NULL,
        previous_snapshot_id TEXT REFERENCES daily_decision_registry(snapshot_id),
        UNIQUE (manifest_path, manifest_hash),
        CHECK ({_table_validation_sql("daily_decision_registry", None)})
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS paper_decision_reviews (
        review_id TEXT PRIMARY KEY,
        snapshot_id TEXT NOT NULL REFERENCES daily_decision_registry(snapshot_id),
        status TEXT NOT NULL,
        reviewed_at TEXT NOT NULL,
        registered_at TEXT NOT NULL,
        manifest_path TEXT,
        manifest_hash TEXT,
        warning_count INTEGER NOT NULL DEFAULT 0,
        failure_category TEXT,
        UNIQUE (manifest_path, manifest_hash),
        CHECK ({_table_validation_sql("paper_decision_reviews", None)})
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_runs_portfolio_decision_time
    ON daily_runs(portfolio_id, decision_time)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_runs_status_started
    ON daily_runs(status, started_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_job_attempts_status_started
    ON daily_job_attempts(status, started_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_decision_registry_portfolio_decision_time
    ON daily_decision_registry(portfolio_id, decision_time)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_decision_registry_decision_id
    ON daily_decision_registry(decision_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_paper_decision_reviews_snapshot_reviewed
    ON paper_decision_reviews(snapshot_id, reviewed_at)
    """,
)
_SCHEMA_V7_TRIGGER_STATEMENTS: Final[tuple[str, ...]] = _validation_trigger_statements(
    table_names=_V7_TABLE_NAMES
)


def connect_state_database(path: str | Path, *, read_only: bool = False,
                           legacy_create: bool = False) -> StateConnection:
    """Open a state database configured for explicit transactions."""

    database = str(path)
    if database != ":memory:":
        from ashare_decision_engine.storage.state_locator import is_postgres_locator, read_locator

        if is_postgres_locator(Path(path), allow_empty_legacy=legacy_create and not read_only):
            locator = read_locator(Path(path))
            return PostgresStateConnection(Path(locator['root']), schema=locator['schema'],
                                           read_only=read_only)
    if database != ":memory:":
        if not Path(database).exists() and not legacy_create:
            raise ValueError('state is not initialized; run init-local for PostgreSQL')
        Path(database).parent.mkdir(parents=True, exist_ok=True)

    if read_only:
        database = Path(database).resolve().as_uri() + '?mode=ro'
    connection = sqlite3.connect(database, timeout=5.0, isolation_level=None, uri=read_only)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        if read_only:
            connection.execute('PRAGMA query_only = ON')
    except BaseException:
        connection.close()
        raise
    return connection


def connect_legacy_state_database(path: str | Path) -> sqlite3.Connection:
    """Explicit offline compatibility/test fixture creation; never used for new production state."""
    connection = connect_state_database(path, legacy_create=True)
    if not isinstance(connection, sqlite3.Connection):
        connection.close()
        raise ValueError('legacy connector cannot open PostgreSQL state')
    return connection


@contextmanager
def transaction(
    connection: StateConnection,
    *,
    immediate: bool = False,
) -> Iterator[StateConnection]:
    """Commit all enclosed writes or roll them back as one explicit unit."""

    if connection.in_transaction:
        raise ActiveTransactionError("nested state-database transactions are not supported")

    postgres = isinstance(connection, PostgresStateConnection)
    connection.execute("BEGIN IMMEDIATE" if immediate and not postgres else "BEGIN")
    try:
        if immediate and isinstance(connection, PostgresStateConnection):
            # Transaction-scoped cooperative writer lock, acquired before reads.
            connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(?, 0))',
                               (f'ashare.state.{connection.schema}',))
        yield connection
        connection.commit()
    except BaseException:
        with suppress(*DATABASE_ERRORS):
            connection.rollback()
        raise


def schema_version(connection: StateConnection) -> int:
    """Return SQLite's application-controlled schema version."""

    if isinstance(connection, PostgresStateConnection):
        from ashare_decision_engine.storage.state_schema import metadata
        return metadata(connection)[1]
    row = connection.execute("PRAGMA user_version").fetchone()
    if row is None:
        raise RuntimeError("SQLite did not return a schema version")
    return int(row[0])


def application_id(connection: StateConnection) -> int:
    """Return SQLite's application ownership marker."""

    if isinstance(connection, PostgresStateConnection):
        from ashare_decision_engine.storage.state_schema import metadata
        return metadata(connection)[0]
    row = connection.execute("PRAGMA application_id").fetchone()
    if row is None:
        raise RuntimeError("SQLite did not return an application id")
    return int(row[0])


def _object_names(connection: sqlite3.Connection, object_type: str) -> frozenset[str]:
    return frozenset(
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%'",
            (object_type,),
        ).fetchall()
    )


def missing_operational_tables(connection: StateConnection) -> tuple[str, ...]:
    """Return required state tables that are absent from the database."""

    if isinstance(connection, PostgresStateConnection):
        from ashare_decision_engine.storage.state_schema import table_names
        return tuple(sorted(REQUIRED_OPERATIONAL_TABLES - table_names(connection)))
    return tuple(sorted(REQUIRED_OPERATIONAL_TABLES - _object_names(connection, "table")))


def _quoted_identifier(identifier: str) -> str:
    escaped_identifier = identifier.replace('"', '""')
    return f'"{escaped_identifier}"'


def _table_signature(
    connection: sqlite3.Connection,
    table_name: str,
) -> TableSignature:
    quoted_table = _quoted_identifier(table_name)
    columns = tuple(
        _ColumnSignature(
            name=str(row[1]),
            declared_type=" ".join(str(row[2]).strip().upper().split()),
            not_null=bool(row[3]),
            default=None if row[4] is None else str(row[4]).strip(),
            primary_key_ordinal=int(row[5]),
            hidden=int(row[6]),
        )
        for row in connection.execute(f"PRAGMA table_xinfo({quoted_table})").fetchall()
    )

    foreign_key_groups: dict[int, list[sqlite3.Row]] = {}
    for row in connection.execute(f"PRAGMA foreign_key_list({quoted_table})").fetchall():
        foreign_key_groups.setdefault(int(row[0]), []).append(row)
    foreign_keys: list[_ForeignKeySignature] = []
    for rows in foreign_key_groups.values():
        ordered_rows = sorted(rows, key=lambda row: int(row[1]))
        first_row = ordered_rows[0]
        foreign_keys.append(
            _ForeignKeySignature(
                referenced_table=str(first_row[2]),
                from_columns=tuple(str(row[3]) for row in ordered_rows),
                to_columns=tuple(None if row[4] is None else str(row[4]) for row in ordered_rows),
                on_update=str(first_row[5]).upper(),
                on_delete=str(first_row[6]).upper(),
                match=str(first_row[7]).upper(),
            )
        )

    automatic_indexes: list[_AutomaticIndexSignature] = []
    for row in connection.execute(f"PRAGMA index_list({quoted_table})").fetchall():
        origin = str(row[3])
        if origin == "c":
            continue
        quoted_index = _quoted_identifier(str(row[1]))
        key_columns = tuple(
            (
                int(index_row[1]),
                None if index_row[2] is None else str(index_row[2]),
                bool(index_row[3]),
                "" if index_row[4] is None else str(index_row[4]).upper(),
            )
            for index_row in connection.execute(f"PRAGMA index_xinfo({quoted_index})").fetchall()
            if int(index_row[5]) == 1
        )
        automatic_indexes.append(
            _AutomaticIndexSignature(
                origin=origin,
                unique=bool(row[2]),
                partial=bool(row[4]),
                key_columns=key_columns,
            )
        )

    table_list_row = next(
        (
            row
            for row in connection.execute("PRAGMA table_list").fetchall()
            if str(row[0]) == "main" and str(row[1]) == table_name and str(row[2]) == "table"
        ),
        None,
    )
    if table_list_row is None:
        raise StateDatabaseIntegrityError(f"SQLite did not return table metadata for {table_name}")

    return TableSignature(
        columns=columns,
        foreign_keys=tuple(sorted(foreign_keys, key=repr)),
        automatic_indexes=tuple(sorted(automatic_indexes, key=repr)),
        without_rowid=bool(table_list_row[4]),
        strict=bool(table_list_row[5]),
    )


@lru_cache(maxsize=2)
def _canonical_table_signatures(version: int) -> dict[str, TableSignature]:
    if version not in {1, LATEST_SCHEMA_VERSION}:
        raise ValueError(f"no canonical table signatures configured for version {version}")

    connection = connect_state_database(":memory:")
    assert isinstance(connection, sqlite3.Connection)
    try:
        with transaction(connection, immediate=True):
            for migration_version in range(1, version + 1):
                _MIGRATIONS[migration_version](connection)
        table_names = _V1_TABLE_NAMES if version == 1 else REQUIRED_OPERATIONAL_TABLES
        return {
            table_name: _table_signature(connection, table_name)
            for table_name in sorted(table_names)
        }
    finally:
        connection.close()


def _table_signature_errors(
    connection: sqlite3.Connection,
    expected_tables: Mapping[str, TableSignature],
) -> list[str]:
    errors: list[str] = []
    table_names = _object_names(connection, "table")
    for table_name, expected_signature in expected_tables.items():
        if table_name not in table_names:
            errors.append(f"missing table {table_name}")
            continue

        actual_signature = _table_signature(connection, table_name)
        expected_column_names = {column.name for column in expected_signature.columns}
        actual_column_names = {column.name for column in actual_signature.columns}
        missing_columns = expected_column_names - actual_column_names
        extra_columns = actual_column_names - expected_column_names
        if missing_columns:
            errors.append(
                f"table {table_name} missing columns: " + ", ".join(sorted(missing_columns))
            )
        if extra_columns:
            errors.append(
                f"table {table_name} has unexpected columns: " + ", ".join(sorted(extra_columns))
            )
        if (
            not missing_columns
            and not extra_columns
            and actual_signature.columns != expected_signature.columns
        ):
            errors.append(f"table {table_name} has an incompatible column signature")
        if actual_signature.foreign_keys != expected_signature.foreign_keys:
            errors.append(f"table {table_name} has an incompatible foreign-key signature")
        if actual_signature.automatic_indexes != expected_signature.automatic_indexes:
            errors.append(f"table {table_name} has an incompatible automatic-index signature")
        if (
            actual_signature.without_rowid != expected_signature.without_rowid
            or actual_signature.strict != expected_signature.strict
        ):
            errors.append(f"table {table_name} has incompatible table flags")
    return errors


def _index_definition_errors(
    connection: sqlite3.Connection,
    expected_indexes: Mapping[str, tuple[str, tuple[str, ...]]],
) -> list[str]:
    errors: list[str] = []
    actual_indexes = {
        str(row[0]): str(row[1])
        for row in connection.execute(
            "SELECT name, tbl_name FROM sqlite_master "
            "WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    for index_name, (expected_table, expected_columns) in expected_indexes.items():
        actual_table = actual_indexes.get(index_name)
        if actual_table is None:
            errors.append(f"missing index {index_name}")
            continue
        if actual_table != expected_table:
            errors.append(
                f"index {index_name} is on table {actual_table}; expected {expected_table}"
            )
            continue

        quoted_index = _quoted_identifier(index_name)
        index_info = connection.execute(f"PRAGMA index_info({quoted_index})").fetchall()
        actual_columns = tuple(
            "<expression>" if row[2] is None else str(row[2]) for row in index_info
        )
        if actual_columns != expected_columns:
            errors.append(
                f"index {index_name} has columns {actual_columns!r}; expected {expected_columns!r}"
            )
            continue

        quoted_table = _quoted_identifier(expected_table)
        index_list_row = next(
            (
                row
                for row in connection.execute(f"PRAGMA index_list({quoted_table})").fetchall()
                if str(row[1]) == index_name
            ),
            None,
        )
        index_xinfo = connection.execute(f"PRAGMA index_xinfo({quoted_index})").fetchall()
        key_columns = [row for row in index_xinfo if int(row[5]) == 1]
        has_plain_definition = (
            index_list_row is not None
            and int(index_list_row[2]) == 0
            and str(index_list_row[3]) == "c"
            and int(index_list_row[4]) == 0
            and len(key_columns) == len(expected_columns)
            and all(int(row[3]) == 0 and str(row[4]).upper() == "BINARY" for row in key_columns)
        )
        if not has_plain_definition:
            errors.append(f"index {index_name} has an incompatible definition")
    return errors


def _trigger_definition_errors(
    connection: sqlite3.Connection,
    expected_triggers: Mapping[str, str],
) -> list[str]:
    errors: list[str] = []
    actual_triggers = {
        str(row[0]): None if row[1] is None else str(row[1])
        for row in connection.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'trigger' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    for trigger_name, expected_sql in expected_triggers.items():
        if trigger_name not in actual_triggers:
            errors.append(f"missing trigger {trigger_name}")
            continue
        actual_sql = actual_triggers[trigger_name]
        if actual_sql is None or _normalize_schema_sql(actual_sql) != expected_sql:
            errors.append(f"trigger {trigger_name} has an incompatible definition")
    return errors


def _schema_errors_for(
    connection: sqlite3.Connection,
    expected_tables: Mapping[str, TableSignature],
    expected_indexes: Mapping[str, tuple[str, tuple[str, ...]]],
    expected_triggers: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    errors = _table_signature_errors(connection, expected_tables)
    errors.extend(_index_definition_errors(connection, expected_indexes))
    if expected_triggers is not None:
        errors.extend(_trigger_definition_errors(connection, expected_triggers))
    return tuple(errors)


def operational_schema_errors(connection: StateConnection) -> tuple[str, ...]:
    """Return structural errors in required tables, columns and named indexes."""

    if isinstance(connection, PostgresStateConnection):
        from ashare_decision_engine.storage.state_schema import schema_errors
        return schema_errors(connection)
    return _schema_errors_for(
        connection,
        _canonical_table_signatures(LATEST_SCHEMA_VERSION),
        _REQUIRED_OPERATIONAL_INDEX_DEFINITIONS,
        _REQUIRED_OPERATIONAL_TRIGGER_DEFINITIONS,
    )


def operational_integrity_errors(connection: StateConnection) -> tuple[str, ...]:
    """Return bounded SQLite page- and foreign-key-integrity failures."""

    if isinstance(connection, PostgresStateConnection):
        from ashare_decision_engine.storage.state_schema import integrity_errors
        return integrity_errors(connection)
    errors: list[str] = []
    quick_check_rows = connection.execute("PRAGMA quick_check").fetchmany(21)
    quick_check_messages = [str(row[0]) for row in quick_check_rows]
    if quick_check_messages != ["ok"]:
        errors.extend(f"quick_check: {message}" for message in quick_check_messages[:20])
        if len(quick_check_messages) > 20:
            errors.append("quick_check: additional failures omitted")

    foreign_key_rows = connection.execute("PRAGMA foreign_key_check").fetchmany(21)
    for row in foreign_key_rows[:20]:
        errors.append(
            f"foreign_key_check: table={row[0]} rowid={row[1]} parent={row[2]} constraint={row[3]}"
        )
    if len(foreign_key_rows) > 20:
        errors.append("foreign_key_check: additional violations omitted")
    return tuple(errors)


def _claim_or_validate_ownership(
    connection: sqlite3.Connection,
    *,
    current_version: int,
) -> None:
    current_application_id = application_id(connection)
    if current_application_id == STATE_APPLICATION_ID:
        return
    if current_application_id != 0:
        raise StateDatabaseOwnershipError(
            f"state database application_id {current_application_id} is not {STATE_APPLICATION_ID}"
        )

    existing_tables = _object_names(connection, "table")
    if not existing_tables:
        connection.execute(f"PRAGMA application_id = {STATE_APPLICATION_ID}")
        return

    legacy_v1_is_exact = (
        current_version == 1
        and existing_tables == _V1_TABLE_NAMES
        and not _schema_errors_for(
            connection, _canonical_table_signatures(1), _V1_INDEX_DEFINITIONS
        )
    )
    if legacy_v1_is_exact:
        migration_row = connection.execute(
            "SELECT name FROM schema_migrations WHERE version = 1"
        ).fetchone()
        if migration_row is not None and migration_row[0] == "initial operational registry":
            connection.execute(f"PRAGMA application_id = {STATE_APPLICATION_ID}")
            return

    raise StateDatabaseOwnershipError(
        "configured state_db is non-empty and has no A Share Decision Engine ownership marker"
    )


def _run_statements(connection: sqlite3.Connection, statements: tuple[str, ...]) -> None:
    for statement in statements:
        connection.execute(statement)


def _validate_existing_state_values(
    connection: sqlite3.Connection,
    *,
    include_cross_field_rules: bool = True,
    table_names: frozenset[str] | None = None,
) -> None:
    validated_tables = _VALIDATED_TABLES if table_names is None else table_names
    for table_name in sorted(validated_tables):
        valid_row = _table_validation_sql(
            table_name,
            None,
            include_cross_field_rules=include_cross_field_rules,
        )
        invalid_row = connection.execute(
            f'SELECT rowid FROM "{table_name}" WHERE NOT ({valid_row}) LIMIT 1'
        ).fetchone()
        if invalid_row is not None:
            raise StateDatabaseIntegrityError(
                f"table {table_name} row {invalid_row[0]} violates canonical state "
                "value constraints"
            )


def _migrate_to_v1(connection: sqlite3.Connection) -> None:
    _run_statements(connection, _SCHEMA_V1_STATEMENTS)
    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations(version, name, applied_at)
        VALUES (1, 'initial operational registry', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        """
    )


def _migrate_to_v2(connection: sqlite3.Connection) -> None:
    _run_statements(connection, _SCHEMA_V2_STATEMENTS)
    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations(version, name, applied_at)
        VALUES (2, 'portfolio and decision state', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        """
    )


def _migrate_to_v3(connection: sqlite3.Connection) -> None:
    _validate_existing_state_values(
        connection,
        include_cross_field_rules=False,
        table_names=_V5_VALIDATED_TABLES,
    )
    _run_statements(connection, _SCHEMA_V3_STATEMENTS)
    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations(version, name, applied_at)
        VALUES (3, 'strict state value constraints', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        """
    )


def _migrate_to_v4(connection: sqlite3.Connection) -> None:
    _validate_existing_state_values(
        connection,
        include_cross_field_rules=False,
        table_names=_V5_VALIDATED_TABLES,
    )
    _run_statements(connection, _SCHEMA_V4_STATEMENTS)
    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations(version, name, applied_at)
        VALUES (4, 'canonical UTC boundary hardening', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        """
    )


def _migrate_to_v5(connection: sqlite3.Connection) -> None:
    _validate_existing_state_values(connection, table_names=_V5_VALIDATED_TABLES)
    _run_statements(connection, _SCHEMA_V5_STATEMENTS)
    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations(version, name, applied_at)
        VALUES (5, 'cross-field state constraints', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        """
    )


def _migrate_to_v6(connection: sqlite3.Connection) -> None:
    _run_statements(connection, _SCHEMA_V6_TABLE_STATEMENTS)
    _validate_existing_state_values(connection, table_names=_V6_VALIDATED_TABLES)
    _run_statements(connection, _SCHEMA_V6_TRIGGER_STATEMENTS)
    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations(version, name, applied_at)
        VALUES (
            6,
            'normalization failure artifact registry',
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        )
        """
    )


def _migrate_to_v7(connection: sqlite3.Connection) -> None:
    _run_statements(connection, _SCHEMA_V7_TABLE_STATEMENTS)
    _validate_existing_state_values(connection)
    _run_statements(connection, _SCHEMA_V7_TRIGGER_STATEMENTS)
    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations(version, name, applied_at)
        VALUES (
            7,
            'daily operations control plane',
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        )
        """
    )


_MIGRATIONS: Final[dict[int, Callable[[sqlite3.Connection], None]]] = {
    1: _migrate_to_v1,
    2: _migrate_to_v2,
    3: _migrate_to_v3,
    4: _migrate_to_v4,
    5: _migrate_to_v5,
    6: _migrate_to_v6,
    7: _migrate_to_v7,
}


def initialize_state_database(connection: StateConnection) -> int:
    """Apply pending migrations atomically and return the resulting version.

    The write lock is acquired before reading the current version, so concurrent
    initializers cannot both plan from the same stale schema state.
    """

    if isinstance(connection, PostgresStateConnection):
        from ashare_decision_engine.storage.state_schema import initialize
        return initialize(connection)
    with transaction(connection, immediate=True):
        current_version = schema_version(connection)
        _claim_or_validate_ownership(connection, current_version=current_version)
        if current_version > LATEST_SCHEMA_VERSION:
            raise UnsupportedSchemaVersionError(
                "state database schema "
                f"{current_version} is newer than supported version {LATEST_SCHEMA_VERSION}"
            )

        for version in range(current_version + 1, LATEST_SCHEMA_VERSION + 1):
            migration = _MIGRATIONS.get(version)
            if migration is None:
                raise RuntimeError(f"missing state database migration {version}")
            migration(connection)
            connection.execute(f"PRAGMA user_version = {version}")

        resulting_version = schema_version(connection)
        schema_errors = operational_schema_errors(connection)
        integrity_errors = operational_integrity_errors(connection)
        if schema_errors or integrity_errors:
            raise StateDatabaseIntegrityError(
                f"state database schema {resulting_version} is invalid: "
                + "; ".join((*schema_errors, *integrity_errors))
            )

    return resulting_version
