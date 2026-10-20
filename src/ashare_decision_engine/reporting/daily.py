"""Answer-first deterministic JSON and Markdown daily decision reports."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from ashare_decision_engine.decision.daily_pipeline import RulesOnlyDailyDecision
from ashare_decision_engine.decision.portfolio import (
    ActionPlanStatus,
    BindingConstraint,
    DesiredAction,
    ExecutionFeasibility,
)
from ashare_decision_engine.orchestration.contracts import (
    DailyRunMode,
    DailyRunStatus,
    DailyStage,
    DailyStageSummary,
    FailureCategory,
    OperationalHealth,
    StageStatus,
)
from ashare_decision_engine.storage.layout import LakeLayout

DAILY_REPORT_FORMAT_VERSION: Literal["daily-decision-report.v1"] = "daily-decision-report.v1"
PAPER_RESEARCH_DISCLAIMER: Literal[
    "Research-only rules output; not investment advice, an order, or execution authority."
] = "Research-only rules output; not investment advice, an order, or execution authority."
P6_REVIEW_STATUS: Literal["UNASSESSED_P6_CLOCK_MISMATCH"] = "UNASSESSED_P6_CLOCK_MISMATCH"

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Symbol = Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
NonEmptyText = Annotated[str, Field(min_length=1, max_length=512)]


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )


class DailyLineageSummary(_StrictFrozenModel):
    decision_input_snapshot_id: Sha256
    market_sector_baseline_id: Sha256
    stock_discovery_baseline_id: Sha256
    portfolio_risk_id: Sha256
    portfolio_snapshot_id: Sha256
    portfolio_decision_id: Sha256


class DailyMarketSummary(_StrictFrozenModel):
    as_of_date: date
    regime: NonEmptyText
    regime_confidence: Annotated[Decimal, Field(ge=0, le=1)]
    top_sectors: tuple[NonEmptyText, ...]
    daily_candidate_symbols: tuple[Symbol, ...]

    @field_validator("daily_candidate_symbols")
    @classmethod
    def validate_candidates(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("daily candidate symbols must be sorted and unique")
        return value


class DailyPortfolioSummary(_StrictFrozenModel):
    nav_cny: Annotated[Decimal, Field(gt=0)]
    cash_cny: Annotated[Decimal, Field(ge=0)]
    current_equity_weight: Annotated[Decimal, Field(ge=0)]
    target_equity_weight: Annotated[Decimal, Field(ge=0, le=1)]
    target_cash_weight: Annotated[Decimal, Field(ge=0, le=1)]
    action_count: Annotated[StrictInt, Field(ge=0)]


class DailyActionSummary(_StrictFrozenModel):
    symbol: Symbol
    action: DesiredAction
    plan_status: ActionPlanStatus
    feasibility: ExecutionFeasibility
    current_weight: Annotated[Decimal, Field(ge=0, le=1)]
    target_base_weight: Annotated[Decimal, Field(ge=0, le=1)]
    planned_trade_weight: Annotated[Decimal, Field(ge=-1, le=1)]
    blockers: tuple[BindingConstraint, ...]
    reasons: tuple[NonEmptyText, ...]
    actionable: Literal[False] = False
    execution_authorized: Literal[False] = False


class DailyDecisionReport(_StrictFrozenModel):
    format_version: Literal["daily-decision-report.v1"] = DAILY_REPORT_FORMAT_VERSION
    run_id: Sha256
    decision_time: datetime
    mode: DailyRunMode
    status: DailyRunStatus
    operational_health: OperationalHealth
    decision_readiness: Literal["RESEARCH_ONLY_DEGRADED", "UNAVAILABLE"]
    actionable: Literal[False] = False
    execution_authorized: Literal[False] = False
    disclaimer: Literal[
        "Research-only rules output; not investment advice, an order, or execution authority."
    ] = PAPER_RESEARCH_DISCLAIMER
    review_status: Literal["UNASSESSED_P6_CLOCK_MISMATCH"] = P6_REVIEW_STATUS
    lineage: DailyLineageSummary | None
    market: DailyMarketSummary | None
    portfolio: DailyPortfolioSummary | None
    actions: tuple[DailyActionSummary, ...]
    stages: tuple[DailyStageSummary, ...]
    warnings: tuple[NonEmptyText, ...]
    failure_category: FailureCategory

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("decision_time must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("warnings")
    @classmethod
    def validate_warnings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("report warnings must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_report(self) -> Self:
        if tuple(item.stage for item in self.stages) != tuple(DailyStage):
            raise ValueError("report must contain every stage exactly once in P9 order")
        stage_by_name = {item.stage: item for item in self.stages}
        eod_stage = stage_by_name[DailyStage.EOD_INGEST]
        if eod_stage.status is not StageStatus.DEFERRED or eod_stage.attempt_count != 0:
            raise ValueError("P9 v1 report requires EOD ingestion to be deferred")
        if (
            stage_by_name[DailyStage.PUBLISH_REPORT].status is not StageStatus.SUCCESS
            or stage_by_name[DailyStage.DECISION_REVIEW].status is not StageStatus.DEFERRED
        ):
            raise ValueError("a published report requires SUCCESS publication and DEFERRED review")
        action_symbols = tuple(item.symbol for item in self.actions)
        if action_symbols != tuple(sorted(set(action_symbols))):
            raise ValueError("report actions must be symbol-sorted and unique")
        completed = self.status is DailyRunStatus.COMPLETED
        summaries = (self.lineage, self.market, self.portfolio)
        if completed:
            if any(item is None for item in summaries) or (
                self.failure_category is not FailureCategory.NONE
            ):
                raise ValueError("completed report requires decision summaries")
            if self.decision_readiness != "RESEARCH_ONLY_DEGRADED":
                raise ValueError("completed report has the wrong decision readiness")
            if self.operational_health is OperationalHealth.RED:
                raise ValueError("completed report cannot have RED operational health")
            if any(
                item.status in {StageStatus.FAILED, StageStatus.BLOCKED} for item in self.stages
            ):
                raise ValueError("completed report cannot contain failed or blocked stages")
        elif (
            any(item is not None for item in summaries)
            or self.actions
            or self.failure_category is FailureCategory.NONE
            or self.operational_health is not OperationalHealth.RED
            or self.decision_readiness != "UNAVAILABLE"
        ):
            raise ValueError("failed report must be RED with no fabricated decision")
        elif (
            len(
                failed_stages := tuple(
                    item for item in self.stages if item.status is StageStatus.FAILED
                )
            )
            != 1
            or failed_stages[0].failure_category is not self.failure_category
        ):
            raise ValueError(
                "failed report requires one failed stage with the report failure category"
            )
        if not completed:
            failed_index = next(
                index for index, item in enumerate(self.stages) if item.status is StageStatus.FAILED
            )
            invalid_downstream = tuple(
                item.stage.value
                for item in self.stages[failed_index + 1 :]
                if item.stage not in {DailyStage.PUBLISH_REPORT, DailyStage.DECISION_REVIEW}
                and (
                    item.status is not StageStatus.BLOCKED
                    or item.failure_category is not self.failure_category
                )
            )
            if invalid_downstream:
                raise ValueError(
                    "failed report requires every downstream business stage to be "
                    "BLOCKED with the actual failure category"
                )
        return self


def build_success_report(
    *,
    layout: LakeLayout,
    run_id: str,
    mode: DailyRunMode,
    health: OperationalHealth,
    decision: RulesOnlyDailyDecision,
    stages: tuple[DailyStageSummary, ...],
    operational_warnings: tuple[str, ...] = (),
) -> DailyDecisionReport:
    """Project one factory-produced decision into a stable research report."""

    decision.require_integrity(layout)
    portfolio = decision.portfolio
    market_sector = decision.market_sector
    top_sectors = tuple(
        f"{item.rank}:{item.industry_code}:{item.industry_name}:{item.stage.value}"
        for item in market_sector.sector_rotation.sectors[:10]
    )
    actions = tuple(
        DailyActionSummary(
            symbol=item.symbol,
            action=item.desired_action,
            plan_status=item.plan_status,
            feasibility=item.feasibility,
            current_weight=item.current_weight,
            target_base_weight=item.target_base_weight,
            planned_trade_weight=item.today_planned_trade_weight,
            blockers=item.blockers,
            reasons=item.reasons,
        )
        for item in portfolio.actions
    )
    report = DailyDecisionReport(
        run_id=run_id,
        decision_time=portfolio.decision_time,
        mode=mode,
        status=DailyRunStatus.COMPLETED,
        operational_health=health,
        decision_readiness="RESEARCH_ONLY_DEGRADED",
        lineage=DailyLineageSummary(
            decision_input_snapshot_id=decision.decision_inputs.snapshot.snapshot_id,
            market_sector_baseline_id=decision.market_sector.baseline_id,
            stock_discovery_baseline_id=decision.stock_discovery.baseline_id,
            portfolio_risk_id=decision.risk.risk_id,
            portfolio_snapshot_id=portfolio.lineage.portfolio_snapshot_id,
            portfolio_decision_id=portfolio.decision_id,
        ),
        market=DailyMarketSummary(
            as_of_date=decision.stock_discovery.as_of_date,
            regime=market_sector.regime.label.value,
            regime_confidence=market_sector.regime.confidence.composite,
            top_sectors=top_sectors,
            daily_candidate_symbols=tuple(
                sorted(decision.stock_discovery.discovery.daily_report_pool)
            ),
        ),
        portfolio=DailyPortfolioSummary(
            nav_cny=portfolio.diagnostics.nav_cny,
            cash_cny=portfolio.diagnostics.cash_cny,
            current_equity_weight=portfolio.diagnostics.current_equity_weight,
            target_equity_weight=portfolio.diagnostics.target_base_equity_weight,
            target_cash_weight=portfolio.diagnostics.target_cash_weight,
            action_count=len(actions),
        ),
        actions=actions,
        stages=stages,
        warnings=tuple(
            sorted(
                {
                    *portfolio.warnings,
                    *operational_warnings,
                    P6_REVIEW_STATUS,
                }
            )
        ),
        failure_category=FailureCategory.NONE,
    )
    return report


def build_failure_report(
    *,
    run_id: str,
    decision_time: datetime,
    mode: DailyRunMode,
    stages: tuple[DailyStageSummary, ...],
    failure_category: FailureCategory,
    warnings: tuple[str, ...],
) -> DailyDecisionReport:
    """Create an explicit RED report without inventing a decision or action."""

    if failure_category is FailureCategory.NONE:
        raise ValueError("failure report requires a failure category")
    return DailyDecisionReport(
        run_id=run_id,
        decision_time=decision_time,
        mode=mode,
        status=DailyRunStatus.FAILED,
        operational_health=OperationalHealth.RED,
        decision_readiness="UNAVAILABLE",
        lineage=None,
        market=None,
        portfolio=None,
        actions=(),
        stages=stages,
        warnings=tuple(sorted(set(warnings) | {P6_REVIEW_STATUS})),
        failure_category=failure_category,
    )


def render_daily_report_markdown(report: DailyDecisionReport) -> bytes:
    """Render a deterministic, escaped Markdown companion to the JSON report."""

    if type(report) is not DailyDecisionReport:
        raise TypeError("report must be a DailyDecisionReport")
    lines = [
        "# A-share Daily Decision Report",
        "",
        f"> {_escape(report.disclaimer)}",
        "",
        f"- Run ID: `{report.run_id}`",
        f"- Decision time (UTC): `{_utc_text(report.decision_time)}`",
        f"- Mode: `{report.mode.value}`",
        f"- Run status: `{report.status.value}`",
        f"- Operational health: `{report.operational_health.value}`",
        f"- Decision readiness: `{report.decision_readiness}`",
        "- Actionable: `false`",
        "- Execution authorized: `false`",
        f"- Review: `{report.review_status}`",
        "",
    ]
    if report.market is None or report.portfolio is None or report.lineage is None:
        lines.extend(
            [
                "## Decision",
                "",
                "No portfolio decision was produced because a critical input or integrity check failed.",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "## Decision summary",
                "",
                f"- Market as of: `{report.market.as_of_date.isoformat()}`",
                f"- Regime: `{_escape(report.market.regime)}`",
                f"- Regime confidence: `{format(report.market.regime_confidence, 'f')}`",
                f"- NAV (CNY): `{format(report.portfolio.nav_cny, 'f')}`",
                f"- Target equity weight: `{format(report.portfolio.target_equity_weight, 'f')}`",
                f"- Portfolio decision ID: `{report.lineage.portfolio_decision_id}`",
                "",
                "## Research-only actions",
                "",
                "| Symbol | Desired action | Plan | Feasibility | Current | Target | Planned delta |",
                "|---|---|---|---|---:|---:|---:|",
            ]
        )
        lines.extend(
            "| "
            + " | ".join(
                (
                    item.symbol,
                    item.action.value,
                    item.plan_status.value,
                    item.feasibility.value,
                    format(item.current_weight, "f"),
                    format(item.target_base_weight, "f"),
                    format(item.planned_trade_weight, "f"),
                )
            )
            + " |"
            for item in report.actions
        )
        if not report.actions:
            lines.append("| — | — | — | — | — | — | — |")
        lines.append("")

    lines.extend(["## Stage status", ""])
    for stage in report.stages:
        warnings = ", ".join(stage.warnings) if stage.warnings else "none"
        lines.append(
            f"- `{stage.stage.value}`: `{stage.status.value}` "
            f"(attempts={stage.attempt_count}, warnings={_escape(warnings)})"
        )
    lines.extend(["", "## Warnings", ""])
    lines.extend(f"- `{_escape(item)}`" for item in report.warnings)
    if not report.warnings:
        lines.append("- none")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def _escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("`", "\\`")
        .replace("|", "\\|")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "DAILY_REPORT_FORMAT_VERSION",
    "P6_REVIEW_STATUS",
    "PAPER_RESEARCH_DISCLAIMER",
    "DailyActionSummary",
    "DailyDecisionReport",
    "DailyLineageSummary",
    "DailyMarketSummary",
    "DailyPortfolioSummary",
    "build_failure_report",
    "build_success_report",
    "render_daily_report_markdown",
]
