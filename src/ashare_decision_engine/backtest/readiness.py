"""Fail-closed bridge from the current P3 snapshot to P6 backtesting.

P3 v1 is a single historical decision cutoff.  It deliberately omits market
rule/security-event roots and its corporate-action dataset has no accounting
authority.  This module makes that mismatch inspectable instead of allowing a
caller to promote P3/P5 research output into a trusted historical backtest.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ashare_decision_engine.backtest.contracts import (
    BacktestContractError,
    BacktestReadiness,
    canonical_sha256,
)
from ashare_decision_engine.data.decision_snapshot import (
    DecisionInputSnapshot,
    ModuleInputStatus,
    ModuleState,
)

_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class BacktestSourceGate(BaseModel):
    """Content-addressed explanation of why P3 v1 is not a trusted P6 history."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    format_version: Literal["backtest-source-gate.v1"] = "backtest-source-gate.v1"
    gate_id: Annotated[str, Field(pattern=_SHA256.pattern)]
    snapshot_id: Annotated[str, Field(pattern=_SHA256.pattern)]
    trusted_real_history_ready: Literal[False] = False
    readiness: Literal[BacktestReadiness.RESEARCH_ONLY_DEGRADED] = (
        BacktestReadiness.RESEARCH_ONLY_DEGRADED
    )
    blockers: Annotated[tuple[str, ...], Field(min_length=1)]
    source_semantics: Literal[
        "P3_SINGLE_CUTOFF_RESEARCH_INPUT_NOT_LONGITUDINAL_EXECUTION_EVIDENCE"
    ] = "P3_SINGLE_CUTOFF_RESEARCH_INPUT_NOT_LONGITUDINAL_EXECUTION_EVIDENCE"

    @model_validator(mode="after")
    def validate_gate(self) -> Self:
        if self.blockers != tuple(sorted(set(self.blockers))):
            raise ValueError("backtest source blockers must be sorted and unique")
        payload = self.model_dump(mode="python", exclude={"gate_id"})
        if self.gate_id != canonical_sha256("backtest-source-gate.v1", payload):
            raise ValueError("gate_id does not match canonical gate content")
        return self


def assess_decision_snapshot_backtest_readiness(
    snapshot: DecisionInputSnapshot,
) -> BacktestSourceGate:
    """Return the immutable P3→P6 blocker report; never construct a request."""

    if type(snapshot) is not DecisionInputSnapshot:
        raise TypeError("snapshot must be a DecisionInputSnapshot")
    try:
        canonical = DecisionInputSnapshot.model_validate(
            snapshot.model_dump(mode="python", exclude_none=False),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as error:
        raise BacktestContractError(
            "decision snapshot failed defensive integrity validation"
        ) from error
    blockers = derive_backtest_source_blockers(
        history_coverage_attested=canonical.history_coverage_attested,
        module_states=canonical.module_states,
    )
    payload = {
        "format_version": "backtest-source-gate.v1",
        "snapshot_id": canonical.snapshot_id,
        "trusted_real_history_ready": False,
        "readiness": BacktestReadiness.RESEARCH_ONLY_DEGRADED,
        "blockers": blockers,
        "source_semantics": (
            "P3_SINGLE_CUTOFF_RESEARCH_INPUT_NOT_LONGITUDINAL_EXECUTION_EVIDENCE"
        ),
    }
    return BacktestSourceGate(
        gate_id=canonical_sha256("backtest-source-gate.v1", payload),
        snapshot_id=canonical.snapshot_id,
        blockers=blockers,
    )


def derive_backtest_source_blockers(
    *,
    history_coverage_attested: bool,
    module_states: tuple[ModuleState, ...],
) -> tuple[str, ...]:
    """Derive only evidence blockers; absence never means clearance."""

    if type(history_coverage_attested) is not bool:
        raise TypeError("history_coverage_attested must be a strict bool")
    if any(type(state) is not ModuleState for state in module_states):
        raise TypeError("module_states must contain only ModuleState values")
    by_module = {state.module: state for state in module_states}
    blockers = {
        "CORPORATE_ACTION_ACCOUNTING_UNRECONCILED",
        "P3_SINGLE_CUTOFF_NOT_LONGITUDINAL_BACKTEST_INPUT",
    }
    if not history_coverage_attested:
        blockers.add("HISTORY_COVERAGE_UNATTESTED")
    for module, code in (
        ("market_rule", "MARKET_RULE_INPUT_NOT_BOUND"),
        ("security_trading_event", "SECURITY_TRADING_EVENT_INPUT_NOT_BOUND"),
    ):
        state = by_module.get(module)
        if state is None or state.status is not ModuleInputStatus.ENABLED:
            blockers.add(code)
    return tuple(sorted(blockers))


__all__ = [
    "BacktestSourceGate",
    "assess_decision_snapshot_backtest_readiness",
    "derive_backtest_source_blockers",
]
