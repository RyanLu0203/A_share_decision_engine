"""Transactional SQLite journal for immutable P9 daily decision bundles."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from ashare_decision_engine.decision.daily_pipeline import RulesOnlyDailyDecision
from ashare_decision_engine.orchestration.contracts import (
    DailyRunStatus,
    DailyStageSummary,
    StageStatus,
)
from ashare_decision_engine.storage.catalog import transaction
from ashare_decision_engine.storage.daily_decision import (
    LoadedDailyDecisionSnapshot,
    load_daily_decision_snapshot,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.state_connection import (
    DATABASE_ERRORS,
    RegistryRow,
    StateConnection,
)


class DailyRegistryError(ValueError):
    """Base error for P9 daily journal registration."""


class DailyRegistryConflictError(DailyRegistryError):
    """Raised when an existing logical run differs from immutable bundle state."""


_REPLAY_CAPABILITY_TOKEN = object()


@dataclass(frozen=True, slots=True, init=False)
class ReplayedDailyDecision:
    """A registration capability minted only after exact P9 replay succeeds."""

    _construction_token: object = field(repr=False, compare=False, init=False)
    loaded: LoadedDailyDecisionSnapshot
    decision: RulesOnlyDailyDecision | None
    operations_version: str

    def __init__(
        self,
        *,
        _construction_token: object,
        loaded: LoadedDailyDecisionSnapshot,
        decision: RulesOnlyDailyDecision | None,
        operations_version: str,
    ) -> None:
        _require_replay_capability_token(_construction_token)
        object.__setattr__(self, "_construction_token", _construction_token)
        object.__setattr__(self, "loaded", loaded)
        object.__setattr__(self, "decision", decision)
        object.__setattr__(self, "operations_version", operations_version)
        self.require_registration_attestation()

    def require_registration_attestation(self) -> None:
        """Reject forged, copied-with-replacement, or internally inconsistent values."""

        _require_replay_capability_token(self._construction_token)
        if type(self.loaded) is not LoadedDailyDecisionSnapshot:
            raise TypeError("replay capability has an invalid loaded daily snapshot")
        _require_operations_version(self.operations_version)
        if self.loaded.manifest.status is DailyRunStatus.COMPLETED:
            if type(self.decision) is not RulesOnlyDailyDecision:
                raise DailyRegistryError(
                    "completed replay capability requires a factory-replayed decision"
                )
            if self.loaded.stored_decision != self.decision.portfolio:
                raise DailyRegistryError(
                    "replay capability decision differs from the immutable bundle"
                )
        elif self.decision is not None:
            raise DailyRegistryError("failed replay capability cannot carry a decision")


def _create_replayed_daily_decision(
    *,
    loaded: LoadedDailyDecisionSnapshot,
    decision: RulesOnlyDailyDecision | None,
    operations_version: str,
) -> ReplayedDailyDecision:
    """Mint the private capability returned by the exact orchestration replay path."""

    return ReplayedDailyDecision(
        _construction_token=_REPLAY_CAPABILITY_TOKEN,
        loaded=loaded,
        decision=decision,
        operations_version=operations_version,
    )


@dataclass(frozen=True, slots=True)
class DailyRegistrationResult:
    run_id: str
    snapshot_id: str
    created_registration: bool


def registered_daily_manifest_reference(
    connection: StateConnection,
    *,
    run_id: str,
) -> ManifestRef | None:
    """Return an exact terminal-run reference; callers must hash-first load it."""

    _require_connection(connection)
    _require_sha256(run_id, field_name="run_id")
    row = connection.execute(
        """
        SELECT output_manifest_path, output_manifest_hash
        FROM daily_runs
        WHERE run_id = ? AND status IN ('SUCCESS', 'DEGRADED', 'FAILED')
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        return ManifestRef(path=str(row[0]), sha256=str(row[1]))
    except (TypeError, ValueError) as error:
        raise DailyRegistryError(
            "registered daily run contains an invalid manifest reference"
        ) from error


def register_daily_decision_snapshot(
    connection: StateConnection,
    replayed: ReplayedDailyDecision,
    *,
    layout: LakeLayout,
    started_at: datetime,
    ended_at: datetime,
) -> DailyRegistrationResult:
    """Register an exactly replayed immutable bundle and its attempted stages.

    Exact retries are no-ops even when the caller's new wall-clock attempt differs;
    operational timestamps describe only the first committed attempt. Any semantic
    difference for the same logical run is a conflict.
    """

    _require_connection(connection)
    if type(replayed) is not ReplayedDailyDecision:
        raise TypeError("replayed must be a sealed ReplayedDailyDecision capability")
    replayed.require_registration_attestation()
    loaded = replayed.loaded
    decision = replayed.decision
    operations_version = replayed.operations_version
    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    verified = load_daily_decision_snapshot(layout, loaded.reference)
    if verified != loaded:
        raise DailyRegistryError(
            "daily registry input differs from its hash-first filesystem reload"
        )
    loaded = verified
    if loaded.manifest.status is DailyRunStatus.COMPLETED:
        if type(decision) is not RulesOnlyDailyDecision:
            raise DailyRegistryError(
                "completed daily registration requires a factory-replayed decision"
            )
        try:
            decision.require_integrity(layout)
        except (OSError, TypeError, ValueError) as error:
            raise DailyRegistryError(
                "daily registration decision failed factory attestation"
            ) from error
        if loaded.stored_decision != decision.portfolio:
            raise DailyRegistryError(
                "factory-replayed decision differs from the immutable bundle"
            )
    elif decision is not None:
        raise DailyRegistryError("failed daily registration cannot carry a decision")
    _require_operations_version(operations_version)
    start = _aware_utc(started_at, field_name="started_at")
    end = _aware_utc(ended_at, field_name="ended_at")
    if end < start:
        raise ValueError("daily run cannot end before it starts")
    manifest = loaded.manifest
    report = loaded.report
    if end < manifest.decision_time:
        raise ValueError("daily run journal cannot complete before decision_time")

    run_status = _run_status(manifest.status, manifest.operational_health.value)
    run_values = (
        manifest.run_id,
        manifest.run_id,
        manifest.portfolio_id,
        _utc_text(manifest.decision_time),
        operations_version,
        manifest.code_version,
        manifest.config_sha256,
        manifest.mode.value,
        run_status,
        manifest.operational_health.value,
        _utc_text(start),
        _utc_text(end),
        1,
        len(manifest.warnings),
        (
            None
            if manifest.failure_category.value == "NONE"
            else manifest.failure_category.value
        ),
        loaded.reference.path,
        loaded.reference.sha256,
    )
    job_rows = tuple(
        _job_row(
            run_id=manifest.run_id,
            stage=stage,
            started_at=start,
            ended_at=end,
            output_reference=loaded.reference,
        )
        for stage in report.stages
        if stage.attempt_count > 0
    )
    decision_values = _decision_row_values(loaded, ended_at=end)

    try:
        with transaction(connection, immediate=True):
            existing = connection.execute(
                "SELECT * FROM daily_runs WHERE run_id = ?",
                (manifest.run_id,),
            ).fetchone()
            if existing is not None:
                _require_existing_run(
                    existing,
                    expected=run_values,
                    expected_decision=decision_values,
                    loaded=loaded,
                    connection=connection,
                )
                return DailyRegistrationResult(
                    run_id=manifest.run_id,
                    snapshot_id=manifest.snapshot_id,
                    created_registration=False,
                )

            connection.execute(
                """
                INSERT INTO daily_runs(
                    run_id, idempotency_key, portfolio_id, decision_time,
                    operations_version, code_commit, config_hash, mode, status,
                    operational_health, started_at, ended_at, attempt_count,
                    warning_count, failure_category, output_manifest_path,
                    output_manifest_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                run_values,
            )
            connection.executemany(
                """
                INSERT INTO daily_job_attempts(
                    run_id, job_name, attempt_no, status, started_at, ended_at,
                    warning_count, failure_category, output_manifest_path,
                    output_manifest_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                job_rows,
            )
            if manifest.status is DailyRunStatus.COMPLETED:
                if decision_values is None:
                    raise DailyRegistryError(
                        "completed daily bundle lacks its validated decision"
                    )
                connection.execute(
                    """
                    INSERT INTO daily_decision_registry(
                        snapshot_id, run_id, decision_time, portfolio_id,
                        input_snapshot_id, decision_id, manifest_path,
                        manifest_hash, code_commit, config_hash,
                        portfolio_policy_version, action_policy_version,
                        operational_health, decision_readiness, registered_at,
                        previous_snapshot_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    decision_values,
                )
    except DailyRegistryError:
        raise
    except DATABASE_ERRORS as error:
        raise DailyRegistryError(
            f"daily registry transaction failed: {error}"
        ) from error
    return DailyRegistrationResult(
        run_id=manifest.run_id,
        snapshot_id=manifest.snapshot_id,
        created_registration=True,
    )


def _require_existing_run(
    row: RegistryRow,
    *,
    expected: tuple[object, ...],
    expected_decision: tuple[object, ...] | None,
    loaded: LoadedDailyDecisionSnapshot,
    connection: StateConnection,
) -> None:
    immutable_indexes = tuple(index for index in range(len(expected)) if index not in {10, 11})
    actual = tuple(row)
    if any(actual[index] != expected[index] for index in immutable_indexes):
        raise DailyRegistryConflictError(
            "registered daily run differs from the immutable bundle"
        )
    attempts = connection.execute(
        """
        SELECT job_name, attempt_no, status, warning_count, failure_category,
               output_manifest_path, output_manifest_hash
        FROM daily_job_attempts WHERE run_id = ? ORDER BY job_name, attempt_no
        """,
        (loaded.manifest.run_id,),
    ).fetchall()
    expected_attempts = sorted(
        (
            item.stage.value,
            item.attempt_count,
            _job_status(item.status),
            len(item.warnings),
            (
                None
                if item.failure_category.value == "NONE"
                else item.failure_category.value
            ),
            (
                loaded.reference.path
                if item.stage.value == "publish-report"
                and item.status is StageStatus.SUCCESS
                else None
            ),
            (
                loaded.reference.sha256
                if item.stage.value == "publish-report"
                and item.status is StageStatus.SUCCESS
                else None
            ),
        )
        for item in loaded.report.stages
        if item.attempt_count > 0
    )
    if [tuple(item) for item in attempts] != expected_attempts:
        raise DailyRegistryConflictError(
            "registered daily job journal differs from the immutable report"
        )
    decision_rows = connection.execute(
        """
        SELECT snapshot_id, run_id, decision_time, portfolio_id,
               input_snapshot_id, decision_id, manifest_path, manifest_hash,
               code_commit, config_hash, portfolio_policy_version,
               action_policy_version, operational_health, decision_readiness,
               registered_at, previous_snapshot_id
        FROM daily_decision_registry WHERE run_id = ?
        """,
        (loaded.manifest.run_id,),
    ).fetchall()
    if expected_decision is None:
        matches_decision = not decision_rows
    else:
        immutable_indexes = tuple(
            index for index in range(len(expected_decision)) if index != 14
        )
        matches_decision = len(decision_rows) == 1 and all(
            decision_rows[0][index] == expected_decision[index]
            for index in immutable_indexes
        )
    if not matches_decision:
        raise DailyRegistryConflictError(
            "registered daily decision row differs from the immutable bundle"
        )


def _decision_row_values(
    loaded: LoadedDailyDecisionSnapshot,
    *,
    ended_at: datetime,
) -> tuple[object, ...] | None:
    manifest = loaded.manifest
    if manifest.status is DailyRunStatus.FAILED:
        return None
    decision = loaded.stored_decision
    if decision is None or manifest.decision_input_snapshot_id is None:
        raise DailyRegistryError("completed daily bundle lacks its validated decision")
    return (
        manifest.snapshot_id,
        manifest.run_id,
        _utc_text(manifest.decision_time),
        manifest.portfolio_id,
        manifest.decision_input_snapshot_id,
        decision.decision_id,
        loaded.reference.path,
        loaded.reference.sha256,
        manifest.code_version,
        manifest.config_sha256,
        decision.policy.version,
        decision.action_policy_version,
        manifest.operational_health.value,
        manifest.decision_readiness,
        _utc_text(ended_at),
        None,
    )


def _job_row(
    *,
    run_id: str,
    stage: DailyStageSummary,
    started_at: datetime,
    ended_at: datetime,
    output_reference: ManifestRef,
) -> tuple[object, ...]:
    carries_output = (
        stage.stage.value == "publish-report" and stage.status is StageStatus.SUCCESS
    )
    return (
        run_id,
        stage.stage.value,
        stage.attempt_count,
        _job_status(stage.status),
        _utc_text(started_at),
        _utc_text(ended_at),
        len(stage.warnings),
        (
            None
            if stage.failure_category.value == "NONE"
            else stage.failure_category.value
        ),
        output_reference.path if carries_output else None,
        output_reference.sha256 if carries_output else None,
    )


def _job_status(status: StageStatus) -> str:
    if status is StageStatus.SUCCESS:
        return "SUCCESS"
    if status is StageStatus.DEGRADED:
        return "DEGRADED"
    if status in {StageStatus.FAILED, StageStatus.BLOCKED}:
        return "FAILED"
    raise DailyRegistryError("unexecuted stage cannot produce an attempt row")


def _run_status(status: DailyRunStatus, health: str) -> str:
    if status is DailyRunStatus.FAILED:
        return "FAILED"
    return "SUCCESS" if health == "GREEN" else "DEGRADED"


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _require_sha256(value: str, *, field_name: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError(f"{field_name} must be a lowercase SHA-256")


def _require_operations_version(value: str) -> None:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError("operations_version must be canonical nonblank text")


def _require_replay_capability_token(value: object) -> None:
    if value is not _REPLAY_CAPABILITY_TOKEN:
        raise TypeError(
            "ReplayedDailyDecision can only be constructed by exact daily replay"
        )


def _require_connection(connection: StateConnection) -> None:
    if not isinstance(connection, StateConnection):
        raise TypeError("connection must be a StateConnection")


__all__ = [
    "DailyRegistrationResult",
    "DailyRegistryConflictError",
    "DailyRegistryError",
    "ReplayedDailyDecision",
    "register_daily_decision_snapshot",
    "registered_daily_manifest_reference",
]
