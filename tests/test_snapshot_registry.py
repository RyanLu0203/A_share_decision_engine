from __future__ import annotations

import hashlib
import importlib
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

import ashare_decision_engine.storage.decision_snapshot as snapshot_storage
import ashare_decision_engine.storage.snapshot_registry as registry
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.decision_snapshot import (
    DecisionInputSnapshot,
    SnapshotReadinessStatus,
)
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionProjectionProfile,
    LoadedDecisionInputSnapshot,
    ReplayedDecisionInputs,
    build_decision_input_snapshot,
    write_decision_input_snapshot,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.snapshot_registry import (
    DECISION_INPUT_BINDING_POLICY_VERSION,
    SnapshotRegistryConflictError,
    SnapshotRegistryIntegrityError,
    register_decision_input_snapshot,
)

_DECISION_TIME = datetime(2026, 9, 5, 0, 30, tzinfo=UTC)
_EXCHANGES = (Exchange.BSE, Exchange.SSE, Exchange.SZSE)


@dataclass(frozen=True)
class _ScopeStub:
    exchanges: tuple[Exchange, ...] = ()
    start_date: date | None = None
    end_date: date | None = None
    taxonomy: str | None = None
    taxonomy_version: str | None = None
    industry_level: int | None = None


@dataclass(frozen=True)
class _ProjectionStub:
    scope: _ScopeStub


@dataclass(frozen=True)
class _BindingStub:
    dataset: DatasetName
    projection: _ProjectionStub


@dataclass(frozen=True)
class _SnapshotStub:
    snapshot_id: str
    decision_time: datetime
    created_at: datetime
    code_version: str
    config_sha256: str
    readiness_status: SnapshotReadinessStatus
    supersedes_snapshot_id: str | None
    datasets: tuple[_BindingStub, ...]


@pytest.fixture
def layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data" / "state.sqlite",
    )


@pytest.fixture
def connection(layout: LakeLayout) -> Iterator[sqlite3.Connection]:
    value = connect_legacy_state_database(layout.state_db)
    initialize_state_database(value)
    try:
        yield value
    finally:
        value.close()


def _digest(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _snapshot(
    label: str,
    *,
    decision_time: datetime = _DECISION_TIME,
    created_at: datetime | None = None,
    supersedes: str | None = None,
    taxonomy_version: str = "sw-2021.v1",
    market_start: date = date(2020, 1, 1),
) -> DecisionInputSnapshot:
    scopes = {
        DatasetName.SECURITY_MASTER: _ScopeStub(exchanges=_EXCHANGES),
        DatasetName.DAILY_BAR: _ScopeStub(
            exchanges=_EXCHANGES,
            start_date=market_start,
            end_date=date(2026, 9, 4),
        ),
        DatasetName.INDUSTRY_MEMBERSHIP: _ScopeStub(
            taxonomy="sw",
            taxonomy_version=taxonomy_version,
            industry_level=1,
        ),
        DatasetName.FUNDAMENTAL_PIT: _ScopeStub(
            start_date=date(2018, 1, 1),
            end_date=date(2026, 9, 4),
        ),
    }
    bindings = tuple(
        _BindingStub(dataset=dataset, projection=_ProjectionStub(scope=scope))
        for dataset, scope in scopes.items()
    )
    value = _SnapshotStub(
        snapshot_id=_digest(f"snapshot:{label}"),
        decision_time=decision_time,
        created_at=(
            decision_time + timedelta(minutes=5)
            if created_at is None
            else created_at
        ),
        code_version=f"git.{label}",
        config_sha256=_digest(f"config:{label}"),
        readiness_status=SnapshotReadinessStatus.DEGRADED,
        supersedes_snapshot_id=supersedes,
        datasets=bindings,
    )
    return cast(DecisionInputSnapshot, value)


def _reference(snapshot: DecisionInputSnapshot) -> ManifestRef:
    return ManifestRef(
        path=(
            "snapshots/decision_date=2026-09-05/decision_time=083000000000/"
            f"snapshot_id={snapshot.snapshot_id}/manifest.json"
        ),
        sha256=_digest(f"manifest:{snapshot.snapshot_id}"),
    )


def _loaded(
    layout: LakeLayout,
    snapshot: DecisionInputSnapshot,
) -> LoadedDecisionInputSnapshot:
    reference = _reference(snapshot)
    return LoadedDecisionInputSnapshot(
        _construction_token=snapshot_storage._STORAGE_CONSTRUCTION_TOKEN,
        snapshot=snapshot,
        reference=reference,
        path=layout.root.joinpath(*reference.path.split("/")),
        replay=cast(ReplayedDecisionInputs, object()),
    )


def _install_loader(
    monkeypatch: pytest.MonkeyPatch,
    *,
    connection: sqlite3.Connection,
    layout: LakeLayout,
    loaded_values: tuple[LoadedDecisionInputSnapshot, ...],
) -> list[ManifestRef]:
    by_reference = {
        (loaded.reference.path, loaded.reference.sha256): loaded
        for loaded in loaded_values
    }
    calls: list[ManifestRef] = []
    trusted_ids = {id(loaded) for loaded in loaded_values}

    def fake_require_storage_attestation(
        loaded: LoadedDecisionInputSnapshot,
        supplied_layout: LakeLayout,
    ) -> None:
        assert supplied_layout is layout
        assert id(loaded) in trusted_ids

    def fake_load(
        supplied_layout: LakeLayout,
        reference: ManifestRef,
    ) -> LoadedDecisionInputSnapshot:
        assert not connection.in_transaction
        assert isinstance(supplied_layout, LakeLayout)
        calls.append(reference)
        return by_reference[(reference.path, reference.sha256)]

    monkeypatch.setattr(registry, "load_decision_input_snapshot", fake_load)
    monkeypatch.setattr(
        LoadedDecisionInputSnapshot,
        "require_storage_attestation",
        fake_require_storage_attestation,
    )
    return calls


def _insert_exact_row(
    connection: sqlite3.Connection,
    loaded: LoadedDecisionInputSnapshot,
) -> None:
    snapshot = loaded.snapshot
    connection.execute(
        """
        INSERT INTO snapshot_registry(
            snapshot_id, decision_time, manifest_path, manifest_hash,
            code_commit, config_hash, policy_version, model_version,
            status, supersedes_snapshot_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
        """,
        (
            snapshot.snapshot_id,
            snapshot.decision_time.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            loaded.reference.path,
            loaded.reference.sha256,
            snapshot.code_version,
            snapshot.config_sha256,
            DECISION_INPUT_BINDING_POLICY_VERSION,
            snapshot.readiness_status.value,
            snapshot.supersedes_snapshot_id,
        ),
    )


def _unrelated_counts(connection: sqlite3.Connection) -> dict[str, int]:
    return {
        table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in (
            "provider_runs",
            "watermarks",
            "dataset_versions",
            "decision_log",
        )
    }


def _all_state_table_counts(connection: sqlite3.Connection) -> dict[str, int]:
    table_names = tuple(
        str(row[0])
        for row in connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
            ORDER BY name
            """
        ).fetchall()
    )
    return {
        table: int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        for table in table_names
    }


def test_real_published_snapshot_tamper_is_rejected_with_zero_database_writes(
    tmp_path: Path,
) -> None:
    storage_e2e = importlib.import_module("test_decision_snapshot_storage")
    layout = storage_e2e._layout(tmp_path)
    sources, universe_reference = storage_e2e._publish_real_input_closure(layout)
    snapshot = build_decision_input_snapshot(
        layout=layout,
        sources=sources,
        expected_universe_reference=universe_reference,
        decision_time=storage_e2e._DECISION_TIME,
        created_at=storage_e2e._DECISION_TIME + timedelta(minutes=5),
        profile=DecisionProjectionProfile(
            market_start_date=storage_e2e._MARKET_DATE,
            market_end_date=storage_e2e._MARKET_DATE,
            symbol_history_start_date=date(2023, 1, 1),
            symbol_history_end_date=storage_e2e._DECISION_DATE,
            taxonomy="citic",
            taxonomy_version="2024",
            industry_level=1,
        ),
        code_version="git.registry-tamper-e2e",
        config_version="decision-config.v1",
        config_sha256="b" * 64,
    )
    published = write_decision_input_snapshot(layout, snapshot)
    published.path.write_bytes(published.path.read_bytes() + b"\n")

    connection = connect_legacy_state_database(layout.state_db)
    try:
        initialize_state_database(connection)
        before = _all_state_table_counts(connection)
        with pytest.raises(SnapshotRegistryIntegrityError, match="full replay"):
            register_decision_input_snapshot(
                connection,
                published.reference,
                layout=layout,
            )
        after = _all_state_table_counts(connection)
        assert after == before
        assert not connection.in_transaction
    finally:
        connection.close()


def test_registration_replays_before_transaction_and_exact_retry_is_noop(
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection,
    layout: LakeLayout,
) -> None:
    loaded = _loaded(layout, _snapshot("root"))
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    calls = _install_loader(
        monkeypatch,
        connection=connection,
        layout=layout,
        loaded_values=(loaded,),
    )
    unrelated_before = _unrelated_counts(connection)

    first = register_decision_input_snapshot(
        connection,
        loaded.reference,
        layout=layout,
    )
    second = register_decision_input_snapshot(
        connection,
        loaded.reference,
        layout=layout,
    )

    assert first.snapshot_id == loaded.snapshot.snapshot_id
    assert first.created_registration is True
    assert second.created_registration is False
    assert len(calls) == 3  # candidate; retry candidate + registered-row replay
    assert sum(statement == "BEGIN IMMEDIATE" for statement in statements) == 2
    row = connection.execute(
        "SELECT policy_version, model_version, status FROM snapshot_registry"
    ).fetchone()
    assert tuple(row) == (
        DECISION_INPUT_BINDING_POLICY_VERSION,
        None,
        SnapshotReadinessStatus.DEGRADED.value,
    )
    assert _unrelated_counts(connection) == unrelated_before


def test_candidate_replay_failure_leaves_every_state_table_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection,
    layout: LakeLayout,
) -> None:
    snapshot = _snapshot("broken")
    reference = _reference(snapshot)
    before = _unrelated_counts(connection)

    def fail_load(
        supplied_layout: LakeLayout,
        supplied_reference: ManifestRef,
    ) -> LoadedDecisionInputSnapshot:
        assert supplied_layout is layout
        assert supplied_reference == reference
        assert not connection.in_transaction
        raise ValueError("projection replay mismatch")

    monkeypatch.setattr(registry, "load_decision_input_snapshot", fail_load)
    with pytest.raises(SnapshotRegistryIntegrityError, match="full replay"):
        register_decision_input_snapshot(connection, reference, layout=layout)

    assert connection.execute("SELECT COUNT(*) FROM snapshot_registry").fetchone()[0] == 0
    assert _unrelated_counts(connection) == before
    assert not connection.in_transaction


def test_forged_loader_capability_is_rejected_before_transaction(
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection,
    layout: LakeLayout,
) -> None:
    loaded = _loaded(layout, _snapshot("forged-capability"))
    object.__setattr__(loaded, "_construction_token", object())

    def fake_load(
        supplied_layout: LakeLayout,
        supplied_reference: ManifestRef,
    ) -> LoadedDecisionInputSnapshot:
        assert supplied_layout is layout
        assert supplied_reference == loaded.reference
        assert not connection.in_transaction
        return loaded

    monkeypatch.setattr(registry, "load_decision_input_snapshot", fake_load)
    with pytest.raises(SnapshotRegistryIntegrityError, match="unattested result"):
        register_decision_input_snapshot(
            connection,
            loaded.reference,
            layout=layout,
        )

    assert connection.execute("SELECT COUNT(*) FROM snapshot_registry").fetchone()[0] == 0
    assert not connection.in_transaction


def test_registry_change_after_preflight_aborts_the_cas_without_own_insert(
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection,
    layout: LakeLayout,
) -> None:
    loaded = _loaded(layout, _snapshot("concurrent-cas"))
    _install_loader(
        monkeypatch,
        connection=connection,
        layout=layout,
        loaded_values=(loaded,),
    )
    original_read = registry._read_registry_rows
    read_count = 0

    def read_with_one_concurrent_registration(
        supplied_connection: sqlite3.Connection,
    ) -> tuple[registry._RegistryRow, ...]:
        nonlocal read_count
        rows = original_read(supplied_connection)
        read_count += 1
        if read_count == 1:
            rival = connect_legacy_state_database(layout.state_db)
            try:
                _insert_exact_row(rival, loaded)
                rival.commit()
            finally:
                rival.close()
        return rows

    monkeypatch.setattr(registry, "_read_registry_rows", read_with_one_concurrent_registration)

    with pytest.raises(SnapshotRegistryConflictError, match="changed after replay preflight"):
        register_decision_input_snapshot(
            connection,
            loaded.reference,
            layout=layout,
        )

    rows = connection.execute(
        "SELECT snapshot_id FROM snapshot_registry ORDER BY snapshot_id"
    ).fetchall()
    assert [str(row[0]) for row in rows] == [loaded.snapshot.snapshot_id]
    assert not connection.in_transaction


def test_poisoned_existing_row_fails_closed_without_repairing_it(
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection,
    layout: LakeLayout,
) -> None:
    loaded = _loaded(layout, _snapshot("poison"))
    _install_loader(
        monkeypatch,
        connection=connection,
        layout=layout,
        loaded_values=(loaded,),
    )
    register_decision_input_snapshot(connection, loaded.reference, layout=layout)
    connection.execute(
        "UPDATE snapshot_registry SET code_commit = 'poisoned' WHERE snapshot_id = ?",
        (loaded.snapshot.snapshot_id,),
    )
    before = tuple(
        connection.execute(
            "SELECT * FROM snapshot_registry WHERE snapshot_id = ?",
            (loaded.snapshot.snapshot_id,),
        ).fetchone()
    )

    with pytest.raises(SnapshotRegistryIntegrityError, match="differs from filesystem replay"):
        register_decision_input_snapshot(connection, loaded.reference, layout=layout)

    after = tuple(
        connection.execute(
            "SELECT * FROM snapshot_registry WHERE snapshot_id = ?",
            (loaded.snapshot.snapshot_id,),
        ).fetchone()
    )
    assert after == before


def test_supersession_is_linear_leaf_only_and_requires_a_later_creation_time(
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection,
    layout: LakeLayout,
) -> None:
    root_snapshot = _snapshot("linear-root")
    child_snapshot = _snapshot(
        "linear-child",
        supersedes=root_snapshot.snapshot_id,
        created_at=_DECISION_TIME + timedelta(minutes=6),
    )
    branch_snapshot = _snapshot(
        "linear-branch",
        supersedes=root_snapshot.snapshot_id,
        created_at=_DECISION_TIME + timedelta(minutes=7),
    )
    stale_snapshot = _snapshot(
        "linear-stale",
        supersedes=child_snapshot.snapshot_id,
        created_at=child_snapshot.created_at,
    )
    loaded_values = tuple(
        _loaded(layout, snapshot)
        for snapshot in (
            root_snapshot,
            child_snapshot,
            branch_snapshot,
            stale_snapshot,
        )
    )
    _install_loader(
        monkeypatch,
        connection=connection,
        layout=layout,
        loaded_values=loaded_values,
    )

    assert register_decision_input_snapshot(
        connection,
        loaded_values[0].reference,
        layout=layout,
    ).created_registration
    assert register_decision_input_snapshot(
        connection,
        loaded_values[1].reference,
        layout=layout,
    ).created_registration

    with pytest.raises(SnapshotRegistryConflictError, match="not the current leaf"):
        register_decision_input_snapshot(
            connection,
            loaded_values[2].reference,
            layout=layout,
        )
    with pytest.raises(SnapshotRegistryConflictError, match="later than its parent"):
        register_decision_input_snapshot(
            connection,
            loaded_values[3].reference,
            layout=layout,
        )
    assert connection.execute("SELECT COUNT(*) FROM snapshot_registry").fetchone()[0] == 2


def test_same_profile_rejects_second_root_but_different_profile_is_independent(
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection,
    layout: LakeLayout,
) -> None:
    first = _loaded(layout, _snapshot("profile-first"))
    same = _loaded(layout, _snapshot("profile-same"))
    different = _loaded(
        layout,
        _snapshot("profile-different", taxonomy_version="sw-2024.v1"),
    )
    _install_loader(
        monkeypatch,
        connection=connection,
        layout=layout,
        loaded_values=(first, same, different),
    )
    register_decision_input_snapshot(connection, first.reference, layout=layout)

    with pytest.raises(SnapshotRegistryConflictError, match="root already exists"):
        register_decision_input_snapshot(connection, same.reference, layout=layout)
    result = register_decision_input_snapshot(
        connection,
        different.reference,
        layout=layout,
    )
    assert result.created_registration is True
    assert connection.execute("SELECT COUNT(*) FROM snapshot_registry").fetchone()[0] == 2


@pytest.mark.parametrize(
    ("change", "message"),
    (
        ("decision_time", "decision time and projection profile"),
        ("projection_profile", "decision time and projection profile"),
    ),
)
def test_supersession_cannot_cross_decision_time_or_projection_profile(
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection,
    layout: LakeLayout,
    change: str,
    message: str,
) -> None:
    root_snapshot = _snapshot("cross-root")
    if change == "decision_time":
        child_snapshot = _snapshot(
            "cross-time",
            decision_time=_DECISION_TIME + timedelta(days=1),
            supersedes=root_snapshot.snapshot_id,
        )
    else:
        child_snapshot = _snapshot(
            "cross-profile",
            supersedes=root_snapshot.snapshot_id,
            market_start=date(2021, 1, 1),
        )
    root = _loaded(layout, root_snapshot)
    child = _loaded(layout, child_snapshot)
    _install_loader(
        monkeypatch,
        connection=connection,
        layout=layout,
        loaded_values=(root, child),
    )
    register_decision_input_snapshot(connection, root.reference, layout=layout)

    with pytest.raises(SnapshotRegistryConflictError, match=message):
        register_decision_input_snapshot(connection, child.reference, layout=layout)
    assert connection.execute("SELECT COUNT(*) FROM snapshot_registry").fetchone()[0] == 1


def test_exact_fork_rows_are_detected_as_poisoned_registry_state(
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection,
    layout: LakeLayout,
) -> None:
    root_snapshot = _snapshot("fork-root")
    first_child = _snapshot(
        "fork-first",
        supersedes=root_snapshot.snapshot_id,
        created_at=_DECISION_TIME + timedelta(minutes=6),
    )
    second_child = _snapshot(
        "fork-second",
        supersedes=root_snapshot.snapshot_id,
        created_at=_DECISION_TIME + timedelta(minutes=7),
    )
    root, first, second = tuple(
        _loaded(layout, snapshot)
        for snapshot in (root_snapshot, first_child, second_child)
    )
    _install_loader(
        monkeypatch,
        connection=connection,
        layout=layout,
        loaded_values=(root, first, second),
    )
    register_decision_input_snapshot(connection, root.reference, layout=layout)
    register_decision_input_snapshot(connection, first.reference, layout=layout)
    _insert_exact_row(connection, second)

    with pytest.raises(SnapshotRegistryIntegrityError, match="forks"):
        register_decision_input_snapshot(connection, first.reference, layout=layout)
    assert connection.execute("SELECT COUNT(*) FROM snapshot_registry").fetchone()[0] == 3
