from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.interfaces.api import create_app
from ashare_decision_engine.observability import readiness
from ashare_decision_engine.storage.state_connection import StateTransportError
from ashare_decision_engine.storage.state_locator import write_locator
from ashare_decision_engine.storage.state_migration import initialize_postgres_state, table_receipts
from test_decision_snapshot_storage import _layout
from test_postgres_state import pg as pg

ROOT = Path(__file__).resolve().parents[1]


def codes(report):
    return {check.code for check in report.checks}


def forbidden(*args, **kwargs):
    raise AssertionError('probe performed forbidden work')


def test_missing_runtime_does_not_initialize(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    monkeypatch.setattr(readiness, 'PostgresStateConnection', forbidden)
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    result = readiness.check_runtime(layout)
    assert result.status == 'ACTION_REQUIRED'
    assert codes(result) == {'DIRECTORIES_UNAVAILABLE', 'STATE_NOT_INITIALIZED', 'DEPENDENCY_BLOCKED'}
    assert result.checked_at.utcoffset().total_seconds() == 0
    assert not layout.root.exists() and not layout.artifacts_root.exists()


@pytest.mark.parametrize('kind', ['directory', 'symlink', 'fifo', 'invalid_json', 'large', 'public'])
def test_invalid_state_file_fails_without_connecting(tmp_path, monkeypatch, kind):
    layout = _layout(tmp_path)
    layout.ensure()
    path = layout.state_db
    if kind == 'directory':
        path.mkdir()
    elif kind == 'symlink':
        path.symlink_to(tmp_path / 'missing')
    elif kind == 'fifo':
        os.mkfifo(path)
    else:
        path.write_text('{' if kind == 'invalid_json' else 'x' * 20000 if kind == 'large' else '{}')
        path.chmod(0o644 if kind == 'public' else 0o600)
    monkeypatch.setattr(readiness, 'PostgresStateConnection', forbidden)
    result = readiness.check_runtime(layout)
    assert 'STATE_LOCATOR_INVALID' in codes(result)
    assert result.status == 'ACTION_REQUIRED'


def test_legacy_header_never_opens_sqlite(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    layout.ensure()
    layout.state_db.write_bytes(b'SQLite format 3\0')
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    monkeypatch.setattr(readiness, 'PostgresStateConnection', forbidden)
    assert 'LEGACY_MIGRATION_REQUIRED' in codes(readiness.check_runtime(layout))


def test_unsafe_managed_directory_is_not_ready(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    layout.ensure()
    layout.bronze.rmdir()
    layout.bronze.symlink_to(layout.silver, target_is_directory=True)
    assert 'DIRECTORIES_UNAVAILABLE' in codes(readiness.check_runtime(layout))


def test_invalid_locator_schema_is_local_failure(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    layout.ensure()
    write_locator(layout.state_db, root=ROOT, schema='state; SELECT secret')
    monkeypatch.setattr(readiness, 'PostgresStateConnection', forbidden)
    assert 'STATE_LOCATOR_INVALID' in codes(readiness.check_runtime(layout))


@pytest.mark.parametrize('failure', ['connect', 'query', 'schema'])
def test_errors_are_redacted_and_connection_is_closed(tmp_path, monkeypatch, failure):
    layout = _layout(tmp_path)
    layout.ensure()
    write_locator(layout.state_db, root=ROOT, schema='state')
    calls = []

    class FakeConnection:
        def __init__(self, root, *, schema, read_only):
            assert read_only
            if failure == 'connect':
                raise StateTransportError('/private/secret credential=synthetic')

        def execute(self, query):
            calls.append(query)

        def rollback(self):
            calls.append('rollback')

        def close(self):
            calls.append('close')

    def schema_errors(connection):
        if failure == 'query':
            raise StateTransportError('/private/secret credential=synthetic')
        return ['secret database detail']

    monkeypatch.setattr(readiness, 'PostgresStateConnection', FakeConnection)
    monkeypatch.setattr(readiness, 'schema_errors', schema_errors)
    result = readiness.check_runtime(layout)
    assert result.status == 'ACTION_REQUIRED'
    assert 'secret' not in result.model_dump_json()
    assert str(ROOT) not in result.model_dump_json()
    if failure != 'connect':
        assert calls[-2:] == ['rollback', 'close']
        assert 'BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY' in calls


def test_liveness_independent_of_readiness_and_protected(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    monkeypatch.setattr('ashare_decision_engine.interfaces.api.check_runtime', forbidden)
    with TestClient(create_app(layout), base_url='http://localhost') as client:
        response = client.get('/api/health')
        assert response.status_code == 200
        assert response.json() == {'status': 'ALIVE', 'scope': 'PROCESS_ONLY'}
        assert response.headers['cache-control'] == 'no-store'
        assert client.post('/api/health').status_code == 405
        assert client.get('/api/health', headers={'Host': 'evil.test'}).status_code == 400
        assert client.get('/api/health', headers={'Origin': 'https://evil.test'}).status_code == 403
    assert not layout.root.exists()


def test_readiness_returns_503_for_missing_state(tmp_path):
    with TestClient(create_app(_layout(tmp_path)), base_url='http://localhost') as client:
        response = client.get('/api/ready')
        assert response.status_code == 503
        body = response.json()
        assert body['status'] == 'ACTION_REQUIRED'
        assert body['data_readiness'] == body['investment_readiness'] == 'NOT_ASSESSED'
        assert body['actionable'] is body['execution_authorized'] is False
        assert str(tmp_path) not in response.text
        assert '503' in client.get('/openapi.json').json()['paths']['/api/ready']['get']['responses']


def test_native_postgres_ready_is_readonly_and_does_not_mean_decision_ready(pg, tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    layout.ensure()
    initialize_postgres_state(layout.state_db, root=ROOT, schema=pg.schema)
    before = table_receipts(pg)
    locator = layout.state_db.read_bytes()
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    monkeypatch.setattr('ashare_decision_engine.storage.catalog.initialize_state_database', forbidden)
    monkeypatch.setattr('ashare_decision_engine.storage.state_schema.integrity_errors', forbidden)
    with TestClient(create_app(layout), base_url='http://localhost') as client:
        response = client.get('/api/ready')
        assert response.status_code == 200
        assert response.json()['status'] == 'RUNTIME_READY'
        assert response.json()['execution_authorized'] is False
        assert response.json()['data_readiness'] == 'NOT_ASSESSED'
        assert response.headers['cache-control'] == 'no-store'
        assert str(ROOT) not in response.text and pg.schema not in response.text
        pg.execute('DROP INDEX idx_provider_runs_dataset_started')
        response = client.get('/api/ready')
        assert response.status_code == 503  # No cached PASS after schema drift.
        assert 'STATE_SCHEMA_INVALID' in {c['code'] for c in response.json()['checks']}
        assert client.get('/api/health').status_code == 200
    assert table_receipts(pg) == before
    assert layout.state_db.read_bytes() == locator


@pytest.mark.parametrize('config', ['missing', 'malformed', 'invalid'])
def test_runtime_cli_config_failure_is_machine_readable(tmp_path, config):
    (tmp_path / 'pyproject.toml').touch()
    (tmp_path / 'src').mkdir()
    path = tmp_path / 'config.yaml'
    if config != 'missing':
        path.write_text('secret-key: [' if config == 'malformed' else 'secret-key: hello')
    result = CliRunner().invoke(app, ['runtime-check', '--root', str(tmp_path), '--config', str(path)])
    assert result.exit_code == 2
    body = json.loads(result.output)
    assert body['checks'][0]['code'] == 'CONFIGURATION_INVALID'
    assert 'secret-key' not in result.output and str(tmp_path) not in result.output
    assert not (tmp_path / 'data').exists()


def test_runtime_cli_exit_codes(pg, tmp_path):
    (tmp_path / 'pyproject.toml').touch()
    (tmp_path / 'src').mkdir()
    arguments = ['runtime-check', '--root', str(tmp_path), '--config', str(ROOT / 'configs/default.yaml')]
    assert CliRunner().invoke(app, arguments).exit_code == 2
    from ashare_decision_engine.config import load_settings
    from ashare_decision_engine.storage.layout import LakeLayout
    layout = LakeLayout.from_settings(load_settings(ROOT / 'configs/default.yaml'), repo_root=tmp_path)
    layout.ensure()
    initialize_postgres_state(layout.state_db, root=ROOT, schema=pg.schema)
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)['status'] == 'RUNTIME_READY'
