"""Historical registration retains freshness without weakening forward CAS."""

from datetime import date

import pytest

from ashare_decision_engine.storage.catalog import initialize_state_database
from ashare_decision_engine.storage.market import DAILY_BAR_SPEC
from ashare_decision_engine.storage.market_batch import MarketBatchIntegrityError
from ashare_decision_engine.storage.market_replay import verify_market_dataset_replay
from ashare_decision_engine.storage.registry import (
    DatasetRegistryConflictError,
    DatasetRegistryError,
    register_market_backfill_commit,
)
from test_market_registry import _build_commit, _layout, _register, _start
from test_postgres_state import pg as pg

LATEST, OLD = date(2026, 9, 2), date(2026, 9, 1)


def backfill(connection, item, **changes):
    arguments = dict(
        data_root=item.layout.root, spec=DAILY_BAR_SPEC,
        primary_run_id=item.primary.run_id, ended_at=item.ended_at,
        received_rows=item.batch.manifest.quality.observed_rows,
        accepted_rows=item.batch.manifest.quality.accepted_rows, rejected_rows=0,
        primary_source_schema_fingerprint=item.primary.schema_fingerprint,
        last_successful_event_date=OLD,
    )
    arguments.update(changes)
    return register_market_backfill_commit(connection, item.published, **arguments)


def history(pg, tmp_path, monkeypatch):
    initialize_state_database(pg)
    layout = _layout(tmp_path)
    monkeypatch.setattr('test_market_registry.TRADE_DATE', LATEST)
    parent = _build_commit(layout, run_id='latest', sequence=0, new_symbols=('600000.SH',))
    _start(pg, parent.primary)
    _register(pg, parent, last_successful_event_date=LATEST)
    monkeypatch.setattr('test_market_registry.TRADE_DATE', OLD)
    child = _build_commit(layout, run_id='older', sequence=1, new_symbols=('600000.SH',), parent=parent)
    _start(pg, child.primary)
    return parent, child


def watermark(pg):
    return tuple(pg.execute('SELECT last_successful_event_date,last_dataset_version,last_run_id FROM watermarks').fetchone())


def test_real_pg_backfill_preserves_latest_rows_watermark_and_replays(pg, tmp_path, monkeypatch):
    parent, child = history(pg, tmp_path, monkeypatch)
    with pytest.raises(DatasetRegistryConflictError, match='cannot move backward'):
        _register(pg, child, last_successful_event_date=OLD)
    before = watermark(pg)
    assert backfill(pg, child).created_version
    assert watermark(pg) == (before[0], child.published.ref.sha256, 'older')
    replay = verify_market_dataset_replay(child.layout.root, child.published.ref, spec=DAILY_BAR_SPEC)
    manifest = replay.history.generations[0].commit.manifest
    assert manifest.total_row_count == 2 and manifest.min_date == OLD and manifest.max_date == LATEST
    assert child.rows[0] == parent.rows[0]
    assert all(row.pit.available_at.date() >= LATEST for row in child.rows)
    assert backfill(pg, child).run_already_complete
    assert pg.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 2
    with pytest.raises(DatasetRegistryConflictError, match='watermark disagrees'):
        _register(pg, child, last_successful_event_date=OLD)


@pytest.mark.parametrize('change', ['scope', 'count', 'schema', 'retained_date'])
def test_real_pg_backfill_rejects_inconsistent_claims_without_partial_state(pg, tmp_path, monkeypatch, change):
    _, child = history(pg, tmp_path, monkeypatch)
    before = watermark(pg)
    arguments = {}
    if change == 'scope':
        arguments['last_successful_event_date'] = LATEST
    elif change == 'count':
        arguments['received_rows'] = 2
    elif change == 'schema':
        arguments['primary_source_schema_fingerprint'] = 'a' * 64
    else:
        pg.execute("UPDATE watermarks SET last_successful_event_date='2026-09-03'")
        before = watermark(pg)
    with pytest.raises(DatasetRegistryError):
        backfill(pg, child, **arguments)
    assert watermark(pg) == before
    assert pg.execute("SELECT status FROM provider_runs WHERE run_id='older'").fetchone()[0] == 'RUNNING'
    assert pg.execute('SELECT COUNT(*) FROM dataset_versions').fetchone()[0] == 1


def test_real_pg_backfill_sibling_cas_cannot_displace_newer_head(pg, tmp_path, monkeypatch):
    parent, child = history(pg, tmp_path, monkeypatch)
    sibling = _build_commit(child.layout, run_id='sibling', sequence=2, new_symbols=('000001.SZ',), parent=parent)
    _start(pg, sibling.primary)
    backfill(pg, child)
    before = watermark(pg)
    with pytest.raises(DatasetRegistryConflictError, match='CAS parent'):
        backfill(pg, sibling)
    assert watermark(pg) == before
    assert pg.execute("SELECT status FROM provider_runs WHERE run_id='sibling'").fetchone()[0] == 'RUNNING'


def test_real_pg_backfill_tampered_manifest_cannot_complete_run(pg, tmp_path, monkeypatch):
    _, child = history(pg, tmp_path, monkeypatch)
    before = watermark(pg)
    path = child.layout.silver / child.published.ref.path
    path.write_bytes(path.read_bytes() + b'\n')
    with pytest.raises(DatasetRegistryError):
        backfill(pg, child)
    assert watermark(pg) == before
    assert pg.execute("SELECT status FROM provider_runs WHERE run_id='older'").fetchone()[0] == 'RUNNING'


def test_real_pg_backfill_rejects_bootstrap_empty_and_same_date_scope(pg, tmp_path, monkeypatch):
    initialize_state_database(pg)
    layout = _layout(tmp_path)
    parent = _build_commit(layout, run_id='parent', sequence=0, new_symbols=('600000.SH',))
    _start(pg, parent.primary)
    with pytest.raises(DatasetRegistryError, match='existing dataset'):
        backfill(pg, parent)
    _register(pg, parent)
    same = _build_commit(layout, run_id='same', sequence=1, new_symbols=('000001.SZ',), parent=parent)
    _start(pg, same.primary)
    with pytest.raises(DatasetRegistryError, match='end before'):
        backfill(pg, same)
    # Empty quote batches are already closed at deterministic normalization.
    with pytest.raises(MarketBatchIntegrityError, match='at least one row'):
        _build_commit(layout, run_id='empty', sequence=2, new_symbols=(), parent=parent)
    assert watermark(pg)[1] == parent.published.ref.sha256
