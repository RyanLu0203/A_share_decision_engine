from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal, getcontext

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.forecast.contracts import (
    ForecastFeatureRow,
    ForecastFeatureValue,
    ForecastInputMode,
    ForecastReadiness,
    canonical_forecast_sha256,
    create_forecast_feature_panel,
    create_forecast_feature_row,
    create_forecast_feature_schema,
    create_forecast_source_gate,
)

_SNAPSHOT = "1" * 64
_SECTOR = "2" * 64
_DISCOVERY = "3" * 64


def _row(
    symbol: str,
    *,
    decision_snapshot_id: str = _SNAPSHOT,
    market_sector_baseline_id: str = _SECTOR,
    stock_discovery_baseline_id: str = _DISCOVERY,
) -> ForecastFeatureRow:
    return create_forecast_feature_row(
        policy_version="forecast-policy.v1",
        feature_set_version="forecast-features.v1",
        decision_snapshot_id=decision_snapshot_id,
        market_sector_baseline_id=market_sector_baseline_id,
        stock_discovery_baseline_id=stock_discovery_baseline_id,
        decision_time=datetime(2024, 1, 3, 0, 30, tzinfo=UTC),
        as_of_date=date(2024, 1, 2),
        symbol=symbol,
        exchange=Exchange.SSE if symbol.endswith("SH") else Exchange.SZSE,
        quality_status=QualityStatus.GREEN,
        candidate_eligible=True,
        features=(ForecastFeatureValue(name="momentum", value=Decimal("0.25")),),
    )


def test_source_gate_is_closed_frozen_and_never_policy_authorized() -> None:
    gate = create_forecast_source_gate(
        input_mode=ForecastInputMode.P3_P5_RESEARCH,
        source_ids=(_DISCOVERY,),
        historical_universe_coverage_attested=True,
        historical_session_calendar_attested=True,
        benchmark_history_attested=True,
        corporate_action_reconciliation_attested=True,
    )

    assert gate.readiness is ForecastReadiness.RESEARCH_ONLY_DEGRADED
    assert gate.blockers == ("P3_P5_RESEARCH_INPUT_NOT_PROMOTABLE",)
    assert gate.policy_use_authorized is False
    with pytest.raises(ValidationError):
        gate.policy_use_authorized = True  # type: ignore[assignment]


def test_feature_panel_is_deterministic_for_row_input_order() -> None:
    schema = create_forecast_feature_schema(
        feature_set_version="forecast-features.v1",
        feature_names=("momentum",),
    )
    gate = create_forecast_source_gate(
        input_mode=ForecastInputMode.SYNTHETIC_CLOSED,
        source_ids=(_DISCOVERY,),
        historical_universe_coverage_attested=True,
        historical_session_calendar_attested=True,
        benchmark_history_attested=True,
        corporate_action_reconciliation_attested=True,
    )
    first = _row("600000.SH")
    second = _row("000001.SZ")

    panel_a = create_forecast_feature_panel(
        policy_version="forecast-policy.v1",
        schema=schema,
        source_gate=gate,
        rows=(first, second),
    )
    panel_b = create_forecast_feature_panel(
        policy_version="forecast-policy.v1",
        schema=schema,
        source_gate=gate,
        rows=(second, first),
    )

    assert panel_a.panel_id == panel_b.panel_id
    assert tuple(row.symbol for row in panel_a.rows) == ("000001.SZ", "600000.SH")
    assert panel_a.readiness is ForecastReadiness.SYNTHETIC_VALIDATED
    assert panel_a.policy_use_authorized is False


def test_feature_panel_requires_one_cross_sectional_lineage_per_date() -> None:
    schema = create_forecast_feature_schema(
        feature_set_version="forecast-features.v1",
        feature_names=("momentum",),
    )
    gate = create_forecast_source_gate(
        input_mode=ForecastInputMode.SYNTHETIC_CLOSED,
        source_ids=(_DISCOVERY, "6" * 64),
        historical_universe_coverage_attested=True,
        historical_session_calendar_attested=True,
        benchmark_history_attested=True,
        corporate_action_reconciliation_attested=True,
    )
    inconsistent = _row(
        "000001.SZ",
        decision_snapshot_id="4" * 64,
        market_sector_baseline_id="5" * 64,
        stock_discovery_baseline_id="6" * 64,
    )

    with pytest.raises(ValidationError, match="one exact source-lineage tuple"):
        create_forecast_feature_panel(
            policy_version="forecast-policy.v1",
            schema=schema,
            source_gate=gate,
            rows=(_row("600000.SH"), inconsistent),
        )


def test_feature_row_rejects_a_post_open_decision_clock() -> None:
    with pytest.raises(ValidationError, match="exactly 08:30"):
        create_forecast_feature_row(
            policy_version="forecast-policy.v1",
            feature_set_version="forecast-features.v1",
            decision_snapshot_id=_SNAPSHOT,
            market_sector_baseline_id=_SECTOR,
            stock_discovery_baseline_id=_DISCOVERY,
            decision_time=datetime(2024, 1, 3, 6, 59, tzinfo=UTC),
            as_of_date=date(2024, 1, 2),
            symbol="600000.SH",
            exchange=Exchange.SSE,
            quality_status=QualityStatus.GREEN,
            candidate_eligible=True,
            features=(
                ForecastFeatureValue(name="momentum", value=Decimal("0.25")),
            ),
        )

    with pytest.raises(ValidationError, match="must precede decision_date"):
        create_forecast_feature_row(
            policy_version="forecast-policy.v1",
            feature_set_version="forecast-features.v1",
            decision_snapshot_id=_SNAPSHOT,
            market_sector_baseline_id=_SECTOR,
            stock_discovery_baseline_id=_DISCOVERY,
            decision_time=datetime(2024, 1, 3, 0, 30, tzinfo=UTC),
            as_of_date=date(2024, 1, 3),
            symbol="600000.SH",
            exchange=Exchange.SSE,
            quality_status=QualityStatus.GREEN,
            candidate_eligible=True,
            features=(
                ForecastFeatureValue(name="momentum", value=Decimal("0.25")),
            ),
        )


def test_canonical_hash_is_domain_separated_and_decimal_context_independent() -> None:
    previous_precision = getcontext().prec
    try:
        getcontext().prec = 3
        first = canonical_forecast_sha256("forecast-domain-a.v1", Decimal("1.2300"))
        getcontext().prec = 50
        second = canonical_forecast_sha256("forecast-domain-a.v1", Decimal("1.23"))
    finally:
        getcontext().prec = previous_precision

    assert first == second
    assert first != canonical_forecast_sha256("forecast-domain-b.v1", Decimal("1.23"))
    with pytest.raises(TypeError, match="unsupported canonical forecast value"):
        canonical_forecast_sha256("forecast-domain-a.v1", 1.23)
