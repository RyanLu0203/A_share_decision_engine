from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.config import load_settings
from ashare_decision_engine.interfaces.api import create_app
from ashare_decision_engine.orchestration.contracts import DailyRunMode, DailyRunRequest
from ashare_decision_engine.orchestration.daily import run_daily
from ashare_decision_engine.storage import state_migration
from ashare_decision_engine.storage.catalog import (
    REQUIRED_OPERATIONAL_TABLES,
    ActiveTransactionError,
    StateDatabaseOwnershipError,
    connect_legacy_state_database,
    connect_state_database,
    initialize_state_database,
    missing_operational_tables,
    operational_integrity_errors,
    operational_schema_errors,
    transaction,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.state_connection import (
    PostgresStateConnection,
    StateConstraintError,
    StateTransportError,
    qmark_sql,
)
from ashare_decision_engine.storage.state_locator import read_locator, write_locator
from ashare_decision_engine.storage.state_migration import (
    initialize_postgres_state,
    migrate_state,
    table_receipts,
)
from test_daily_operations import _cash_only_ledger, _clock
from test_decision_snapshot_storage import _layout

ROOT = Path(__file__).resolve().parents[1]
STAMP = '2026-09-01T01:02:03.123456Z'
HASH = 'a' * 64


@pytest.fixture
def pg(tmp_path, monkeypatch):
    if dsn := os.environ.get('CSMAR_TEST_ADMIN_DSN'):
        # Test-only service routing; production locators never accept a DSN/host.
        monkeypatch.setattr('ashare_decision_engine.storage.state_connection.connect',
                            lambda root: psycopg.connect(dsn))
    schema = 'state_test_' + uuid4().hex
    connection = PostgresStateConnection(ROOT, schema=schema)
    backup = state_migration._backup
    monkeypatch.setattr(state_migration, '_backup',
                        lambda path, root, receipt: backup(path, tmp_path, receipt))
    try:
        yield connection
    finally:
        connection.rollback()
        connection.raw.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        connection.close()


def seed_all(connection):
    def insert(table, **values):
        connection.execute(f'INSERT INTO {table} ({",".join(values)}) VALUES '
                           f'({",".join("?" for _ in values)})', tuple(values.values()))
    insert('provider_runs', run_id='provider-1', provider='synthetic', dataset='daily_bar',
           request_hash=HASH, started_at=STAMP, status='RUNNING', expected_rows=2,
           code_commit='test', config_hash=HASH)
    insert('dataset_versions', dataset_version=HASH, dataset='daily_bar',
           manifest_path='silver/synthetic.json', manifest_hash=HASH, created_at=STAMP,
           row_count=2, quality_status='PASS')
    insert('watermarks', dataset='daily_bar', last_successful_event_date='2026-09-01',
           last_dataset_version=HASH, last_run_id='provider-1', updated_at=STAMP)
    insert('snapshot_registry', snapshot_id=HASH, decision_time=STAMP, manifest_path='input.json',
           manifest_hash=HASH, code_commit='test', config_hash=HASH, policy_version='v1', status='READY')
    insert('portfolio_positions', portfolio_id='paper', symbol='000001.SZ', quantity=42,
           average_cost=10.1234567890123, acquired_at=STAMP, source='synthetic', effective_from=STAMP)
    insert('cash_ledger', portfolio_id='paper', event_id='cash-1', event_time=STAMP,
           amount=-12.25, event_type='TEST', note='合成 ? 100%')
    insert('watchlist', symbol='000001.SZ', effective_from=STAMP, thesis='research only')
    insert('decision_log', snapshot_id=HASH, symbol='000001.SZ', action='HOLD', score=0.125,
           probability=0.25, target_weight_low=0.1, target_weight_high=0.2,
           reason_json='{}', status='RESEARCH_ONLY_DEGRADED')
    insert('manual_overrides', override_id='override-1', effective_from=STAMP, scope='paper',
           value_json='{}', reason='synthetic', created_at=STAMP)
    insert('normalization_failures', run_id='provider-1', manifest_path='failure.json',
           manifest_hash=HASH, normalizer_version='v1', failure_kind='synthetic')
    insert('daily_runs', run_id='run-1', idempotency_key=HASH, portfolio_id='paper',
           decision_time=STAMP, operations_version='v1', code_commit='test', config_hash=HASH,
           mode='HISTORICAL_DRY_RUN', status='DEGRADED', operational_health='AMBER',
           started_at=STAMP, ended_at=STAMP, attempt_count=1, output_manifest_path='report.json',
           output_manifest_hash=HASH)
    insert('daily_job_attempts', run_id='run-1', job_name='publish-report', attempt_no=1,
           status='DEGRADED', started_at=STAMP, ended_at=STAMP,
           output_manifest_path='report.json', output_manifest_hash=HASH)
    insert('daily_decision_registry', snapshot_id='b'*64, run_id='run-1', decision_time=STAMP,
           portfolio_id='paper', input_snapshot_id=HASH, decision_id='c'*64,
           manifest_path='report.json', manifest_hash=HASH, code_commit='test', config_hash=HASH,
           portfolio_policy_version='v1', action_policy_version='v1', operational_health='AMBER',
           decision_readiness='RESEARCH_ONLY_DEGRADED', registered_at=STAMP)
    insert('paper_decision_reviews', review_id='d'*64, snapshot_id='b'*64, status='COMPLETE',
           reviewed_at=STAMP, registered_at=STAMP, manifest_path='review.json', manifest_hash=HASH)


def legacy(path):
    connection = connect_legacy_state_database(path)
    initialize_state_database(connection)
    seed_all(connection)
    return connection


def test_native_schema_all_tables_and_no_sqlite_runtime(pg, monkeypatch):
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('PG used SQLite'))
    assert initialize_state_database(pg) == 7
    assert initialize_state_database(pg) == 7
    seed_all(pg)
    assert missing_operational_tables(pg) == ()
    assert operational_schema_errors(pg) == operational_integrity_errors(pg) == ()
    assert len(table_receipts(pg)) == 15
    row = pg.execute('SELECT quantity,average_cost FROM portfolio_positions').fetchone()
    assert tuple(row) == (42, 10.1234567890123)
    assert isinstance(row['quantity'], int)
    assert row.keys() == ('quantity', 'average_cost')


def test_qmark_binding_preserves_literals_comments_and_values(pg):
    assert qmark_sql("SELECT '?',\"?\",? -- ? %\n/* ? */") == "SELECT '?',\"?\",%s -- ? %%\n/* ? */"
    value = "'; DROP SCHEMA state CASCADE; -- ? 100% 合成"
    row = pg.execute("SELECT '?' AS literal, ?::text AS bound, '100%' AS percent -- ?", (value,)).fetchone()
    assert tuple(row) == ('?', value, '100%')


@pytest.mark.parametrize('stamp', ['2026-02-29T00:00:00Z', '0000-01-01T00:00:00Z',
    '2026-01-01T24:00:00Z', '2026-01-01T00:00:60Z', '2026-01-01T00:00:00+00:00',
    '2026-01-01T00:00:00.1234567Z', '2026-01-01', '', None])
def test_invalid_utc_rejected(pg, stamp):
    initialize_state_database(pg)
    with pytest.raises(StateConstraintError):
        pg.execute('INSERT INTO watchlist(symbol,effective_from) VALUES (?,?)', ('test', stamp))


@pytest.mark.parametrize('stamp', ['2024-02-29T00:00:00Z', STAMP, '0001-01-01T00:00:00.1Z'])
def test_canonical_utc_accepted(pg, stamp):
    initialize_state_database(pg)
    pg.execute('INSERT INTO watchlist(symbol,effective_from) VALUES (?,?)', ('test', stamp))


@pytest.mark.parametrize('column,value', [('quantity', 1.5), ('quantity', -1),
    ('quantity', 2**63), ('average_cost', float('nan')), ('average_cost', float('inf')),
    ('effective_to', '2026-09-01T01:02:03.123455Z')])
def test_native_value_constraints(pg, column, value):
    initialize_state_database(pg)
    seed_all(pg)
    with pytest.raises(StateConstraintError):
        pg.execute(f'UPDATE portfolio_positions SET {column}=?', (value,))


@pytest.mark.parametrize('assignment,value', [('operational_health', None), ('attempt_count', 0),
    ('ended_at', None), ('output_manifest_hash', None), ('config_hash', 'BAD'), ('mode', 'LIVE_TRADE')])
def test_cross_field_and_identity_constraints(pg, assignment, value):
    initialize_state_database(pg)
    seed_all(pg)
    with pytest.raises(StateConstraintError):
        pg.execute(f'UPDATE daily_runs SET {assignment}=?', (value,))


def test_microsecond_interval_and_foreign_keys(pg):
    initialize_state_database(pg)
    seed_all(pg)
    pg.execute('UPDATE portfolio_positions SET effective_to=?', ('2026-09-01T01:02:03.123457Z',))
    with pytest.raises(StateConstraintError):
        pg.execute('UPDATE watermarks SET last_run_id=?', ('nonexistent',))
    with pytest.raises(StateConstraintError):
        pg.execute('DELETE FROM provider_runs')


@pytest.mark.parametrize('change', [
    'DROP INDEX idx_provider_runs_dataset_started',
    'ALTER TABLE daily_runs DROP CONSTRAINT daily_runs_canonical_values',
    'ALTER TABLE cash_ledger ALTER COLUMN amount TYPE real',
    'ALTER TABLE watchlist ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE watermarks DISABLE TRIGGER ALL',
])
def test_schema_drift_fail_closed(pg, change):
    initialize_state_database(pg)
    pg.raw.execute(change)
    assert 'PostgreSQL state schema drift detected' in operational_schema_errors(pg)
    with pytest.raises(RuntimeError, match='drift'):
        initialize_state_database(pg)


def test_unknown_schema_never_claimed(pg):
    pg.raw.execute(f'CREATE SCHEMA "{pg.schema}"')
    with pytest.raises(StateDatabaseOwnershipError):
        initialize_state_database(pg)


def test_transaction_rollback_and_nested_rejection(pg):
    initialize_state_database(pg)
    with pytest.raises(RuntimeError, match='synthetic'), transaction(pg, immediate=True):
        pg.execute('INSERT INTO watchlist(symbol,effective_from) VALUES (?,?)', ('test', STAMP))
        with pytest.raises(ActiveTransactionError), transaction(pg):
            pass
        raise RuntimeError('synthetic')
    assert pg.execute('SELECT count(*) FROM watchlist').fetchone()[0] == 0
    assert not pg.in_transaction


def test_writer_lock_acquired_before_reads(pg):
    initialize_state_database(pg)
    ready, done = threading.Event(), threading.Event()
    observed, failures = [], []
    def other_writer():
        second = PostgresStateConnection(ROOT, schema=pg.schema)
        try:
            ready.set()
            with transaction(second, immediate=True):
                observed.append(second.execute('SELECT count(*) FROM watchlist').fetchone()[0])
        except Exception as error:
            failures.append(error)
        finally:
            second.close()
            done.set()
    with transaction(pg, immediate=True):
        worker = threading.Thread(target=other_writer)
        worker.start()
        assert ready.wait(2)
        assert not done.wait(0.05)
        pg.execute('INSERT INTO watchlist(symbol,effective_from) VALUES (?,?)', ('test', STAMP))
    worker.join(3)
    assert done.is_set() and not failures and observed == [1]


def test_migrate_all_populated_tables_backup_and_idempotence(pg, tmp_path):
    path = tmp_path / 'state.sqlite3'
    source = legacy(path)
    expected = table_receipts(source)
    assert all(item['rows'] > 0 for item in expected.values())
    source.close()
    receipt = migrate_state(path, root=ROOT, schema=pg.schema, writers_stopped=True)
    assert receipt['tables'] == expected == table_receipts(pg)
    assert len(expected) == len(REQUIRED_OPERATIONAL_TABLES) == 15
    backup = sqlite3.connect(Path(receipt['backup']).as_uri() + '?mode=ro', uri=True)
    try:
        assert table_receipts(backup) == expected
    finally:
        backup.close()
    assert Path(receipt['backup']).stat().st_mode & 0o077 == 0
    reopened = connect_state_database(path)
    try:
        assert isinstance(reopened, PostgresStateConnection)
        assert table_receipts(reopened) == expected
    finally:
        reopened.close()
    assert migrate_state(path, root=ROOT, schema=pg.schema, writers_stopped=True)['already_active']


def test_conflicting_target_refused_and_source_preserved(pg, tmp_path):
    path = tmp_path / 'state.sqlite3'
    legacy(path).close()
    original = path.read_bytes()
    initialize_state_database(pg)
    with pytest.raises(ValueError, match='refusing to overwrite'):
        migrate_state(path, root=ROOT, schema=pg.schema, writers_stopped=True)
    assert path.read_bytes() == original


def test_failed_activation_is_retryable(pg, tmp_path, monkeypatch):
    path = tmp_path / 'state.sqlite3'
    source = legacy(path)
    expected = table_receipts(source)
    source.close()
    original = path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(state_migration, 'write_locator', lambda *a, **kw: (_ for _ in ()).throw(OSError('synthetic')))
        with pytest.raises(OSError, match='synthetic'):
            migrate_state(path, root=ROOT, schema=pg.schema, writers_stopped=True)
    assert path.read_bytes() == original
    assert table_receipts(pg) == expected
    assert not migrate_state(path, root=ROOT, schema=pg.schema, writers_stopped=True)['already_active']


def test_missing_and_invalid_locators_never_create_sqlite(pg, tmp_path, monkeypatch):
    path = tmp_path / 'state.sqlite3'
    with pytest.raises(ValueError, match='not initialized'):
        connect_state_database(path)
    assert not path.exists()
    initialize_postgres_state(path, root=ROOT, schema=pg.schema)
    def forbidden(*a, **kw):
        pytest.fail('unexpected SQLite fallback')
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    connection = connect_state_database(path, read_only=True)
    try:
        with pytest.raises(StateTransportError):
            connection.execute('DELETE FROM schema_migrations')
    finally:
        connection.close()
    monkeypatch.setattr('ashare_decision_engine.storage.state_connection.connect',
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('secret')))
    with pytest.raises(StateTransportError, match='unavailable') as error:
        connect_state_database(path)
    assert 'secret' not in str(error.value)
    path.write_text('{}')
    with pytest.raises(ValueError, match='invalid'):
        connect_state_database(path)


def test_migration_requires_writer_quiescence(pg, tmp_path):
    path = tmp_path / 'state.sqlite3'
    legacy(path).close()
    with pytest.raises(ValueError, match='stop all state writers'):
        migrate_state(path, root=ROOT, schema=pg.schema, writers_stopped=False)


def test_extra_source_objects_are_not_silently_dropped(pg, tmp_path):
    path = tmp_path / 'state.sqlite3'
    connection = legacy(path)
    connection.execute('CREATE TABLE extra_state (value TEXT)')
    connection.close()
    original = path.read_bytes()
    with pytest.raises(ValueError, match='unexpected SQLite table'):
        migrate_state(path, root=ROOT, schema=pg.schema, writers_stopped=True)
    assert path.read_bytes() == original


def test_daily_red_journal_and_readonly_api_use_postgres(pg, tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    initialize_postgres_state(layout.state_db, root=ROOT, schema=pg.schema)
    settings = load_settings(ROOT / 'configs/default.yaml')
    decision_time = datetime(2026, 9, 3, tzinfo=UTC)
    request = DailyRunRequest(mode=DailyRunMode.HISTORICAL_DRY_RUN, decision_time=decision_time,
        code_version='git.pg-test', decision_snapshot_reference=ManifestRef(path='snapshots/missing.json', sha256=HASH),
        portfolio=_cash_only_ledger(decision_time=decision_time, as_of_date=date(2026, 9, 2)))
    start = decision_time + timedelta(days=1)
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('PG path used SQLite'))
    execution = run_daily(request, layout=layout, settings=settings,
                          clock=_clock(start, start + timedelta(seconds=1)))
    assert execution.replayed.loaded.report.operational_health.value == 'RED'
    before = table_receipts(pg)
    with TestClient(create_app(layout), base_url='http://localhost') as client:
        response = client.get('/api/runs')
        assert response.status_code == 200 and len(response.json()['items']) == 1
        assert client.get('/api/runs/' + execution.replayed.loaded.manifest.run_id).status_code == 200
    assert table_receipts(pg) == before
    assert json.loads(layout.state_db.read_text())['format'] == 'ashare.postgresql-state.v1'


def test_locator_symlink_and_relocation_rejected(tmp_path):
    path = tmp_path / 'one'
    write_locator(path, root=ROOT, schema='state')
    other = tmp_path / 'two'
    other.write_bytes(path.read_bytes())
    other.chmod(0o600)
    with pytest.raises(ValueError, match='relocated'):
        read_locator(other)
    link = tmp_path / 'link'
    link.symlink_to(path)
    with pytest.raises(ValueError, match='symlink'):
        connect_state_database(link)


@pytest.mark.parametrize('name', [
    'test_publish_and_register_is_atomic_and_same_call_is_idempotent',
    'test_same_content_from_a_new_run_reuses_version_and_advances_run_lineage',
    'test_failed_run_is_idempotent_and_never_advances_a_watermark',
    'test_watermark_cannot_regress_and_failed_transition_rolls_back',
])
def test_existing_registry_contract_on_postgres(pg, tmp_path, name):
    import inspect

    import test_dataset_registry
    initialize_state_database(pg)
    contract = getattr(test_dataset_registry, name)
    arguments = dict(connection=pg, tmp_path=tmp_path)
    contract(**{key: arguments[key] for key in inspect.signature(contract).parameters})


def test_daily_success_and_exact_retry_on_postgres(pg, tmp_path_factory):
    from test_daily_operations import daily_case
    case = daily_case.__wrapped__(tmp_path_factory)
    initialize_postgres_state(case.layout.state_db, root=ROOT, schema=pg.schema)
    start = datetime(2026, 9, 6, 1, tzinfo=UTC)
    first = run_daily(case.request, layout=case.layout, settings=case.settings,
                      clock=_clock(start, start + timedelta(seconds=1)))
    assert first.replayed.decision is not None
    assert first.replayed.loaded.report.operational_health.value != 'RED'
    before = table_receipts(pg)
    second = run_daily(case.request, layout=case.layout, settings=case.settings,
                       clock=_clock(start + timedelta(seconds=2), start + timedelta(seconds=3)))
    assert second.idempotent_replay
    assert first.replayed.loaded.reference == second.replayed.loaded.reference
    assert table_receipts(pg) == before
    assert before['daily_decision_registry']['rows'] == 1
    assert before['snapshot_registry']['rows'] == 1


def test_init_cli_defaults_to_postgres(pg, tmp_path, monkeypatch):
    (tmp_path / 'pyproject.toml').touch()
    (tmp_path / 'src').mkdir()
    calls = []
    monkeypatch.setattr('ashare_decision_engine.storage.postgres.start_local', calls.append)
    initialize = state_migration.initialize_postgres_state
    monkeypatch.setattr(state_migration, 'initialize_postgres_state',
                        lambda path, root: initialize(path, root=ROOT, schema=pg.schema))
    result = CliRunner().invoke(app, ['init-local', '--root', str(tmp_path),
                                      '--config', str(ROOT / 'configs/default.yaml')])
    assert result.exit_code == 0, result.output
    assert calls == [tmp_path]
    assert json.loads(result.output)['state_backend'] == 'postgresql'
    result = CliRunner().invoke(app, ['doctor', '--root', str(tmp_path),
                                      '--config', str(ROOT / 'configs/default.yaml')])
    assert result.exit_code == 0
    assert json.loads(result.output)['state']['backend'] == 'postgresql'


@pytest.mark.parametrize("invalid", [b"\x80bad", b"[" * 2000, b"", b'{"a":1,"a":1}'])
def test_locator_invalid_json_is_sanitized_and_never_opens_database(
    tmp_path: Path, invalid: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "private"
    path.write_bytes(invalid)
    path.chmod(0o600)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened legacy database"))
    with pytest.raises(ValueError, match=r"^malformed PostgreSQL state locator$") as exc:
        connect_state_database(path)
    assert type(exc.value) is ValueError
    assert path.read_bytes() == invalid


def test_locator_rejects_ambiguous_but_otherwise_valid_parameters(tmp_path: Path) -> None:
    path = tmp_path / "private"
    write_locator(path, root=ROOT, schema="state")
    original = path.read_text(encoding="utf-8")
    path.write_text('{"schema": "state_legacy", ' + original[1:], encoding="utf-8")
    with pytest.raises(ValueError, match="malformed"):
        read_locator(path)
