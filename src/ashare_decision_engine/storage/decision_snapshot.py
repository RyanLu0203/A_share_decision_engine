"""Immutable publication and exact replay of historical decision inputs.

The snapshot JSON is a binding, not an authority.  Publication and loading both
replay the eleven exact Silver inputs, rebuild their point-in-time projections,
and compare every declared count and content hash before returning a trusted
snapshot.  No provider, network, mutable ``latest`` pointer, or SQLite state is
consulted by this module.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from pydantic import ValidationError

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.decision_snapshot import (
    DECISION_INPUT_SNAPSHOT_FORMAT_VERSION,
    DecisionInputSnapshot,
    canonical_decision_input_snapshot_bytes,
    create_decision_input_snapshot,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage._decision_snapshot_errors import (
    DecisionSnapshotIntegrityError,
    DecisionSnapshotStorageError,
    DecisionSnapshotWriteConflictError,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    aware_utc as _aware_utc,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    decision_input_snapshot_reference as _decision_input_snapshot_reference,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    publish_immutable_bytes as _publish_immutable_bytes,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    read_regular_file_without_symlinks as _read_regular_file_without_symlinks,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    resolve_existing_root as _resolve_existing_root,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    resolve_snapshot_candidate as _resolve_snapshot_candidate,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    strict_json_object as _strict_json_object,
)
from ashare_decision_engine.storage._decision_snapshot_replay import (
    _MARKET_SPECS,
    _SILVER_SPECS,
    _STORAGE_CONSTRUCTION_TOKEN,
    DecisionProjectionProfile,
    DecisionSnapshotSource,
    ReplayedDecisionInputs,
    ReplayedProjection,
    _canonical_sources,
    _load_silver_input,
    _p3_module_states,
    _profile_from_snapshot,
    _replay_explicit_sources,
    _require_storage_construction_token,
    _validate_profile_cutoff,
)
from ashare_decision_engine.storage._decision_snapshot_replay import (
    _require_history_causal_to_artifact as _require_history_causal_to_artifact,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    sha256_bytes,
)
from ashare_decision_engine.storage.market_replay import verify_market_dataset_replay
from ashare_decision_engine.storage.partitioned_manifest import DatasetCommitManifest, ManifestRef

# Keep the historical public import/pickle identity while implementation lives
# in the private replay module.  The facade remains the only supported API.
DecisionSnapshotIntegrityError.__module__ = __name__
DecisionSnapshotStorageError.__module__ = __name__
DecisionSnapshotWriteConflictError.__module__ = __name__
DecisionProjectionProfile.__module__ = __name__
DecisionSnapshotSource.__module__ = __name__
ReplayedDecisionInputs.__module__ = __name__
ReplayedProjection.__module__ = __name__


@dataclass(frozen=True, slots=True)
class DecisionSourceInspection:
    """Exact source replay for intake; it grants no complete P3 attestation."""

    dataset: DatasetName
    reference: ManifestRef
    row_count: int
    min_date: date | None
    max_date: date | None
    created_at: datetime
    quality_status: QualityStatus


def inspect_decision_input_source(
    *, layout: LakeLayout, source: DecisionSnapshotSource, decision_time: datetime,
) -> DecisionSourceInspection:
    """Check one existing source without manufacturing the other ten datasets."""
    cutoff = _aware_utc(decision_time, field_name="decision_time")
    if source.dataset in _SILVER_SPECS:
        loaded = _load_silver_input(layout=layout, source=source, decision_time=cutoff)
        manifest = loaded.manifest
        return DecisionSourceInspection(source.dataset, source.reference, manifest.row_count,
                                        manifest.min_date, manifest.max_date, manifest.created_at,
                                        manifest.quality.status)
    if source.dataset not in _MARKET_SPECS:
        raise ValueError("source is outside the closed P3 dataset contract")
    replayed = verify_market_dataset_replay(layout.root, source.reference, spec=_MARKET_SPECS[source.dataset])
    head = replayed.history.generations[0].commit.manifest
    if not isinstance(head, DatasetCommitManifest) or head.dataset is not source.dataset:
        raise ValueError("source does not identify the requested market dataset")
    if head.created_at > cutoff or head.quality.summary.status is QualityStatus.RED:
        raise ValueError("market source is not eligible at the intake cutoff")
    return DecisionSourceInspection(source.dataset, source.reference, head.total_row_count,
                                    head.min_date, head.max_date, head.created_at,
                                    head.quality.summary.status)


@dataclass(frozen=True, slots=True)
class LoadedDecisionInputSnapshot:
    """A hash-first loaded snapshot plus its newly replayed input closure."""

    _construction_token: object = field(repr=False, compare=False)
    snapshot: DecisionInputSnapshot
    reference: ManifestRef
    path: Path
    replay: ReplayedDecisionInputs

    def __post_init__(self) -> None:
        _require_storage_construction_token(self._construction_token)

    def require_storage_attestation(self, layout: LakeLayout) -> None:
        """Recheck structural links retained by the trusted load capability."""

        _require_snapshot_result_attestation(
            construction_token=self._construction_token,
            layout=layout,
            snapshot=self.snapshot,
            reference=self.reference,
            path=self.path,
            replay=self.replay,
        )


@dataclass(frozen=True, slots=True)
class PublishedDecisionInputSnapshot:
    """One immutable publication and the exact replay returned after writing."""

    _construction_token: object = field(repr=False, compare=False)
    snapshot: DecisionInputSnapshot
    reference: ManifestRef
    path: Path
    created: bool
    replay: ReplayedDecisionInputs

    def __post_init__(self) -> None:
        _require_storage_construction_token(self._construction_token)
        if type(self.created) is not bool:
            raise TypeError("created must be a strict bool")

    def require_storage_attestation(self, layout: LakeLayout) -> None:
        """Recheck structural links retained by the trusted write capability."""

        _require_snapshot_result_attestation(
            construction_token=self._construction_token,
            layout=layout,
            snapshot=self.snapshot,
            reference=self.reference,
            path=self.path,
            replay=self.replay,
        )


def _require_snapshot_result_attestation(
    *,
    construction_token: object,
    layout: LakeLayout,
    snapshot: DecisionInputSnapshot,
    reference: ManifestRef,
    path: Path,
    replay: ReplayedDecisionInputs,
) -> None:
    _require_storage_construction_token(construction_token)
    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(snapshot, DecisionInputSnapshot):
        raise DecisionSnapshotIntegrityError("storage result has an invalid snapshot")
    if not isinstance(reference, ManifestRef):
        raise DecisionSnapshotIntegrityError("storage result has an invalid reference")
    if not isinstance(path, Path):
        raise DecisionSnapshotIntegrityError("storage result has an invalid path")
    if not isinstance(replay, ReplayedDecisionInputs):
        raise DecisionSnapshotIntegrityError("storage result has an invalid replay closure")
    try:
        snapshot.require_integrity()
    except (TypeError, ValueError) as error:
        raise DecisionSnapshotIntegrityError(
            "storage result snapshot failed its content integrity check"
        ) from error
    if snapshot.module_states != _p3_module_states():
        raise DecisionSnapshotIntegrityError(
            "storage result module states differ from the closed P3 profile"
        )
    expected_reference = decision_input_snapshot_reference(snapshot)
    if reference != expected_reference:
        raise DecisionSnapshotIntegrityError(
            "storage result reference differs from its snapshot identity"
        )
    root = _resolve_existing_root(layout.root)
    expected_path = _resolve_snapshot_candidate(root, reference)
    actual_path, payload = _read_regular_file_without_symlinks(expected_path)
    if path != actual_path or sha256_bytes(payload) != reference.sha256:
        raise DecisionSnapshotIntegrityError(
            "storage result path or bytes differ from its exact reference"
        )
    if payload != canonical_decision_input_snapshot_bytes(snapshot):
        raise DecisionSnapshotIntegrityError(
            "storage result bytes differ from its canonical snapshot"
        )
    replay.require_storage_attestation()
    if (
        replay.expected_universe_binding != snapshot.expected_universe
        or replay.dataset_bindings != snapshot.datasets
    ):
        raise DecisionSnapshotIntegrityError(
            "storage result replay closure differs from its snapshot bindings"
        )


def build_decision_input_snapshot(
    *,
    layout: LakeLayout,
    sources: Iterable[DecisionSnapshotSource],
    expected_universe_reference: ManifestRef,
    decision_time: datetime,
    created_at: datetime,
    profile: DecisionProjectionProfile,
    code_version: str,
    config_version: str,
    config_sha256: str,
    supersedes_snapshot_id: str | None = None,
) -> DecisionInputSnapshot:
    """Replay explicit sources and derive every binding; callers supply no hashes."""

    cutoff = _aware_utc(decision_time, field_name="decision_time")
    _validate_profile_cutoff(profile, decision_time=cutoff)
    canonical_sources = _canonical_sources(sources)
    replay = _replay_explicit_sources(
        layout=layout,
        sources=canonical_sources,
        expected_universe_reference=expected_universe_reference,
        decision_time=cutoff,
        profile=profile,
    )
    return create_decision_input_snapshot(
        decision_time=cutoff,
        created_at=created_at,
        code_version=code_version,
        config_version=config_version,
        config_sha256=config_sha256,
        expected_universe=replay.expected_universe_binding,
        datasets=replay.dataset_bindings,
        module_states=_p3_module_states(),
        supersedes_snapshot_id=supersedes_snapshot_id,
    )


def decision_input_snapshot_reference(snapshot: DecisionInputSnapshot) -> ManifestRef:
    """Return the canonical data-root-relative path and exact manifest digest."""

    return _decision_input_snapshot_reference(snapshot)


def replay_decision_input_snapshot(
    layout: LakeLayout,
    snapshot: DecisionInputSnapshot,
) -> ReplayedDecisionInputs:
    """Defensively replay one already parsed snapshot through the common primitive."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(snapshot, DecisionInputSnapshot):
        raise TypeError("snapshot must be a DecisionInputSnapshot")
    try:
        snapshot.require_integrity()
        sources = tuple(
            DecisionSnapshotSource(
                dataset=binding.dataset,
                reference=ManifestRef(
                    path=binding.manifest_path,
                    sha256=binding.manifest_sha256,
                ),
            )
            for binding in snapshot.datasets
        )
        profile = _profile_from_snapshot(snapshot)
        replay = _replay_explicit_sources(
            layout=layout,
            sources=sources,
            expected_universe_reference=ManifestRef(
                path=snapshot.expected_universe.artifact_path,
                sha256=snapshot.expected_universe.artifact_sha256,
            ),
            decision_time=snapshot.decision_time,
            profile=profile,
        )
    except DecisionSnapshotIntegrityError:
        raise
    except (TypeError, ValueError) as error:
        raise DecisionSnapshotIntegrityError(
            f"decision-input source replay failed: {error}"
        ) from error
    if replay.expected_universe_binding != snapshot.expected_universe:
        raise DecisionSnapshotIntegrityError(
            "expected-universe binding differs from exact source replay"
        )
    if replay.dataset_bindings != snapshot.datasets:
        raise DecisionSnapshotIntegrityError(
            "dataset bindings or PIT projections differ from exact source replay"
        )
    if snapshot.module_states != _p3_module_states():
        raise DecisionSnapshotIntegrityError(
            "module states differ from the closed P3 snapshot profile"
        )
    return replay


def write_decision_input_snapshot(
    layout: LakeLayout,
    snapshot: DecisionInputSnapshot,
) -> PublishedDecisionInputSnapshot:
    """Replay first, then atomically publish exact canonical bytes without clobber."""

    # Admission is deliberately complete before the first filesystem mutation.
    # The post-publication load below then attests the exact bytes that won a
    # concurrent no-clobber race, rather than returning only this pre-write view.
    replay_decision_input_snapshot(layout, snapshot)
    payload = canonical_decision_input_snapshot_bytes(snapshot)
    reference = decision_input_snapshot_reference(snapshot)
    root = _resolve_existing_root(layout.root)
    target = _resolve_snapshot_candidate(root, reference)
    created = _publish_immutable_bytes(root=root, target=target, payload=payload)

    loaded = load_decision_input_snapshot(layout, reference)
    return PublishedDecisionInputSnapshot(
        _construction_token=_STORAGE_CONSTRUCTION_TOKEN,
        snapshot=loaded.snapshot,
        reference=reference,
        path=target,
        created=created,
        replay=loaded.replay,
    )


def load_decision_input_snapshot(
    layout: LakeLayout,
    reference: ManifestRef,
) -> LoadedDecisionInputSnapshot:
    """Hash-first load canonical JSON, then replay all eleven pinned inputs."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    root = _resolve_existing_root(layout.root)
    target = _resolve_snapshot_candidate(root, reference)
    path, payload = _read_regular_file_without_symlinks(target)

    if sha256_bytes(payload) != reference.sha256:
        raise DecisionSnapshotIntegrityError(
            "decision-input manifest byte checksum differs from its external reference"
        )
    raw = _strict_json_object(payload)
    if raw.get("format_version") != DECISION_INPUT_SNAPSHOT_FORMAT_VERSION:
        raise DecisionSnapshotIntegrityError("unknown decision-input snapshot format_version")
    try:
        snapshot = DecisionInputSnapshot.model_validate_json(payload, strict=True)
    except (ValidationError, ValueError) as error:
        raise DecisionSnapshotIntegrityError(
            f"decision-input snapshot contract validation failed: {error}"
        ) from error
    if payload != canonical_decision_input_snapshot_bytes(snapshot):
        raise DecisionSnapshotIntegrityError(
            "decision-input snapshot bytes are not canonical JSON"
        )
    if decision_input_snapshot_reference(snapshot) != reference:
        raise DecisionSnapshotIntegrityError(
            "decision-input snapshot identity does not reproduce its exact reference"
        )
    replay = replay_decision_input_snapshot(layout, snapshot)
    return LoadedDecisionInputSnapshot(
        _construction_token=_STORAGE_CONSTRUCTION_TOKEN,
        snapshot=snapshot,
        reference=reference,
        path=path,
        replay=replay,
    )


__all__ = [
    "DecisionProjectionProfile",
    "DecisionSnapshotIntegrityError",
    "DecisionSnapshotSource",
    "DecisionSnapshotStorageError",
    "DecisionSnapshotWriteConflictError",
    "DecisionSourceInspection",
    "LoadedDecisionInputSnapshot",
    "PublishedDecisionInputSnapshot",
    "ReplayedDecisionInputs",
    "ReplayedProjection",
    "build_decision_input_snapshot",
    "decision_input_snapshot_reference",
    "inspect_decision_input_source",
    "load_decision_input_snapshot",
    "replay_decision_input_snapshot",
    "write_decision_input_snapshot",
]
