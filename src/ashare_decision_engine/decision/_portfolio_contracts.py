"""Strict contracts for the rules-only portfolio and action policy.

The module deliberately models desired portfolio state separately from any order or
fill.  P8 is a research-only, premarket planning boundary: it can expose a desired
action and a known T+1 blocker, but it cannot attest the next opening auction.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, time
from decimal import ROUND_DOWN, Context, Decimal, localcontext
from enum import StrEnum
from itertools import pairwise
from typing import Annotated, Any, Literal, Self
from weakref import ReferenceType, ref
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from ashare_decision_engine.backtest.contracts import PortfolioState
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Board

PORTFOLIO_POLICY_FORMAT_VERSION = "portfolio-policy.v1"
PORTFOLIO_LEDGER_FORMAT_VERSION = "portfolio-ledger-snapshot.v1"
PORTFOLIO_DECISION_FORMAT_VERSION = "portfolio-decision-result.v1"
PORTFOLIO_DECISION_SEMANTICS = (
    "research_only_rules_based_target_and_action_plan_not_recommendation_or_order"
)
UNRESOLVED_ISSUER = "UNRESOLVED_ISSUER"
UNRESOLVED_SECTOR = "UNRESOLVED_SECTOR"
UNRESOLVED_STYLE = "UNRESOLVED_STYLE"

_ZERO = Decimal(0)
_ONE = Decimal(1)
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_REGULAR_SESSION_CLOSE = time(15, 0)
_PORTFOLIO_DECIMAL_CONTEXT = Context(prec=50, rounding=ROUND_DOWN)
_DECISION_FACTORY_REGISTRY: dict[
    int,
    tuple[ReferenceType[PortfolioDecisionResult], str],
] = {}

FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False)]
PositiveDecimal = Annotated[Decimal, Field(gt=_ZERO, allow_inf_nan=False)]
NonNegativeDecimal = Annotated[Decimal, Field(ge=_ZERO, allow_inf_nan=False)]
UnitDecimal = Annotated[Decimal, Field(ge=_ZERO, le=_ONE, allow_inf_nan=False)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
VersionIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$"),
]
Symbol = Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
Code = Annotated[str, Field(min_length=1, max_length=128)]
WarningCode = Annotated[
    str,
    Field(min_length=1, max_length=160, pattern=r"^[A-Z][A-Z0-9_]*$"),
]
WarningText = Annotated[str, Field(min_length=1, max_length=512)]


class PortfolioPolicyError(ValueError):
    """Raised when a portfolio request cannot satisfy the closed P8 contract."""


class PortfolioPolicyIntegrityError(PortfolioPolicyError):
    """Raised when a supposedly trusted P8 input violates its own lineage."""


class PortfolioSourceKind(StrEnum):
    MANUAL_ATTESTED = "MANUAL_ATTESTED"
    IMPORTED_ATTESTED = "IMPORTED_ATTESTED"
    P6_REPLAY_ATTESTED = "P6_REPLAY_ATTESTED"


class DesiredAction(StrEnum):
    AVOID = "AVOID"
    WATCH = "WATCH"
    HOLD = "HOLD"
    ADD = "ADD"
    REDUCE = "REDUCE"
    EXIT = "EXIT"


class ExecutionFeasibility(StrEnum):
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNKNOWN_NEXT_OPEN = "UNKNOWN_NEXT_OPEN"
    BLOCKED = "BLOCKED"


class ActionPlanStatus(StrEnum):
    NO_TRADE = "NO_TRADE"
    PROPOSED_RESEARCH_ONLY = "PROPOSED_RESEARCH_ONLY"
    PARTIAL = "PARTIAL"
    BLOCKED = "BLOCKED"


class PortfolioReadiness(StrEnum):
    RESEARCH_ONLY_DEGRADED = "RESEARCH_ONLY_DEGRADED"


class EntryConfirmation(StrEnum):
    CONFIRMED = "CONFIRMED"
    NOT_CONFIRMED = "NOT_CONFIRMED"
    UNKNOWN = "UNKNOWN"


class ThesisState(StrEnum):
    INTACT = "INTACT"
    INVALIDATED = "INVALIDATED"
    UNKNOWN = "UNKNOWN"


class ExposureKind(StrEnum):
    ISSUER = "ISSUER"
    SECTOR = "SECTOR"
    CORRELATION_CLUSTER = "CORRELATION_CLUSTER"
    BOARD = "BOARD"
    STYLE = "STYLE"


class BindingConstraint(StrEnum):
    HARD_VETO = "HARD_VETO"
    POOR_DATA = "POOR_DATA"
    MISSING_CLASSIFICATION = "MISSING_CLASSIFICATION"
    MISSING_RISK_EVIDENCE = "MISSING_RISK_EVIDENCE"
    NO_ENTRY_CONFIRMATION = "NO_ENTRY_CONFIRMATION"
    SECTOR_STAGE = "SECTOR_STAGE"
    REGIME_EXPOSURE = "REGIME_EXPOSURE"
    DRAWDOWN_DE_RISK = "DRAWDOWN_DE_RISK"
    DATA_QUALITY = "DATA_QUALITY"
    TARGET_VOLATILITY = "TARGET_VOLATILITY"
    SINGLE_STOCK_CAP = "SINGLE_STOCK_CAP"
    ISSUER_CAP = "ISSUER_CAP"
    SECTOR_CAP = "SECTOR_CAP"
    CORRELATION_CLUSTER_CAP = "CORRELATION_CLUSTER_CAP"
    LIQUIDITY_EXIT_CAP = "LIQUIDITY_EXIT_CAP"
    MINIMUM_POSITION = "MINIMUM_POSITION"
    CASH_BUFFER = "CASH_BUFFER"
    DAILY_TURNOVER = "DAILY_TURNOVER"
    T_PLUS_ONE = "T_PLUS_ONE"
    NAV_HISTORY_COVERAGE = "NAV_HISTORY_COVERAGE"


_CONSTRAINT_ORDER = tuple(BindingConstraint)


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )


class DrawdownDeRiskLevel(_StrictFrozenModel):
    threshold: Annotated[Decimal, Field(ge=-_ONE, lt=_ZERO, allow_inf_nan=False)]
    exposure_multiplier: UnitDecimal


class PortfolioPolicy(_StrictFrozenModel):
    format_version: Literal["portfolio-policy.v1"] = "portfolio-policy.v1"
    version: VersionIdentifier
    action_policy_version: VersionIdentifier
    formula_version: VersionIdentifier
    max_single_stock_weight: Annotated[
        Decimal, Field(gt=_ZERO, le=_ONE, allow_inf_nan=False)
    ]
    max_issuer_weight: Annotated[
        Decimal, Field(gt=_ZERO, le=_ONE, allow_inf_nan=False)
    ]
    max_sector_weight: Annotated[
        Decimal, Field(gt=_ZERO, le=_ONE, allow_inf_nan=False)
    ]
    max_correlated_cluster_weight: Annotated[
        Decimal, Field(gt=_ZERO, le=_ONE, allow_inf_nan=False)
    ]
    max_daily_turnover: UnitDecimal
    minimum_cash_buffer: UnitDecimal
    target_annualized_volatility: PositiveDecimal
    risk_lookback_sessions: Annotated[StrictInt, Field(ge=2, le=10_000)]
    minimum_risk_observations: Annotated[StrictInt, Field(ge=2, le=10_000)]
    annualization_sessions: Annotated[StrictInt, Field(gt=0, le=10_000)]
    volatility_floor: PositiveDecimal
    correlation_threshold: Annotated[
        Decimal, Field(gt=_ZERO, le=_ONE, allow_inf_nan=False)
    ]
    minimum_correlation_overlap: Annotated[StrictInt, Field(ge=2, le=10_000)]
    maximum_adv_participation_rate: Annotated[
        Decimal,
        Field(gt=_ZERO, lt=_ONE, allow_inf_nan=False),
    ]
    maximum_exit_days: Annotated[StrictInt, Field(gt=0)]
    minimum_position_weight: UnitDecimal
    new_position_multiplier: UnitDecimal
    minimum_candidate_score: UnitDecimal
    minimum_candidate_confidence: UnitDecimal
    quality_amber_multiplier: UnitDecimal
    conviction_multiplier_floor: PositiveDecimal
    conviction_multiplier_ceiling: PositiveDecimal
    sector_score_floor_multiplier: UnitDecimal
    target_envelope_half_width: UnitDecimal
    entry_trade_threshold: UnitDecimal
    exit_trade_threshold: UnitDecimal
    action_retention_band: UnitDecimal
    maximum_prior_action_age_days: Annotated[StrictInt, Field(gt=0)]
    maximum_portfolio_age_days: Annotated[StrictInt, Field(gt=0)]
    maximum_risk_evidence_age_days: Annotated[StrictInt, Field(gt=0)]
    minimum_nav_history_observations: Annotated[
        StrictInt,
        Field(ge=2, le=10_000),
    ]
    minimum_nav_history_span_days: Annotated[StrictInt, Field(gt=0, le=10_000)]
    maximum_nav_history_gap_days: Annotated[StrictInt, Field(gt=0, le=366)]
    incomplete_nav_history_exposure_multiplier: UnitDecimal
    risk_metric_quantum: Annotated[Decimal, Field(gt=_ZERO, le=Decimal("0.001"))]
    weight_quantum: Annotated[Decimal, Field(gt=_ZERO, le=Decimal("0.001"))]
    drawdown_de_risk_levels: Annotated[
        tuple[DrawdownDeRiskLevel, ...],
        Field(min_length=1),
    ]
    turnover_definition: Literal["gross_sum_absolute_asset_weight_changes.v1"] = (
        "gross_sum_absolute_asset_weight_changes.v1"
    )
    allocation_tie_break: Literal[
        "risk_reduction_first,action_priority,rank,score_desc,symbol_asc"
    ] = "risk_reduction_first,action_priority,rank,score_desc,symbol_asc"

    @model_validator(mode="after")
    def validate_policy(self) -> Self:
        for field_name, quantum in (
            ("risk_metric_quantum", self.risk_metric_quantum),
            ("weight_quantum", self.weight_quantum),
        ):
            normalized = quantum.normalize()
            exponent = normalized.as_tuple().exponent
            if (
                normalized.as_tuple().digits != (1,)
                or not isinstance(exponent, int)
                or not -18 <= exponent <= 0
            ):
                raise ValueError(
                    f"{field_name} must be a power of ten from 1e-18 through 1"
                )
        if self.max_single_stock_weight > self.max_issuer_weight:
            raise ValueError("single-stock cap must not exceed issuer cap")
        if self.max_issuer_weight > self.max_sector_weight:
            raise ValueError("issuer cap must not exceed sector cap")
        if self.max_single_stock_weight > self.max_correlated_cluster_weight:
            raise ValueError("single-stock cap must not exceed cluster cap")
        if self.minimum_cash_buffer >= _ONE:
            raise ValueError("minimum cash buffer must leave room for equity")
        if self.minimum_position_weight > self.max_single_stock_weight:
            raise ValueError("minimum position weight exceeds the single-stock cap")
        if self.minimum_risk_observations > self.risk_lookback_sessions:
            raise ValueError("minimum risk observations exceed lookback")
        if self.minimum_correlation_overlap > self.risk_lookback_sessions:
            raise ValueError("minimum correlation overlap exceeds lookback")
        if not (
            self.conviction_multiplier_floor
            <= _ONE
            <= self.conviction_multiplier_ceiling
        ):
            raise ValueError("conviction multiplier bounds must contain one")
        if self.action_retention_band > min(
            self.entry_trade_threshold,
            self.exit_trade_threshold,
        ):
            raise ValueError("retention band must fit inside trade thresholds")
        if self.weight_quantum > min(
            self.minimum_position_weight,
            self.target_envelope_half_width,
            self.entry_trade_threshold,
            self.exit_trade_threshold,
        ):
            raise ValueError("weight quantum is too coarse for configured thresholds")
        levels = self.drawdown_de_risk_levels
        for previous, current in pairwise(levels):
            if current.threshold >= previous.threshold:
                raise ValueError("drawdown thresholds must become more severe")
            if current.exposure_multiplier > previous.exposure_multiplier:
                raise ValueError("drawdown multipliers must not rise with severity")
        if self.incomplete_nav_history_exposure_multiplier > min(
            item.exposure_multiplier for item in levels
        ):
            raise ValueError(
                "incomplete NAV-history multiplier must be no greater than the "
                "most severe drawdown multiplier"
            )
        return self

    @property
    def policy_sha256(self) -> str:
        return canonical_sha256(
            "portfolio-policy.v1",
            self.model_dump(mode="python"),
        )


class NetAssetValueObservation(_StrictFrozenModel):
    session_date: date
    nav_cny: PositiveDecimal
    net_external_flow_cny: FiniteDecimal
    flow_adjusted_nav: PositiveDecimal
    available_at: datetime

    @field_validator("available_at")
    @classmethod
    def normalize_available_at(cls, value: datetime) -> datetime:
        return aware_utc(value, field_name="NAV available_at")


class CashLedgerAttestation(_StrictFrozenModel):
    """Attest settled, unencumbered cash already reflected in portfolio state."""

    entry_count: Annotated[StrictInt, Field(ge=0)]
    balance_cny: NonNegativeDecimal
    latest_effective_at: datetime | None
    source_reference: Annotated[str, Field(min_length=1)]
    source_content_sha256: Sha256

    @field_validator("latest_effective_at")
    @classmethod
    def normalize_latest_effective_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return aware_utc(value, field_name="cash-ledger latest_effective_at")

    @model_validator(mode="after")
    def validate_empty_ledger(self) -> Self:
        if (self.entry_count == 0) != (self.latest_effective_at is None):
            raise ValueError("empty cash ledger and latest timestamp disagree")
        if self.entry_count == 0 and self.balance_cny != _ZERO:
            raise ValueError("empty cash ledger must have a zero balance")
        return self


class PortfolioLedgerSnapshot(_StrictFrozenModel):
    format_version: Literal["portfolio-ledger-snapshot.v1"] = "portfolio-ledger-snapshot.v1"
    snapshot_id: Sha256
    portfolio_id: VersionIdentifier
    source_kind: PortfolioSourceKind
    decision_time: datetime
    imported_at: datetime
    state: PortfolioState
    cash_ledger: CashLedgerAttestation
    nav_history: Annotated[tuple[NetAssetValueObservation, ...], Field(min_length=1)]
    nav_history_complete: StrictBool
    external_flow_timing: Literal["END_OF_SESSION"] = "END_OF_SESSION"
    realized_pnl_cny: FiniteDecimal
    recent_gross_turnover: NonNegativeDecimal
    quality_status: QualityStatus
    source_reference: Annotated[str, Field(min_length=1)]
    source_content_sha256: Sha256
    warnings: tuple[WarningCode, ...] = ()

    @field_validator("decision_time", "imported_at")
    @classmethod
    def normalize_times(cls, value: datetime) -> datetime:
        return aware_utc(value, field_name="portfolio snapshot timestamp")

    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        if self.quality_status is QualityStatus.RED:
            raise ValueError("RED portfolio state cannot enter policy evaluation")
        if self.imported_at > self.decision_time or self.state.state_as_of > self.decision_time:
            raise ValueError("portfolio state is not point-in-time eligible")
        if self.imported_at < self.state.state_as_of:
            raise ValueError("portfolio import cannot predate the economic state")
        if self.cash_ledger.balance_cny != self.state.cash_cny:
            raise ValueError("cash-ledger balance must equal portfolio-state cash")
        if self.cash_ledger.latest_effective_at is not None and (
            self.cash_ledger.latest_effective_at > self.imported_at
        ):
            raise ValueError("cash ledger was unavailable at portfolio import")
        marks = {item.symbol: item for item in self.state.valuation_marks}
        if any(item.available_at > self.imported_at for item in marks.values()):
            raise ValueError("valuation marks were unavailable at portfolio import")
        if any(item.available_at > self.imported_at for item in self.nav_history):
            raise ValueError("NAV history was unavailable at portfolio import")
        if any(
            item.available_at.astimezone(_SHANGHAI).date() < item.session_date
            for item in self.nav_history
        ):
            raise ValueError("NAV observation predates its labeled session")
        expected_history = tuple(
            sorted(self.nav_history, key=lambda item: (item.session_date, item.available_at))
        )
        if self.nav_history != expected_history:
            raise ValueError("NAV history must be chronologically sorted")
        if len({item.session_date for item in self.nav_history}) != len(self.nav_history):
            raise ValueError("NAV history must be unique by session date")
        state_date = self.state.state_as_of.astimezone(_SHANGHAI).date()
        state_local = self.state.state_as_of.astimezone(_SHANGHAI)
        if state_local.time().replace(tzinfo=None) != _REGULAR_SESSION_CLOSE:
            raise ValueError("portfolio state must be marked at the 15:00 Shanghai close")
        if any(item.acquired_session_date > state_date for item in self.state.inventory_lots):
            raise ValueError("portfolio inventory cannot be acquired after the state date")
        if any(
            item.sellable_from_session_date <= item.acquired_session_date
            for item in self.state.inventory_lots
        ):
            raise ValueError("A-share inventory must become sellable after acquisition")
        if any(item.as_of_session_date != state_date for item in marks.values()):
            raise ValueError("all valuation marks must be from the portfolio state date")
        if any(item.available_at < self.state.state_as_of for item in marks.values()):
            raise ValueError("valuation marks cannot be available before the close state")
        if self.nav_history[-1].session_date != state_date:
            raise ValueError("latest NAV date must equal portfolio state date")
        if self.nav_history[-1].available_at < self.state.state_as_of:
            raise ValueError("latest NAV cannot be available before the close state")
        if self.nav_history[-1].nav_cny != self.current_nav_cny:
            raise ValueError("latest NAV must reconcile to cash plus marked inventory")
        first = self.nav_history[0]
        if first.net_external_flow_cny != _ZERO or first.flow_adjusted_nav != first.nav_cny:
            raise ValueError("first NAV observation must be a zero-flow raw-NAV anchor")
        with localcontext(_PORTFOLIO_DECIMAL_CONTEXT):
            for previous, current in pairwise(self.nav_history):
                investment_nav = current.nav_cny - current.net_external_flow_cny
                if investment_nav <= _ZERO:
                    raise ValueError("external flow leaves no positive investment NAV")
                expected_adjusted = (
                    previous.flow_adjusted_nav
                    * investment_nav
                    / previous.nav_cny
                )
                if current.flow_adjusted_nav != expected_adjusted:
                    raise ValueError(
                        "flow-adjusted NAV does not match the end-of-session flow recurrence"
                    )
        if self.warnings != tuple(sorted(set(self.warnings))):
            raise ValueError("portfolio warnings must be sorted and unique")
        payload = self.model_dump(mode="python", exclude={"snapshot_id"})
        if self.snapshot_id != canonical_sha256("portfolio-ledger-snapshot.v1", payload):
            raise ValueError("snapshot_id does not match portfolio ledger content")
        return self

    @property
    def current_nav_cny(self) -> Decimal:
        with localcontext(_PORTFOLIO_DECIMAL_CONTEXT):
            quantities: dict[str, int] = {}
            for lot in self.state.inventory_lots:
                quantities[lot.symbol] = quantities.get(lot.symbol, 0) + lot.quantity_shares
            marks = {item.symbol: item.price_cny for item in self.state.valuation_marks}
            return self.state.cash_cny + sum(
                (marks[symbol] * quantity for symbol, quantity in quantities.items()),
                _ZERO,
            )


class FactorExposure(_StrictFrozenModel):
    factor: Code
    exposure: FiniteDecimal


class SecurityRiskClassification(_StrictFrozenModel):
    symbol: Symbol
    issuer_id: Code | None
    industry_code: Code | None
    industry_name: Code | None
    board: Board | None
    style_bucket: Code | None
    factor_exposures: tuple[FactorExposure, ...] = ()
    effective_from: date
    effective_to: date | None
    available_at: datetime
    quality_status: QualityStatus
    source_reference: Annotated[str, Field(min_length=1)]
    source_content_sha256: Sha256

    @field_validator("available_at")
    @classmethod
    def normalize_available_at(cls, value: datetime) -> datetime:
        return aware_utc(value, field_name="classification available_at")

    @model_validator(mode="after")
    def validate_classification(self) -> Self:
        if (self.industry_code is None) != (self.industry_name is None):
            raise ValueError("industry code and name must be jointly present")
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("classification interval must be half-open and non-empty")
        factors = tuple(item.factor for item in self.factor_exposures)
        if factors != tuple(sorted(set(factors))):
            raise ValueError("factor exposures must be sorted and unique")
        return self


class SecurityPolicyOverlay(_StrictFrozenModel):
    """Timestamped rule/manual evidence that gates entry or invalidates a thesis.

    The overlay never supplies a score or weight.  Missing/unknown entry evidence
    prevents a new position; missing thesis evidence freezes rather than fabricates
    an exit thesis for an existing position.
    """

    symbol: Symbol
    entry_confirmation: EntryConfirmation
    thesis_state: ThesisState
    invalidation_conditions: tuple[str, ...] = ()
    available_at: datetime
    quality_status: QualityStatus
    source_reference: Annotated[str, Field(min_length=1)]
    source_content_sha256: Sha256

    @field_validator("available_at")
    @classmethod
    def normalize_available_at(cls, value: datetime) -> datetime:
        return aware_utc(value, field_name="policy overlay available_at")

    @model_validator(mode="after")
    def validate_overlay(self) -> Self:
        if self.invalidation_conditions != tuple(
            sorted(set(self.invalidation_conditions))
        ):
            raise ValueError("invalidation conditions must be sorted and unique")
        if (
            self.thesis_state is ThesisState.INVALIDATED
            and not self.invalidation_conditions
        ):
            raise ValueError("invalidated thesis requires an explicit condition")
        return self


class PriorActionState(_StrictFrozenModel):
    portfolio_id: VersionIdentifier
    prior_decision_id: Sha256
    policy_version: VersionIdentifier
    decision_time: datetime
    symbol: Symbol
    action: DesiredAction

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        return aware_utc(value, field_name="prior action decision_time")


class PortfolioFitDiagnostic(_StrictFrozenModel):
    diversification_benefit: UnitDecimal
    regime_compatibility: UnitDecimal
    liquidity_fit: UnitDecimal
    risk_budget_availability: UnitDecimal
    sector_concentration_penalty: UnitDecimal
    correlation_cluster_penalty: UnitDecimal
    drawdown_contribution_penalty: UnitDecimal
    turnover_penalty: UnitDecimal
    composite: UnitDecimal


class TargetWeightEnvelope(_StrictFrozenModel):
    symbol: Symbol
    issuer_id: Code
    industry_code: Code
    correlation_cluster_id: Code
    board: Code
    style_bucket: Code
    factor_exposures: tuple[FactorExposure, ...]
    current_weight: UnitDecimal
    sellable_weight: UnitDecimal
    target_lower_weight: UnitDecimal
    target_base_weight: UnitDecimal
    target_upper_weight: UnitDecimal
    raw_allocation_score: NonNegativeDecimal
    effective_annualized_risk: PositiveDecimal
    liquidity_weight_cap: UnitDecimal
    stock_score: UnitDecimal | None
    stock_confidence: UnitDecimal | None
    confidence_multiplier: PositiveDecimal
    sector_rank: Annotated[StrictInt, Field(gt=0)] | None
    sector_stage: Code | None
    sector_confidence: UnitDecimal | None
    evidence_quality_status: QualityStatus
    portfolio_fit: PortfolioFitDiagnostic
    binding_constraints: tuple[BindingConstraint, ...]

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        if self.sellable_weight > self.current_weight:
            raise ValueError("sellable weight cannot exceed current weight")
        if not (
            self.target_lower_weight
            <= self.target_base_weight
            <= self.target_upper_weight
        ):
            raise ValueError("target weight envelope is reversed")
        expected = tuple(item for item in _CONSTRAINT_ORDER if item in self.binding_constraints)
        if self.binding_constraints != expected:
            raise ValueError("binding constraints must be unique and canonical")
        factors = tuple(item.factor for item in self.factor_exposures)
        if factors != tuple(sorted(set(factors))):
            raise ValueError("target factor exposures must be sorted and unique")
        return self


class ExposureDiagnostic(_StrictFrozenModel):
    kind: ExposureKind
    key: Code
    current_weight: UnitDecimal
    target_lower_weight: UnitDecimal
    target_base_weight: UnitDecimal
    target_upper_weight: UnitDecimal
    hard_cap: UnitDecimal | None
    current_breach: StrictBool

    @model_validator(mode="after")
    def validate_exposure(self) -> Self:
        if not (
            self.target_lower_weight
            <= self.target_base_weight
            <= self.target_upper_weight
        ):
            raise ValueError("aggregate target envelope is reversed")
        if self.hard_cap is not None:
            if self.target_upper_weight > self.hard_cap:
                raise ValueError("aggregate target exceeds its hard cap")
            if self.current_breach != (self.current_weight > self.hard_cap):
                raise ValueError("current breach flag differs from hard cap")
        elif self.current_breach:
            raise ValueError("uncapped exposure cannot be marked as a hard breach")
        return self


class FactorExposureDiagnostic(_StrictFrozenModel):
    factor: Code
    current_exposure: FiniteDecimal
    target_base_exposure: FiniteDecimal


class PortfolioDiagnostics(_StrictFrozenModel):
    nav_cny: PositiveDecimal
    cash_cny: NonNegativeDecimal
    realized_pnl_cny: FiniteDecimal
    unrealized_pnl_cny: FiniteDecimal
    peak_flow_adjusted_nav: PositiveDecimal
    portfolio_drawdown: Annotated[Decimal, Field(ge=-_ONE, le=_ZERO)]
    drawdown_exposure_multiplier: UnitDecimal
    data_quality_multiplier: UnitDecimal
    regime_exposure_lower: UnitDecimal
    regime_exposure_upper: UnitDecimal
    effective_exposure_lower: UnitDecimal
    effective_exposure_base: UnitDecimal
    effective_exposure_upper: UnitDecimal
    current_equity_weight: NonNegativeDecimal
    target_lower_equity_weight: UnitDecimal
    target_base_equity_weight: UnitDecimal
    target_upper_equity_weight: UnitDecimal
    target_cash_weight: UnitDecimal
    current_weighted_risk_proxy: NonNegativeDecimal
    target_weighted_risk_proxy: NonNegativeDecimal
    target_annualized_volatility_limit: PositiveDecimal
    recent_gross_turnover: NonNegativeDecimal
    exposure_diagnostics: tuple[ExposureDiagnostic, ...]
    factor_exposures: tuple[FactorExposureDiagnostic, ...]
    current_constraint_breaches: tuple[BindingConstraint, ...]

    @model_validator(mode="after")
    def validate_diagnostics(self) -> Self:
        if not (
            self.regime_exposure_lower <= self.regime_exposure_upper
            and self.effective_exposure_lower
            <= self.effective_exposure_base
            <= self.effective_exposure_upper
        ):
            raise ValueError("portfolio exposure bands are reversed")
        if not (
            self.target_lower_equity_weight
            <= self.target_base_equity_weight
            <= self.target_upper_equity_weight
        ):
            raise ValueError("target equity envelope is reversed")
        expected = tuple(
            item for item in _CONSTRAINT_ORDER if item in self.current_constraint_breaches
        )
        if self.current_constraint_breaches != expected:
            raise ValueError("current breaches must be unique and canonical")
        return self


class ActionDecision(_StrictFrozenModel):
    symbol: Symbol
    desired_action: DesiredAction
    prior_action: DesiredAction | None
    hysteresis_retained: StrictBool
    feasibility: ExecutionFeasibility
    plan_status: ActionPlanStatus
    current_weight: UnitDecimal
    sellable_weight: UnitDecimal
    target_lower_weight: UnitDecimal
    target_base_weight: UnitDecimal
    target_upper_weight: UnitDecimal
    desired_trade_weight: FiniteDecimal
    today_planned_trade_weight: FiniteDecimal
    actionable: Literal[False] = False
    execution_authorized: Literal[False] = False
    reasons: tuple[WarningCode, ...]
    blockers: tuple[BindingConstraint, ...]
    invalidation_conditions: tuple[str, ...]

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if self.sellable_weight > self.current_weight:
            raise ValueError("sellable weight cannot exceed current weight")
        if not (
            self.target_lower_weight
            <= self.target_base_weight
            <= self.target_upper_weight
        ):
            raise ValueError("action target envelope is reversed")
        if self.reasons != tuple(sorted(set(self.reasons))):
            raise ValueError("action reasons must be sorted and unique")
        expected = tuple(item for item in _CONSTRAINT_ORDER if item in self.blockers)
        if self.blockers != expected:
            raise ValueError("action blockers must be unique and canonical")
        if self.invalidation_conditions != tuple(
            sorted(set(self.invalidation_conditions))
        ):
            raise ValueError("invalidation conditions must be sorted and unique")
        if self.plan_status is ActionPlanStatus.BLOCKED and not self.blockers:
            raise ValueError("blocked action requires an explicit blocker")
        with localcontext(_PORTFOLIO_DECIMAL_CONTEXT):
            target_delta = self.target_base_weight - self.current_weight
        trade_actions = {
            DesiredAction.ADD,
            DesiredAction.REDUCE,
            DesiredAction.EXIT,
        }
        if self.desired_action is DesiredAction.ADD:
            if self.desired_trade_weight <= _ZERO or self.desired_trade_weight != target_delta:
                raise ValueError("ADD must request the positive base-target delta")
        elif self.desired_action is DesiredAction.REDUCE:
            if self.desired_trade_weight >= _ZERO or self.desired_trade_weight != target_delta:
                raise ValueError("REDUCE must request the negative base-target delta")
        elif self.desired_action is DesiredAction.EXIT:
            if (
                self.current_weight <= _ZERO
                or self.desired_trade_weight != self.current_weight.copy_negate()
            ):
                raise ValueError("EXIT must request the entire current position")
        elif self.desired_trade_weight != _ZERO:
            raise ValueError("non-trading desired action cannot request a trade")
        if self.hysteresis_retained and (
            self.prior_action is None
            or self.desired_action is not self.prior_action
            or self.desired_action not in {DesiredAction.ADD, DesiredAction.REDUCE}
        ):
            raise ValueError("retained hysteresis must preserve a prior ADD or REDUCE")
        sell_action = self.desired_action in {DesiredAction.REDUCE, DesiredAction.EXIT}
        t_plus_one_shortfall = sell_action and (
            self.sellable_weight < self.desired_trade_weight.copy_abs()
        )
        if (BindingConstraint.T_PLUS_ONE in self.blockers) != t_plus_one_shortfall:
            raise ValueError("T+1 blocker differs from visible sellable capacity")
        if BindingConstraint.CASH_BUFFER in self.blockers and (
            self.desired_action is not DesiredAction.ADD
        ):
            raise ValueError("cash-buffer blocker is only valid for ADD")
        if self.today_planned_trade_weight != _ZERO:
            if self.desired_trade_weight == _ZERO:
                raise ValueError("planned trade requires a non-zero desired trade")
            if (
                (self.today_planned_trade_weight > _ZERO)
                != (self.desired_trade_weight > _ZERO)
            ):
                raise ValueError("planned trade direction differs from desired trade")
            if (
                self.today_planned_trade_weight.copy_abs()
                > self.desired_trade_weight.copy_abs()
            ):
                raise ValueError("planned trade exceeds the desired trade")
            if (
                sell_action
                and self.today_planned_trade_weight.copy_abs() > self.sellable_weight
            ):
                raise ValueError("planned sell exceeds visible sellable capacity")
        if self.plan_status is ActionPlanStatus.NO_TRADE:
            if (
                self.desired_action in trade_actions
                or self.today_planned_trade_weight != _ZERO
                or self.feasibility is not ExecutionFeasibility.NOT_APPLICABLE
                or self.blockers
            ):
                raise ValueError("no-trade state is internally inconsistent")
        elif self.plan_status is ActionPlanStatus.PROPOSED_RESEARCH_ONLY:
            if (
                self.desired_action not in trade_actions
                or self.today_planned_trade_weight != self.desired_trade_weight
                or self.feasibility is not ExecutionFeasibility.UNKNOWN_NEXT_OPEN
                or self.blockers
            ):
                raise ValueError("fully proposed trade state is internally inconsistent")
        elif self.plan_status is ActionPlanStatus.PARTIAL:
            if (
                self.desired_action not in trade_actions
                or self.today_planned_trade_weight == _ZERO
                or self.today_planned_trade_weight.copy_abs()
                >= self.desired_trade_weight.copy_abs()
                or not self.blockers
                or self.feasibility
                not in {
                    ExecutionFeasibility.BLOCKED,
                    ExecutionFeasibility.UNKNOWN_NEXT_OPEN,
                }
            ):
                raise ValueError("partial trade state is internally inconsistent")
            if (self.feasibility is ExecutionFeasibility.BLOCKED) != t_plus_one_shortfall:
                raise ValueError("partial feasibility must reflect the T+1 blocker")
        elif (
            self.desired_action not in trade_actions
            or self.desired_trade_weight == _ZERO
            or self.today_planned_trade_weight != _ZERO
            or self.feasibility is not ExecutionFeasibility.BLOCKED
        ):
            raise ValueError("blocked trade state is internally inconsistent")
        return self


class PortfolioDecisionLineage(_StrictFrozenModel):
    stock_discovery_baseline_id: Sha256
    market_sector_baseline_id: Sha256
    decision_snapshot_id: Sha256
    regime_id: Sha256
    sector_leaderboard_id: Sha256
    stock_discovery_id: Sha256
    portfolio_snapshot_id: Sha256
    portfolio_risk_id: Sha256
    classifications_sha256: Sha256
    overlays_sha256: Sha256
    prior_actions_sha256: Sha256


class PortfolioDecisionResult(_StrictFrozenModel):
    format_version: Literal["portfolio-decision-result.v1"] = "portfolio-decision-result.v1"
    decision_id: Sha256
    portfolio_id: VersionIdentifier
    decision_time: datetime
    as_of_date: date
    policy: PortfolioPolicy
    policy_sha256: Sha256
    action_policy_version: VersionIdentifier
    semantics: Literal[
        "research_only_rules_based_target_and_action_plan_not_recommendation_or_order"
    ] = "research_only_rules_based_target_and_action_plan_not_recommendation_or_order"
    readiness: Literal[PortfolioReadiness.RESEARCH_ONLY_DEGRADED] = (
        PortfolioReadiness.RESEARCH_ONLY_DEGRADED
    )
    actionable: Literal[False] = False
    execution_authorized: Literal[False] = False
    warnings: tuple[WarningText, ...]
    diagnostics: PortfolioDiagnostics
    targets: tuple[TargetWeightEnvelope, ...]
    actions: tuple[ActionDecision, ...]
    lineage: PortfolioDecisionLineage

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        return aware_utc(value, field_name="portfolio decision_time")

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if (
            self.policy_sha256 != self.policy.policy_sha256
            or self.action_policy_version != self.policy.action_policy_version
        ):
            raise ValueError("portfolio result policy identity is inconsistent")
        if any(item != item.strip() for item in self.warnings):
            raise ValueError("portfolio warnings must be nonblank canonical text")
        if self.warnings != tuple(sorted(set(self.warnings))):
            raise ValueError("portfolio warnings must be sorted and unique")
        mandatory = {
            "NEXT_OPEN_EXECUTION_UNATTESTED",
            "P4_P5_RESEARCH_ONLY",
            "P6_FEE_LOT_AND_FILL_REALIZATION_REQUIRED",
            "P7_OUTPUT_EXCLUDED_FROM_POLICY",
        }
        if not mandatory.issubset(self.warnings):
            raise ValueError("portfolio result omits mandatory research-boundary warnings")
        target_symbols = tuple(item.symbol for item in self.targets)
        action_symbols = tuple(item.symbol for item in self.actions)
        if target_symbols != tuple(sorted(set(target_symbols))):
            raise ValueError("portfolio targets must be symbol-sorted and unique")
        if action_symbols != target_symbols:
            raise ValueError("portfolio actions must exactly cover target symbols")
        if self.as_of_date >= self.decision_time.astimezone(_SHANGHAI).date():
            raise ValueError("portfolio result as_of_date must predate decision day")
        _validate_result_constraints(self)
        payload = self.model_dump(mode="python", exclude={"decision_id"})
        if self.decision_id != canonical_sha256("portfolio-decision-result.v1", payload):
            raise ValueError("decision_id does not match portfolio decision content")
        return self

    def require_integrity(self) -> None:
        """Require an intact result produced by the P8 calculation boundary."""

        payload = self.model_dump(mode="python")
        registration = _DECISION_FACTORY_REGISTRY.get(id(self))
        expected = canonical_sha256("portfolio-decision-factory-seal.v1", payload)
        if (
            registration is None
            or registration[0]() is not self
            or registration[1] != expected
        ):
            raise PortfolioPolicyIntegrityError(
                "portfolio decision is not an intact factory-produced result"
            )
        try:
            canonical = PortfolioDecisionResult.model_validate(payload, strict=True)
        except (TypeError, ValueError) as error:
            raise PortfolioPolicyIntegrityError(
                "portfolio decision failed defensive validation"
            ) from error
        if canonical.model_dump(mode="python") != payload:
            raise PortfolioPolicyIntegrityError(
                "portfolio decision is not in canonical validated form"
            )


def _register_portfolio_decision_result(result: PortfolioDecisionResult) -> None:
    """Register only the exact object returned by the P8 calculation factory."""

    key = id(result)

    def discard(reference: ReferenceType[PortfolioDecisionResult]) -> None:
        registered = _DECISION_FACTORY_REGISTRY.get(key)
        if registered is not None and registered[0] is reference:
            _DECISION_FACTORY_REGISTRY.pop(key, None)

    reference = ref(result, discard)
    seal = canonical_sha256(
        "portfolio-decision-factory-seal.v1",
        result.model_dump(mode="python"),
    )
    _DECISION_FACTORY_REGISTRY[key] = (reference, seal)


def build_portfolio_ledger_snapshot(
    *,
    portfolio_id: str,
    source_kind: PortfolioSourceKind,
    decision_time: datetime,
    imported_at: datetime,
    state: PortfolioState,
    cash_ledger: CashLedgerAttestation,
    nav_history: tuple[NetAssetValueObservation, ...],
    nav_history_complete: bool,
    realized_pnl_cny: Decimal,
    recent_gross_turnover: Decimal,
    quality_status: QualityStatus,
    source_reference: str,
    source_content_sha256: str,
    warnings: tuple[str, ...] = (),
) -> PortfolioLedgerSnapshot:
    """Build one content-addressed manual/imported/P6-replay portfolio snapshot."""

    payload: dict[str, object] = {
        "format_version": PORTFOLIO_LEDGER_FORMAT_VERSION,
        "portfolio_id": portfolio_id,
        "source_kind": source_kind,
        "decision_time": decision_time,
        "imported_at": imported_at,
        "state": state,
        "cash_ledger": cash_ledger,
        "nav_history": nav_history,
        "nav_history_complete": nav_history_complete,
        "external_flow_timing": "END_OF_SESSION",
        "realized_pnl_cny": realized_pnl_cny,
        "recent_gross_turnover": recent_gross_turnover,
        "quality_status": quality_status,
        "source_reference": source_reference,
        "source_content_sha256": source_content_sha256,
        "warnings": tuple(sorted(set(warnings))),
    }
    snapshot_id = canonical_sha256("portfolio-ledger-snapshot.v1", payload)
    return PortfolioLedgerSnapshot.model_validate(
        {"snapshot_id": snapshot_id, **payload},
        strict=True,
    )


def _validate_result_constraints(result: PortfolioDecisionResult) -> None:
    with localcontext(_PORTFOLIO_DECIMAL_CONTEXT):
        _validate_result_constraints_fixed(result)


def _validate_result_constraints_fixed(result: PortfolioDecisionResult) -> None:
    policy = result.policy
    targets = result.targets
    diagnostics = result.diagnostics
    lower_total = sum((item.target_lower_weight for item in targets), _ZERO)
    base_total = sum((item.target_base_weight for item in targets), _ZERO)
    upper_total = sum((item.target_upper_weight for item in targets), _ZERO)
    current_total = sum((item.current_weight for item in targets), _ZERO)
    if (
        lower_total != diagnostics.target_lower_equity_weight
        or base_total != diagnostics.target_base_equity_weight
        or upper_total != diagnostics.target_upper_equity_weight
        or current_total != diagnostics.current_equity_weight
    ):
        raise ValueError("portfolio diagnostics do not reconcile to target rows")
    if upper_total > _ONE - policy.minimum_cash_buffer:
        raise ValueError("target portfolio violates the cash buffer")
    if (
        diagnostics.effective_exposure_upper > _ONE - policy.minimum_cash_buffer
        or base_total > diagnostics.effective_exposure_base
        or upper_total > diagnostics.effective_exposure_upper
    ):
        raise ValueError("target portfolio violates its effective exposure budget")
    if diagnostics.target_cash_weight != _ONE - base_total:
        raise ValueError("target cash does not reconcile to base equity")
    for target in targets:
        if target.target_upper_weight > policy.max_single_stock_weight:
            raise ValueError("target portfolio violates the single-stock cap")
        if target.target_upper_weight > target.liquidity_weight_cap:
            raise ValueError("target portfolio violates the liquidity exit cap")
    group_caps = (
        ("issuer_id", policy.max_issuer_weight),
        ("industry_code", policy.max_sector_weight),
        ("correlation_cluster_id", policy.max_correlated_cluster_weight),
    )
    for field_name, cap in group_caps:
        keys = {getattr(item, field_name) for item in targets}
        for key in keys:
            total = sum(
                (
                    item.target_upper_weight
                    for item in targets
                    if getattr(item, field_name) == key
                ),
                _ZERO,
            )
            if total > cap:
                raise ValueError(f"target portfolio violates the {field_name} cap")
    lower_risk = sum(
        (item.target_lower_weight * item.effective_annualized_risk for item in targets),
        _ZERO,
    )
    base_risk = sum(
        (item.target_base_weight * item.effective_annualized_risk for item in targets),
        _ZERO,
    )
    upper_risk = sum(
        (item.target_upper_weight * item.effective_annualized_risk for item in targets),
        _ZERO,
    )
    if base_risk != diagnostics.target_weighted_risk_proxy:
        raise ValueError("target risk proxy does not reconcile to target rows")
    if any(
        risk_value > policy.target_annualized_volatility
        for risk_value in (lower_risk, base_risk, upper_risk)
    ):
        raise ValueError("target portfolio violates the annualized-risk proxy cap")
    current_risk = sum(
        (item.current_weight * item.effective_annualized_risk for item in targets),
        _ZERO,
    )
    if current_risk != diagnostics.current_weighted_risk_proxy:
        raise ValueError("current risk proxy does not reconcile to target rows")
    _validate_exposure_diagnostics(result)
    _validate_factor_diagnostics(result)
    planned_turnover = sum(
        (abs(item.today_planned_trade_weight) for item in result.actions),
        _ZERO,
    )
    if planned_turnover > policy.max_daily_turnover:
        raise ValueError("action plan violates the gross daily-turnover cap")
    targets_by_symbol = {item.symbol: item for item in targets}
    for action in result.actions:
        target = targets_by_symbol[action.symbol]
        if (
            action.current_weight != target.current_weight
            or action.sellable_weight != target.sellable_weight
            or action.target_lower_weight != target.target_lower_weight
            or action.target_base_weight != target.target_base_weight
            or action.target_upper_weight != target.target_upper_weight
        ):
            raise ValueError("action and target envelopes do not match")
        held = action.current_weight > _ZERO
        if held and action.desired_action in {DesiredAction.AVOID, DesiredAction.WATCH}:
            raise ValueError("held security cannot use an unowned action")
        if not held and action.desired_action in {
            DesiredAction.HOLD,
            DesiredAction.REDUCE,
            DesiredAction.EXIT,
        }:
            raise ValueError("unowned security cannot use an owned-position action")
        if action.desired_action is DesiredAction.ADD and action.desired_trade_weight < _ZERO:
            raise ValueError("ADD cannot request a negative trade")
        if action.desired_action in {DesiredAction.REDUCE, DesiredAction.EXIT} and (
            action.desired_trade_weight > _ZERO
        ):
            raise ValueError("REDUCE/EXIT cannot request a positive trade")
    _validate_post_plan_constraints(result)


def _validate_post_plan_constraints(result: PortfolioDecisionResult) -> None:
    """Recompute conservative plan-state constraints from visible result rows."""

    policy = result.policy
    targets = {item.symbol: item for item in result.targets}
    actions = {item.symbol: item for item in result.actions}
    current_cash_weight = result.diagnostics.cash_cny / result.diagnostics.nav_cny
    planned_buys = sum(
        (max(_ZERO, item.today_planned_trade_weight) for item in result.actions),
        _ZERO,
    )
    available_buy_budget = max(
        _ZERO,
        current_cash_weight - policy.minimum_cash_buffer,
    )
    if planned_buys > available_buy_budget:
        raise ValueError("planned buys exceed settled cash above the cash buffer")

    post_weights = {
        symbol: targets[symbol].current_weight
        + actions[symbol].today_planned_trade_weight
        for symbol in targets
    }
    if any(weight < _ZERO or weight > _ONE for weight in post_weights.values()):
        raise ValueError("planned trades create an invalid security weight")
    sell_only_weights = {
        symbol: targets[symbol].current_weight
        + min(_ZERO, actions[symbol].today_planned_trade_weight)
        for symbol in targets
    }
    for symbol, target in targets.items():
        post = post_weights[symbol]
        sell_only = sell_only_weights[symbol]
        single_limit = policy.max_single_stock_weight
        if post > (sell_only if sell_only > single_limit else single_limit):
            raise ValueError("planned trades create or worsen a single-stock breach")
        liquidity_limit = target.liquidity_weight_cap
        if post > (sell_only if sell_only > liquidity_limit else liquidity_limit):
            raise ValueError("planned trades create or worsen a liquidity breach")

    for field_name, cap in (
        ("issuer_id", policy.max_issuer_weight),
        ("industry_code", policy.max_sector_weight),
        ("correlation_cluster_id", policy.max_correlated_cluster_weight),
    ):
        for key in {getattr(item, field_name) for item in targets.values()}:
            members = tuple(
                item.symbol
                for item in targets.values()
                if getattr(item, field_name) == key
            )
            sell_only = sum((sell_only_weights[symbol] for symbol in members), _ZERO)
            post = sum((post_weights[symbol] for symbol in members), _ZERO)
            if post > (sell_only if sell_only > cap else cap):
                raise ValueError(
                    f"planned trades create or worsen a {field_name} breach"
                )

    sell_only_equity = sum(sell_only_weights.values(), _ZERO)
    post_equity = sum(post_weights.values(), _ZERO)
    exposure_limit = result.diagnostics.effective_exposure_upper
    if post_equity > (
        sell_only_equity if sell_only_equity > exposure_limit else exposure_limit
    ):
        raise ValueError("planned trades create or worsen an exposure-budget breach")
    sell_only_risk = sum(
        (
            sell_only_weights[item.symbol] * item.effective_annualized_risk
            for item in targets.values()
        ),
        _ZERO,
    )
    post_risk = sum(
        (
            post_weights[item.symbol] * item.effective_annualized_risk
            for item in targets.values()
        ),
        _ZERO,
    )
    risk_limit = policy.target_annualized_volatility
    if post_risk > (sell_only_risk if sell_only_risk > risk_limit else risk_limit):
        raise ValueError("planned trades create or worsen the risk-proxy breach")


def _validate_exposure_diagnostics(result: PortfolioDecisionResult) -> None:
    policy = result.policy
    fields = {
        ExposureKind.ISSUER: "issuer_id",
        ExposureKind.SECTOR: "industry_code",
        ExposureKind.CORRELATION_CLUSTER: "correlation_cluster_id",
        ExposureKind.BOARD: "board",
        ExposureKind.STYLE: "style_bucket",
    }
    caps: dict[ExposureKind, Decimal | None] = {
        ExposureKind.ISSUER: policy.max_issuer_weight,
        ExposureKind.SECTOR: policy.max_sector_weight,
        ExposureKind.CORRELATION_CLUSTER: policy.max_correlated_cluster_weight,
        ExposureKind.BOARD: None,
        ExposureKind.STYLE: None,
    }
    expected: list[ExposureDiagnostic] = []
    for kind, field_name in fields.items():
        keys = sorted({getattr(item, field_name) for item in result.targets})
        for key in keys:
            members = tuple(
                item for item in result.targets if getattr(item, field_name) == key
            )
            current = sum((item.current_weight for item in members), _ZERO)
            cap = caps[kind]
            expected.append(
                ExposureDiagnostic(
                    kind=kind,
                    key=key,
                    current_weight=current,
                    target_lower_weight=sum(
                        (item.target_lower_weight for item in members), _ZERO
                    ),
                    target_base_weight=sum(
                        (item.target_base_weight for item in members), _ZERO
                    ),
                    target_upper_weight=sum(
                        (item.target_upper_weight for item in members), _ZERO
                    ),
                    hard_cap=cap,
                    current_breach=False if cap is None else current > cap,
                )
            )
    canonical = tuple(sorted(expected, key=lambda item: (item.kind.value, item.key)))
    if result.diagnostics.exposure_diagnostics != canonical:
        raise ValueError("exposure diagnostics do not reconcile to target rows")


def _validate_factor_diagnostics(result: PortfolioDecisionResult) -> None:
    factor_names = sorted(
        {item.factor for target in result.targets for item in target.factor_exposures}
    )
    expected: list[FactorExposureDiagnostic] = []
    for factor in factor_names:
        current = _ZERO
        target_base = _ZERO
        for target in result.targets:
            exposures = {item.factor: item.exposure for item in target.factor_exposures}
            if factor in exposures:
                current += target.current_weight * exposures[factor]
                target_base += target.target_base_weight * exposures[factor]
        expected.append(
            FactorExposureDiagnostic(
                factor=factor,
                current_exposure=current,
                target_base_exposure=target_base,
            )
        )
    if result.diagnostics.factor_exposures != tuple(expected):
        raise ValueError("factor diagnostics do not reconcile to target rows")


def aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def canonical_sha256(domain: str, value: object) -> str:
    payload = json.dumps(
        _canonical_json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(domain.encode("utf-8") + b"\0" + payload).hexdigest()


def _canonical_json_value(value: object) -> Any:
    if isinstance(value, BaseModel):
        return _canonical_json_value(value.model_dump(mode="python", exclude_none=False))
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("canonical JSON mappings require string keys")
        return {
            key: _canonical_json_value(item)
            for key, item in sorted(value.items())
        }
    if isinstance(value, (tuple, list)):
        return [_canonical_json_value(item) for item in value]
    if isinstance(value, Decimal):
        return _canonical_decimal_text(value)
    if isinstance(value, datetime):
        return aware_utc(value, field_name="datetime").isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise TypeError(f"unsupported canonical JSON value: {type(value).__name__}")


def _canonical_decimal_text(value: Decimal) -> str:
    if not value.is_finite():
        raise TypeError("canonical JSON decimals must be finite")
    sign, digit_tuple, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise TypeError("canonical JSON decimals require a finite exponent")
    digits = list(digit_tuple)
    if not digits or all(digit == 0 for digit in digits):
        return "0"
    while digits[-1] == 0:
        digits.pop()
        exponent += 1
    coefficient = "".join(str(digit) for digit in digits)
    return f"{'-' if sign else ''}{coefficient}e{exponent}"


__all__ = [
    "PORTFOLIO_DECISION_FORMAT_VERSION",
    "PORTFOLIO_DECISION_SEMANTICS",
    "PORTFOLIO_LEDGER_FORMAT_VERSION",
    "PORTFOLIO_POLICY_FORMAT_VERSION",
    "UNRESOLVED_ISSUER",
    "UNRESOLVED_SECTOR",
    "UNRESOLVED_STYLE",
    "ActionDecision",
    "ActionPlanStatus",
    "BindingConstraint",
    "CashLedgerAttestation",
    "DesiredAction",
    "DrawdownDeRiskLevel",
    "EntryConfirmation",
    "ExecutionFeasibility",
    "ExposureDiagnostic",
    "ExposureKind",
    "FactorExposure",
    "FactorExposureDiagnostic",
    "NetAssetValueObservation",
    "PortfolioDecisionLineage",
    "PortfolioDecisionResult",
    "PortfolioDiagnostics",
    "PortfolioFitDiagnostic",
    "PortfolioLedgerSnapshot",
    "PortfolioPolicy",
    "PortfolioPolicyError",
    "PortfolioPolicyIntegrityError",
    "PortfolioReadiness",
    "PortfolioSourceKind",
    "PriorActionState",
    "SecurityPolicyOverlay",
    "SecurityRiskClassification",
    "TargetWeightEnvelope",
    "ThesisState",
    "aware_utc",
    "build_portfolio_ledger_snapshot",
    "canonical_sha256",
]
