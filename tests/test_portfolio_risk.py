from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, localcontext
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.features.adjusted_returns import AdjustedDailyReturnBatch
from ashare_decision_engine.features.portfolio_risk import (
    UNRESOLVED_CORRELATION_CLUSTER_ID,
    PairCorrelationStatus,
    PortfolioRiskIntegrityError,
    PortfolioRiskPolicy,
    PortfolioRiskResult,
    calculate_portfolio_risk,
)
from test_adjusted_returns import _bar, _catalog, _derive, _factor

SHANGHAI = ZoneInfo("Asia/Shanghai")
DECISION_TIME = datetime(2026, 9, 4, 8, 30, tzinfo=SHANGHAI)
DATES = (date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3))
A = "000001.SZ"
B = "000002.SZ"
C = "600001.SH"


def _policy(**updates: Any) -> PortfolioRiskPolicy:
    values: dict[str, object] = {
        "policy_version": "portfolio-risk-test.v1",
        "annualization_sessions": 2,
        "lookback_sessions": 2,
        "minimum_symbol_observations": 2,
        "minimum_pair_overlap": 2,
        "positive_correlation_threshold": Decimal("0.80"),
        "metric_quantum": Decimal("0.000000000001"),
    }
    values.update(updates)
    return PortfolioRiskPolicy(**values)  # type: ignore[arg-type]


def _risk_batch(
    paths: dict[str, tuple[tuple[date, str], ...]],
    *,
    decision_time: datetime = DECISION_TIME,
    output_start_date: date | None = None,
    symbols: tuple[str, ...] | None = None,
    qualities: dict[DatasetName, QualityStatus] | None = None,
    reverse_inputs: bool = False,
) -> AdjustedDailyReturnBatch:
    bars = [
        _bar(trade_date, close, symbol=symbol)
        for symbol, path in paths.items()
        for trade_date, close in path
    ]
    factors = [
        _factor(trade_date, "1", symbol=symbol)
        for symbol, path in paths.items()
        for trade_date, _ in path
    ]
    if reverse_inputs:
        bars.reverse()
        factors.reverse()
    all_dates = tuple(trade_date for path in paths.values() for trade_date, _ in path)
    start = min(all_dates)
    end = max(all_dates)
    return _derive(
        _catalog(
            bars,
            factors,
            decision_time=decision_time,
            qualities=qualities,
        ),
        history_start_date=start,
        output_start_date=output_start_date or sorted(set(all_dates))[1],
        end_date=end,
        symbols=symbols or tuple(sorted(paths)),
    )


def _three_symbol_batch(*, reverse_inputs: bool = False) -> AdjustedDailyReturnBatch:
    return _risk_batch(
        {
            A: ((DATES[0], "100"), (DATES[1], "110"), (DATES[2], "99")),
            B: ((DATES[0], "100"), (DATES[1], "120"), (DATES[2], "96")),
            C: ((DATES[0], "100"), (DATES[1], "90"), (DATES[2], "99")),
        },
        reverse_inputs=reverse_inputs,
    )


def test_exact_risk_statistics_pair_correlations_and_clusters() -> None:
    result = calculate_portfolio_risk(_three_symbol_batch(), policy=_policy())

    by_symbol = {item.symbol: item for item in result.symbol_metrics}
    assert by_symbol[A].annualized_volatility == Decimal("0.200000000000")
    assert by_symbol[A].annualized_downside_volatility == Decimal("0.100000000000")
    assert by_symbol[A].maximum_drawdown == Decimal("-0.100000000000")
    assert by_symbol[B].annualized_volatility == Decimal("0.400000000000")
    assert by_symbol[B].annualized_downside_volatility == Decimal("0.200000000000")
    assert by_symbol[B].maximum_drawdown == Decimal("-0.200000000000")

    pairs = {(item.left_symbol, item.right_symbol): item for item in result.pair_correlations}
    assert pairs[A, B].correlation == Decimal("1.000000000000")
    assert pairs[A, B].positive_threshold_edge is True
    assert pairs[A, C].correlation == Decimal("-1.000000000000")
    assert pairs[A, C].positive_threshold_edge is False
    assert pairs[B, C].correlation == Decimal("-1.000000000000")
    assert tuple(cluster.symbols for cluster in result.clusters) == ((A, B), (C,))
    assert all(not cluster.unresolved for cluster in result.clusters)
    assert result.as_of_date == DATES[-1]
    assert result.decision_time == DECISION_TIME.astimezone(UTC)
    assert result.warnings == ()


def test_positive_threshold_graph_uses_transitive_connected_components() -> None:
    dates = (*DATES, date(2026, 9, 4))
    batch = _risk_batch(
        {
            A: tuple(zip(dates, ("100", "110", "99", "99"), strict=True)),
            B: tuple(zip(dates, ("100", "110", "110", "99"), strict=True)),
            C: tuple(zip(dates, ("100", "100", "110", "99"), strict=True)),
        },
        decision_time=datetime(2026, 9, 5, 8, 30, tzinfo=SHANGHAI),
    )
    result = calculate_portfolio_risk(
        batch,
        policy=_policy(
            annualization_sessions=3,
            lookback_sessions=3,
            minimum_symbol_observations=3,
            minimum_pair_overlap=3,
            positive_correlation_threshold=Decimal("0.40"),
        ),
    )

    pairs = {(item.left_symbol, item.right_symbol): item for item in result.pair_correlations}
    assert pairs[A, B].positive_threshold_edge is True
    assert pairs[B, C].positive_threshold_edge is True
    assert pairs[A, C].positive_threshold_edge is False
    assert tuple(cluster.symbols for cluster in result.clusters) == ((A, B, C),)


def test_lookback_uses_only_the_last_n_ok_observations() -> None:
    dates = (*DATES, date(2026, 9, 4))
    batch = _risk_batch(
        {A: tuple(zip(dates, ("100", "200", "220", "198"), strict=True))},
        decision_time=datetime(2026, 9, 5, 8, 30, tzinfo=SHANGHAI),
    )

    result = calculate_portfolio_risk(batch, policy=_policy())
    metric = result.symbol_metrics[0]

    assert metric.observation_count == 2
    assert metric.observed_start_date == dates[2]
    assert metric.observed_end_date == dates[3]
    assert metric.annualized_volatility == Decimal("0.200000000000")
    assert metric.maximum_drawdown == Decimal("-0.100000000000")


def test_under_observed_symbols_share_one_unresolved_cluster() -> None:
    batch = _risk_batch(
        {
            A: ((DATES[0], "100"), (DATES[1], "110"), (DATES[2], "99")),
            B: ((DATES[0], "100"), (DATES[2], "110")),
            C: ((DATES[0], "100"), (DATES[2], "90")),
        }
    )

    result = calculate_portfolio_risk(batch, policy=_policy())
    by_symbol = {item.symbol: item for item in result.symbol_metrics}
    unresolved = next(cluster for cluster in result.clusters if cluster.unresolved)

    assert unresolved.cluster_id == UNRESOLVED_CORRELATION_CLUSTER_ID
    assert unresolved.symbols == (B, C)
    assert by_symbol[B].cluster_id == by_symbol[C].cluster_id
    assert by_symbol[B].risk_metrics_available is False
    assert by_symbol[C].risk_metrics_available is False
    assert by_symbol[A].correlation_resolved is True
    assert result.warnings == (
        "INSUFFICIENT_PAIR_OVERLAP",
        "INSUFFICIENT_RISK_OBSERVATIONS",
        "UNRESOLVED_CORRELATION",
    )


def test_sufficient_symbols_with_inadequate_pair_overlap_fail_closed_together() -> None:
    dates = tuple(date(2026, 9, day) for day in range(1, 6))
    batch = _risk_batch(
        {
            A: ((dates[0], "100"), (dates[1], "110"), (dates[2], "99")),
            B: ((dates[0], "100"), (dates[3], "120"), (dates[4], "96")),
        },
        decision_time=datetime(2026, 9, 6, 8, 30, tzinfo=SHANGHAI),
        output_start_date=dates[1],
    )

    result = calculate_portfolio_risk(batch, policy=_policy())

    assert result.pair_correlations[0].status is PairCorrelationStatus.INSUFFICIENT_OVERLAP
    assert len(result.clusters) == 1
    assert result.clusters[0].cluster_id == UNRESOLVED_CORRELATION_CLUSTER_ID
    assert result.clusters[0].symbols == (A, B)


def test_positive_edge_into_unresolved_symbol_propagates_to_prevent_cap_bypass() -> None:
    fourth_date = date(2026, 9, 4)
    batch = _risk_batch(
        {
            A: (
                (DATES[0], "100"),
                (DATES[1], "110"),
                (DATES[2], "99"),
                (fourth_date, "108.9"),
            ),
            B: ((DATES[0], "100"), (DATES[1], "110"), (DATES[2], "99")),
        },
        decision_time=datetime(2026, 9, 5, 8, 30, tzinfo=SHANGHAI),
    )
    policy = _policy(
        lookback_sessions=3,
        minimum_symbol_observations=3,
        minimum_pair_overlap=2,
    )

    result = calculate_portfolio_risk(batch, policy=policy)

    assert result.pair_correlations[0].positive_threshold_edge is True
    assert len(result.clusters) == 1
    assert result.clusters[0].cluster_id == UNRESOLVED_CORRELATION_CLUSTER_ID
    assert result.clusters[0].symbols == (A, B)


def test_zero_variance_pair_is_unresolved_instead_of_zero_correlation() -> None:
    batch = _risk_batch(
        {
            A: ((DATES[0], "100"), (DATES[1], "100"), (DATES[2], "100")),
            B: ((DATES[0], "100"), (DATES[1], "110"), (DATES[2], "99")),
        }
    )

    result = calculate_portfolio_risk(batch, policy=_policy())

    pair = result.pair_correlations[0]
    assert pair.status is PairCorrelationStatus.UNDEFINED_ZERO_VARIANCE
    assert pair.correlation is None
    assert result.clusters[0].cluster_id == UNRESOLVED_CORRELATION_CLUSTER_ID
    assert result.clusters[0].symbols == (A, B)
    assert "UNDEFINED_ZERO_VARIANCE_CORRELATION" in result.warnings


def test_result_is_independent_of_source_order_and_decimal_context() -> None:
    forward = calculate_portfolio_risk(_three_symbol_batch(), policy=_policy())
    reversed_batch = _three_symbol_batch(reverse_inputs=True)
    with localcontext() as context:
        context.prec = 3
        context.rounding = ROUND_DOWN
        constrained = calculate_portfolio_risk(reversed_batch, policy=_policy())

    assert constrained == forward
    assert constrained.risk_id == forward.risk_id
    assert constrained.input_content_sha256 == forward.input_content_sha256


def test_quality_and_exact_content_are_bound_into_result_identity() -> None:
    green = calculate_portfolio_risk(_three_symbol_batch(), policy=_policy())
    amber_batch = _risk_batch(
        {
            A: ((DATES[0], "100"), (DATES[1], "110"), (DATES[2], "99")),
            B: ((DATES[0], "100"), (DATES[1], "120"), (DATES[2], "96")),
            C: ((DATES[0], "100"), (DATES[1], "90"), (DATES[2], "99")),
        },
        qualities={DatasetName.DAILY_BAR: QualityStatus.AMBER},
    )
    amber = calculate_portfolio_risk(amber_batch, policy=_policy())

    assert amber.quality_status is QualityStatus.AMBER
    assert amber.warnings == ("INPUT_QUALITY_AMBER",)
    assert amber.input_content_sha256 != green.input_content_sha256
    assert amber.risk_id != green.risk_id


def test_policy_is_decimal_only_bounded_and_content_addressed() -> None:
    policy = _policy()
    assert len(policy.policy_sha256) == 64
    equivalent = _policy(
        positive_correlation_threshold=Decimal("0.800"),
        metric_quantum=Decimal("0.0000000000010"),
    )
    assert equivalent == policy
    assert equivalent.policy_sha256 == policy.policy_sha256
    assert (
        calculate_portfolio_risk(_three_symbol_batch(), policy=equivalent).risk_id
        == calculate_portfolio_risk(_three_symbol_batch(), policy=policy).risk_id
    )

    with pytest.raises(ValidationError, match="explicit Decimal"):
        _policy(positive_correlation_threshold=0.8)
    with pytest.raises(ValidationError, match="cannot exceed lookback"):
        _policy(lookback_sessions=2, minimum_symbol_observations=3)
    with pytest.raises(ValidationError, match="cannot exceed lookback"):
        _policy(lookback_sessions=2, minimum_pair_overlap=3)
    with pytest.raises(ValidationError, match="power of ten"):
        _policy(metric_quantum=Decimal("0.03"))


def test_same_day_or_post_cutoff_evidence_is_rejected() -> None:
    same_day_decision = datetime(2026, 9, 3, 18, tzinfo=SHANGHAI)
    same_day = _three_symbol_batch_for_decision(same_day_decision)
    with pytest.raises(
        PortfolioRiskIntegrityError,
        match="must end before the Shanghai decision date",
    ):
        calculate_portfolio_risk(same_day, policy=_policy())

    tampered = _three_symbol_batch()
    rows = tampered.table.to_pylist()
    rows[-1]["available_at"] = tampered.decision_time + timedelta(microseconds=1)
    object.__setattr__(tampered, "table", pa.Table.from_pylist(rows, schema=tampered.table.schema))
    with pytest.raises(
        PortfolioRiskIntegrityError,
        match="defensive integrity validation",
    ):
        calculate_portfolio_risk(tampered, policy=_policy())


def _three_symbol_batch_for_decision(decision_time: datetime) -> AdjustedDailyReturnBatch:
    return _risk_batch(
        {
            A: ((DATES[0], "100"), (DATES[1], "110"), (DATES[2], "99")),
            B: ((DATES[0], "100"), (DATES[1], "120"), (DATES[2], "96")),
            C: ((DATES[0], "100"), (DATES[1], "90"), (DATES[2], "99")),
        },
        decision_time=decision_time,
    )


def test_public_boundary_rejects_noncanonical_types_and_rehashed_tampering() -> None:
    policy = _policy()
    with pytest.raises(TypeError, match="factory-produced"):
        calculate_portfolio_risk(object(), policy=policy)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="PortfolioRiskPolicy"):
        calculate_portfolio_risk(_three_symbol_batch(), policy=object())  # type: ignore[arg-type]

    result = calculate_portfolio_risk(_three_symbol_batch(), policy=policy)
    result.require_integrity()
    reconstructed = PortfolioRiskResult.model_validate(
        result.model_dump(mode="python", exclude_none=False),
        strict=True,
    )
    with pytest.raises(PortfolioRiskIntegrityError, match="factory-produced"):
        reconstructed.require_integrity()
    copied = result.model_copy(update={"_factory_seal": "forged"})
    with pytest.raises(PortfolioRiskIntegrityError, match="factory-produced"):
        copied.require_integrity()
    payload = result.model_dump(mode="python", exclude_none=False)
    payload["risk_id"] = "0" * 64
    with pytest.raises(ValidationError, match="risk_id does not match"):
        PortfolioRiskResult.model_validate(payload, strict=True)


def test_portfolio_risk_module_has_no_forecast_dependency() -> None:
    module_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "ashare_decision_engine"
        / "features"
        / "portfolio_risk.py"
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imported_modules = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imported_modules.update(
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    )
    assert not any(
        module == "ashare_decision_engine.forecast"
        or module.startswith("ashare_decision_engine.forecast.")
        for module in imported_modules
    )
