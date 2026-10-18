"""One-command, offline-replayable P9 daily decision orchestration."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pyarrow as pa

from ashare_decision_engine.config import ProjectSettings, settings_sha256
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.trading_calendar import validate_calendar_coverage
from ashare_decision_engine.decision.daily_pipeline import (
    RulesOnlyDailyDecision,
    build_rules_only_daily_decision,
)
from ashare_decision_engine.orchestration.contracts import (
    CoreInputState,
    DailyRunMode,
    DailyRunRequest,
    DailyStage,
    DailyStageSummary,
    FailureCategory,
    OperationalHealth,
    OptionalModelState,
    StageStatus,
    canonical_model_bytes,
    daily_run_id,
)
from ashare_decision_engine.reporting.daily import (
    P6_REVIEW_STATUS,
    build_failure_report,
    build_success_report,
    render_daily_report_markdown,
)
from ashare_decision_engine.storage.catalog import (
    connect_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.daily_decision import (
    LoadedDailyDecisionSnapshot,
    PublishedDailyDecisionSnapshot,
    load_daily_decision_snapshot,
    publish_daily_decision_snapshot,
)
from ashare_decision_engine.storage.daily_registry import (
    DailyRegistrationResult,
    ReplayedDailyDecision,
    _create_replayed_daily_decision,
    register_daily_decision_snapshot,
    registered_daily_manifest_reference,
)
from ashare_decision_engine.storage.decision_snapshot import (
    LoadedDecisionInputSnapshot,
    load_decision_input_snapshot,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.reference import load_trading_calendar
from ashare_decision_engine.storage.snapshot_registry import (
    register_decision_input_snapshot,
)
from ashare_decision_engine.storage.state_connection import StateTransportError


class DailyOperationsError(RuntimeError):
    """Raised when a daily run cannot safely publish or replay its report."""


class _OperationalInputError(ValueError):
    """Categorized fail-closed input error projected into the daily journal."""

    def __init__(
        self,
        stage: DailyStage,
        category: FailureCategory,
        message: str,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.category = category


@dataclass(frozen=True, slots=True)
class DailyRunExecution:
    published: PublishedDailyDecisionSnapshot | None
    replayed: ReplayedDailyDecision
    registration: DailyRegistrationResult | None
    idempotent_replay: bool
    started_at: datetime
    ended_at: datetime


def run_daily(
    request: DailyRunRequest,
    *,
    layout: LakeLayout,
    settings: ProjectSettings,
    clock: Callable[[], datetime] | None = None,
) -> DailyRunExecution:
    """Run or replay one logical P9 decision and journal its immutable result.

    P9 v1 consumes an already published P3 input closure. It does not pretend to
    implement missing live eleven-source ingestion, and it never sends an order.
    Critical failures still publish a RED report with no fabricated P8 decision.
    """

    if type(request) is not DailyRunRequest:
        raise TypeError("request must be a DailyRunRequest")
    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if type(settings) is not ProjectSettings:
        raise TypeError("settings must be a ProjectSettings")
    try:
        request = DailyRunRequest.model_validate(
            request.model_dump(mode="python"),
            strict=True,
        )
    except (TypeError, ValueError) as error:
        raise DailyOperationsError("daily request failed strict revalidation") from error
    settings = _revalidated_settings(settings)
    selected_clock = clock or _utc_now
    started_at = _clock_value(selected_clock)
    if request.decision_time > started_at:
        raise DailyOperationsError("future decision_time cannot be journaled as complete")
    config_hash = settings_sha256(settings)
    run_id = daily_run_id(request, config_sha256=config_hash)

    layout.ensure()
    connection = connect_state_database(layout.state_db)
    try:
        initialize_state_database(connection)
        existing_reference = registered_daily_manifest_reference(
            connection,
            run_id=run_id,
        )
        if existing_reference is not None:
            replayed = replay_daily_decision_snapshot(
                layout=layout,
                settings=settings,
                reference=existing_reference,
            )
            ended_at = _clock_value(selected_clock)
            registration = register_daily_decision_snapshot(
                connection,
                replayed,
                layout=layout,
                started_at=started_at,
                ended_at=ended_at,
            )
            return DailyRunExecution(
                published=None,
                replayed=replayed,
                registration=registration,
                idempotent_replay=True,
                started_at=started_at,
                ended_at=ended_at,
            )

        _validate_live_runtime(
            request,
            settings=settings,
            started_at=started_at,
        )
        decision: RulesOnlyDailyDecision | None = None
        decision_inputs: LoadedDecisionInputSnapshot | None = None
        core_age_sessions: int | None = None
        failed_stage: DailyStage | None = None
        failure_category = FailureCategory.NONE
        normalized_inputs_validated = False
        try:
            decision_inputs, core_age_sessions = _load_and_validate_current_inputs(
                request,
                layout=layout,
                settings=settings,
            )
            normalized_inputs_validated = True
            _validate_operational_freshness(request, settings=settings)
        except _OperationalInputError as error:
            failed_stage = error.stage
            failure_category = error.category
        except (OSError, TypeError, ValueError):
            failed_stage = (
                DailyStage.PREMARKET_CONTEXT_AND_LEDGER
                if normalized_inputs_validated
                else DailyStage.NORMALIZE_AND_VALIDATE
            )
            failure_category = FailureCategory.INTEGRITY

        if decision_inputs is not None and failed_stage is None:
            try:
                register_decision_input_snapshot(
                    connection,
                    request.decision_snapshot_reference,
                    layout=layout,
                )
            except (OSError, TypeError, ValueError) as error:
                raise DailyOperationsError(
                    "decision-input registry admission failed safely"
                ) from error
            try:
                decision = _build_daily_decision(
                    request,
                    layout=layout,
                    settings=settings,
                    decision_inputs=decision_inputs,
                )
            except (OSError, TypeError, ValueError):
                failed_stage = DailyStage.BUILD_FEATURES
                failure_category = FailureCategory.INTEGRITY

        if decision is None:
            stages = _failure_stage_summaries(
                failed_stage=failed_stage or DailyStage.BUILD_FEATURES,
                failure_category=failure_category,
                request=request,
                normalized_inputs_validated=normalized_inputs_validated,
            )
            report = build_failure_report(
                run_id=run_id,
                decision_time=request.decision_time,
                mode=request.mode,
                stages=stages,
                failure_category=failure_category,
                warnings=(
                    "CRITICAL_DAILY_INPUT_OR_INTEGRITY_FAILURE",
                    "NO_PORTFOLIO_DECISION_PRODUCED",
                ),
            )
        else:
            health, operational_warnings = _operational_health(
                request,
                decision=decision,
                core_age_sessions=_require_core_age(core_age_sessions),
            )
            stages = _success_stage_summaries(
                request,
                decision=decision,
                core_age_sessions=_require_core_age(core_age_sessions),
            )
            report = build_success_report(
                layout=layout,
                run_id=run_id,
                mode=request.mode,
                health=health,
                decision=decision,
                stages=stages,
                operational_warnings=operational_warnings,
            )

        published = publish_daily_decision_snapshot(
            layout=layout,
            request=request,
            report=report,
            config_sha256=config_hash,
            decision=decision,
        )
        replayed = replay_daily_decision_snapshot(
            layout=layout,
            settings=settings,
            reference=published.reference,
        )
        ended_at = _clock_value(selected_clock)
        registration = register_daily_decision_snapshot(
            connection,
            replayed,
            layout=layout,
            started_at=started_at,
            ended_at=ended_at,
        )
        return DailyRunExecution(
            published=published,
            replayed=replayed,
            registration=registration,
            idempotent_replay=False,
            started_at=started_at,
            ended_at=ended_at,
        )
    except (OSError, sqlite3.DatabaseError, StateTransportError, TypeError, ValueError) as error:
        raise DailyOperationsError(f"daily run failed to commit safely: {error}") from error
    finally:
        connection.close()


def replay_daily_decision_snapshot(
    *,
    layout: LakeLayout,
    settings: ProjectSettings,
    reference: ManifestRef,
) -> ReplayedDailyDecision:
    """Perform a zero-network hash replay, rebuilding all factory-sealed results."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if type(settings) is not ProjectSettings:
        raise TypeError("settings must be a ProjectSettings")
    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    settings = _revalidated_settings(settings)
    loaded = load_daily_decision_snapshot(layout, reference)
    if loaded.manifest.config_sha256 != settings_sha256(settings):
        raise DailyOperationsError(
            "current settings differ from the immutable daily-run configuration"
        )
    request = loaded.request
    normalized_inputs_validated = False
    active_stage = DailyStage.NORMALIZE_AND_VALIDATE
    try:
        decision_inputs, core_age_sessions = _load_and_validate_current_inputs(
            request,
            layout=layout,
            settings=settings,
        )
        normalized_inputs_validated = True
        active_stage = DailyStage.PREMARKET_CONTEXT_AND_LEDGER
        _validate_operational_freshness(request, settings=settings)
        active_stage = DailyStage.BUILD_FEATURES
        rebuilt = _build_daily_decision(
            request,
            layout=layout,
            settings=settings,
            decision_inputs=decision_inputs,
        )
    except _OperationalInputError as error:
        if loaded.stored_decision is not None:
            raise DailyOperationsError(
                "completed daily bundle now fails its operational input checks"
            ) from error
        _require_reproduced_failure(
            loaded,
            failed_stage=error.stage,
            failure_category=error.category,
            normalized_inputs_validated=normalized_inputs_validated,
        )
        return _create_replayed_daily_decision(
            loaded=loaded,
            decision=None,
            operations_version=settings.operations.policy_version,
        )
    except DailyOperationsError:
        raise
    except (OSError, TypeError, ValueError) as error:
        if loaded.stored_decision is not None:
            raise DailyOperationsError(
                "daily bundle could not reproduce the factory P3-to-P8 closure"
            ) from error
        _require_reproduced_failure(
            loaded,
            failed_stage=active_stage,
            failure_category=FailureCategory.INTEGRITY,
            normalized_inputs_validated=normalized_inputs_validated,
        )
        return _create_replayed_daily_decision(
            loaded=loaded,
            decision=None,
            operations_version=settings.operations.policy_version,
        )

    if loaded.stored_decision is None:
        raise DailyOperationsError(
            "stored RED failure is no longer reproduced by its immutable inputs"
        )

    try:
        file_bytes = dict(loaded.file_bytes)
        if canonical_model_bytes(rebuilt.portfolio) != file_bytes["decision.json"]:
            raise DailyOperationsError("replayed P8 bytes differ from the immutable decision")
        replayed_health, replayed_warnings = _operational_health(
            request,
            decision=rebuilt,
            core_age_sessions=core_age_sessions,
        )
        replayed_stages = _success_stage_summaries(
            request,
            decision=rebuilt,
            core_age_sessions=core_age_sessions,
        )
        regenerated_report = build_success_report(
            layout=layout,
            run_id=loaded.manifest.run_id,
            mode=request.mode,
            health=replayed_health,
            decision=rebuilt,
            stages=replayed_stages,
            operational_warnings=replayed_warnings,
        )
        if (
            canonical_model_bytes(regenerated_report) != file_bytes["report.json"]
            or render_daily_report_markdown(regenerated_report) != file_bytes["report.md"]
        ):
            raise DailyOperationsError("replayed report bytes differ from the immutable report")
        _require_replayed_ids(loaded, rebuilt)
    except DailyOperationsError:
        raise
    except (OSError, TypeError, ValueError) as error:
        raise DailyOperationsError(
            "daily bundle could not reproduce the factory P3-to-P8 closure"
        ) from error
    return _create_replayed_daily_decision(
        loaded=loaded,
        decision=rebuilt,
        operations_version=settings.operations.policy_version,
    )


def _require_replayed_ids(
    loaded: LoadedDailyDecisionSnapshot,
    rebuilt: RulesOnlyDailyDecision,
) -> None:
    manifest = loaded.manifest
    if (
        rebuilt.decision_inputs.snapshot.snapshot_id != manifest.decision_input_snapshot_id
        or rebuilt.market_sector.baseline_id != manifest.market_sector_baseline_id
        or rebuilt.stock_discovery.baseline_id != manifest.stock_discovery_baseline_id
        or rebuilt.risk.risk_id != manifest.portfolio_risk_id
        or rebuilt.portfolio.decision_id != manifest.portfolio_decision_id
    ):
        raise DailyOperationsError("replayed P3/P4/P5/risk/P8 identities differ from the manifest")


def _validate_operational_freshness(
    request: DailyRunRequest,
    *,
    settings: ProjectSettings,
) -> None:
    if request.mode is DailyRunMode.LIVE_PAPER:
        local_decision_time = request.decision_time.astimezone(ZoneInfo(settings.app.timezone))
        if (
            local_decision_time.strftime("%H:%M") != settings.app.decision_time
            or local_decision_time.second != 0
            or local_decision_time.microsecond != 0
        ):
            raise _OperationalInputError(
                DailyStage.PORTFOLIO_AND_POLICY,
                FailureCategory.INVALID_REQUEST,
                "LIVE_PAPER decision_time must equal the configured cutoff exactly",
            )
    ledger_age = request.decision_time - request.portfolio.imported_at
    if ledger_age > timedelta(minutes=settings.operations.staleness.maximum_ledger_age_minutes):
        raise _OperationalInputError(
            DailyStage.PREMARKET_CONTEXT_AND_LEDGER,
            FailureCategory.CRITICAL_INPUT,
            "portfolio ledger exceeds the premarket age budget",
        )


def _validate_live_runtime(
    request: DailyRunRequest,
    *,
    settings: ProjectSettings,
    started_at: datetime,
) -> None:
    """Bind a new LIVE_PAPER attempt to its declared Shanghai operating cycle."""

    if request.mode is not DailyRunMode.LIVE_PAPER:
        return
    local_started_at = started_at.astimezone(ZoneInfo(settings.operations.timezone))
    if request.operating_date is None or local_started_at.date() != request.operating_date:
        raise DailyOperationsError(
            "new LIVE_PAPER run is outside its declared Shanghai operating date"
        )
    policy_window = next(
        window
        for window in settings.operations.stage_windows
        if window.stage == DailyStage.PORTFOLIO_AND_POLICY.value
    )
    start_clock = time.fromisoformat(policy_window.start_local)
    end_clock = time.fromisoformat(policy_window.end_local)
    attempted_clock = local_started_at.timetz().replace(tzinfo=None)
    if not start_clock <= attempted_clock < end_clock:
        raise DailyOperationsError(
            "new LIVE_PAPER run must start inside the configured policy window"
        )


def _load_and_validate_current_inputs(
    request: DailyRunRequest,
    *,
    layout: LakeLayout,
    settings: ProjectSettings,
) -> tuple[LoadedDecisionInputSnapshot, int]:
    try:
        loaded = load_decision_input_snapshot(
            layout,
            request.decision_snapshot_reference,
        )
    except (OSError, TypeError, ValueError) as error:
        raise _OperationalInputError(
            DailyStage.NORMALIZE_AND_VALIDATE,
            FailureCategory.INTEGRITY,
            "pinned P3 decision inputs failed hash-first replay",
        ) from error
    try:
        age_sessions = _derive_core_input_age_sessions(
            request,
            layout=layout,
            loaded=loaded,
        )
    except _OperationalInputError:
        raise
    except (OSError, TypeError, ValueError) as error:
        raise _OperationalInputError(
            DailyStage.NORMALIZE_AND_VALIDATE,
            FailureCategory.INTEGRITY,
            "core input age could not be derived from pinned evidence",
        ) from error

    _validate_derived_core_input_state(
        request,
        age_sessions=age_sessions,
        settings=settings,
    )
    return loaded, age_sessions


def _validate_derived_core_input_state(
    request: DailyRunRequest,
    *,
    age_sessions: int,
    settings: ProjectSettings,
) -> None:
    if type(age_sessions) is not int or age_sessions < 0:
        raise TypeError("age_sessions must be a non-negative strict integer")
    canonical_budget = settings.operations.staleness.maximum_canonical_data_age_sessions
    fallback_budget = settings.operations.staleness.maximum_fallback_data_age_sessions
    if age_sessions > fallback_budget:
        raise _OperationalInputError(
            DailyStage.NORMALIZE_AND_VALIDATE,
            FailureCategory.CRITICAL_INPUT,
            "core input exceeds the configured fallback session-age budget",
        )
    if age_sessions > canonical_budget:
        if request.core_input_state is not CoreInputState.STALE_ACCEPTED:
            raise _OperationalInputError(
                DailyStage.NORMALIZE_AND_VALIDATE,
                FailureCategory.CRITICAL_INPUT,
                "non-current core input was not explicitly accepted as stale",
            )
    elif request.core_input_state is not CoreInputState.CURRENT:
        raise _OperationalInputError(
            DailyStage.NORMALIZE_AND_VALIDATE,
            FailureCategory.INVALID_REQUEST,
            "STALE_ACCEPTED conflicts with the derived canonical session age",
        )


def _derive_core_input_age_sessions(
    request: DailyRunRequest,
    *,
    layout: LakeLayout,
    loaded: LoadedDecisionInputSnapshot,
) -> int:
    freshness_datasets = (
        DatasetName.DAILY_BAR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.ADJUSTMENT_FACTOR,
    )
    projections = {item.dataset: item for item in loaded.replay.projections}
    latest_dates: list[date] = []
    for dataset in freshness_datasets:
        projection = projections.get(dataset)
        if projection is None or not isinstance(projection.rows, pa.Table):
            raise ValueError(f"{dataset.value} has no trusted market projection")
        values = tuple(projection.rows.column("trade_date").to_pylist())
        if not values or any(type(value) is not date for value in values):
            raise ValueError(f"{dataset.value} has no canonical trade dates")
        latest_dates.append(max(values))
    market_as_of = min(latest_dates)
    local_decision = request.decision_time.astimezone(ZoneInfo("Asia/Shanghai"))
    decision_date = local_decision.date()
    if market_as_of > decision_date:
        raise ValueError("market projection ends after the decision date")

    calendar_binding = next(
        item for item in loaded.snapshot.datasets if item.dataset is DatasetName.TRADING_CALENDAR
    )
    calendar = load_trading_calendar(
        layout.silver / calendar_binding.manifest_path,
        expected_manifest_sha256=calendar_binding.manifest_sha256,
    )
    covered_exchanges = loaded.snapshot.expected_universe.covered_exchanges
    if not covered_exchanges:
        raise ValueError("core age requires at least one covered exchange")
    coverage_start = min(market_as_of + timedelta(days=1), decision_date)
    validate_calendar_coverage(
        calendar,
        start_date=coverage_start,
        end_date=decision_date,
        exchanges=covered_exchanges,
    ).raise_for_errors()
    relevant_calendar = tuple(
        item
        for item in calendar
        if item.exchange in set(covered_exchanges)
        and coverage_start <= item.session_date <= decision_date
    )
    if any(
        item.pit.available_at is None or item.pit.available_at > request.decision_time
        for item in relevant_calendar
    ):
        raise ValueError("core-age calendar evidence was unavailable at decision time")

    if request.mode is DailyRunMode.LIVE_PAPER:
        current_session = {
            item.exchange: item
            for item in relevant_calendar
            if item.session_date == decision_date and item.exchange in set(covered_exchanges)
        }
        if any(
            exchange not in current_session or not current_session[exchange].is_open
            for exchange in covered_exchanges
        ):
            raise _OperationalInputError(
                DailyStage.PORTFOLIO_AND_POLICY,
                FailureCategory.INVALID_REQUEST,
                "LIVE_PAPER requires an open pinned exchange session",
            )

    ages = []
    for exchange in covered_exchanges:
        completed_sessions = 0
        for session in relevant_calendar:
            if (
                session.exchange is exchange
                and session.is_open
                and session.session_date > market_as_of
            ):
                if session.close_time is None:
                    raise ValueError("open session lacks a close time")
                close_at = datetime.combine(
                    session.session_date,
                    session.close_time,
                    tzinfo=ZoneInfo(session.timezone),
                )
                if close_at <= local_decision:
                    completed_sessions += 1
        ages.append(completed_sessions)
    return max(ages)


def _build_daily_decision(
    request: DailyRunRequest,
    *,
    layout: LakeLayout,
    settings: ProjectSettings,
    decision_inputs: LoadedDecisionInputSnapshot,
) -> RulesOnlyDailyDecision:
    return build_rules_only_daily_decision(
        layout=layout,
        settings=settings,
        decision_snapshot_reference=request.decision_snapshot_reference,
        previous_decision_snapshot_reference=(request.previous_decision_snapshot_reference),
        portfolio=request.portfolio,
        classifications=request.classifications,
        policy_overlays=request.policy_overlays,
        prior_actions=request.prior_actions,
        focus_symbols=request.focus_symbols,
        code_version=request.code_version,
        loaded_decision_inputs=decision_inputs,
    )


def _require_core_age(value: int | None) -> int:
    if type(value) is not int or value < 0:
        raise DailyOperationsError("successful daily run lacks derived core age")
    return value


def _require_reproduced_failure(
    loaded: LoadedDailyDecisionSnapshot,
    *,
    failed_stage: DailyStage,
    failure_category: FailureCategory,
    normalized_inputs_validated: bool,
) -> None:
    stages = _failure_stage_summaries(
        failed_stage=failed_stage,
        failure_category=failure_category,
        request=loaded.request,
        normalized_inputs_validated=normalized_inputs_validated,
    )
    regenerated = build_failure_report(
        run_id=loaded.manifest.run_id,
        decision_time=loaded.request.decision_time,
        mode=loaded.request.mode,
        stages=stages,
        failure_category=failure_category,
        warnings=(
            "CRITICAL_DAILY_INPUT_OR_INTEGRITY_FAILURE",
            "NO_PORTFOLIO_DECISION_PRODUCED",
        ),
    )
    file_bytes = dict(loaded.file_bytes)
    if (
        canonical_model_bytes(regenerated) != file_bytes["report.json"]
        or render_daily_report_markdown(regenerated) != file_bytes["report.md"]
    ):
        raise DailyOperationsError(
            "stored RED report does not match its reproduced failure semantics"
        )


def _operational_health(
    request: DailyRunRequest,
    *,
    decision: RulesOnlyDailyDecision,
    core_age_sessions: int,
) -> tuple[OperationalHealth, tuple[str, ...]]:
    warnings: set[str] = {
        f"CORE_INPUT_AGE_SESSIONS_{core_age_sessions}",
        "P7_OUTPUT_EXCLUDED_FROM_POLICY",
        "P7_STAGE_NOT_EXECUTED",
    }
    if request.previous_decision_snapshot_reference is None:
        warnings.add("P4_HYSTERESIS_RESET_NO_PREVIOUS_SNAPSHOT")
    if request.mode is DailyRunMode.LIVE_PAPER:
        warnings.add("LIVE_INGEST_NOT_IMPLEMENTED_USING_PINNED_P3")
    if request.core_input_state is CoreInputState.STALE_ACCEPTED:
        warnings.add("STALE_ACCEPTED_CORE_INPUT")
        health = OperationalHealth.ORANGE
    else:
        health = OperationalHealth.AMBER
    warnings.add(f"OPTIONAL_MODEL_STATE_{request.optional_model_state.value}_STATUS_ONLY")
    if not request.classifications:
        warnings.add("CLASSIFICATIONS_ABSENT_FAIL_CLOSED")
    if not request.policy_overlays:
        warnings.add("POLICY_OVERLAYS_ABSENT_NO_ENTRY_CONFIRMATION")
    if any(
        "MISSING_CLASSIFICATION" in {blocker.value for blocker in item.blockers}
        for item in decision.portfolio.actions
    ):
        warnings.add("CLASSIFICATIONS_INCOMPLETE_FAIL_CLOSED")
    return health, tuple(sorted(warnings))


def _success_stage_summaries(
    request: DailyRunRequest,
    *,
    decision: RulesOnlyDailyDecision,
    core_age_sessions: int,
) -> tuple[DailyStageSummary, ...]:
    del decision
    eod_warnings = {"PINNED_P3_NO_INGEST_ATTEMPT"}
    if request.mode is DailyRunMode.LIVE_PAPER:
        eod_warnings.add("LIVE_INGEST_NOT_IMPLEMENTED_USING_PINNED_P3")
    if request.core_input_state is CoreInputState.STALE_ACCEPTED:
        eod_warnings.add("STALE_ACCEPTED_CORE_INPUT")
    eod_warnings.add(f"CORE_INPUT_AGE_SESSIONS_{core_age_sessions}")
    build_warnings = (
        ("P4_HYSTERESIS_RESET_NO_PREVIOUS_SNAPSHOT",)
        if request.previous_decision_snapshot_reference is None
        else ()
    )
    build_status = StageStatus.DEGRADED if build_warnings else StageStatus.SUCCESS
    model_status, model_attempts, model_warnings = _model_stage(request)
    context_warnings: set[str] = set()
    if not request.classifications:
        context_warnings.add("CLASSIFICATIONS_ABSENT_FAIL_CLOSED")
    if not request.policy_overlays:
        context_warnings.add("POLICY_OVERLAYS_ABSENT_NO_ENTRY_CONFIRMATION")
    context_status = StageStatus.DEGRADED if context_warnings else StageStatus.SUCCESS
    return (
        _stage(
            DailyStage.EOD_INGEST,
            StageStatus.DEFERRED,
            attempts=0,
            warnings=eod_warnings,
        ),
        _stage(
            DailyStage.NORMALIZE_AND_VALIDATE,
            StageStatus.DEGRADED,
            warnings=("PINNED_P3_REPLAY_VALIDATION_ONLY",),
        ),
        _stage(DailyStage.BUILD_FEATURES, build_status, warnings=build_warnings),
        _stage(
            DailyStage.TRAIN_OR_SCORE,
            model_status,
            attempts=model_attempts,
            warnings=model_warnings,
        ),
        _stage(
            DailyStage.PREMARKET_CONTEXT_AND_LEDGER,
            context_status,
            warnings=context_warnings,
        ),
        _stage(DailyStage.PORTFOLIO_AND_POLICY, StageStatus.SUCCESS),
        _stage(DailyStage.PUBLISH_REPORT, StageStatus.SUCCESS),
        _stage(
            DailyStage.DECISION_REVIEW,
            StageStatus.DEFERRED,
            attempts=0,
            warnings=(P6_REVIEW_STATUS,),
        ),
    )


def _failure_stage_summaries(
    *,
    failed_stage: DailyStage,
    failure_category: FailureCategory,
    request: DailyRunRequest,
    normalized_inputs_validated: bool,
) -> tuple[DailyStageSummary, ...]:
    if type(normalized_inputs_validated) is not bool:
        raise TypeError("normalized_inputs_validated must be a strict boolean")
    if failed_stage in {
        DailyStage.EOD_INGEST,
        DailyStage.PUBLISH_REPORT,
        DailyStage.DECISION_REVIEW,
    }:
        raise ValueError("P9 v1 failure must occur after deferred EOD and before publication")
    if normalized_inputs_validated and failed_stage is DailyStage.NORMALIZE_AND_VALIDATE:
        raise ValueError("a validated normalize stage cannot also be the failed stage")
    if not normalized_inputs_validated and failed_stage is DailyStage.BUILD_FEATURES:
        raise ValueError("BUILD_FEATURES cannot be attempted before P3 normalization")
    if failure_category is FailureCategory.NONE:
        raise ValueError("failure stage requires a concrete failure category")
    values: list[DailyStageSummary] = []
    failed_seen = False
    for stage in DailyStage:
        if stage is DailyStage.EOD_INGEST:
            eod_warnings = {"PINNED_P3_NO_INGEST_ATTEMPT"}
            if request.mode is DailyRunMode.LIVE_PAPER:
                eod_warnings.add("LIVE_INGEST_NOT_IMPLEMENTED_USING_PINNED_P3")
            values.append(
                _stage(
                    stage,
                    StageStatus.DEFERRED,
                    attempts=0,
                    warnings=eod_warnings,
                )
            )
            continue
        if stage is DailyStage.PUBLISH_REPORT:
            values.append(_stage(stage, StageStatus.SUCCESS))
            continue
        if stage is DailyStage.DECISION_REVIEW:
            values.append(
                _stage(
                    stage,
                    StageStatus.DEFERRED,
                    attempts=0,
                    warnings=(P6_REVIEW_STATUS,),
                )
            )
            continue
        if stage is failed_stage:
            failed_seen = True
            values.append(
                _stage(
                    stage,
                    StageStatus.FAILED,
                    failure_category=failure_category,
                    warnings=("CRITICAL_STAGE_FAILED",),
                )
            )
        elif failed_seen:
            values.append(
                _stage(
                    stage,
                    StageStatus.BLOCKED,
                    attempts=0,
                    failure_category=failure_category,
                    warnings=("BLOCKED_BY_CRITICAL_UPSTREAM",),
                )
            )
        elif stage is DailyStage.NORMALIZE_AND_VALIDATE and normalized_inputs_validated:
            values.append(
                _stage(
                    stage,
                    StageStatus.DEGRADED,
                    warnings=("PINNED_P3_REPLAY_VALIDATION_ONLY",),
                )
            )
        else:
            values.append(
                _stage(
                    stage,
                    StageStatus.DEFERRED,
                    attempts=0,
                    warnings=("NOT_ATTEMPTED_BEFORE_TERMINAL_FAILURE",),
                )
            )
    return tuple(values)


def _model_stage(
    request: DailyRunRequest,
) -> tuple[StageStatus, int, tuple[str, ...]]:
    state = request.optional_model_state
    if state is OptionalModelState.DISABLED:
        return StageStatus.DISABLED, 0, ("OPTIONAL_MODEL_DISABLED",)
    return (
        StageStatus.DISABLED,
        0,
        (
            f"OPTIONAL_MODEL_STATE_{state.value}_STATUS_ONLY",
            "P7_STAGE_NOT_EXECUTED",
        ),
    )


def _stage(
    stage: DailyStage,
    status: StageStatus,
    *,
    attempts: int = 1,
    failure_category: FailureCategory = FailureCategory.NONE,
    warnings: tuple[str, ...] | set[str] = (),
) -> DailyStageSummary:
    return DailyStageSummary(
        stage=stage,
        status=status,
        attempt_count=attempts,
        failure_category=failure_category,
        warnings=tuple(sorted(warnings)),
    )


def _revalidated_settings(settings: ProjectSettings) -> ProjectSettings:
    try:
        return ProjectSettings.model_validate(
            settings.model_dump(mode="python", by_alias=True, warnings=False)
        )
    except (TypeError, ValueError) as error:
        raise DailyOperationsError("project settings failed deep revalidation") from error


def _clock_value(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise DailyOperationsError("clock must return a timezone-aware datetime")
    return value.astimezone(UTC)


def _utc_now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "DailyOperationsError",
    "DailyRunExecution",
    "ReplayedDailyDecision",
    "replay_daily_decision_snapshot",
    "run_daily",
]
