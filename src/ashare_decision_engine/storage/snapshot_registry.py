"""Transactional registration for replayed historical decision-input snapshots.

The filesystem snapshot and all of its pinned inputs remain the source of
truth.  This module performs a hash-first load and full replay before opening a
SQLite transaction.  SQLite records only the exact immutable reference and a
linear supersession relation; it never promotes dataset watermarks or provider
state.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Final

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.decision_snapshot import DecisionInputSnapshot
from ashare_decision_engine.storage.catalog import transaction
from ashare_decision_engine.storage.decision_snapshot import (
    LoadedDecisionInputSnapshot,
    load_decision_input_snapshot,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.state_connection import (
    DATABASE_ERRORS,
    StateConnection,
)

DECISION_INPUT_BINDING_POLICY_VERSION: Final[str] = (
    "decision-input-binding-profile.v1"
)

_SHA256_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_REGISTRY_COLUMNS: Final[tuple[str, ...]] = (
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
)


class SnapshotRegistryError(ValueError):
    """Base error for decision-input snapshot registration."""


class SnapshotRegistryIntegrityError(SnapshotRegistryError):
    """Raised when a registry row or its filesystem closure is not trustworthy."""


class SnapshotRegistryConflictError(SnapshotRegistryError):
    """Raised when immutable or linear-CAS registration semantics conflict."""


@dataclass(frozen=True, slots=True)
class SnapshotRegistrationResult:
    """Outcome of one exact, replayed registry admission attempt."""

    snapshot_id: str
    created_registration: bool


@dataclass(frozen=True, slots=True)
class _RegistryRow:
    snapshot_id: str
    decision_time: str
    manifest_path: str
    manifest_hash: str
    code_commit: str
    config_hash: str
    policy_version: str
    model_version: str | None
    status: str
    supersedes_snapshot_id: str | None


@dataclass(frozen=True, slots=True)
class _ProjectionProfileSemantics:
    """Supersession identity with corrected source/content identities removed."""

    universe_exchanges: tuple[str, ...]
    market_exchanges: tuple[str, ...]
    market_start_date: date
    market_end_date: date
    symbol_history_start_date: date
    symbol_history_end_date: date
    taxonomy: str
    taxonomy_version: str
    industry_level: int


@dataclass(frozen=True, slots=True)
class _RegisteredSnapshot:
    row: _RegistryRow
    loaded: LoadedDecisionInputSnapshot
    profile: _ProjectionProfileSemantics


def register_decision_input_snapshot(
    connection: StateConnection,
    reference: ManifestRef,
    *,
    layout: LakeLayout,
) -> SnapshotRegistrationResult:
    """Replay every file first, then register with one linear SQLite CAS.

    Exact retries are no-ops.  Any existing poisoned row, concurrent registry
    change, second root for the same decision/profile, or attempt to supersede a
    non-leaf fails without leaving a SQLite write behind.
    """

    if not isinstance(connection, StateConnection):
        raise TypeError("connection must be a StateConnection")
    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")

    # The candidate and every pre-existing registry artifact are hash-first
    # loaded and fully replayed before BEGIN IMMEDIATE.  A registry row is not a
    # trust anchor and cannot save work at this boundary.
    candidate = _load_for_preflight(layout, reference, subject="candidate")
    candidate_row = _registry_row_from_loaded(candidate)

    before_rows = _read_registry_rows(connection)
    registered = _preflight_registered_snapshots(
        layout=layout,
        rows=before_rows,
    )
    children = _validate_existing_graph(registered)
    create_registration = _validate_candidate(
        candidate=candidate,
        candidate_row=candidate_row,
        registered=registered,
        children=children,
    )

    try:
        with transaction(connection, immediate=True):
            # BEGIN IMMEDIATE serializes writers.  Re-reading the complete small
            # control-plane relation is our CAS: if it changed after filesystem
            # preflight, abort and require a fresh replay outside the transaction.
            current_rows = _read_registry_rows(connection)
            if current_rows != before_rows:
                raise SnapshotRegistryConflictError(
                    "snapshot registry changed after replay preflight"
                )

            if create_registration:
                connection.execute(
                    f"""
                    INSERT INTO snapshot_registry({", ".join(_REGISTRY_COLUMNS)})
                    VALUES ({", ".join("?" for _ in _REGISTRY_COLUMNS)})
                    """,
                    _row_values(candidate_row),
                )
                stored = _read_registry_row(
                    connection,
                    snapshot_id=candidate_row.snapshot_id,
                )
                if stored != candidate_row:
                    raise SnapshotRegistryIntegrityError(
                        "inserted snapshot registry row differs from replayed candidate"
                    )
    except DATABASE_ERRORS as error:
        raise SnapshotRegistryIntegrityError(
            f"snapshot registry transaction failed: {error}"
        ) from error

    return SnapshotRegistrationResult(
        snapshot_id=candidate.snapshot.snapshot_id,
        created_registration=create_registration,
    )


def _load_for_preflight(
    layout: LakeLayout,
    reference: ManifestRef,
    *,
    subject: str,
) -> LoadedDecisionInputSnapshot:
    try:
        loaded = load_decision_input_snapshot(layout, reference)
    except (TypeError, ValueError) as error:
        raise SnapshotRegistryIntegrityError(
            f"{subject} snapshot failed hash-first full replay: {error}"
        ) from error
    if not isinstance(loaded, LoadedDecisionInputSnapshot):
        raise SnapshotRegistryIntegrityError(
            f"{subject} snapshot loader returned an untrusted result type"
        )
    try:
        loaded.require_storage_attestation(layout)
    except (TypeError, ValueError) as error:
        raise SnapshotRegistryIntegrityError(
            f"{subject} snapshot loader returned an unattested result"
        ) from error
    if loaded.reference != reference:
        raise SnapshotRegistryIntegrityError(
            f"{subject} snapshot loader changed its exact external reference"
        )
    return loaded


def _preflight_registered_snapshots(
    *,
    layout: LakeLayout,
    rows: tuple[_RegistryRow, ...],
) -> dict[str, _RegisteredSnapshot]:
    registered: dict[str, _RegisteredSnapshot] = {}
    for row in rows:
        try:
            reference = ManifestRef(
                path=row.manifest_path,
                sha256=row.manifest_hash,
            )
        except (TypeError, ValueError) as error:
            raise SnapshotRegistryIntegrityError(
                f"registered snapshot {row.snapshot_id} has an invalid exact reference"
            ) from error
        loaded = _load_for_preflight(
            layout,
            reference,
            subject=f"registered {row.snapshot_id}",
        )
        expected = _registry_row_from_loaded(loaded)
        if row != expected:
            raise SnapshotRegistryIntegrityError(
                f"registered snapshot {row.snapshot_id} row differs from filesystem replay"
            )
        if row.snapshot_id in registered:
            raise SnapshotRegistryIntegrityError("snapshot registry contains duplicate IDs")
        registered[row.snapshot_id] = _RegisteredSnapshot(
            row=row,
            loaded=loaded,
            profile=_profile_semantics(loaded.snapshot),
        )
    return registered


def _validate_existing_graph(
    registered: dict[str, _RegisteredSnapshot],
) -> dict[str, tuple[str, ...]]:
    mutable_children: dict[str, list[str]] = defaultdict(list)
    groups: dict[
        tuple[datetime, _ProjectionProfileSemantics],
        list[str],
    ] = defaultdict(list)

    for snapshot_id, entry in registered.items():
        snapshot = entry.loaded.snapshot
        group_key = (snapshot.decision_time, entry.profile)
        groups[group_key].append(snapshot_id)
        parent_id = snapshot.supersedes_snapshot_id
        if parent_id is None:
            continue
        if parent_id == snapshot_id:
            raise SnapshotRegistryIntegrityError("registered snapshot supersedes itself")
        parent = registered.get(parent_id)
        if parent is None:
            raise SnapshotRegistryIntegrityError(
                f"registered snapshot {snapshot_id} has an absent supersession parent"
            )
        if (
            parent.loaded.snapshot.decision_time != snapshot.decision_time
            or parent.profile != entry.profile
        ):
            raise SnapshotRegistryIntegrityError(
                "registered supersession crosses decision time or projection profile"
            )
        if snapshot.created_at <= parent.loaded.snapshot.created_at:
            raise SnapshotRegistryIntegrityError(
                "registered supersession does not advance snapshot created_at"
            )
        mutable_children[parent_id].append(snapshot_id)

    for parent_id, child_ids in mutable_children.items():
        if len(child_ids) > 1:
            raise SnapshotRegistryIntegrityError(
                f"registered supersession forks at {parent_id}"
            )

    children = {
        parent_id: tuple(sorted(child_ids))
        for parent_id, child_ids in mutable_children.items()
    }
    for group_ids in groups.values():
        group = set(group_ids)
        roots = tuple(
            snapshot_id
            for snapshot_id in sorted(group)
            if registered[snapshot_id].loaded.snapshot.supersedes_snapshot_id is None
        )
        if len(roots) != 1:
            raise SnapshotRegistryIntegrityError(
                "one decision time and projection profile must have one supersession root"
            )
        visited: set[str] = set()
        current: str | None = roots[0]
        while current is not None:
            if current in visited:
                raise SnapshotRegistryIntegrityError(
                    "snapshot registry supersession graph contains a cycle"
                )
            visited.add(current)
            descendants = children.get(current, ())
            current = descendants[0] if descendants else None
        if visited != group:
            raise SnapshotRegistryIntegrityError(
                "snapshot registry supersession graph is disconnected or cyclic"
            )
    return children


def _validate_candidate(
    *,
    candidate: LoadedDecisionInputSnapshot,
    candidate_row: _RegistryRow,
    registered: dict[str, _RegisteredSnapshot],
    children: dict[str, tuple[str, ...]],
) -> bool:
    snapshot = candidate.snapshot
    existing = registered.get(snapshot.snapshot_id)
    if existing is not None:
        if (
            existing.row != candidate_row
            or existing.loaded.reference != candidate.reference
            or existing.loaded.snapshot != snapshot
        ):
            raise SnapshotRegistryConflictError(
                "snapshot_id is already registered with different immutable content"
            )
        return False

    profile = _profile_semantics(snapshot)
    same_group = tuple(
        entry
        for entry in registered.values()
        if entry.loaded.snapshot.decision_time == snapshot.decision_time
        and entry.profile == profile
    )
    parent_id = snapshot.supersedes_snapshot_id
    if parent_id is None:
        if same_group:
            raise SnapshotRegistryConflictError(
                "a root already exists for this decision time and projection profile"
            )
        return True

    parent = registered.get(parent_id)
    if parent is None:
        raise SnapshotRegistryConflictError(
            "superseded snapshot is not registered and replay-verified"
        )
    if (
        parent.loaded.snapshot.decision_time != snapshot.decision_time
        or parent.profile != profile
    ):
        raise SnapshotRegistryConflictError(
            "supersession must retain decision time and projection profile semantics"
        )
    if children.get(parent_id):
        raise SnapshotRegistryConflictError(
            "supersession parent is not the current leaf"
        )
    if snapshot.created_at <= parent.loaded.snapshot.created_at:
        raise SnapshotRegistryConflictError(
            "superseding snapshot created_at must be later than its parent"
        )
    return True


def _profile_semantics(snapshot: DecisionInputSnapshot) -> _ProjectionProfileSemantics:
    by_dataset = {binding.dataset: binding for binding in snapshot.datasets}
    universe_scope = by_dataset[DatasetName.SECURITY_MASTER].projection.scope
    market_scope = by_dataset[DatasetName.DAILY_BAR].projection.scope
    industry_scope = by_dataset[DatasetName.INDUSTRY_MEMBERSHIP].projection.scope
    symbol_scope = by_dataset[DatasetName.FUNDAMENTAL_PIT].projection.scope

    if (
        market_scope.start_date is None
        or market_scope.end_date is None
        or symbol_scope.start_date is None
        or symbol_scope.end_date is None
        or industry_scope.taxonomy is None
        or industry_scope.taxonomy_version is None
        or industry_scope.industry_level is None
    ):
        raise SnapshotRegistryIntegrityError(
            "snapshot projection profile is not closed under v1 semantics"
        )
    return _ProjectionProfileSemantics(
        universe_exchanges=tuple(item.value for item in universe_scope.exchanges),
        market_exchanges=tuple(item.value for item in market_scope.exchanges),
        market_start_date=market_scope.start_date,
        market_end_date=market_scope.end_date,
        symbol_history_start_date=symbol_scope.start_date,
        symbol_history_end_date=symbol_scope.end_date,
        taxonomy=industry_scope.taxonomy,
        taxonomy_version=industry_scope.taxonomy_version,
        industry_level=industry_scope.industry_level,
    )


def _registry_row_from_loaded(loaded: LoadedDecisionInputSnapshot) -> _RegistryRow:
    snapshot = loaded.snapshot
    return _RegistryRow(
        snapshot_id=snapshot.snapshot_id,
        decision_time=_utc_text(snapshot.decision_time),
        manifest_path=loaded.reference.path,
        manifest_hash=loaded.reference.sha256,
        code_commit=snapshot.code_version,
        config_hash=snapshot.config_sha256,
        policy_version=DECISION_INPUT_BINDING_POLICY_VERSION,
        model_version=None,
        status=snapshot.readiness_status.value,
        supersedes_snapshot_id=snapshot.supersedes_snapshot_id,
    )


def _read_registry_rows(connection: StateConnection) -> tuple[_RegistryRow, ...]:
    try:
        raw_rows = connection.execute(
            f"SELECT {', '.join(_REGISTRY_COLUMNS)} "
            "FROM snapshot_registry ORDER BY snapshot_id"
        ).fetchall()
    except DATABASE_ERRORS as error:
        raise SnapshotRegistryIntegrityError(
            f"snapshot registry cannot be read: {error}"
        ) from error
    return tuple(_coerce_registry_row(tuple(row)) for row in raw_rows)


def _read_registry_row(
    connection: StateConnection,
    *,
    snapshot_id: str,
) -> _RegistryRow | None:
    row = connection.execute(
        f"SELECT {', '.join(_REGISTRY_COLUMNS)} "
        "FROM snapshot_registry WHERE snapshot_id = ?",
        (snapshot_id,),
    ).fetchone()
    return None if row is None else _coerce_registry_row(tuple(row))


def _coerce_registry_row(values: tuple[object, ...]) -> _RegistryRow:
    if len(values) != len(_REGISTRY_COLUMNS):
        raise SnapshotRegistryIntegrityError("snapshot registry row has the wrong shape")
    snapshot_id = _required_sha256(values[0], field_name="snapshot_id")
    decision_time = _required_text(values[1], field_name="decision_time")
    _parse_canonical_utc_text(decision_time)
    manifest_path = _required_text(values[2], field_name="manifest_path")
    manifest_hash = _required_sha256(values[3], field_name="manifest_hash")
    code_commit = _required_text(values[4], field_name="code_commit")
    config_hash = _required_sha256(values[5], field_name="config_hash")
    policy_version = _required_text(values[6], field_name="policy_version")
    model_version = _optional_text(values[7], field_name="model_version")
    status = _required_text(values[8], field_name="status")
    if status not in {"ready", "degraded"}:
        raise SnapshotRegistryIntegrityError(
            "snapshot registry status is not a decision-input readiness value"
        )
    supersedes = (
        None
        if values[9] is None
        else _required_sha256(values[9], field_name="supersedes_snapshot_id")
    )
    return _RegistryRow(
        snapshot_id=snapshot_id,
        decision_time=decision_time,
        manifest_path=manifest_path,
        manifest_hash=manifest_hash,
        code_commit=code_commit,
        config_hash=config_hash,
        policy_version=policy_version,
        model_version=model_version,
        status=status,
        supersedes_snapshot_id=supersedes,
    )


def _row_values(row: _RegistryRow) -> tuple[object, ...]:
    return (
        row.snapshot_id,
        row.decision_time,
        row.manifest_path,
        row.manifest_hash,
        row.code_commit,
        row.config_hash,
        row.policy_version,
        row.model_version,
        row.status,
        row.supersedes_snapshot_id,
    )


def _required_text(value: object, *, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise SnapshotRegistryIntegrityError(
            f"snapshot registry {field_name} must be canonical nonblank text"
        )
    return value


def _optional_text(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    return _required_text(value, field_name=field_name)


def _required_sha256(value: object, *, field_name: str) -> str:
    text = _required_text(value, field_name=field_name)
    if _SHA256_PATTERN.fullmatch(text) is None:
        raise SnapshotRegistryIntegrityError(
            f"snapshot registry {field_name} must be a lower-case SHA-256"
        )
    return text


def _utc_text(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise SnapshotRegistryIntegrityError("snapshot decision_time must be timezone-aware")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_canonical_utc_text(value: str) -> datetime:
    if not value.endswith("Z"):
        raise SnapshotRegistryIntegrityError(
            "snapshot registry decision_time must be canonical UTC"
        )
    try:
        parsed = datetime.fromisoformat(f"{value[:-1]}+00:00")
    except ValueError as error:
        raise SnapshotRegistryIntegrityError(
            "snapshot registry decision_time must be canonical UTC"
        ) from error
    if _utc_text(parsed) != value:
        raise SnapshotRegistryIntegrityError(
            "snapshot registry decision_time must be canonical UTC"
        )
    return parsed.astimezone(UTC)


__all__ = [
    "DECISION_INPUT_BINDING_POLICY_VERSION",
    "SnapshotRegistrationResult",
    "SnapshotRegistryConflictError",
    "SnapshotRegistryError",
    "SnapshotRegistryIntegrityError",
    "register_decision_input_snapshot",
]
