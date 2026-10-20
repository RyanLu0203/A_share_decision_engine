import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import ashare_decision_engine.storage.catalog as catalog
from ashare_decision_engine.storage.catalog import (
    LATEST_SCHEMA_VERSION,
    REQUIRED_OPERATIONAL_TABLES,
    REQUIRED_OPERATIONAL_TRIGGERS,
    STATE_APPLICATION_ID,
    ActiveTransactionError,
    StateDatabaseIntegrityError,
    StateDatabaseOwnershipError,
    UnsupportedSchemaVersionError,
    application_id,
    connect_legacy_state_database,
    initialize_state_database,
    missing_operational_tables,
    operational_integrity_errors,
    operational_schema_errors,
    schema_version,
    transaction,
)


def _insert_provider_run(connection: sqlite3.Connection, run_id: str) -> None:
    connection.execute(
        """
        INSERT INTO provider_runs(
            run_id, provider, dataset, request_hash, started_at, status,
            code_commit, config_hash
        )
        VALUES (?, 'fixture', 'daily_bar', 'request-hash', ?, 'RUNNING', 'abc123', 'cfg123')
        """,
        (run_id, "2026-09-01T08:00:00Z"),
    )


def _initialize_legacy_v2(connection: sqlite3.Connection) -> None:
    with transaction(connection, immediate=True):
        catalog._migrate_to_v1(connection)
        catalog._migrate_to_v2(connection)
        connection.execute("PRAGMA user_version = 2")
        connection.execute(f"PRAGMA application_id = {STATE_APPLICATION_ID}")


def _initialize_legacy_v4(connection: sqlite3.Connection) -> None:
    with transaction(connection, immediate=True):
        for migration in (
            catalog._migrate_to_v1,
            catalog._migrate_to_v2,
            catalog._migrate_to_v3,
            catalog._migrate_to_v4,
        ):
            migration(connection)
        connection.execute("PRAGMA user_version = 4")
        connection.execute(f"PRAGMA application_id = {STATE_APPLICATION_ID}")


def _initialize_legacy_v5(connection: sqlite3.Connection) -> None:
    with transaction(connection, immediate=True):
        for migration in (
            catalog._migrate_to_v1,
            catalog._migrate_to_v2,
            catalog._migrate_to_v3,
            catalog._migrate_to_v4,
            catalog._migrate_to_v5,
        ):
            migration(connection)
        connection.execute("PRAGMA user_version = 5")
        connection.execute(f"PRAGMA application_id = {STATE_APPLICATION_ID}")


def _initialize_legacy_v6(connection: sqlite3.Connection) -> None:
    with transaction(connection, immediate=True):
        for migration in (
            catalog._migrate_to_v1,
            catalog._migrate_to_v2,
            catalog._migrate_to_v3,
            catalog._migrate_to_v4,
            catalog._migrate_to_v5,
            catalog._migrate_to_v6,
        ):
            migration(connection)
        connection.execute("PRAGMA user_version = 6")
        connection.execute(f"PRAGMA application_id = {STATE_APPLICATION_ID}")


def _insert_normalization_failure(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    manifest_path: object = "artifacts/normalization-failures/run-1.json",
    manifest_hash: object = "manifest-sha256",
    normalizer_version: object = "tushare.daily.primary-all-in-scope.v1",
    failure_kind: object = "schema_validation",
) -> None:
    connection.execute(
        """
        INSERT INTO normalization_failures(
            run_id, manifest_path, manifest_hash, normalizer_version, failure_kind
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            run_id,
            manifest_path,
            manifest_hash,
            normalizer_version,
            failure_kind,
        ),
    )


def _insert_input_snapshot(
    connection: sqlite3.Connection,
    *,
    snapshot_id: str = "e" * 64,
) -> None:
    connection.execute(
        """
        INSERT INTO snapshot_registry(
            snapshot_id, decision_time, manifest_path, manifest_hash,
            code_commit, config_hash, policy_version, status
        )
        VALUES (?, '2026-09-01T00:00:00Z', 'snapshots/input/manifest.json',
                'input-manifest-hash', 'abc123', 'cfg123', 'snapshot-policy.v1', 'READY')
        """,
        (snapshot_id,),
    )


def _insert_daily_run(
    connection: sqlite3.Connection,
    **overrides: object,
) -> None:
    values: dict[str, object] = {
        "run_id": "daily-run-1",
        "idempotency_key": "a" * 64,
        "portfolio_id": "main",
        "decision_time": "2026-09-01T00:00:00Z",
        "operations_version": "daily-operations.v1",
        "code_commit": "abc123",
        "config_hash": "b" * 64,
        "mode": "HISTORICAL_DRY_RUN",
        "status": "DEGRADED",
        "operational_health": "AMBER",
        "started_at": "2026-09-01T00:00:01Z",
        "ended_at": "2026-09-01T00:01:00Z",
        "attempt_count": 1,
        "warning_count": 1,
        "failure_category": None,
        "output_manifest_path": "artifacts/daily-runs/daily-run-1/manifest.json",
        "output_manifest_hash": "c" * 64,
    }
    values.update(overrides)
    connection.execute(
        """
        INSERT INTO daily_runs(
            run_id, idempotency_key, portfolio_id, decision_time,
            operations_version, code_commit, config_hash, mode, status,
            operational_health, started_at, ended_at, attempt_count,
            warning_count, failure_category, output_manifest_path,
            output_manifest_hash
        )
        VALUES (
            :run_id, :idempotency_key, :portfolio_id, :decision_time,
            :operations_version, :code_commit, :config_hash, :mode, :status,
            :operational_health, :started_at, :ended_at, :attempt_count,
            :warning_count, :failure_category, :output_manifest_path,
            :output_manifest_hash
        )
        """,
        values,
    )


def _insert_daily_job_attempt(
    connection: sqlite3.Connection,
    **overrides: object,
) -> None:
    values: dict[str, object] = {
        "run_id": "daily-run-1",
        "job_name": "eod-ingest",
        "attempt_no": 1,
        "status": "SUCCESS",
        "started_at": "2026-09-01T00:00:01Z",
        "ended_at": "2026-09-01T00:00:30Z",
        "warning_count": 0,
        "failure_category": None,
        "output_manifest_path": None,
        "output_manifest_hash": None,
    }
    values.update(overrides)
    connection.execute(
        """
        INSERT INTO daily_job_attempts(
            run_id, job_name, attempt_no, status, started_at, ended_at,
            warning_count, failure_category, output_manifest_path,
            output_manifest_hash
        )
        VALUES (
            :run_id, :job_name, :attempt_no, :status, :started_at, :ended_at,
            :warning_count, :failure_category, :output_manifest_path,
            :output_manifest_hash
        )
        """,
        values,
    )


def _insert_daily_decision(
    connection: sqlite3.Connection,
    **overrides: object,
) -> None:
    values: dict[str, object] = {
        "snapshot_id": "f" * 64,
        "run_id": "daily-run-1",
        "decision_time": "2026-09-01T00:00:00Z",
        "portfolio_id": "main",
        "input_snapshot_id": "e" * 64,
        "decision_id": "0" * 64,
        "manifest_path": "artifacts/daily-decisions/decision-1/manifest.json",
        "manifest_hash": "1" * 64,
        "code_commit": "abc123",
        "config_hash": "b" * 64,
        "portfolio_policy_version": "portfolio-policy.v1",
        "action_policy_version": "action-policy.v1",
        "operational_health": "AMBER",
        "decision_readiness": "RESEARCH_ONLY_DEGRADED",
        "registered_at": "2026-09-01T00:01:01Z",
        "previous_snapshot_id": None,
    }
    values.update(overrides)
    connection.execute(
        """
        INSERT INTO daily_decision_registry(
            snapshot_id, run_id, decision_time, portfolio_id, input_snapshot_id,
            decision_id, manifest_path, manifest_hash, code_commit, config_hash,
            portfolio_policy_version, action_policy_version, operational_health,
            decision_readiness, registered_at, previous_snapshot_id
        )
        VALUES (
            :snapshot_id, :run_id, :decision_time, :portfolio_id, :input_snapshot_id,
            :decision_id, :manifest_path, :manifest_hash, :code_commit, :config_hash,
            :portfolio_policy_version, :action_policy_version, :operational_health,
            :decision_readiness, :registered_at, :previous_snapshot_id
        )
        """,
        values,
    )


def _insert_paper_review(
    connection: sqlite3.Connection,
    **overrides: object,
) -> None:
    values: dict[str, object] = {
        "review_id": "2" * 64,
        "snapshot_id": "f" * 64,
        "status": "COMPLETE",
        "reviewed_at": "2026-09-01T08:00:00Z",
        "registered_at": "2026-09-01T08:00:01Z",
        "manifest_path": "artifacts/paper-reviews/review-1/manifest.json",
        "manifest_hash": "3" * 64,
        "warning_count": 0,
        "failure_category": None,
    }
    values.update(overrides)
    connection.execute(
        """
        INSERT INTO paper_decision_reviews(
            review_id, snapshot_id, status, reviewed_at, registered_at,
            manifest_path, manifest_hash, warning_count, failure_category
        )
        VALUES (
            :review_id, :snapshot_id, :status, :reviewed_at, :registered_at,
            :manifest_path, :manifest_hash, :warning_count, :failure_category
        )
        """,
        values,
    )


def _restore_validation_triggers(
    connection: sqlite3.Connection,
    table_name: str,
) -> None:
    for statement in catalog._validation_trigger_statements():
        if f"validate_{table_name}_" in statement:
            connection.execute(statement)


def test_initialization_is_versioned_and_idempotent(tmp_path: Path) -> None:
    database_path = tmp_path / "state" / "decision_engine.sqlite3"
    connection = connect_legacy_state_database(database_path)
    try:
        assert initialize_state_database(connection) == LATEST_SCHEMA_VERSION
        with transaction(connection):
            _insert_provider_run(connection, "run-kept")

        assert initialize_state_database(connection) == LATEST_SCHEMA_VERSION
        table_names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }

        assert table_names >= REQUIRED_OPERATIONAL_TABLES
        assert missing_operational_tables(connection) == ()
        assert schema_version(connection) == LATEST_SCHEMA_VERSION
        assert application_id(connection) == STATE_APPLICATION_ID
        assert operational_schema_errors(connection) == ()
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM provider_runs WHERE run_id = 'run-kept'"
            ).fetchone()[0]
            == 1
        )
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        connection.close()


def test_transaction_commits_or_rolls_back_the_complete_unit(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)

        with transaction(connection):
            _insert_provider_run(connection, "run-committed")

        with pytest.raises(RuntimeError, match="fixture failure"), transaction(connection):
            _insert_provider_run(connection, "run-rolled-back")
            raise RuntimeError("fixture failure")

        run_ids = {
            row[0] for row in connection.execute("SELECT run_id FROM provider_runs").fetchall()
        }
        assert run_ids == {"run-committed"}
    finally:
        connection.close()


def test_transaction_rolls_back_when_deferred_constraint_fails_at_commit(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)

        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            connection.execute("PRAGMA defer_foreign_keys = ON")
            connection.execute(
                """
                INSERT INTO decision_log(
                    snapshot_id, symbol, action, reason_json, status
                )
                VALUES ('missing-snapshot', '600000.SH', 'WATCH', '{}', 'PROPOSED')
                """
            )

        assert connection.in_transaction is False
        assert connection.execute("SELECT COUNT(*) FROM decision_log").fetchone()[0] == 0
        with transaction(connection):
            _insert_provider_run(connection, "connection-recovered")
    finally:
        connection.close()


def test_nested_transaction_is_rejected_explicitly(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)

        with (
            transaction(connection),
            pytest.raises(ActiveTransactionError, match="nested"),
            transaction(connection),
        ):
            pass
    finally:
        connection.close()


def test_newer_schema_version_is_not_downgraded(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        connection.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION + 1}")

        with pytest.raises(UnsupportedSchemaVersionError, match="newer"):
            initialize_state_database(connection)

        assert schema_version(connection) == LATEST_SCHEMA_VERSION + 1
    finally:
        connection.close()


def test_declared_schema_with_missing_tables_fails_closed(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        connection.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION}")

        with pytest.raises(StateDatabaseIntegrityError, match="missing table"):
            initialize_state_database(connection)

        assert set(missing_operational_tables(connection)) == REQUIRED_OPERATIONAL_TABLES
    finally:
        connection.close()


def test_portfolio_and_decision_tables_enforce_core_constraints(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)

        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            connection.execute(
                """
                INSERT INTO portfolio_positions(
                    portfolio_id, symbol, quantity, average_cost, acquired_at,
                    source, effective_from, effective_to
                )
                VALUES ('main', '600000.SH', 100, 10.0, ?, 'manual', ?, ?)
                """,
                (
                    "2026-09-01T00:00:00Z",
                    "2026-09-02T00:00:00Z",
                    "2026-09-01T00:00:00Z",
                ),
            )

        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            connection.execute(
                """
                INSERT INTO portfolio_positions(
                    portfolio_id, symbol, quantity, average_cost, acquired_at,
                    source, effective_from, effective_to
                )
                VALUES ('main', '600001.SH', 100, 10.0, ?, 'manual', ?, ?)
                """,
                (
                    "2026-09-01T00:00:00Z",
                    "2026-09-01T00:30:00Z",
                    "2026-09-01T08:00:00+08:00",
                ),
            )

        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            connection.execute(
                """
                INSERT INTO portfolio_positions(
                    portfolio_id, symbol, quantity, average_cost, acquired_at,
                    source, effective_from
                )
                VALUES ('main', '600002.SH', 1.5, 10.0, ?, 'manual', ?)
                """,
                ("2026-09-01T00:00:00Z", "2026-09-01T00:00:00Z"),
            )

        for invalid_cost in ("not-a-number", math.inf):
            with pytest.raises(sqlite3.IntegrityError), transaction(connection):
                connection.execute(
                    """
                    INSERT INTO portfolio_positions(
                        portfolio_id, symbol, quantity, average_cost, acquired_at,
                        source, effective_from
                    )
                    VALUES ('main', '600003.SH', 100, ?, ?, 'manual', ?)
                    """,
                    (
                        invalid_cost,
                        "2026-09-01T00:00:00Z",
                        "2026-09-01T00:00:00Z",
                    ),
                )

        with transaction(connection):
            connection.execute(
                """
                INSERT INTO snapshot_registry(
                    snapshot_id, decision_time, manifest_path, manifest_hash,
                    code_commit, config_hash, policy_version, status
                )
                VALUES ('snapshot-001', ?, 'manifest.json', 'hash', 'abc123', 'cfg123',
                        'policy-v0', 'DRAFT')
                """,
                ("2026-09-02T00:30:00Z",),
            )

        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            connection.execute(
                """
                INSERT INTO decision_log(
                    snapshot_id, symbol, action, probability, reason_json, status
                )
                VALUES ('snapshot-001', '600000.SH', 'WATCH', 1.5, '{}', 'PROPOSED')
                """
            )

        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            connection.execute(
                """
                INSERT INTO decision_log(
                    snapshot_id, symbol, action, probability, reason_json, status
                )
                VALUES ('missing-snapshot', '600000.SH', 'WATCH', 0.5, '{}', 'PROPOSED')
                """
            )
    finally:
        connection.close()


def test_raw_sql_enforces_canonical_utc_and_numeric_storage(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)

        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            connection.execute(
                """
                INSERT INTO provider_runs(
                    run_id, provider, dataset, request_hash, started_at, status,
                    code_commit, config_hash
                )
                VALUES ('naive', 'fixture', 'daily_bar', 'hash', ?, 'RUNNING', 'abc', 'cfg')
                """,
                ("2026-09-01T08:00:00",),
            )

        for invalid_timestamp in (
            "2026-09-01T08:00:00+08:00",
            "2026-09-01T24:00:00Z",
            "0000-01-01T00:00:00Z",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
                connection.execute(
                    """
                    INSERT INTO provider_runs(
                        run_id, provider, dataset, request_hash, started_at, status,
                        code_commit, config_hash
                    )
                    VALUES (?, 'fixture', 'daily_bar', 'hash', ?, 'RUNNING', 'abc', 'cfg')
                    """,
                    (invalid_timestamp, invalid_timestamp),
                )

        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            connection.execute(
                """
                INSERT INTO provider_runs(
                    run_id, provider, dataset, request_hash, started_at, expected_rows,
                    status, code_commit, config_hash
                )
                VALUES ('fractional-count', 'fixture', 'daily_bar', 'hash', ?, 1.5,
                        'RUNNING', 'abc', 'cfg')
                """,
                ("2026-09-01T08:00:00.123456Z",),
            )

        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            connection.execute(
                """
                INSERT INTO cash_ledger(
                    portfolio_id, event_id, event_time, amount, event_type
                )
                VALUES ('main', 'cash-inf', ?, ?, 'DEPOSIT')
                """,
                ("2026-09-01T08:00:00Z", math.inf),
            )

        with transaction(connection):
            _insert_provider_run(connection, "valid-fractional-update")
            connection.execute(
                "UPDATE provider_runs SET ended_at = ? WHERE run_id = ?",
                ("2026-09-01T08:01:00.123456Z", "valid-fractional-update"),
            )

        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            connection.execute(
                "UPDATE provider_runs SET ended_at = ? WHERE run_id = ?",
                ("2026-09-01 08:01:00", "valid-fractional-update"),
            )
    finally:
        connection.close()


def test_legacy_v1_registry_is_claimed_and_migrated_to_latest(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        with transaction(connection, immediate=True):
            catalog._migrate_to_v1(connection)
            connection.execute("PRAGMA user_version = 1")

        assert initialize_state_database(connection) == LATEST_SCHEMA_VERSION
        assert application_id(connection) == STATE_APPLICATION_ID
        assert missing_operational_tables(connection) == ()
    finally:
        connection.close()


def test_v2_database_is_migrated_without_losing_valid_positions(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        _initialize_legacy_v2(connection)
        with transaction(connection, immediate=True):
            connection.execute(
                """
                INSERT INTO portfolio_positions(
                    portfolio_id, symbol, quantity, average_cost, acquired_at,
                    source, effective_from
                )
                VALUES ('main', '600000.SH', 100, 10.0, ?, 'manual', ?)
                """,
                ("2026-09-01T00:00:00Z", "2026-09-01T00:00:00Z"),
            )

        assert initialize_state_database(connection) == LATEST_SCHEMA_VERSION
        stored = connection.execute(
            "SELECT quantity, typeof(quantity) FROM portfolio_positions"
        ).fetchone()
        assert tuple(stored) == (100, "integer")
    finally:
        connection.close()


def test_v3_migration_rejects_invalid_legacy_state_atomically(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        _initialize_legacy_v2(connection)
        connection.execute(
            """
            INSERT INTO portfolio_positions(
                portfolio_id, symbol, quantity, average_cost, acquired_at,
                source, effective_from
            )
            VALUES ('main', '600000.SH', 1.5, 10.0, ?, 'manual', ?)
            """,
            ("2026-09-01T00:00:00Z", "2026-09-01T00:00:00Z"),
        )

        with pytest.raises(StateDatabaseIntegrityError, match="portfolio_positions"):
            initialize_state_database(connection)

        assert schema_version(connection) == 2
        assert connection.execute("SELECT quantity FROM portfolio_positions").fetchone()[0] == 1.5
    finally:
        connection.close()


def test_v5_migration_rejects_invalid_cross_field_state_atomically(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        _initialize_legacy_v4(connection)
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(
            """
            INSERT INTO watchlist(symbol, effective_from, effective_to)
            VALUES ('600000.SH', ?, ?)
            """,
            ("2026-09-02T00:00:00Z", "2026-09-01T00:00:00Z"),
        )
        connection.execute("PRAGMA ignore_check_constraints = OFF")

        with pytest.raises(StateDatabaseIntegrityError, match="watchlist"):
            initialize_state_database(connection)

        assert schema_version(connection) == 4
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = 5"
            ).fetchone()[0]
            == 0
        )
    finally:
        connection.close()


def test_v5_database_migrates_normalization_failure_registry_idempotently(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        _initialize_legacy_v5(connection)
        with transaction(connection):
            _insert_provider_run(connection, "failed-run")

        assert "normalization_failures" not in {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert initialize_state_database(connection) == LATEST_SCHEMA_VERSION
        migration = connection.execute(
            "SELECT name FROM schema_migrations WHERE version = 6"
        ).fetchone()
        assert migration is not None
        assert migration[0] == "normalization failure artifact registry"

        with transaction(connection):
            _insert_normalization_failure(connection, run_id="failed-run")

        assert initialize_state_database(connection) == LATEST_SCHEMA_VERSION
        stored = connection.execute(
            """
            SELECT run_id, manifest_path, manifest_hash, normalizer_version, failure_kind
            FROM normalization_failures
            """
        ).fetchone()
        assert tuple(stored) == (
            "failed-run",
            "artifacts/normalization-failures/run-1.json",
            "manifest-sha256",
            "tushare.daily.primary-all-in-scope.v1",
            "schema_validation",
        )
        assert operational_schema_errors(connection) == ()
    finally:
        connection.close()


def test_v6_database_migrates_daily_operations_control_plane_idempotently(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        _initialize_legacy_v6(connection)
        with transaction(connection):
            _insert_provider_run(connection, "failed-run")
            _insert_normalization_failure(connection, run_id="failed-run")

        assert not catalog._V7_TABLE_NAMES.intersection(
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        )
        assert initialize_state_database(connection) == LATEST_SCHEMA_VERSION
        assert schema_version(connection) == 7
        migration = connection.execute(
            "SELECT name FROM schema_migrations WHERE version = 7"
        ).fetchone()
        assert migration is not None
        assert migration[0] == "daily operations control plane"
        assert not catalog._V7_TABLE_NAMES.difference(
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        )
        assert (
            connection.execute(
                "SELECT manifest_hash FROM normalization_failures WHERE run_id = 'failed-run'"
            ).fetchone()[0]
            == "manifest-sha256"
        )

        assert initialize_state_database(connection) == LATEST_SCHEMA_VERSION
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = 7"
            ).fetchone()[0]
            == 1
        )
        assert operational_schema_errors(connection) == ()
    finally:
        connection.close()


def test_daily_operations_schema_is_independent_and_preserves_exact_text(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with transaction(connection):
            _insert_input_snapshot(connection)
            _insert_daily_run(connection)
            _insert_daily_job_attempt(connection)
            _insert_daily_decision(connection)
            _insert_paper_review(connection)

        for table_name in catalog._V7_TABLE_NAMES:
            declared_types = {
                str(row[2]).upper()
                for row in connection.execute(f'PRAGMA table_info("{table_name}")').fetchall()
            }
            assert declared_types <= {"TEXT", "INTEGER"}
            assert "REAL" not in declared_types

        decision_foreign_tables = {
            row[2]
            for row in connection.execute(
                "PRAGMA foreign_key_list(daily_decision_registry)"
            ).fetchall()
        }
        assert decision_foreign_tables == {
            "daily_decision_registry",
            "daily_runs",
            "snapshot_registry",
        }
        assert "decision_log" not in decision_foreign_tables
        review_foreign_tables = {
            row[2]
            for row in connection.execute(
                "PRAGMA foreign_key_list(paper_decision_reviews)"
            ).fetchall()
        }
        assert review_foreign_tables == {"daily_decision_registry"}

        run_types = connection.execute(
            """
            SELECT typeof(run_id), typeof(idempotency_key), typeof(config_hash),
                   typeof(output_manifest_path), typeof(output_manifest_hash)
            FROM daily_runs
            """
        ).fetchone()
        assert tuple(run_types) == ("text", "text", "text", "text", "text")
        decision_types = connection.execute(
            """
            SELECT typeof(snapshot_id), typeof(run_id), typeof(input_snapshot_id),
                   typeof(decision_id), typeof(manifest_path), typeof(manifest_hash),
                   typeof(config_hash)
            FROM daily_decision_registry
            """
        ).fetchone()
        assert tuple(decision_types) == ("text",) * 7
        review_types = connection.execute(
            """
            SELECT typeof(review_id), typeof(snapshot_id), typeof(manifest_path),
                   typeof(manifest_hash)
            FROM paper_decision_reviews
            """
        ).fetchone()
        assert tuple(review_types) == ("text",) * 4
        assert operational_schema_errors(connection) == ()
    finally:
        connection.close()


@pytest.mark.parametrize(
    "overrides",
    (
        {"run_id": sqlite3.Binary(b"daily-run-1")},
        {"idempotency_key": "A" * 64},
        {"config_hash": "b" * 63},
        {"decision_time": "2026-09-01T08:00:00+08:00"},
        {"mode": "PAPER"},
        {"warning_count": -1},
        {"attempt_count": 1.5},
        {"ended_at": "2026-09-01T00:00:00Z"},
        {"status": "SUCCESS", "operational_health": "AMBER"},
        {
            "output_manifest_path": "artifacts/daily-runs/daily-run-1/eod-ingest.json",
            "output_manifest_hash": None,
        },
        {"status": "FAILED", "operational_health": "RED"},
        {
            "status": "RUNNING",
            "operational_health": None,
            "ended_at": None,
            "attempt_count": 0,
            "output_manifest_path": None,
            "output_manifest_hash": None,
        },
    ),
    ids=(
        "blob-run-id",
        "uppercase-hash",
        "short-hash",
        "non-utc-decision-time",
        "unknown-mode",
        "negative-warning-count",
        "fractional-attempt-count",
        "end-before-start",
        "status-health-mismatch",
        "partial-output-reference",
        "failed-without-category",
        "running-with-zero-attempts",
    ),
)
def test_daily_runs_reject_noncanonical_and_inconsistent_values(
    tmp_path: Path,
    overrides: dict[str, object],
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            _insert_daily_run(connection, **overrides)
        assert connection.execute("SELECT COUNT(*) FROM daily_runs").fetchone()[0] == 0
    finally:
        connection.close()


@pytest.mark.parametrize(
    "overrides",
    (
        {"attempt_no": 0},
        {"attempt_no": 1.5},
        {"job_name": "unknown-job"},
        {"started_at": "2026-09-01T08:00:00+08:00"},
        {"warning_count": -1},
        {"ended_at": "2026-09-01T00:00:00Z"},
        {
            "output_manifest_path": "artifacts/daily-runs/daily-run-1/eod-ingest.json",
            "output_manifest_hash": None,
        },
        {"status": "FAILED"},
        {"status": "RUNNING"},
    ),
    ids=(
        "zero-attempt",
        "fractional-attempt",
        "unknown-job",
        "non-utc-start",
        "negative-warning-count",
        "end-before-start",
        "partial-output-reference",
        "failed-without-category",
        "running-with-terminal-fields",
    ),
)
def test_daily_job_attempts_reject_noncanonical_and_inconsistent_values(
    tmp_path: Path,
    overrides: dict[str, object],
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with transaction(connection):
            _insert_daily_run(connection)
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            _insert_daily_job_attempt(connection, **overrides)
        assert connection.execute("SELECT COUNT(*) FROM daily_job_attempts").fetchone()[0] == 0
    finally:
        connection.close()


@pytest.mark.parametrize(
    "overrides",
    (
        {"snapshot_id": "F" * 64},
        {"input_snapshot_id": sqlite3.Binary(b"e" * 64)},
        {"manifest_hash": "1" * 63},
        {"decision_time": "2026-09-01T08:00:00+08:00"},
        {"registered_at": "2026-08-31T23:59:59Z"},
        {"previous_snapshot_id": "f" * 64},
        {"operational_health": "RED"},
        {"decision_readiness": "READY"},
        {"manifest_path": ""},
    ),
    ids=(
        "uppercase-snapshot-hash",
        "blob-input-reference",
        "short-manifest-hash",
        "non-utc-decision-time",
        "registered-before-decision",
        "self-previous-reference",
        "red-registry-health",
        "promoted-readiness",
        "empty-manifest-path",
    ),
)
def test_daily_decision_registry_rejects_noncanonical_and_inconsistent_values(
    tmp_path: Path,
    overrides: dict[str, object],
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with transaction(connection):
            _insert_input_snapshot(connection)
            _insert_daily_run(connection)
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            _insert_daily_decision(connection, **overrides)
        assert connection.execute("SELECT COUNT(*) FROM daily_decision_registry").fetchone()[0] == 0
    finally:
        connection.close()


@pytest.mark.parametrize(
    "overrides",
    (
        {"review_id": "Z" * 64},
        {"status": "PENDING"},
        {"reviewed_at": "2026-09-01T16:00:00+08:00"},
        {"registered_at": "2026-09-01T07:59:59Z"},
        {"manifest_path": ""},
        {"manifest_hash": None},
        {"warning_count": -1},
        {"status": "FAILED", "manifest_path": None, "manifest_hash": None},
    ),
    ids=(
        "nonhex-review-id",
        "unknown-status",
        "non-utc-reviewed-at",
        "registered-before-review",
        "empty-manifest-path",
        "partial-manifest-reference",
        "negative-warning-count",
        "failed-without-category",
    ),
)
def test_paper_decision_reviews_reject_noncanonical_and_inconsistent_values(
    tmp_path: Path,
    overrides: dict[str, object],
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with transaction(connection):
            _insert_input_snapshot(connection)
            _insert_daily_run(connection)
            _insert_daily_decision(connection)
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            _insert_paper_review(connection, **overrides)
        assert connection.execute("SELECT COUNT(*) FROM paper_decision_reviews").fetchone()[0] == 0
    finally:
        connection.close()


def test_daily_operations_foreign_keys_and_idempotency_fail_closed(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            _insert_daily_job_attempt(connection, run_id="missing-run")

        with transaction(connection):
            _insert_input_snapshot(connection)
            _insert_daily_run(connection)
        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            _insert_daily_run(connection, run_id="daily-run-2")
        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            _insert_daily_decision(connection, input_snapshot_id="9" * 64)
        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            _insert_paper_review(connection)

        with transaction(connection):
            _insert_daily_decision(connection)
        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            _insert_paper_review(connection, snapshot_id="8" * 64)
    finally:
        connection.close()


def test_daily_registry_allows_p9_variants_to_share_p8_decision_identity(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with transaction(connection):
            _insert_input_snapshot(connection)
            _insert_daily_run(connection)
            _insert_daily_decision(connection)
            _insert_daily_run(
                connection,
                run_id="daily-run-2",
                idempotency_key="d" * 64,
                mode="LIVE_PAPER",
                status="SUCCESS",
                operational_health="GREEN",
                output_manifest_path=("artifacts/daily-runs/daily-run-2/manifest.json"),
                output_manifest_hash="2" * 64,
            )
            _insert_daily_decision(
                connection,
                snapshot_id="9" * 64,
                run_id="daily-run-2",
                decision_id="0" * 64,
                manifest_path=("artifacts/daily-decisions/decision-2/manifest.json"),
                manifest_hash="3" * 64,
                operational_health="GREEN",
                previous_snapshot_id="f" * 64,
            )

        stored = connection.execute(
            """
            SELECT registry.decision_id, registry.snapshot_id, registry.run_id,
                   registry.manifest_path, registry.manifest_hash,
                   runs.mode, runs.operational_health
            FROM daily_decision_registry AS registry
            JOIN daily_runs AS runs ON runs.run_id = registry.run_id
            ORDER BY registry.run_id
            """
        ).fetchall()
        assert [tuple(row) for row in stored] == [
            (
                "0" * 64,
                "f" * 64,
                "daily-run-1",
                "artifacts/daily-decisions/decision-1/manifest.json",
                "1" * 64,
                "HISTORICAL_DRY_RUN",
                "AMBER",
            ),
            (
                "0" * 64,
                "9" * 64,
                "daily-run-2",
                "artifacts/daily-decisions/decision-2/manifest.json",
                "3" * 64,
                "LIVE_PAPER",
                "GREEN",
            ),
        ]

        index_rows = connection.execute('PRAGMA index_list("daily_decision_registry")').fetchall()
        lookup_index = next(
            row for row in index_rows if row[1] == "idx_daily_decision_registry_decision_id"
        )
        assert lookup_index[2] == 0
        assert tuple(
            row[2]
            for row in connection.execute(
                'PRAGMA index_info("idx_daily_decision_registry_decision_id")'
            ).fetchall()
        ) == ("decision_id",)
        assert operational_schema_errors(connection) == ()
    finally:
        connection.close()


def test_paper_reviews_append_retry_without_overwriting_failed_history(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with transaction(connection):
            _insert_input_snapshot(connection)
            _insert_daily_run(connection)
            _insert_daily_decision(connection)
            _insert_paper_review(
                connection,
                review_id="4" * 64,
                status="FAILED",
                manifest_path=None,
                manifest_hash=None,
                failure_category="INTEGRITY",
            )
            _insert_paper_review(
                connection,
                reviewed_at="2026-09-01T08:10:00Z",
                registered_at="2026-09-01T08:10:01Z",
            )

        stored = connection.execute(
            """
            SELECT review_id, status, failure_category
            FROM paper_decision_reviews
            WHERE snapshot_id = ?
            ORDER BY reviewed_at, review_id
            """,
            ("f" * 64,),
        ).fetchall()
        assert [tuple(row) for row in stored] == [
            ("4" * 64, "FAILED", "INTEGRITY"),
            ("2" * 64, "COMPLETE", None),
        ]
    finally:
        connection.close()


def test_daily_operation_triggers_guard_cross_fields_when_checks_are_disabled(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        connection.execute("PRAGMA ignore_check_constraints = ON")
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            _insert_daily_run(connection, ended_at="2026-09-01T00:00:00Z")

        with transaction(connection):
            _insert_input_snapshot(connection)
            _insert_daily_run(connection)
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            _insert_daily_job_attempt(connection, ended_at="2026-09-01T00:00:00Z")
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            _insert_daily_decision(connection, previous_snapshot_id="f" * 64)

        with transaction(connection):
            _insert_daily_decision(connection)
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            _insert_paper_review(connection, registered_at="2026-09-01T07:59:59Z")
    finally:
        connection.close()


def test_normalization_failure_registry_binds_one_run_to_one_unique_artifact(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with transaction(connection):
            for run_id in ("failed-1", "failed-2", "failed-3"):
                _insert_provider_run(connection, run_id)
            _insert_normalization_failure(connection, run_id="failed-1")

        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            _insert_normalization_failure(
                connection,
                run_id="failed-1",
                manifest_path="artifacts/normalization-failures/other.json",
                manifest_hash="other-sha256",
            )

        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            _insert_normalization_failure(connection, run_id="failed-2")

        with pytest.raises(sqlite3.IntegrityError), transaction(connection):
            _insert_normalization_failure(connection, run_id="missing-run")

        with transaction(connection):
            _insert_normalization_failure(
                connection,
                run_id="failed-3",
                manifest_path="artifacts/normalization-failures/run-3.json",
                manifest_hash="manifest-3-sha256",
            )
        assert connection.execute("SELECT COUNT(*) FROM normalization_failures").fetchone()[0] == 2
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("column_name", "invalid_value"),
    (
        ("manifest_path", sqlite3.Binary(b"artifact-path")),
        ("manifest_hash", sqlite3.Binary(b"artifact-hash")),
        ("manifest_path", ""),
        ("manifest_hash", ""),
        ("normalizer_version", ""),
        ("failure_kind", ""),
    ),
)
def test_normalization_failure_registry_rejects_noncanonical_text_values(
    tmp_path: Path,
    column_name: str,
    invalid_value: object,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        with transaction(connection):
            _insert_provider_run(connection, "failed-run")

        values: dict[str, object] = {
            "manifest_path": "artifacts/normalization-failures/run-1.json",
            "manifest_hash": "manifest-sha256",
            "normalizer_version": "tushare.daily.primary-all-in-scope.v1",
            "failure_kind": "schema_validation",
        }
        values[column_name] = invalid_value
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            _insert_normalization_failure(connection, run_id="failed-run", **values)

        assert connection.execute("SELECT COUNT(*) FROM normalization_failures").fetchone()[0] == 0
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("replacement_ddl", "expected_error"),
    (
        (
            """
            CREATE TABLE normalization_failures (
                run_id TEXT PRIMARY KEY REFERENCES provider_runs(run_id),
                manifest_path TEXT NOT NULL,
                manifest_hash BLOB NOT NULL,
                normalizer_version TEXT NOT NULL,
                failure_kind TEXT NOT NULL,
                UNIQUE (manifest_path, manifest_hash)
            )
            """,
            "table normalization_failures has an incompatible column signature",
        ),
        (
            """
            CREATE TABLE normalization_failures (
                run_id TEXT PRIMARY KEY,
                manifest_path TEXT NOT NULL,
                manifest_hash TEXT NOT NULL,
                normalizer_version TEXT NOT NULL,
                failure_kind TEXT NOT NULL,
                UNIQUE (manifest_path, manifest_hash)
            )
            """,
            "table normalization_failures has an incompatible foreign-key signature",
        ),
        (
            """
            CREATE TABLE normalization_failures (
                run_id TEXT PRIMARY KEY REFERENCES provider_runs(run_id),
                manifest_path TEXT NOT NULL,
                manifest_hash TEXT NOT NULL,
                normalizer_version TEXT NOT NULL,
                failure_kind TEXT NOT NULL
            )
            """,
            "table normalization_failures has an incompatible automatic-index signature",
        ),
    ),
    ids=("wrong-hash-type", "missing-run-foreign-key", "missing-artifact-unique"),
)
def test_schema_validation_rejects_corrupt_normalization_failure_table(
    tmp_path: Path,
    replacement_ddl: str,
    expected_error: str,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        connection.execute("DROP TABLE normalization_failures")
        connection.execute(replacement_ddl)
        _restore_validation_triggers(connection, "normalization_failures")

        assert expected_error in operational_schema_errors(connection)
        with pytest.raises(StateDatabaseIntegrityError, match="incompatible"):
            initialize_state_database(connection)
    finally:
        connection.close()


def test_generated_triggers_enforce_cross_field_constraints_without_table_checks(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        connection.execute("PRAGMA ignore_check_constraints = ON")

        invalid_statements = (
            (
                """
                INSERT INTO portfolio_positions(
                    portfolio_id, symbol, quantity, average_cost, acquired_at,
                    source, effective_from, effective_to
                )
                VALUES ('main', '600000.SH', 100, 10, ?, 'manual', ?, ?)
                """,
                (
                    "2026-09-01T00:00:00Z",
                    "2026-09-02T00:00:00Z",
                    "2026-09-01T00:00:00Z",
                ),
            ),
            (
                """
                INSERT INTO watchlist(symbol, effective_from, effective_to)
                VALUES ('600001.SH', ?, ?)
                """,
                ("2026-09-02T00:00:00Z", "2026-09-01T00:00:00Z"),
            ),
            (
                """
                INSERT INTO manual_overrides(
                    override_id, effective_from, effective_to, scope,
                    value_json, reason, created_at
                )
                VALUES ('override-1', ?, ?, 'global', '{}', 'fixture', ?)
                """,
                (
                    "2026-09-02T00:00:00Z",
                    "2026-09-01T00:00:00Z",
                    "2026-09-01T00:00:00Z",
                ),
            ),
        )
        for statement, parameters in invalid_statements:
            with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
                connection.execute(statement, parameters)

        with transaction(connection):
            connection.execute(
                """
                INSERT INTO snapshot_registry(
                    snapshot_id, decision_time, manifest_path, manifest_hash,
                    code_commit, config_hash, policy_version, status
                )
                VALUES ('snapshot-cross-field', ?, 'manifest.json', 'hash',
                        'abc123', 'cfg123', 'policy-v0', 'DRAFT')
                """,
                ("2026-09-02T00:00:00Z",),
            )
        with pytest.raises(sqlite3.IntegrityError, match="canonical"), transaction(connection):
            connection.execute(
                """
                INSERT INTO decision_log(
                    snapshot_id, symbol, action, target_weight_low,
                    target_weight_high, reason_json, status
                )
                VALUES ('snapshot-cross-field', '600002.SH', 'WATCH',
                        0.8, 0.2, '{}', 'PROPOSED')
                """
            )
    finally:
        connection.close()


def test_schema_validation_requires_value_guard_triggers(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        trigger_name = min(REQUIRED_OPERATIONAL_TRIGGERS)
        connection.execute(f'DROP TRIGGER "{trigger_name}"')

        assert f"missing trigger {trigger_name}" in operational_schema_errors(connection)
        with pytest.raises(StateDatabaseIntegrityError, match="missing trigger"):
            initialize_state_database(connection)
    finally:
        connection.close()


def test_integrity_validation_rejects_orphaned_foreign_keys(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            """
            INSERT INTO decision_log(snapshot_id, symbol, action, reason_json, status)
            VALUES ('missing-snapshot', '600000.SH', 'WATCH', '{}', 'PROPOSED')
            """
        )
        connection.execute("PRAGMA foreign_keys = ON")

        errors = operational_integrity_errors(connection)
        assert any(error.startswith("foreign_key_check:") for error in errors)
        with pytest.raises(StateDatabaseIntegrityError, match="foreign_key_check"):
            initialize_state_database(connection)
    finally:
        connection.close()


def test_schema_validation_rejects_same_named_noop_trigger(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        trigger_name = "validate_provider_runs_insert"
        connection.execute(f'DROP TRIGGER "{trigger_name}"')
        connection.execute(
            f"""
            CREATE TRIGGER {trigger_name}
            BEFORE INSERT ON provider_runs
            FOR EACH ROW
            BEGIN
                SELECT 1;
            END
            """
        )

        assert (
            f"trigger {trigger_name} has an incompatible definition"
            in operational_schema_errors(connection)
        )
        with pytest.raises(StateDatabaseIntegrityError, match="incompatible definition"):
            initialize_state_database(connection)
    finally:
        connection.close()


def test_schema_validation_rejects_wrong_required_index_definition(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        index_name = "idx_provider_runs_dataset_started"
        connection.execute(f'DROP INDEX "{index_name}"')
        connection.execute(f"CREATE INDEX {index_name} ON provider_runs(started_at, dataset)")

        errors = operational_schema_errors(connection)
        assert any(error.startswith(f"index {index_name} has columns") for error in errors)
        with pytest.raises(StateDatabaseIntegrityError, match="has columns"):
            initialize_state_database(connection)

        connection.execute(f'DROP INDEX "{index_name}"')
        connection.execute(f"CREATE INDEX {index_name} ON provider_runs(dataset DESC, started_at)")
        assert f"index {index_name} has an incompatible definition" in operational_schema_errors(
            connection
        )
    finally:
        connection.close()


@pytest.mark.parametrize(
    "cash_ledger_ddl",
    (
        """
        CREATE TABLE cash_ledger (
            portfolio_id TEXT NOT NULL,
            event_id TEXT PRIMARY KEY,
            event_time TEXT NOT NULL,
            amount TEXT NOT NULL,
            event_type TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT ''
        )
        """,
        """
        CREATE TABLE cash_ledger (
            portfolio_id TEXT NOT NULL,
            event_id TEXT PRIMARY KEY,
            event_time TEXT NOT NULL,
            amount REAL NOT NULL,
            event_type TEXT,
            note TEXT NOT NULL DEFAULT ''
        )
        """,
        """
        CREATE TABLE cash_ledger (
            portfolio_id TEXT NOT NULL,
            event_id TEXT,
            event_time TEXT NOT NULL,
            amount REAL NOT NULL,
            event_type TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT ''
        )
        """,
    ),
    ids=("wrong-type", "wrong-not-null", "wrong-primary-key"),
)
def test_schema_validation_rejects_same_columns_with_wrong_column_contract(
    tmp_path: Path,
    cash_ledger_ddl: str,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        connection.execute("DROP TABLE cash_ledger")
        connection.execute(cash_ledger_ddl)
        _restore_validation_triggers(connection, "cash_ledger")

        assert (
            "table cash_ledger has an incompatible column signature"
            in operational_schema_errors(connection)
        )
        with pytest.raises(StateDatabaseIntegrityError, match="column signature"):
            initialize_state_database(connection)
    finally:
        connection.close()


def test_schema_validation_rejects_same_columns_without_required_foreign_key(
    tmp_path: Path,
) -> None:
    connection = connect_legacy_state_database(tmp_path / "state.sqlite3")
    try:
        initialize_state_database(connection)
        connection.execute("DROP TABLE decision_log")
        connection.execute(
            """
            CREATE TABLE decision_log (
                snapshot_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                action TEXT NOT NULL,
                prior_action TEXT,
                score REAL,
                probability REAL,
                target_weight_low REAL,
                target_weight_high REAL,
                reason_json TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (snapshot_id, symbol)
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX idx_decision_log_symbol
            ON decision_log(symbol, snapshot_id)
            """
        )
        _restore_validation_triggers(connection, "decision_log")

        assert (
            "table decision_log has an incompatible foreign-key signature"
            in operational_schema_errors(connection)
        )
        with pytest.raises(StateDatabaseIntegrityError, match="foreign-key signature"):
            initialize_state_database(connection)
    finally:
        connection.close()


def test_nonempty_foreign_database_is_never_claimed(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "foreign.sqlite3")
    try:
        connection.execute("CREATE TABLE foreign_data(value TEXT NOT NULL)")
        connection.execute("INSERT INTO foreign_data(value) VALUES ('keep')")

        with pytest.raises(StateDatabaseOwnershipError, match="ownership marker"):
            initialize_state_database(connection)

        assert application_id(connection) == 0
        assert schema_version(connection) == 0
        assert connection.execute("SELECT value FROM foreign_data").fetchone()[0] == "keep"
        assert "provider_runs" not in {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        connection.close()


def test_same_named_tables_with_wrong_columns_fail_schema_validation(tmp_path: Path) -> None:
    connection = connect_legacy_state_database(tmp_path / "malformed.sqlite3")
    try:
        for table in sorted(REQUIRED_OPERATIONAL_TABLES):
            connection.execute(f'CREATE TABLE "{table}"(x TEXT)')
        connection.execute(f"PRAGMA application_id = {STATE_APPLICATION_ID}")
        connection.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION}")

        with pytest.raises(StateDatabaseIntegrityError, match="missing columns"):
            initialize_state_database(connection)

        assert operational_schema_errors(connection)
    finally:
        connection.close()


def test_concurrent_initializers_serialize_before_reading_schema(tmp_path: Path) -> None:
    database_path = tmp_path / "state.sqlite3"

    def initialize_once() -> int:
        connection = connect_legacy_state_database(database_path)
        try:
            return initialize_state_database(connection)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        versions = list(executor.map(lambda _: initialize_once(), range(2)))

    assert versions == [LATEST_SCHEMA_VERSION, LATEST_SCHEMA_VERSION]


def test_explicit_legacy_connector_accepts_an_uninitialized_peer_file(tmp_path: Path) -> None:
    database_path = tmp_path / "state.sqlite3"
    first = connect_legacy_state_database(database_path)
    try:
        # Reproduce the window between SQLite opening a new file and writing its
        # header, without relying on thread scheduling to expose the race.
        assert database_path.stat().st_size == 0
        second = connect_legacy_state_database(database_path)
        try:
            assert initialize_state_database(second) == LATEST_SCHEMA_VERSION
            assert initialize_state_database(first) == LATEST_SCHEMA_VERSION
        finally:
            second.close()
    finally:
        first.close()


@pytest.mark.parametrize("read_only,legacy_create", [(False, False), (True, False), (True, True)])
def test_normal_connector_never_treats_an_empty_locator_as_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_only: bool, legacy_create: bool,
) -> None:
    path = tmp_path / "state.sqlite3"
    path.touch(mode=0o600)

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected SQLite fallback")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    with pytest.raises(ValueError):
        catalog.connect_state_database(path, read_only=read_only, legacy_create=legacy_create)
    assert path.read_bytes() == b""


@pytest.mark.parametrize("payload", [b"{", b"{}", b"not a locator"])
def test_explicit_legacy_connector_never_claims_nonempty_invalid_locators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: bytes,
) -> None:
    path = tmp_path / "state.sqlite3"
    path.write_bytes(payload)
    path.chmod(0o600)

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected SQLite fallback")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    with pytest.raises(ValueError):
        connect_legacy_state_database(path)
    assert path.read_bytes() == payload
