from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import cninfo_registration as registration
from ashare_decision_engine.storage import registry
from ashare_decision_engine.storage.catalog import initialize_state_database
from ashare_decision_engine.storage.cninfo_financial import store_evidence
from ashare_decision_engine.storage.cninfo_fundamentals import publish_original_income
from ashare_decision_engine.storage.state_connection import PostgresStateConnection
from test_cninfo_financial import source as source
from test_cninfo_fundamentals import REPO, prepare
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database
from test_postgres_state import pg as pg


@pytest.fixture
def state_routing(pg, monkeypatch):
    # Fresh real PostgreSQL connections share this test's disposable schema.
    # Production still uses the configured locator; there is no SQLite path.
    monkeypatch.setattr(registration, "connect_state_database", lambda path, read_only=False: PostgresStateConnection(REPO, schema=pg.schema, read_only=read_only))
    initialize_state_database(pg)
    return pg


def normalized(tmp_path, db, payload):
    capture = prepare(tmp_path, db, payload)
    return publish_original_income(db, tmp_path, capture)


def test_native_counts_and_canonical_version_are_distinct_and_idempotent(state_routing, tmp_path, db, source):
    state = state_routing
    norm = normalized(tmp_path, db, source[0])
    first = registration.register_original_income(db, tmp_path, norm["reference"]["sha256"])
    assert first == registration.register_original_income(db, tmp_path, norm["reference"]["sha256"])
    assert first == registration.replay_income_registration(db, tmp_path, first["reference"]["sha256"])
    assert first["native_received_rows"] == first["native_accepted_rows"] == 2
    assert first["canonical_fact_rows"] == 6 and first["operationally_registered"]
    assert not first["source_acceptance_complete"] and not first["p3_complete"]
    run = state.execute("SELECT status,expected_rows,received_rows,accepted_rows,rejected_rows FROM provider_runs WHERE run_id=?", (first["source_run_id"],)).fetchone()
    assert tuple(run) == ("SUCCESS", 2, 2, 2, 0)
    version = state.execute("SELECT row_count,manifest_hash FROM dataset_versions").fetchone()
    assert tuple(version) == (6, norm["silver_reference"]["sha256"])
    assert state.execute("SELECT count(*) FROM provider_runs").fetchone()[0] == 1


def test_generic_registration_still_rejects_native_two_as_six_canonical(state_routing, tmp_path, db, source):
    norm = normalized(tmp_path, db, source[0])
    _, bronze, published = registration._projection(db, tmp_path, norm["reference"]["sha256"])
    with pytest.raises(registry.DatasetRegistryError, match="manifest row_count"):
        registry.register_published_dataset(state_routing, published, data_root=registration._layout(tmp_path).root,
            primary_run_id=bronze.result.request_id, ended_at=datetime.now(UTC), received_rows=2, accepted_rows=2,
            rejected_rows=0, primary_source_schema_fingerprint=bronze.source_lineage.source_schema_fingerprint,
            last_successful_event_date=published.manifest.max_date)
    assert state_routing.execute("SELECT count(*) FROM dataset_versions").fetchone()[0] == 0


@pytest.mark.parametrize("field,value", [
    ("native_received_rows", 6), ("native_accepted_rows", 6), ("canonical_fact_rows", 2),
    ("source_acceptance_complete", True), ("p3_complete", True), ("execution_authorized", True),
    ("registration_policy", "unknown.v1"), ("registered_at", "2099-01-01T00:00:00+00:00"),
    ("registered_at", "same-instant-non-utc"),
])
def test_self_consistent_registration_tampering_fails(state_routing, tmp_path, db, source, field, value):
    norm = normalized(tmp_path, db, source[0])
    first = registration.register_original_income(db, tmp_path, norm["reference"]["sha256"])
    layout = registration._layout(tmp_path)
    receipt = json.loads((layout.root / first["reference"]["path"]).read_bytes())
    receipt[field] = (
        datetime.fromisoformat(receipt[field]).astimezone(timezone(timedelta(hours=8))).isoformat()
        if value == "same-instant-non-utc" else value
    )
    raw = canonical_bytes(receipt)
    digest = hashlib.sha256(raw).hexdigest()
    path = layout.root / registration._reference(digest).path
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        registration.replay_income_registration(db, tmp_path, digest)
    assert state_routing.execute("SELECT row_count FROM dataset_versions").fetchone()[0] == 6


def test_watermark_failure_rolls_back_version_and_completion_then_can_recover(state_routing, tmp_path, db, source, monkeypatch):
    norm = normalized(tmp_path, db, source[0])
    original = registry._advance_watermark
    def unavailable(*args, **kwargs):
        raise registry.DatasetRegistryConflictError("synthetic watermark conflict")
    monkeypatch.setattr(registry, "_advance_watermark", unavailable)
    with pytest.raises(registry.DatasetRegistryConflictError, match="watermark"):
        registration.register_original_income(db, tmp_path, norm["reference"]["sha256"])
    assert state_routing.execute("SELECT count(*) FROM dataset_versions").fetchone()[0] == 0
    assert state_routing.execute("SELECT status FROM provider_runs").fetchone()[0] == "RUNNING"
    monkeypatch.setattr(registry, "_advance_watermark", original)
    result = registration.register_original_income(db, tmp_path, norm["reference"]["sha256"])
    assert result["native_received_rows"] == 2


def test_replay_rejects_changed_native_counts_in_sql(state_routing, tmp_path, db, source):
    norm = normalized(tmp_path, db, source[0])
    first = registration.register_original_income(db, tmp_path, norm["reference"]["sha256"])
    state_routing.execute("UPDATE provider_runs SET received_rows=6,accepted_rows=6 WHERE run_id=?", (first["source_run_id"],))
    with pytest.raises(registry.DatasetRegistryError):
        registration.replay_income_registration(db, tmp_path, first["reference"]["sha256"])


def test_replay_never_repairs_deleted_registry_rows(state_routing, tmp_path, db, source):
    norm = normalized(tmp_path, db, source[0])
    first = registration.register_original_income(db, tmp_path, norm["reference"]["sha256"])
    state_routing.execute("DELETE FROM watermarks")
    with pytest.raises(registry.DatasetRegistryError):
        registration.replay_income_registration(db, tmp_path, first["reference"]["sha256"])
    assert state_routing.execute("SELECT count(*) FROM watermarks").fetchone()[0] == 0


def test_old_registration_replay_preserves_a_newer_head(state_routing, tmp_path, db, source):
    norm = normalized(tmp_path, db, source[0])
    first = registration.register_original_income(db, tmp_path, norm["reference"]["sha256"])
    payload = copy.deepcopy(source[0])
    payload["observed_at"] = datetime.now(UTC).isoformat()
    capture = store_evidence(db, tmp_path, payload)
    newer = publish_original_income(db, tmp_path, capture["capture_sha256"])
    second = registration.register_original_income(db, tmp_path, newer["reference"]["sha256"])
    head = tuple(state_routing.execute("SELECT * FROM watermarks").fetchone())
    assert first != second
    assert registration.register_original_income(db, tmp_path, norm["reference"]["sha256"]) == first
    assert tuple(state_routing.execute("SELECT * FROM watermarks").fetchone()) == head


def test_bad_source_fails_before_operational_registration(state_routing, tmp_path, db, source):
    norm = normalized(tmp_path, db, source[0])
    db.execute("UPDATE csmar.public_financial_evidence SET source_bytes=%s WHERE capture_sha256=%s", (b"{}", norm["capture_sha256"]))
    with pytest.raises(ValueError, match="PostgreSQL"):
        registration.register_original_income(db, tmp_path, norm["reference"]["sha256"])
    assert state_routing.execute("SELECT count(*) FROM provider_runs").fetchone()[0] == 0
