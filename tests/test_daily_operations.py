from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from ashare_decision_engine.backtest.contracts import PortfolioState
from ashare_decision_engine.config import (
    ProjectSettings,
    load_settings,
    settings_sha256,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Board
from ashare_decision_engine.decision.daily_pipeline import (
    RulesOnlyDailyDecision,
    build_rules_only_daily_decision,
)
from ashare_decision_engine.decision.portfolio import (
    CashLedgerAttestation,
    DesiredAction,
    EntryConfirmation,
    FactorExposure,
    NetAssetValueObservation,
    PortfolioLedgerSnapshot,
    PortfolioSourceKind,
    PriorActionState,
    SecurityPolicyOverlay,
    SecurityRiskClassification,
    ThesisState,
    build_portfolio_ledger_snapshot,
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
from ashare_decision_engine.orchestration.daily import (
    DailyOperationsError,
    DailyRunExecution,
    ReplayedDailyDecision,
    _derive_core_input_age_sessions,
    _operational_health,
    _revalidated_settings,
    _success_stage_summaries,
    _validate_derived_core_input_state,
    _validate_live_runtime,
    replay_daily_decision_snapshot,
    run_daily,
)
from ashare_decision_engine.orchestration.daily import (
    _failure_stage_summaries as _runtime_failure_stage_summaries,
)
from ashare_decision_engine.orchestration.retry import (
    StageOperationError,
    run_with_bounded_retry,
)
from ashare_decision_engine.reporting.daily import (
    P6_REVIEW_STATUS,
    DailyDecisionReport,
    DailyLineageSummary,
    build_failure_report,
)
from ashare_decision_engine.storage.daily_decision import (
    DailyDecisionIntegrityError,
    DailyDecisionSnapshotManifest,
    _require_loaded_links,
    load_daily_decision_snapshot,
    publish_daily_decision_snapshot,
)
from ashare_decision_engine.storage.daily_registry import (
    DailyRegistryConflictError,
    register_daily_decision_snapshot,
)
from ashare_decision_engine.storage.decision_snapshot import (
    write_decision_input_snapshot,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from test_decision_snapshot_storage import (
    _build_snapshot,
    _layout,
    _publish_real_input_closure,
)
from test_market_sector_baseline import (
    MARKET_END,
    MARKET_START,
    ROOT,
    SYMBOLS,
    _market_rows,
    _membership_records,
    _security_records,
    _taxonomy_nodes,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")

# These historical regression fixtures intentionally exercise the offline legacy
# backend. Production run_daily no longer creates SQLite when state is missing.
_run_daily = run_daily


def run_daily(*args, **kwargs):
    from ashare_decision_engine.storage.catalog import (
        connect_legacy_state_database,
        initialize_state_database,
    )
    layout = kwargs['layout']
    if not layout.state_db.exists():
        connection = connect_legacy_state_database(layout.state_db)
        initialize_state_database(connection)
        connection.close()
    return _run_daily(*args, **kwargs)


@dataclass(frozen=True, slots=True)
class _DailyCase:
    layout: LakeLayout
    settings: ProjectSettings
    request: DailyRunRequest


@pytest.fixture(scope="module")
def daily_case(tmp_path_factory: pytest.TempPathFactory) -> _DailyCase:
    layout = _layout(tmp_path_factory.mktemp("daily-operations-real"))
    sources, universe_reference = _publish_real_input_closure(
        layout,
        security_records=_security_records(),
        taxonomy_nodes=_taxonomy_nodes(),
        membership_records=_membership_records(),
        market_rows=_market_rows(),
        market_start_date=MARKET_START,
        market_end_date=MARKET_END,
    )
    snapshot = _build_snapshot(
        layout,
        sources,
        universe_reference,
        market_start_date=MARKET_START,
        market_end_date=MARKET_END,
    )
    published = write_decision_input_snapshot(layout, snapshot)
    settings = load_settings(ROOT / "configs/default.yaml")
    settings = settings.model_copy(
        update={
            "universe": settings.universe.model_copy(
                update={"minimum_median_amount_cny_20_observations": 0}
            ),
            "sector_rotation": settings.sector_rotation.model_copy(
                update={
                    "minimums": settings.sector_rotation.minimums.model_copy(
                        update={"sector_constituents": 2}
                    )
                }
            ),
        }
    )
    ledger = _cash_only_ledger(
        decision_time=snapshot.decision_time,
        as_of_date=MARKET_END,
    )
    request = DailyRunRequest(
        mode=DailyRunMode.HISTORICAL_DRY_RUN,
        decision_time=snapshot.decision_time,
        code_version="git.daily-operations-test",
        decision_snapshot_reference=published.reference,
        portfolio=ledger,
        classifications=(),
        policy_overlays=(),
        prior_actions=(),
        focus_symbols=SYMBOLS,
        core_input_state=CoreInputState.CURRENT,
        optional_model_state=OptionalModelState.DISABLED,
    )
    return _DailyCase(layout=layout, settings=settings, request=request)


@pytest.fixture(scope="module")
def rules_decision(daily_case: _DailyCase) -> RulesOnlyDailyDecision:
    request = daily_case.request
    return build_rules_only_daily_decision(
        layout=daily_case.layout,
        settings=daily_case.settings,
        decision_snapshot_reference=request.decision_snapshot_reference,
        portfolio=request.portfolio,
        classifications=request.classifications,
        policy_overlays=request.policy_overlays,
        prior_actions=request.prior_actions,
        focus_symbols=request.focus_symbols,
        code_version=request.code_version,
    )


@pytest.fixture(scope="module")
def daily_execution(daily_case: _DailyCase) -> DailyRunExecution:
    start = datetime(2026, 9, 6, 1, tzinfo=UTC)
    return run_daily(
        daily_case.request,
        layout=daily_case.layout,
        settings=daily_case.settings,
        clock=_clock(start, start + timedelta(seconds=5)),
    )


def test_read_only_api_serves_completed_snapshot(
    daily_case: _DailyCase, daily_execution: DailyRunExecution, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from ashare_decision_engine.interfaces.api import create_app

    loaded = daily_execution.replayed.loaded
    assert loaded.report.operational_health != OperationalHealth.RED
    before = daily_case.layout.state_db.read_bytes()

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("GET must not recalculate a decision")

    monkeypatch.setattr("ashare_decision_engine.orchestration.daily.run_daily", forbidden)
    monkeypatch.setattr("ashare_decision_engine.orchestration.daily.replay_daily_decision_snapshot", forbidden)
    monkeypatch.setattr("ashare_decision_engine.decision.daily_pipeline.build_rules_only_daily_decision", forbidden)
    with TestClient(create_app(daily_case.layout), base_url="http://localhost") as client:
        response = client.get("/api/runs/" + loaded.manifest.run_id)
        assert response.status_code == 200
        assert response.json()["report"] == loaded.report.model_dump(mode="json")
        assert response.json()["execution_authorized"] is False
        history = client.get("/api/runs?limit=1").json()
        assert history["items"][0]["report"]["run_id"] == loaded.manifest.run_id
        assert client.get("/api/runs?offset=1").json()["items"] == []
    assert daily_case.layout.state_db.read_bytes() == before


def _sha(label: str) -> str:
    from hashlib import sha256

    return sha256(label.encode("utf-8")).hexdigest()


def _cash_only_ledger(
    *,
    decision_time: datetime,
    as_of_date: date,
) -> PortfolioLedgerSnapshot:
    state_time = datetime.combine(as_of_date, time(15), tzinfo=SHANGHAI)
    available_at = datetime.combine(as_of_date, time(15, 5), tzinfo=SHANGHAI)
    cash = Decimal("100000")
    state = PortfolioState(
        state_as_of=state_time,
        cash_cny=cash,
        inventory_lots=(),
        valuation_marks=(),
    )
    history = tuple(
        [
            NetAssetValueObservation(
                session_date=as_of_date - timedelta(days=days_ago),
                nav_cny=cash,
                net_external_flow_cny=Decimal(0),
                flow_adjusted_nav=cash,
                available_at=datetime.combine(
                    as_of_date - timedelta(days=days_ago),
                    time(15, 5),
                    tzinfo=SHANGHAI,
                ),
            )
            for days_ago in range(90, 0, -1)
        ]
        + [
            NetAssetValueObservation(
                session_date=as_of_date,
                nav_cny=cash,
                net_external_flow_cny=Decimal(0),
                flow_adjusted_nav=cash,
                available_at=available_at,
            )
        ]
    )
    return build_portfolio_ledger_snapshot(
        portfolio_id="daily-paper-portfolio.v1",
        source_kind=PortfolioSourceKind.MANUAL_ATTESTED,
        decision_time=decision_time,
        imported_at=decision_time - timedelta(minutes=10),
        state=state,
        cash_ledger=CashLedgerAttestation(
            entry_count=1,
            balance_cny=cash,
            latest_effective_at=state_time,
            source_reference="fixture://daily/cash-ledger",
            source_content_sha256=_sha("daily-cash-ledger"),
        ),
        nav_history=history,
        nav_history_complete=True,
        realized_pnl_cny=Decimal(0),
        recent_gross_turnover=Decimal(0),
        quality_status=QualityStatus.GREEN,
        source_reference="fixture://daily/portfolio",
        source_content_sha256=_sha("daily-portfolio"),
        warnings=("MANUAL_PORTFOLIO_STATE_ATTESTED",),
    )


def _clock(*values: datetime):
    iterator = iter(values)
    return lambda: next(iterator)


def _failure_stage_summaries(
    failed_stage: DailyStage = DailyStage.NORMALIZE_AND_VALIDATE,
    failure_category: FailureCategory = FailureCategory.INTEGRITY,
) -> tuple[DailyStageSummary, ...]:
    summaries: list[DailyStageSummary] = []
    failed_seen = False
    for stage in DailyStage:
        if stage is DailyStage.EOD_INGEST:
            summaries.append(
                DailyStageSummary(
                    stage=stage,
                    status=StageStatus.DEFERRED,
                    attempt_count=0,
                    warnings=("PINNED_P3_NO_INGEST_ATTEMPT",),
                )
            )
        elif stage is DailyStage.PUBLISH_REPORT:
            summaries.append(
                DailyStageSummary(
                    stage=stage,
                    status=StageStatus.SUCCESS,
                    attempt_count=1,
                )
            )
        elif stage is DailyStage.DECISION_REVIEW:
            summaries.append(
                DailyStageSummary(
                    stage=stage,
                    status=StageStatus.DEFERRED,
                    attempt_count=0,
                    warnings=(P6_REVIEW_STATUS,),
                )
            )
        elif stage is failed_stage:
            failed_seen = True
            summaries.append(
                DailyStageSummary(
                    stage=stage,
                    status=StageStatus.FAILED,
                    attempt_count=1,
                    failure_category=failure_category,
                    warnings=("CRITICAL_STAGE_FAILED",),
                )
            )
        elif failed_seen:
            summaries.append(
                DailyStageSummary(
                    stage=stage,
                    status=StageStatus.BLOCKED,
                    attempt_count=0,
                    failure_category=failure_category,
                    warnings=("BLOCKED_BY_CRITICAL_UPSTREAM",),
                )
            )
        else:
            summaries.append(
                DailyStageSummary(
                    stage=stage,
                    status=StageStatus.DEFERRED,
                    attempt_count=0,
                    warnings=("NOT_ATTEMPTED_BEFORE_TERMINAL_FAILURE",),
                )
            )
    return tuple(summaries)


def test_daily_request_is_strict_canonical_and_content_addressed(
    daily_case: _DailyCase,
) -> None:
    request = daily_case.request
    payload = canonical_model_bytes(request)
    roundtrip = DailyRunRequest.model_validate_json(payload, strict=True)

    assert roundtrip == request
    assert roundtrip.request_sha256 == request.request_sha256
    assert daily_run_id(request, config_sha256="a" * 64) == daily_run_id(
        roundtrip,
        config_sha256="a" * 64,
    )
    with pytest.raises(ValidationError, match="focus_symbols"):
        DailyRunRequest.model_validate(
            {
                **request.model_dump(mode="python"),
                "focus_symbols": tuple(reversed(request.focus_symbols)),
            },
            strict=True,
        )
    with pytest.raises(ValidationError, match="operating_date"):
        DailyRunRequest.model_validate(
            {
                **request.model_dump(mode="python"),
                "operating_date": request.decision_time.astimezone(SHANGHAI).date(),
            },
            strict=True,
        )


def test_daily_stage_summary_failure_category_matches_terminal_semantics() -> None:
    with pytest.raises(ValidationError, match="less than or equal to 1"):
        DailyStageSummary(
            stage=DailyStage.BUILD_FEATURES,
            status=StageStatus.SUCCESS,
            attempt_count=2,
        )
    with pytest.raises(ValidationError, match="unexecuted stage"):
        DailyStageSummary(
            stage=DailyStage.TRAIN_OR_SCORE,
            status=StageStatus.DISABLED,
            attempt_count=1,
        )

    for category in (FailureCategory.NONE, FailureCategory.UPSTREAM_TRANSIENT):
        summary = DailyStageSummary(
            stage=DailyStage.TRAIN_OR_SCORE,
            status=StageStatus.DEGRADED,
            attempt_count=1,
            failure_category=category,
        )
        assert summary.failure_category is category

    for status, attempt_count in (
        (StageStatus.FAILED, 1),
        (StageStatus.BLOCKED, 0),
    ):
        with pytest.raises(ValidationError, match="requires a failure category"):
            DailyStageSummary(
                stage=DailyStage.TRAIN_OR_SCORE,
                status=status,
                attempt_count=attempt_count,
                failure_category=FailureCategory.NONE,
            )

    for status, attempt_count in (
        (StageStatus.SUCCESS, 1),
        (StageStatus.DISABLED, 0),
        (StageStatus.DEFERRED, 0),
    ):
        with pytest.raises(ValidationError, match="cannot declare a failure category"):
            DailyStageSummary(
                stage=DailyStage.TRAIN_OR_SCORE,
                status=status,
                attempt_count=attempt_count,
                failure_category=FailureCategory.UPSTREAM_TRANSIENT,
            )


def test_daily_report_requires_closed_stage_journal_and_atomic_summaries() -> None:
    report = build_failure_report(
        run_id="a" * 64,
        decision_time=datetime(2026, 9, 6, 1, tzinfo=UTC),
        mode=DailyRunMode.HISTORICAL_DRY_RUN,
        stages=_failure_stage_summaries(),
        failure_category=FailureCategory.INTEGRITY,
        warnings=("SYNTHETIC_FAILURE",),
    )
    report_payload = report.model_dump(mode="python")
    reordered = (
        report.stages[1],
        report.stages[0],
        *report.stages[2:],
    )
    for invalid_stages in (report.stages[:-1], reordered):
        with pytest.raises(ValidationError, match="every stage exactly once in P9 order"):
            DailyDecisionReport.model_validate(
                {**report_payload, "stages": invalid_stages},
                strict=True,
            )

    invalid_eod = (
        DailyStageSummary(
            stage=DailyStage.EOD_INGEST,
            status=StageStatus.SUCCESS,
            attempt_count=1,
        ),
        *report.stages[1:],
    )
    with pytest.raises(ValidationError, match="EOD ingestion to be deferred"):
        DailyDecisionReport.model_validate(
            {**report_payload, "stages": invalid_eod},
            strict=True,
        )

    invalid_causality = list(report.stages)
    invalid_causality[2] = DailyStageSummary(
        stage=DailyStage.BUILD_FEATURES,
        status=StageStatus.SUCCESS,
        attempt_count=1,
    )
    with pytest.raises(ValidationError, match="downstream business stage"):
        DailyDecisionReport.model_validate(
            {**report_payload, "stages": tuple(invalid_causality)},
            strict=True,
        )

    wrong_downstream_category = list(report.stages)
    wrong_downstream_category[2] = DailyStageSummary(
        stage=DailyStage.BUILD_FEATURES,
        status=StageStatus.BLOCKED,
        attempt_count=0,
        failure_category=FailureCategory.CRITICAL_INPUT,
        warnings=("BLOCKED_BY_CRITICAL_UPSTREAM",),
    )
    with pytest.raises(ValidationError, match="actual failure category"):
        DailyDecisionReport.model_validate(
            {**report_payload, "stages": tuple(wrong_downstream_category)},
            strict=True,
        )

    partial_lineage = DailyLineageSummary(
        decision_input_snapshot_id="1" * 64,
        market_sector_baseline_id="2" * 64,
        stock_discovery_baseline_id="3" * 64,
        portfolio_risk_id="4" * 64,
        portfolio_snapshot_id="5" * 64,
        portfolio_decision_id="6" * 64,
    )
    with pytest.raises(ValidationError, match="no fabricated decision"):
        DailyDecisionReport.model_validate(
            {**report_payload, "lineage": partial_lineage},
            strict=True,
        )


def test_daily_request_canonical_json_restores_all_nonempty_p8_inputs(
    daily_case: _DailyCase,
    tmp_path: Path,
) -> None:
    request = daily_case.request
    symbol = request.focus_symbols[0]
    available_at = request.decision_time - timedelta(hours=1)
    classification = SecurityRiskClassification(
        symbol=symbol,
        issuer_id=f"ISSUER-{symbol}",
        industry_code="801010",
        industry_name="AGRICULTURE",
        board=Board.MAIN,
        style_bucket="LARGE-CAP",
        factor_exposures=(FactorExposure(factor="MARKET-BETA", exposure=Decimal("1.25")),),
        effective_from=date(2020, 1, 1),
        effective_to=None,
        available_at=available_at,
        quality_status=QualityStatus.GREEN,
        source_reference=f"fixture://classification/{symbol}",
        source_content_sha256=_sha(f"classification:{symbol}"),
    )
    overlay = SecurityPolicyOverlay(
        symbol=symbol,
        entry_confirmation=EntryConfirmation.CONFIRMED,
        thesis_state=ThesisState.INTACT,
        invalidation_conditions=(),
        available_at=available_at,
        quality_status=QualityStatus.GREEN,
        source_reference=f"fixture://overlay/{symbol}",
        source_content_sha256=_sha(f"overlay:{symbol}"),
    )
    prior = PriorActionState(
        portfolio_id=request.portfolio.portfolio_id,
        prior_decision_id=_sha("prior-decision"),
        policy_version="portfolio-policy.v1",
        decision_time=request.decision_time - timedelta(days=1),
        symbol=symbol,
        action=DesiredAction.WATCH,
    )
    enriched = DailyRunRequest.model_validate(
        {
            **request.model_dump(mode="python"),
            "classifications": (classification,),
            "policy_overlays": (overlay,),
            "prior_actions": (prior,),
        },
        strict=True,
    )
    payload = canonical_model_bytes(enriched)
    restored = DailyRunRequest.model_validate_json(payload, strict=True)

    assert restored == enriched
    assert isinstance(restored.portfolio.state.cash_cny, Decimal)
    assert isinstance(restored.classifications[0].factor_exposures[0].exposure, Decimal)
    assert restored.classifications[0].board is Board.MAIN
    assert restored.policy_overlays[0].entry_confirmation is EntryConfirmation.CONFIRMED
    assert restored.prior_actions[0].action is DesiredAction.WATCH
    with pytest.raises(ValidationError, match="explicit Decimal"):
        DailyRunRequest.model_validate(
            enriched.model_dump(mode="json"),
            strict=True,
        )

    noncanonical = json.loads(payload)
    noncanonical["portfolio"]["state"]["cash_cny"] = 100000
    with pytest.raises(ValidationError, match="decimal"):
        DailyRunRequest.model_validate_json(
            json.dumps(noncanonical),
            strict=True,
        )

    layout = _layout(tmp_path)
    layout.ensure()
    config_sha256 = "b" * 64
    report = build_failure_report(
        run_id=daily_run_id(enriched, config_sha256=config_sha256),
        decision_time=enriched.decision_time,
        mode=enriched.mode,
        stages=_failure_stage_summaries(),
        failure_category=FailureCategory.INTEGRITY,
        warnings=("SYNTHETIC_FAILURE",),
    )
    published = publish_daily_decision_snapshot(
        layout=layout,
        request=enriched,
        report=report,
        config_sha256=config_sha256,
        decision=None,
    )
    manifest_payload = published.manifest.model_dump(mode="python")
    reordered_manifest_stages = (
        published.manifest.stages[1],
        published.manifest.stages[0],
        *published.manifest.stages[2:],
    )
    for invalid_stages in (
        published.manifest.stages[:-1],
        reordered_manifest_stages,
    ):
        with pytest.raises(ValidationError, match="every stage exactly once in P9 order"):
            DailyDecisionSnapshotManifest.model_validate(
                {**manifest_payload, "stages": invalid_stages},
                strict=True,
            )
    invalid_manifest_eod = (
        DailyStageSummary(
            stage=DailyStage.EOD_INGEST,
            status=StageStatus.SUCCESS,
            attempt_count=1,
        ),
        *published.manifest.stages[1:],
    )
    with pytest.raises(ValidationError, match="EOD ingestion to be deferred"):
        DailyDecisionSnapshotManifest.model_validate(
            {**manifest_payload, "stages": invalid_manifest_eod},
            strict=True,
        )
    loaded = load_daily_decision_snapshot(layout, published.reference)
    assert loaded.request == enriched
    assert loaded.report == report
    assert loaded.manifest == published.manifest


def test_public_pipeline_rebuilds_factory_closure_and_fails_closed(
    daily_case: _DailyCase,
    rules_decision: RulesOnlyDailyDecision,
) -> None:
    rules_decision.require_integrity(daily_case.layout)
    assert len(rules_decision.portfolio.decision_id) == 64
    assert len(rules_decision.risk.risk_id) == 64
    assert all(item.actionable is False for item in rules_decision.portfolio.actions)
    assert all(item.execution_authorized is False for item in rules_decision.portfolio.actions)
    assert not any(item.desired_action.value == "ADD" for item in rules_decision.portfolio.actions)


def test_core_age_is_calendar_derived_and_state_must_match(
    daily_case: _DailyCase,
    rules_decision: RulesOnlyDailyDecision,
) -> None:
    age_sessions = _derive_core_input_age_sessions(
        daily_case.request,
        layout=daily_case.layout,
        loaded=rules_decision.decision_inputs,
    )

    assert age_sessions == 1
    _validate_derived_core_input_state(
        daily_case.request,
        age_sessions=age_sessions,
        settings=daily_case.settings,
    )
    with pytest.raises(ValueError, match="conflicts with the derived"):
        _validate_derived_core_input_state(
            daily_case.request.model_copy(
                update={"core_input_state": CoreInputState.STALE_ACCEPTED}
            ),
            age_sessions=age_sessions,
            settings=daily_case.settings,
        )
    with pytest.raises(ValueError, match="not explicitly accepted"):
        _validate_derived_core_input_state(
            daily_case.request,
            age_sessions=2,
            settings=daily_case.settings,
        )
    _validate_derived_core_input_state(
        daily_case.request.model_copy(update={"core_input_state": CoreInputState.STALE_ACCEPTED}),
        age_sessions=2,
        settings=daily_case.settings,
    )


def test_declared_current_p7_state_never_claims_an_execution(
    daily_case: _DailyCase,
    rules_decision: RulesOnlyDailyDecision,
) -> None:
    request = daily_case.request.model_copy(
        update={"optional_model_state": OptionalModelState.CURRENT}
    )
    stages = _success_stage_summaries(
        request,
        decision=rules_decision,
        core_age_sessions=1,
    )
    health, warnings = _operational_health(
        request,
        decision=rules_decision,
        core_age_sessions=1,
    )
    model_stage = next(item for item in stages if item.stage is DailyStage.TRAIN_OR_SCORE)

    assert model_stage.status is StageStatus.DISABLED
    assert model_stage.attempt_count == 0
    assert health is OperationalHealth.AMBER
    assert "P7_STAGE_NOT_EXECUTED" in warnings


def test_live_paper_is_bound_to_its_operating_date_and_window(
    daily_case: _DailyCase,
) -> None:
    decision_time = datetime(2026, 9, 3, 0, 30, tzinfo=UTC)
    request = DailyRunRequest(
        **{
            **daily_case.request.model_dump(mode="python"),
            "mode": DailyRunMode.LIVE_PAPER,
            "decision_time": decision_time,
            "operating_date": date(2026, 9, 3),
            "portfolio": _cash_only_ledger(
                decision_time=decision_time,
                as_of_date=MARKET_END,
            ),
        }
    )
    assert (
        DailyRunRequest.model_validate_json(
            canonical_model_bytes(request),
            strict=True,
        )
        == request
    )

    for allowed_start in (
        datetime(2026, 9, 3, 0, 30, tzinfo=UTC),
        datetime(2026, 9, 3, 0, 35, tzinfo=UTC),
        datetime(2026, 9, 3, 0, 39, 59, 999999, tzinfo=UTC),
    ):
        _validate_live_runtime(
            request,
            settings=daily_case.settings,
            started_at=allowed_start,
        )
    for rejected_start in (
        datetime(2026, 9, 3, 0, 29, 59, 999999, tzinfo=UTC),
        datetime(2026, 9, 3, 0, 40, tzinfo=UTC),
    ):
        with pytest.raises(DailyOperationsError, match="policy window"):
            _validate_live_runtime(
                request,
                settings=daily_case.settings,
                started_at=rejected_start,
            )
    with pytest.raises(DailyOperationsError, match="operating date"):
        _validate_live_runtime(
            request,
            settings=daily_case.settings,
            started_at=datetime(2026, 9, 4, 0, 35, tzinfo=UTC),
        )
    with pytest.raises(DailyOperationsError, match="policy window"):
        _validate_live_runtime(
            request,
            settings=daily_case.settings,
            started_at=datetime(2026, 9, 3, 1, 0, tzinfo=UTC),
        )


def test_failure_stage_journal_preserves_only_real_attempts(
    daily_case: _DailyCase,
) -> None:
    stages = _runtime_failure_stage_summaries(
        failed_stage=DailyStage.BUILD_FEATURES,
        failure_category=FailureCategory.UPSTREAM_TRANSIENT,
        request=daily_case.request,
        normalized_inputs_validated=True,
    )
    stage_by_name = {item.stage: item for item in stages}

    assert (
        stage_by_name[DailyStage.EOD_INGEST].status,
        stage_by_name[DailyStage.EOD_INGEST].attempt_count,
    ) == (StageStatus.DEFERRED, 0)
    assert (
        stage_by_name[DailyStage.NORMALIZE_AND_VALIDATE].status,
        stage_by_name[DailyStage.NORMALIZE_AND_VALIDATE].attempt_count,
    ) == (StageStatus.DEGRADED, 1)
    assert (
        stage_by_name[DailyStage.BUILD_FEATURES].status,
        stage_by_name[DailyStage.BUILD_FEATURES].attempt_count,
        stage_by_name[DailyStage.BUILD_FEATURES].failure_category,
    ) == (StageStatus.FAILED, 1, FailureCategory.UPSTREAM_TRANSIENT)
    for stage in (
        DailyStage.TRAIN_OR_SCORE,
        DailyStage.PREMARKET_CONTEXT_AND_LEDGER,
        DailyStage.PORTFOLIO_AND_POLICY,
    ):
        assert (
            stage_by_name[stage].status,
            stage_by_name[stage].attempt_count,
            stage_by_name[stage].failure_category,
        ) == (StageStatus.BLOCKED, 0, FailureCategory.UPSTREAM_TRANSIENT)

    normalize_failure = _runtime_failure_stage_summaries(
        failed_stage=DailyStage.NORMALIZE_AND_VALIDATE,
        failure_category=FailureCategory.INTEGRITY,
        request=daily_case.request,
        normalized_inputs_validated=False,
    )
    assert normalize_failure[0].status is StageStatus.DEFERRED
    assert normalize_failure[0].attempt_count == 0
    assert normalize_failure[1].status is StageStatus.FAILED
    assert normalize_failure[1].attempt_count == 1
    with pytest.raises(ValueError, match="cannot be attempted before P3 normalization"):
        _runtime_failure_stage_summaries(
            failed_stage=DailyStage.BUILD_FEATURES,
            failure_category=FailureCategory.INTEGRITY,
            request=daily_case.request,
            normalized_inputs_validated=False,
        )


def test_daily_entrypoint_executes_with_the_deeply_revalidated_settings(
    daily_case: _DailyCase,
    tmp_path: Path,
) -> None:
    forged = daily_case.settings.model_copy(
        update={
            "operations": daily_case.settings.operations.model_copy(
                update={
                    "staleness": daily_case.settings.operations.staleness.model_dump(mode="python")
                }
            )
        }
    )
    validated = _revalidated_settings(forged)
    assert type(validated.operations.staleness) is type(daily_case.settings.operations.staleness)
    layout = _layout(tmp_path)
    start = datetime(2026, 9, 6, 1, tzinfo=UTC)
    result = run_daily(
        daily_case.request,
        layout=layout,
        settings=forged,
        clock=_clock(start, start + timedelta(seconds=1)),
    )

    assert result.replayed.loaded.manifest.operational_health is OperationalHealth.RED


def test_event_sidecar_replays_daily_closure_without_mutating_it(
    daily_case: _DailyCase, daily_execution: DailyRunExecution,
) -> None:
    from ashare_decision_engine.data.event_evidence import EventEvidenceRequest
    from ashare_decision_engine.orchestration.event_evidence import (
        replay_event_evidence,
        run_event_evidence,
    )

    daily_reference = daily_execution.replayed.loaded.reference
    daily_path = daily_case.layout.root / daily_reference.path
    before = daily_path.read_bytes()
    with sqlite3.connect(daily_case.layout.state_db) as connection:
        journal_before = connection.execute("SELECT COUNT(*) FROM daily_runs").fetchone()
    request = EventEvidenceRequest(
        decision_time=daily_case.request.decision_time,
        decision_snapshot=daily_case.request.decision_snapshot_reference,
        daily_snapshot=daily_reference, code_version="git.event-sidecar-test",
    )
    reference = run_event_evidence(request, layout=daily_case.layout, settings=daily_case.settings)
    report = replay_event_evidence(reference, layout=daily_case.layout, settings=daily_case.settings)
    assert report.policy_use_authorized is False
    assert all(not card.claims for card in report.cards)
    assert daily_path.read_bytes() == before
    with sqlite3.connect(daily_case.layout.state_db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM daily_runs").fetchone() == journal_before


def test_daily_run_is_immutable_idempotent_journaled_and_replayed(
    daily_case: _DailyCase,
    daily_execution: DailyRunExecution,
) -> None:
    start = datetime(2026, 9, 6, 1, tzinfo=UTC)
    end = start + timedelta(seconds=5)
    first = daily_execution
    manifest = first.replayed.loaded.manifest

    assert first.idempotent_replay is False
    assert first.published is not None and first.published.created is True
    assert manifest.operational_health is OperationalHealth.AMBER
    assert manifest.decision_readiness == "RESEARCH_ONLY_DEGRADED"
    assert manifest.actionable is False
    assert manifest.execution_authorized is False
    assert first.replayed.decision is not None
    assert first.registration is not None
    stage_by_name = {item.stage: item for item in first.replayed.loaded.report.stages}
    assert stage_by_name[DailyStage.EOD_INGEST].status is StageStatus.DEFERRED
    assert stage_by_name[DailyStage.EOD_INGEST].attempt_count == 0
    assert stage_by_name[DailyStage.TRAIN_OR_SCORE].status is StageStatus.DISABLED
    assert stage_by_name[DailyStage.TRAIN_OR_SCORE].attempt_count == 0
    assert "CORE_INPUT_AGE_SESSIONS_1" in manifest.warnings
    assert (daily_case.layout.root / first.replayed.loaded.reference.path).is_file()
    assert (
        daily_case.layout.reports / "2026" / "09" / "03" / f"{manifest.snapshot_id}.md"
    ).is_file()

    with sqlite3.connect(daily_case.layout.state_db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM daily_runs").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM daily_job_attempts").fetchone()[0] == 5

    live_request = DailyRunRequest.model_validate(
        {
            **daily_case.request.model_dump(mode="python"),
            "mode": DailyRunMode.LIVE_PAPER,
            "operating_date": daily_case.request.decision_time.astimezone(SHANGHAI).date(),
        },
        strict=True,
    )
    mismatched_manifest = manifest.model_copy(
        update={"request_sha256": live_request.request_sha256}
    )
    with pytest.raises(DailyDecisionIntegrityError, match="request differs"):
        _require_loaded_links(
            manifest=mismatched_manifest,
            request=live_request,
            report=first.replayed.loaded.report,
            decision=first.replayed.loaded.stored_decision,
        )

    with sqlite3.connect(daily_case.layout.state_db) as connection:
        with pytest.raises(TypeError, match="only be constructed by exact daily replay"):
            ReplayedDailyDecision(
                _construction_token=object(),
                loaded=first.replayed.loaded,
                decision=None,
                operations_version="forged-operations-version",
            )
        connection.execute(
            "UPDATE daily_decision_registry SET decision_id = ? WHERE run_id = ?",
            ("9" * 64, manifest.run_id),
        )
        connection.commit()
        with pytest.raises(DailyRegistryConflictError, match="decision row differs"):
            register_daily_decision_snapshot(
                connection,
                first.replayed,
                layout=daily_case.layout,
                started_at=start,
                ended_at=end,
            )
        connection.execute(
            "UPDATE daily_decision_registry SET decision_id = ? WHERE run_id = ?",
            (manifest.portfolio_decision_id, manifest.run_id),
        )
        connection.commit()
        attempts = connection.execute(
            """
            SELECT job_name, attempt_no, output_manifest_path, output_manifest_hash
            FROM daily_job_attempts ORDER BY rowid
            """
        ).fetchall()
        assert [row[0] for row in attempts] == [
            "normalize-and-validate",
            "build-features",
            "premarket-context-and-ledger",
            "portfolio-and-policy",
            "publish-report",
        ]
        assert all(row[1] == 1 for row in attempts)
        assert all(row[2] is None and row[3] is None for row in attempts[:-1])
        assert attempts[-1][2:] == (
            first.replayed.loaded.reference.path,
            first.replayed.loaded.reference.sha256,
        )
        assert connection.execute("SELECT COUNT(*) FROM daily_decision_registry").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM decision_log").fetchone()[0] == 0
        assert (
            connection.execute(
                "SELECT operations_version FROM daily_runs WHERE run_id = ?",
                (manifest.run_id,),
            ).fetchone()[0]
            == daily_case.settings.operations.policy_version
        )

    before = first.replayed.loaded.path.read_bytes()
    retry = run_daily(
        daily_case.request,
        layout=daily_case.layout,
        settings=daily_case.settings,
        clock=_clock(end + timedelta(minutes=1), end + timedelta(minutes=2)),
    )
    assert retry.idempotent_replay is True
    assert retry.published is None
    assert retry.replayed.loaded.reference == first.replayed.loaded.reference
    assert retry.replayed.loaded.path.read_bytes() == before
    with sqlite3.connect(daily_case.layout.state_db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM daily_runs").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM daily_job_attempts").fetchone()[0] == 5


def test_missing_critical_p3_publishes_red_report_without_decision_row(
    daily_case: _DailyCase,
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    request = daily_case.request.model_copy(
        update={
            "decision_snapshot_reference": ManifestRef(
                path=(
                    "snapshots/decision_date=2026-09-03/decision_time=080000000000/"
                    f"snapshot_id={'f' * 64}/manifest.json"
                ),
                sha256="f" * 64,
            )
        }
    )
    start = datetime(2026, 9, 6, 2, tzinfo=UTC)
    result = run_daily(
        request,
        layout=layout,
        settings=daily_case.settings,
        clock=_clock(start, start + timedelta(seconds=1)),
    )

    assert result.replayed.decision is None
    assert result.replayed.loaded.manifest.operational_health is OperationalHealth.RED
    assert result.replayed.loaded.report.actions == ()
    assert result.replayed.loaded.report.actionable is False
    stage_by_name = {item.stage: item for item in result.replayed.loaded.report.stages}
    assert (
        stage_by_name[DailyStage.EOD_INGEST].status,
        stage_by_name[DailyStage.EOD_INGEST].attempt_count,
    ) == (StageStatus.DEFERRED, 0)
    assert (
        stage_by_name[DailyStage.NORMALIZE_AND_VALIDATE].status,
        stage_by_name[DailyStage.NORMALIZE_AND_VALIDATE].attempt_count,
        stage_by_name[DailyStage.NORMALIZE_AND_VALIDATE].failure_category,
    ) == (StageStatus.FAILED, 1, FailureCategory.INTEGRITY)
    assert all(
        item.failure_category is FailureCategory.INTEGRITY
        for item in result.replayed.loaded.report.stages[2:6]
    )
    with sqlite3.connect(layout.state_db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM daily_runs").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM daily_decision_registry").fetchone()[0] == 0
        attempts = connection.execute(
            """
            SELECT job_name, attempt_no, status, failure_category
            FROM daily_job_attempts ORDER BY rowid
            """
        ).fetchall()
        assert [tuple(row) for row in attempts] == [
            ("normalize-and-validate", 1, "FAILED", "INTEGRITY"),
            ("publish-report", 1, "SUCCESS", None),
        ]


def test_registry_rejects_hash_valid_forged_success_report(
    daily_case: _DailyCase,
    daily_execution: DailyRunExecution,
) -> None:
    decision = daily_execution.replayed.decision
    report = daily_execution.replayed.loaded.report
    assert decision is not None
    assert report.market is not None
    forged_report = report.model_copy(
        update={"market": report.market.model_copy(update={"regime": "FABRICATED_REGIME"})}
    )
    published = publish_daily_decision_snapshot(
        layout=daily_case.layout,
        request=daily_case.request,
        report=forged_report,
        config_sha256=settings_sha256(daily_case.settings),
        decision=decision,
    )
    loaded = load_daily_decision_snapshot(daily_case.layout, published.reference)
    assert loaded.report.market is not None
    assert loaded.report.market.regime == "FABRICATED_REGIME"

    with (
        sqlite3.connect(":memory:") as connection,
        pytest.raises(TypeError, match="sealed ReplayedDailyDecision capability"),
    ):
        register_daily_decision_snapshot(
            connection,
            loaded,  # type: ignore[arg-type]
            layout=daily_case.layout,
            started_at=datetime(2026, 9, 6, 1, tzinfo=UTC),
            ended_at=datetime(2026, 9, 6, 1, 0, 1, tzinfo=UTC),
        )
    with pytest.raises(TypeError, match="only be constructed by exact daily replay"):
        ReplayedDailyDecision(
            _construction_token=object(),
            loaded=loaded,
            decision=decision,
            operations_version="forged-operations-version",
        )
    with pytest.raises(TypeError):
        replace(daily_execution.replayed, loaded=loaded)


def test_red_replay_rejects_a_hash_valid_but_false_failure_cause(
    daily_case: _DailyCase,
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    request = daily_case.request.model_copy(
        update={
            "decision_snapshot_reference": ManifestRef(
                path=(
                    "snapshots/decision_date=2026-09-03/decision_time=080000000000/"
                    f"snapshot_id={'d' * 64}/manifest.json"
                ),
                sha256="d" * 64,
            )
        }
    )
    config_hash = settings_sha256(daily_case.settings)
    report = build_failure_report(
        run_id=daily_run_id(request, config_sha256=config_hash),
        decision_time=request.decision_time,
        mode=request.mode,
        stages=_failure_stage_summaries(DailyStage.BUILD_FEATURES),
        failure_category=FailureCategory.INTEGRITY,
        warnings=(
            "CRITICAL_DAILY_INPUT_OR_INTEGRITY_FAILURE",
            "NO_PORTFOLIO_DECISION_PRODUCED",
        ),
    )
    published = publish_daily_decision_snapshot(
        layout=layout,
        request=request,
        report=report,
        config_sha256=config_hash,
        decision=None,
    )
    loaded = load_daily_decision_snapshot(layout, published.reference)

    with pytest.raises(DailyOperationsError, match="failure semantics"):
        replay_daily_decision_snapshot(
            layout=layout,
            settings=daily_case.settings,
            reference=published.reference,
        )
    with (
        sqlite3.connect(":memory:") as connection,
        pytest.raises(TypeError, match="sealed ReplayedDailyDecision capability"),
    ):
        register_daily_decision_snapshot(
            connection,
            loaded,  # type: ignore[arg-type]
            layout=layout,
            started_at=datetime(2026, 9, 6, 1, tzinfo=UTC),
            ended_at=datetime(2026, 9, 6, 1, 0, 1, tzinfo=UTC),
        )
    with pytest.raises(TypeError, match="only be constructed by exact daily replay"):
        ReplayedDailyDecision(
            _construction_token=object(),
            loaded=loaded,
            decision=None,
            operations_version="forged-operations-version",
        )


def test_daily_loader_rejects_child_tampering(
    daily_case: _DailyCase,
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    request = daily_case.request.model_copy(
        update={
            "decision_snapshot_reference": ManifestRef(
                path=(
                    "snapshots/decision_date=2026-09-03/decision_time=080000000000/"
                    f"snapshot_id={'e' * 64}/manifest.json"
                ),
                sha256="e" * 64,
            )
        }
    )
    stages = _failure_stage_summaries()
    config_hash = "b" * 64
    report = build_failure_report(
        run_id=daily_run_id(request, config_sha256=config_hash),
        decision_time=request.decision_time,
        mode=request.mode,
        stages=stages,
        failure_category=FailureCategory.INTEGRITY,
        warnings=("SYNTHETIC_FAILURE",),
    )
    published = publish_daily_decision_snapshot(
        layout=layout,
        request=request,
        report=report,
        config_sha256=config_hash,
        decision=None,
    )
    report_path = published.path.parent / "report.json"
    report_path.write_bytes(report_path.read_bytes() + b" ")

    with pytest.raises(DailyDecisionIntegrityError, match="differs from manifest"):
        load_daily_decision_snapshot(layout, published.reference)


def test_replay_rejects_different_settings(
    daily_case: _DailyCase,
    daily_execution: DailyRunExecution,
) -> None:
    changed = daily_case.settings.model_copy(
        update={
            "reporting": daily_case.settings.reporting.model_copy(
                update={"include_portfolio_fit": False}
            )
        }
    )
    with pytest.raises(DailyOperationsError, match="settings differ"):
        replay_daily_decision_snapshot(
            layout=daily_case.layout,
            settings=changed,
            reference=daily_execution.replayed.loaded.reference,
        )


def test_retry_is_bounded_and_only_retries_explicit_transient_failures(
    daily_case: _DailyCase,
) -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def transient(attempt: int) -> str:
        calls.append(attempt)
        if attempt < 3:
            raise StageOperationError(
                FailureCategory.UPSTREAM_TRANSIENT,
                "synthetic transient failure",
            )
        return "ok"

    result = run_with_bounded_retry(
        transient,
        policy=daily_case.settings.operations.retry,
        sleeper=sleeps.append,
    )
    assert result.value == "ok"
    assert result.attempts == 3
    assert calls == [1, 2, 3]
    assert sleeps == [1.0, 2.0]

    calls.clear()
    with pytest.raises(StageOperationError):
        run_with_bounded_retry(
            lambda attempt: (
                calls.append(attempt),
                (_ for _ in ()).throw(
                    StageOperationError(
                        FailureCategory.INTEGRITY,
                        "permanent",
                    )
                ),
            )[1],
            policy=daily_case.settings.operations.retry,
            sleeper=sleeps.append,
        )
    assert calls == [1]


def test_build_failure_journal_preserves_completed_normalize_attempt(
    daily_case: _DailyCase,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Keep the expensive immutable input closure, but give this failure run its
    # own mutable journal so module sharing and collection order cannot leak it.
    layout = replace(daily_case.layout, state_db=tmp_path / "build-failure.sqlite3")
    shared_before = daily_case.layout.state_db.read_bytes() if daily_case.layout.state_db.exists() else None
    request = daily_case.request.model_copy(
        update={"code_version": "git.daily-operations-build-failure-test"}
    )

    def fail_build(*args: object, **kwargs: object) -> RulesOnlyDailyDecision:
        del args, kwargs
        raise ValueError("synthetic factory failure")

    monkeypatch.setattr(
        "ashare_decision_engine.orchestration.daily._build_daily_decision",
        fail_build,
    )
    start = datetime(2026, 9, 6, 3, tzinfo=UTC)
    result = run_daily(
        request,
        layout=layout,
        settings=daily_case.settings,
        clock=_clock(start, start + timedelta(seconds=1)),
    )

    assert result.replayed.decision is None
    stage_by_name = {item.stage: item for item in result.replayed.loaded.report.stages}
    assert (
        stage_by_name[DailyStage.NORMALIZE_AND_VALIDATE].status,
        stage_by_name[DailyStage.NORMALIZE_AND_VALIDATE].attempt_count,
    ) == (StageStatus.DEGRADED, 1)
    assert (
        stage_by_name[DailyStage.BUILD_FEATURES].status,
        stage_by_name[DailyStage.BUILD_FEATURES].attempt_count,
        stage_by_name[DailyStage.BUILD_FEATURES].failure_category,
    ) == (StageStatus.FAILED, 1, FailureCategory.INTEGRITY)

    with sqlite3.connect(layout.state_db) as connection:
        attempts = connection.execute(
            """
            SELECT job_name, attempt_no, status, failure_category
            FROM daily_job_attempts WHERE run_id = ? ORDER BY rowid
            """,
            (result.replayed.loaded.manifest.run_id,),
        ).fetchall()
    assert attempts == [
        ("normalize-and-validate", 1, "DEGRADED", None),
        ("build-features", 1, "FAILED", "INTEGRITY"),
        ("publish-report", 1, "SUCCESS", None),
    ]
    shared_after = daily_case.layout.state_db.read_bytes() if daily_case.layout.state_db.exists() else None
    assert shared_after == shared_before
