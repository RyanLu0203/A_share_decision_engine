"""Offline CSMAR publication backed by real PostgreSQL and immutable Parquet."""

import hashlib
from contextlib import nullcontext
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.providers.csmar_status import request
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.interfaces import csmar_cli
from ashare_decision_engine.storage import csmar_daily, csmar_measures
from ashare_decision_engine.storage.state_connection import PostgresStateConnection
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database
from test_csmar_market import payload as trading_payload
from test_csmar_measures import payload as measures_payload
from test_csmar_status import row
from test_postgres_state import pg as pg


def setup(root, pg, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    (root / 'configs').mkdir()
    (root / 'configs/default.yaml').write_bytes((repo / 'configs/default.yaml').read_bytes())
    for module in (csmar_daily, csmar_measures):
        monkeypatch.setattr(module, 'connect_state_database', lambda _: PostgresStateConnection(pg.root, schema=pg.schema))
    folder = root / '.local/csmar/contract-evidence'
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    manual = b'%PDF-synthetic-unit-dictionary'
    digest = hashlib.sha256(manual).hexdigest()
    path = folder / f'manual-{digest}.pdf'
    path.write_bytes(manual)
    path.chmod(0o600)
    monkeypatch.setattr(csmar_measures, 'MANUAL_SHA256', digest)
    return folder


def daily_source(day):
    value = trading_payload()
    stamp = date(2025, 1, day)
    source = value['daily_probe']
    source['request'].update(startTime=str(stamp), endTime=str(stamp))
    source['response']['previewDatas'] = [{**source['response']['previewDatas'][-1], 'Trddt': str(stamp)}]
    source['count'] = 1
    value['event_probe']['response']['previewDatas'] = []
    value['event_probe']['count'] = 0
    status = value['legacy_snapshot']
    status['request'] = request('000001.SZ', stamp, stamp)
    status['response']['previewDatas'] = [row(day)]
    status['count'] = 1
    value['closure_observed_at'] = datetime.now(UTC).isoformat()
    return value


def measure_source(day):
    value = measures_payload()
    stamp = str(date(2025, 1, day))
    for name, key in (('daily_probe', 'Trddt'), ('factor_probe', 'TradingDate'), ('measure_probe', 'TradingDate')):
        source = value[name]
        source['request']['endTime'] = stamp
        if name != 'factor_probe':
            source['request']['startTime'] = stamp
        source['response']['previewDatas'] = [r for r in source['response']['previewDatas'] if r[key] <= stamp
                                             and (name == 'factor_probe' or r[key] == stamp)]
        source['count'] = len(source['response']['previewDatas'])
    value['observed_at'] = datetime.now(UTC).isoformat()
    return value


def heads(pg):
    return tuple(tuple(r) for r in pg.execute('SELECT dataset,last_successful_event_date,last_dataset_version FROM watermarks ORDER BY dataset').fetchall())


@pytest.mark.parametrize('kind', ['daily', 'measures'])
def test_real_pg_explicit_backfill_retains_watermarks_replays_old_receipt_and_keeps_source(db, pg, tmp_path, monkeypatch, kind):
    setup(tmp_path, pg, monkeypatch)
    publish, source = (csmar_daily.publish_daily, daily_source) if kind == 'daily' else (csmar_measures.publish_measures, measure_source)
    first = publish(db, tmp_path, source(3))
    before = heads(pg)
    old_value = source(2)
    older = publish(db, tmp_path, old_value, backfill=True)
    after = heads(pg)
    assert [r[:2] for r in before] == [r[:2] for r in after]
    assert all(r[1] == '2025-01-03' for r in after)
    assert all(a[2] != b[2] for a, b in zip(before, after, strict=True))
    datasets = older['datasets'].values() if kind == 'measures' else [older]
    assert all(item['dataset_rows'] == 2 and item['accepted_rows'] == 1 for item in datasets)
    assert older['registration_policy'] == 'historical-backfill.preserve-high-water.v1'
    assert older == publish(db, tmp_path, old_value, backfill=True)
    with pytest.raises(ValueError, match='another registration policy'):
        publish(db, tmp_path, old_value)
    publish(db, tmp_path, source(3))
    latest = heads(pg)
    assert older == publish(db, tmp_path, old_value, backfill=True)
    assert heads(pg) == latest
    assert not first['p3_complete'] and not older['execution_authorized']
    assert pg.execute('SELECT COUNT(*) FROM provider_runs WHERE status != ?', ('SUCCESS',)).fetchone()[0] == 0
    if kind == 'daily':
        assert pg.execute("SELECT COUNT(*) FROM watermarks WHERE dataset='suspension'").fetchone()[0] == 0
        saved = db.execute('SELECT source_bytes FROM csmar.trading_source_capture WHERE capture_sha256=%s', (older['capture_sha256'],)).fetchone()[0]
        assert bytes(saved) == canonical_bytes(old_value)


def test_daily_source_loader_checks_private_exact_bytes_and_receipt_replay_checks_sql(db, pg, tmp_path, monkeypatch):
    folder = setup(tmp_path, pg, monkeypatch)
    value = daily_source(3)
    raw = canonical_bytes(value)
    digest = hashlib.sha256(raw).hexdigest()
    path = folder / f'trading-source-{digest}.json'
    path.write_bytes(raw)
    path.chmod(0o600)
    assert csmar_daily.load_source(tmp_path, digest) == value
    receipt = csmar_daily.publish_daily(db, tmp_path, value)
    path.write_bytes(b'{}')
    with pytest.raises(ValueError, match='identity changed'):
        csmar_daily.load_source(tmp_path, digest)
    db.execute('UPDATE csmar.trading_source_capture SET source_bytes=%s WHERE capture_sha256=%s', (b'{}', receipt['capture_sha256']))
    with pytest.raises(ValueError, match='capture replay mismatch'):
        csmar_daily.publish_daily(db, tmp_path, value)


@pytest.mark.parametrize('kind', ['daily', 'measures'])
def test_cli_requires_explicit_backfill_flag_and_passes_closed_mode(tmp_path, monkeypatch, kind):
    module = csmar_daily if kind == 'daily' else csmar_measures
    monkeypatch.setattr(csmar_cli, '_root', lambda _: tmp_path)
    monkeypatch.setattr(module, 'load_source', lambda root, digest: {'digest': digest})
    monkeypatch.setattr('ashare_decision_engine.storage.postgres.connect', lambda root: nullcontext(object()))
    received = []
    def publish(connection, root, payload, *, backfill=False):
        received.append((root, payload, backfill))
        return {'status': 'BOUNDED_P2_PUBLISHED'}
    monkeypatch.setattr(module, f'publish_{kind}', publish)
    for flag, expected in (([], False), (['--backfill'], True)):
        result = CliRunner().invoke(app, ['csmar', f'publish-{kind}', 'a' * 64, *flag])
        assert result.exit_code == 0, result.output
        assert received[-1] == (tmp_path, {'digest': 'a' * 64}, expected)
