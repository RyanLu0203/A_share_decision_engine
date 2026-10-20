"""PIT-bound market-regime calculation over trusted canonical market inputs."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException
from typing import Protocol, cast

from ashare_decision_engine.config import MarketRegimeConfig
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.expected_universe import (
    ExpectedUniverseSnapshot,
    UniverseCoverageStatus,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.decision._market_regime_contracts import (
    _COMPONENT_ORDER,
    _LABEL_ORDER,
    _RESULT_FACTORY_TOKEN,
    _WARNING_ORDER,
    MARKET_REGIME_SCHEMA_VERSION,
    ComponentAvailability,
    ComponentScore,
    ConfidenceBreakdown,
    ConfidencePolicy,
    ExposureBand,
    InputLineage,
    MarketRegimeError,
    MarketRegimeIntegrityError,
    MarketRegimePolicy,
    MarketRegimeResult,
    MetricValue,
    MinimumCoveragePolicy,
    NormalizationPolicy,
    PriorRegimeState,
    RegimeComponent,
    RegimeExposureBandsPolicy,
    RegimeFormulaPolicy,
    RegimeHysteresisPolicy,
    RegimeLabel,
    RegimeLineage,
    RegimeReadiness,
    RegimeStressPolicy,
    RegimeThresholdPolicy,
    RegimeWarning,
    RegimeWeightPolicy,
    RegimeWindowPolicy,
    _aware_utc,
    _canonical_json_bytes,
    _clamp_unit,
    _clamp_zero_one,
    _maximum_drawdown,
    _mean,
    _median,
    _metrics,
    _positive_share,
    _quantize,
    _regime_hash,
    _require_finite_decimal,
    _require_nonnegative_decimal,
    _require_positive_decimal,
    _result_payload_from_fields,
    _sample_standard_deviation,
    _sqrt,
)
from ashare_decision_engine.features.adjusted_returns import (
    AdjustedDailyReturnBatch,
    AdjustedReturnStatus,
)
from ashare_decision_engine.features.market_inputs import (
    MarketCatalogAttestation,
    MarketFeatureInput,
)
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef


class _RegimeMarketAttestation(MarketCatalogAttestation, Protocol):
    """The stronger head identity required by the regime lineage boundary."""

    @property
    def reference(self) -> ManifestRef: ...

    @property
    def dataset_version(self) -> str: ...

    @property
    def dataset_content_hash(self) -> str: ...


@dataclass(frozen=True, slots=True)
class _DomesticScores:
    trend_raw: Decimal
    trend_normalized: Decimal
    trend_metrics: tuple[MetricValue, ...]
    trend_observations: int
    breadth_raw: Decimal
    breadth_normalized: Decimal
    breadth_metrics: tuple[MetricValue, ...]
    breadth_observations: int
    liquidity_raw: Decimal
    liquidity_normalized: Decimal
    liquidity_metrics: tuple[MetricValue, ...]
    liquidity_observations: int
    stress_raw: Decimal
    stress_normalized: Decimal
    stress_metrics: tuple[MetricValue, ...]
    stress_observations: int
    style_raw: Decimal
    style_normalized: Decimal
    style_metrics: tuple[MetricValue, ...]
    style_observations: int
    hard_stress_triggers: tuple[str, ...]
    history_session_count: int
    latest_return_coverage: Decimal
    indicator_coverage: Decimal
    minimum_horizon_symbol_coverage: Decimal
    minimum_historical_daily_coverage: Decimal


def calculate_market_regime(
    *,
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    policy: MarketRegimePolicy,
    previous: PriorRegimeState | None = None,
    reference_quality_status: QualityStatus = QualityStatus.GREEN,
) -> MarketRegimeResult:
    """Calculate one historical market regime from closed, canonical inputs.

    All source rows were already bounded by the verified catalog decision time.
    This function independently requires identical decision time, date and
    symbol scopes, and never reads beyond ``adjusted_returns.end_date``.
    """

    _require_input_types(
        expected_universe,
        adjusted_returns,
        daily_bars,
        daily_indicators,
        policy,
        previous,
        reference_quality_status,
    )
    _require_matching_scopes(
        expected_universe,
        adjusted_returns,
        daily_bars,
        daily_indicators,
        policy=policy,
        previous=previous,
    )
    scores = _calculate_domestic_scores(
        adjusted_returns=adjusted_returns,
        daily_bars=daily_bars,
        daily_indicators=daily_indicators,
        policy=policy,
    )
    configured = policy.weights.as_mapping()
    effective = _effective_weights(configured, quantum=policy.numeric_quantum)
    domestic_values: dict[RegimeComponent, tuple[Decimal, Decimal, tuple[MetricValue, ...], int]] = {
        RegimeComponent.TREND: (
            scores.trend_raw,
            scores.trend_normalized,
            scores.trend_metrics,
            scores.trend_observations,
        ),
        RegimeComponent.BREADTH: (
            scores.breadth_raw,
            scores.breadth_normalized,
            scores.breadth_metrics,
            scores.breadth_observations,
        ),
        RegimeComponent.LIQUIDITY: (
            scores.liquidity_raw,
            scores.liquidity_normalized,
            scores.liquidity_metrics,
            scores.liquidity_observations,
        ),
        RegimeComponent.VOLATILITY_STRESS: (
            scores.stress_raw,
            scores.stress_normalized,
            scores.stress_metrics,
            scores.stress_observations,
        ),
        RegimeComponent.STYLE_RELATIVE_STRENGTH: (
            scores.style_raw,
            scores.style_normalized,
            scores.style_metrics,
            scores.style_observations,
        ),
    }
    components: list[ComponentScore] = []
    for component in _COMPONENT_ORDER[:-1]:
        raw, normalized, metrics, observations = domestic_values[component]
        components.append(
            ComponentScore(
                component=component,
                availability=ComponentAvailability.AVAILABLE,
                raw=_quantize(raw, policy.numeric_quantum),
                normalized=_quantize(normalized, policy.numeric_quantum),
                configured_weight=configured[component],
                effective_weight=effective[component],
                contribution=_quantize(
                    _quantize(normalized, policy.numeric_quantum) * effective[component],
                    policy.numeric_quantum,
                ),
                observation_count=observations,
                metrics=metrics,
            )
        )
    components.append(
        ComponentScore(
            component=RegimeComponent.EXTERNAL_RISK,
            availability=ComponentAvailability.UNAVAILABLE,
            raw=None,
            normalized=None,
            configured_weight=configured[RegimeComponent.EXTERNAL_RISK],
            effective_weight=Decimal(0),
            contribution=Decimal(0),
            observation_count=0,
            metrics=(),
        )
    )
    composite = _quantize(
        sum((component.contribution for component in components), Decimal(0)),
        policy.numeric_quantum,
    )
    # Preserve the exact contribution identity after the final composite quantization.
    contribution_delta = composite - sum(
        (component.contribution for component in components), Decimal(0)
    )
    if contribution_delta:
        residual_index = max(
            index
            for index, item in enumerate(components)
            if item.effective_weight > 0
        )
        residual_component = components[residual_index]
        components[residual_index] = ComponentScore(
            component=residual_component.component,
            availability=residual_component.availability,
            raw=residual_component.raw,
            normalized=residual_component.normalized,
            configured_weight=residual_component.configured_weight,
            effective_weight=residual_component.effective_weight,
            contribution=residual_component.contribution + contribution_delta,
            observation_count=residual_component.observation_count,
            metrics=residual_component.metrics,
        )

    candidate = _candidate_label(
        composite,
        breadth=scores.breadth_normalized,
        style=scores.style_normalized,
        policy=policy,
    )
    label, retained = _apply_hysteresis(
        candidate=candidate,
        composite=composite,
        breadth=scores.breadth_normalized,
        style=scores.style_normalized,
        hard_stress=bool(scores.hard_stress_triggers),
        previous=previous,
        policy=policy,
    )
    warnings, readiness = _warnings_and_readiness(
        expected_universe=expected_universe,
        adjusted_returns=adjusted_returns,
        daily_bars=daily_bars,
        daily_indicators=daily_indicators,
        scores=scores,
        policy=policy,
        hysteresis_retained=retained,
        reference_quality_status=reference_quality_status,
    )
    confidence = _confidence(
        components=tuple(components),
        scores=scores,
        composite=composite,
        transitioned=previous is not None and label is not previous.label,
        qualities=(
            adjusted_returns.quality_status,
            daily_bars.quality_status,
            daily_indicators.quality_status,
            reference_quality_status,
        ),
        policy=policy,
    )
    lineage = _lineage(
        expected_universe,
        adjusted_returns,
        daily_bars,
        daily_indicators,
        reference_quality_status=reference_quality_status,
    )
    result_fields: dict[str, object] = {
        "schema_version": MARKET_REGIME_SCHEMA_VERSION,
        "policy_version": policy.version,
        "policy_sha256": policy.policy_sha256,
        "formula_version": policy.formula.version,
        "decision_time": adjusted_returns.decision_time,
        "as_of_date": adjusted_returns.end_date,
        "readiness": readiness,
        "components": tuple(components),
        "composite": composite,
        "label": label,
        "exposure_band": policy.exposure_bands.as_mapping()[label],
        "confidence": confidence,
        "previous_label": None if previous is None else previous.label,
        "previous_as_of_date": None if previous is None else previous.as_of_date,
        "previous_regime_id": None if previous is None else previous.regime_id,
        "previous_decision_time": None if previous is None else previous.decision_time,
        "previous_universe_hash": None if previous is None else previous.universe_hash,
        "previous_symbol_scope_hash": (
            None if previous is None else previous.symbol_scope_hash
        ),
        "previous_requested_exchanges": (
            None if previous is None else previous.requested_exchanges
        ),
        "previous_covered_exchanges": (
            None if previous is None else previous.covered_exchanges
        ),
        "hysteresis_retained": retained,
        "stress_triggers": scores.hard_stress_triggers,
        "warnings": warnings,
        "lineage": lineage,
    }
    provisional = _result_payload_from_fields(result_fields)
    return MarketRegimeResult(
        schema_version=MARKET_REGIME_SCHEMA_VERSION,
        policy_version=policy.version,
        policy_sha256=policy.policy_sha256,
        formula_version=policy.formula.version,
        regime_id=_regime_hash(provisional),
        decision_time=adjusted_returns.decision_time,
        as_of_date=adjusted_returns.end_date,
        readiness=readiness,
        components=tuple(components),
        composite=composite,
        label=label,
        exposure_band=policy.exposure_bands.as_mapping()[label],
        confidence=confidence,
        previous_label=None if previous is None else previous.label,
        previous_as_of_date=None if previous is None else previous.as_of_date,
        previous_regime_id=None if previous is None else previous.regime_id,
        previous_decision_time=None if previous is None else previous.decision_time,
        previous_universe_hash=None if previous is None else previous.universe_hash,
        previous_symbol_scope_hash=(
            None if previous is None else previous.symbol_scope_hash
        ),
        previous_requested_exchanges=(
            None if previous is None else previous.requested_exchanges
        ),
        previous_covered_exchanges=(
            None if previous is None else previous.covered_exchanges
        ),
        hysteresis_retained=retained,
        stress_triggers=scores.hard_stress_triggers,
        warnings=warnings,
        lineage=lineage,
        _factory_token=_RESULT_FACTORY_TOKEN,
    )


def market_regime_policy_from_config(config: MarketRegimeConfig) -> MarketRegimePolicy:
    """Convert the strict application config into the Decimal policy contract.

    Conversion is intentionally field-by-field.  In particular, every Pydantic
    float crosses the deterministic numeric boundary through ``Decimal(str(x))``
    rather than the binary float constructor.
    """

    if type(config) is not MarketRegimeConfig:
        raise TypeError("config must be a MarketRegimeConfig")

    def decimal(value: float) -> Decimal:
        return Decimal(str(value))

    return MarketRegimePolicy(
        version=config.version,
        windows=RegimeWindowPolicy(
            trend_short_sessions=config.windows.trend_short_sessions,
            trend_medium_sessions=config.windows.trend_medium_sessions,
            trend_long_sessions=config.windows.trend_long_sessions,
            liquidity_short_sessions=config.windows.liquidity_short_sessions,
            liquidity_baseline_sessions=config.windows.liquidity_baseline_sessions,
            minimum_history_sessions=config.windows.minimum_history_sessions,
        ),
        minimums=MinimumCoveragePolicy(
            cross_section_size=config.minimums.cross_section_size,
            style_cohort_size=config.minimums.style_cohort_size,
            minimum_latest_return_coverage=decimal(
                config.minimums.minimum_latest_return_coverage
            ),
            minimum_indicator_coverage=decimal(config.minimums.minimum_indicator_coverage),
            minimum_horizon_symbol_coverage=decimal(
                config.minimums.minimum_horizon_symbol_coverage
            ),
            minimum_historical_daily_coverage=decimal(
                config.minimums.minimum_historical_daily_coverage
            ),
        ),
        weights=RegimeWeightPolicy(
            trend=decimal(config.weights.trend),
            breadth=decimal(config.weights.breadth),
            liquidity=decimal(config.weights.liquidity),
            volatility_stress=decimal(config.weights.volatility_stress),
            style_relative_strength=decimal(config.weights.style_relative_strength),
            external_risk=decimal(config.weights.external_risk),
        ),
        formula=RegimeFormulaPolicy(
            version=config.formula.version,
            trend_short_weight=decimal(config.formula.trend_weights.short),
            trend_medium_weight=decimal(config.formula.trend_weights.medium),
            trend_long_weight=decimal(config.formula.trend_weights.long),
            breadth_latest_weight=decimal(config.formula.breadth_weights.latest),
            breadth_trailing_weight=decimal(config.formula.breadth_weights.trailing),
            liquidity_amount_weight=decimal(config.formula.liquidity_weights.amount),
            liquidity_turnover_weight=decimal(
                config.formula.liquidity_weights.turnover
            ),
            stress_volatility_weight=decimal(config.formula.stress_weights.volatility),
            stress_drawdown_weight=decimal(config.formula.stress_weights.drawdown),
            stress_down_fraction_weight=decimal(
                config.formula.stress_weights.down_fraction
            ),
        ),
        normalization=NormalizationPolicy(
            trend_return_scale=decimal(config.normalization.trend_return_scale),
            liquidity_change_scale=decimal(config.normalization.liquidity_change_scale),
            style_spread_scale=decimal(config.normalization.style_spread_scale),
            normal_annualized_volatility=decimal(
                config.normalization.normal_annualized_volatility
            ),
            normal_drawdown=decimal(config.normalization.normal_drawdown),
            normal_down_fraction=decimal(config.normalization.normal_down_fraction),
        ),
        thresholds=RegimeThresholdPolicy(
            risk_on_min=decimal(config.thresholds.risk_on_min),
            selective_risk_on_min=decimal(
                config.thresholds.selective_risk_on_min
            ),
            neutral_min=decimal(config.thresholds.neutral_min),
            risk_off_min=decimal(config.thresholds.risk_off_min),
            style_agreement_for_broad_risk_on=decimal(
                config.thresholds.style_agreement_for_broad_risk_on
            ),
        ),
        hysteresis=RegimeHysteresisPolicy(
            margin=decimal(config.hysteresis.margin),
            stress_exit_score=decimal(config.hysteresis.stress_exit_score),
            maximum_prior_gap_days=config.hysteresis.maximum_prior_gap_days,
        ),
        stress=RegimeStressPolicy(
            hard_annualized_volatility=decimal(
                config.stress.hard_annualized_volatility
            ),
            hard_drawdown=decimal(config.stress.hard_drawdown),
            hard_down_fraction=decimal(config.stress.hard_down_fraction),
        ),
        confidence=ConfidencePolicy(
            coverage_weight=decimal(config.confidence.coverage_weight),
            agreement_weight=decimal(config.confidence.agreement_weight),
            boundary_distance_weight=decimal(
                config.confidence.boundary_distance_weight
            ),
            boundary_full_distance=decimal(config.confidence.boundary_full_distance),
            transition_penalty=decimal(config.confidence.transition_penalty),
            quality_amber_multiplier=decimal(
                config.confidence.quality_amber_multiplier
            ),
        ),
        exposure_bands=RegimeExposureBandsPolicy(
            risk_on=ExposureBand(
                decimal(config.exposure_bands.risk_on[0]),
                decimal(config.exposure_bands.risk_on[1]),
            ),
            selective_risk_on=ExposureBand(
                decimal(config.exposure_bands.selective_risk_on[0]),
                decimal(config.exposure_bands.selective_risk_on[1]),
            ),
            neutral=ExposureBand(
                decimal(config.exposure_bands.neutral[0]),
                decimal(config.exposure_bands.neutral[1]),
            ),
            risk_off=ExposureBand(
                decimal(config.exposure_bands.risk_off[0]),
                decimal(config.exposure_bands.risk_off[1]),
            ),
            stress=ExposureBand(
                decimal(config.exposure_bands.stress[0]),
                decimal(config.exposure_bands.stress[1]),
            ),
        ),
        numeric_quantum=decimal(config.numeric_quantum),
    )


def _require_input_types(
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    policy: MarketRegimePolicy,
    previous: PriorRegimeState | None,
    reference_quality_status: QualityStatus,
) -> None:
    if type(expected_universe) is not ExpectedUniverseSnapshot:
        raise TypeError("expected_universe must be an ExpectedUniverseSnapshot")
    try:
        expected_universe.require_manifest_attestation()
    except ValueError as error:
        raise MarketRegimeIntegrityError(
            "expected_universe must carry an intact manifest attestation"
        ) from error
    if type(adjusted_returns) is not AdjustedDailyReturnBatch:
        raise TypeError("adjusted_returns must be an AdjustedDailyReturnBatch")
    if type(daily_bars) is not MarketFeatureInput:
        raise TypeError("daily_bars must be a MarketFeatureInput")
    if type(daily_indicators) is not MarketFeatureInput:
        raise TypeError("daily_indicators must be a MarketFeatureInput")
    if type(policy) is not MarketRegimePolicy:
        raise TypeError("policy must be a MarketRegimePolicy")
    if previous is not None and type(previous) is not PriorRegimeState:
        raise TypeError("previous must be a PriorRegimeState or None")
    if reference_quality_status not in {QualityStatus.GREEN, QualityStatus.AMBER}:
        raise MarketRegimeIntegrityError(
            "reference_quality_status must be GREEN or AMBER"
        )


def _require_matching_scopes(
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    *,
    policy: MarketRegimePolicy,
    previous: PriorRegimeState | None,
) -> None:
    if daily_bars.dataset is not DatasetName.DAILY_BAR:
        raise MarketRegimeIntegrityError("daily_bars has the wrong dataset")
    if daily_indicators.dataset is not DatasetName.DAILY_INDICATOR:
        raise MarketRegimeIntegrityError("daily_indicators has the wrong dataset")
    if not (
        adjusted_returns.decision_time
        == daily_bars.decision_time
        == daily_indicators.decision_time
        == expected_universe.decision_time
    ):
        raise MarketRegimeIntegrityError("all regime inputs must share one decision_time")
    if not (
        daily_bars.start_date
        == daily_indicators.start_date
        == adjusted_returns.history_start_date
        and daily_bars.end_date
        == daily_indicators.end_date
        == adjusted_returns.end_date
    ):
        raise MarketRegimeIntegrityError("all regime inputs must share one history date scope")
    if not adjusted_returns.output_start_date <= adjusted_returns.end_date:
        raise MarketRegimeIntegrityError("adjusted return output scope is invalid")
    if adjusted_returns.symbols is None or not (
        adjusted_returns.symbols
        == daily_bars.symbols
        == daily_indicators.symbols
        == expected_universe.symbols
    ):
        raise MarketRegimeIntegrityError(
            "all regime inputs must exactly match the manifest-attested universe symbols"
        )
    if adjusted_returns.end_date > expected_universe.trade_date:
        raise MarketRegimeIntegrityError(
            "market as_of_date cannot follow the universe calendar trade_date"
        )
    if previous is not None:
        if previous.policy_version != policy.version:
            raise MarketRegimeIntegrityError(
                "previous regime policy_version must match the current policy"
            )
        if previous.policy_sha256 != policy.policy_sha256:
            raise MarketRegimeIntegrityError(
                "previous regime policy hash must match the current policy"
            )
        if previous.decision_time >= adjusted_returns.decision_time:
            raise MarketRegimeIntegrityError(
                "previous regime decision_time must precede the current cutoff"
            )
        if (
            adjusted_returns.symbols is None
            or previous.symbol_scope_hash
            != _symbol_scope_hash(adjusted_returns.symbols)
            or previous.requested_exchanges != expected_universe.requested_exchanges
            or previous.covered_exchanges != expected_universe.covered_exchanges
        ):
            raise MarketRegimeIntegrityError(
                "previous regime universe/symbol scope must match the current run"
            )
        if previous.as_of_date >= adjusted_returns.end_date:
            raise MarketRegimeIntegrityError(
                "previous regime date must be earlier than the current as_of_date"
            )
        if (
            adjusted_returns.end_date - previous.as_of_date
        ).days > policy.hysteresis.maximum_prior_gap_days:
            raise MarketRegimeIntegrityError(
                "previous regime is too stale for the configured hysteresis gap"
            )
    _require_same_attestation(
        adjusted_returns.daily_bar_attestation,
        daily_bars.attestation,
        dataset=DatasetName.DAILY_BAR,
    )


def _require_same_attestation(
    left: MarketCatalogAttestation,
    right: MarketCatalogAttestation,
    *,
    dataset: DatasetName,
) -> None:
    try:
        closed_left = _closed_attestation(left)
        closed_right = _closed_attestation(right)
        left_values = (
            closed_left.dataset,
            closed_left.canonical_schema_fingerprint,
            _aware_utc(closed_left.commit_created_at, field_name="left.commit_created_at"),
            _aware_utc(closed_left.decision_time, field_name="left.decision_time"),
            closed_left.projected_row_count,
            closed_left.effective_quality_status,
            closed_left.reference,
            closed_left.dataset_version,
            closed_left.dataset_content_hash,
        )
        right_values = (
            closed_right.dataset,
            closed_right.canonical_schema_fingerprint,
            _aware_utc(closed_right.commit_created_at, field_name="right.commit_created_at"),
            _aware_utc(closed_right.decision_time, field_name="right.decision_time"),
            closed_right.projected_row_count,
            closed_right.effective_quality_status,
            closed_right.reference,
            closed_right.dataset_version,
            closed_right.dataset_content_hash,
        )
    except AttributeError as error:
        raise MarketRegimeIntegrityError("input attestation is incomplete") from error
    if left_values != right_values or left_values[0] is not dataset:
        raise MarketRegimeIntegrityError("daily-bar lineage does not match adjusted returns")


def _calculate_domestic_scores(
    *,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    policy: MarketRegimePolicy,
) -> _DomesticScores:
    try:
        returns_by_date, returns_by_symbol = _return_maps(adjusted_returns)
        bars_by_date = _daily_bar_maps(daily_bars)
        indicators_by_date = _indicator_maps(daily_indicators)
        dates = tuple(sorted(returns_by_date))
        if len(dates) < policy.windows.minimum_history_sessions:
            raise MarketRegimeError(
                "adjusted returns do not satisfy minimum_history_sessions"
            )
        as_of_date = adjusted_returns.end_date
        if dates[-1] != as_of_date:
            raise MarketRegimeError("adjusted returns have no usable row on as_of_date")
        if not bars_by_date or max(bars_by_date) != as_of_date:
            raise MarketRegimeError("daily bars have no row on as_of_date")
        if not indicators_by_date or max(indicators_by_date) != as_of_date:
            raise MarketRegimeError("daily indicators have no row on as_of_date")

        latest_return_symbols = frozenset(returns_by_date[as_of_date])
        latest_indicator_symbols = frozenset(indicators_by_date[as_of_date])
        expected_count = _expected_symbol_count(
            adjusted_returns.symbols,
            returns_by_date,
            bars_by_date,
            indicators_by_date,
        )
        if len(latest_return_symbols) < policy.minimums.cross_section_size:
            raise MarketRegimeError("latest return cross-section is too small")
        if len(latest_indicator_symbols) < policy.minimums.cross_section_size:
            raise MarketRegimeError("latest indicator cross-section is too small")
        latest_return_coverage = Decimal(len(latest_return_symbols)) / Decimal(expected_count)
        indicator_coverage = Decimal(len(latest_indicator_symbols)) / Decimal(expected_count)

        trend_horizons = (
            policy.windows.trend_short_sessions,
            policy.windows.trend_medium_sessions,
            policy.windows.trend_long_sessions,
        )
        cumulative_by_horizon: dict[int, dict[str, Decimal]] = {}
        trend_medians: dict[int, Decimal] = {}
        horizon_symbol_coverage: dict[int, Decimal] = {}
        for horizon in trend_horizons:
            if len(dates) < horizon:
                continue
            cumulative = _cumulative_returns_by_symbol(
                returns_by_symbol,
                dates[-horizon:],
            )
            if len(cumulative) < policy.minimums.cross_section_size:
                raise MarketRegimeError(
                    f"{horizon}-session trend cross-section is too small"
                )
            cumulative_by_horizon[horizon] = cumulative
            trend_medians[horizon] = _median(tuple(cumulative.values()))
            horizon_symbol_coverage[horizon] = Decimal(len(cumulative)) / Decimal(
                expected_count
            )
        if policy.windows.trend_short_sessions not in cumulative_by_horizon:
            raise MarketRegimeError("the complete 20-session trend horizon is unavailable")
        configured_trend_weights = {
            policy.windows.trend_short_sessions: policy.formula.trend_short_weight,
            policy.windows.trend_medium_sessions: policy.formula.trend_medium_weight,
            policy.windows.trend_long_sessions: policy.formula.trend_long_weight,
        }
        available_trend_weight = sum(
            (configured_trend_weights[horizon] for horizon in trend_medians),
            Decimal(0),
        )
        effective_trend_weights = {
            horizon: configured_trend_weights[horizon] / available_trend_weight
            for horizon in trend_medians
        }
        trend_raw = sum(
            (
                trend_medians[horizon] * effective_trend_weights[horizon]
                for horizon in trend_medians
            ),
            Decimal(0),
        )
        trend_normalized = _clamp_unit(
            trend_raw / policy.normalization.trend_return_scale
        )
        minimum_horizon_symbol_coverage = min(horizon_symbol_coverage.values())

        coverage_dates = dates[-policy.windows.trend_long_sessions :]
        return_daily_min, return_daily_mean = _daily_coverage_summary(
            returns_by_date,
            coverage_dates,
            expected_count=expected_count,
        )
        bar_daily_min, bar_daily_mean = _daily_coverage_summary(
            bars_by_date,
            coverage_dates,
            expected_count=expected_count,
        )
        indicator_daily_min, indicator_daily_mean = _daily_coverage_summary(
            indicators_by_date,
            coverage_dates,
            expected_count=expected_count,
        )
        minimum_historical_daily_coverage = min(
            return_daily_min,
            bar_daily_min,
            indicator_daily_min,
        )

        latest_positive_share = _positive_share(tuple(returns_by_date[as_of_date].values()))
        longest_horizon = max(cumulative_by_horizon)
        longest_cumulative = cumulative_by_horizon[longest_horizon]
        long_positive_share = _positive_share(tuple(longest_cumulative.values()))
        breadth_raw = (
            (latest_positive_share * Decimal(2) - Decimal(1))
            * policy.formula.breadth_latest_weight
            + (long_positive_share * Decimal(2) - Decimal(1))
            * policy.formula.breadth_trailing_weight
        )
        breadth_normalized = _clamp_unit(breadth_raw)

        amount_change, turnover_change, liquidity_observations = _liquidity_changes(
            bars_by_date,
            indicators_by_date,
            as_of_date=as_of_date,
            short_sessions=policy.windows.liquidity_short_sessions,
            baseline_sessions=policy.windows.liquidity_baseline_sessions,
        )
        liquidity_raw = (
            amount_change * policy.formula.liquidity_amount_weight
            + turnover_change * policy.formula.liquidity_turnover_weight
        )
        liquidity_normalized = _clamp_unit(
            liquidity_raw / policy.normalization.liquidity_change_scale
        )

        volatility_dates = dates[-policy.windows.trend_long_sessions :]
        daily_market_returns = tuple(
            _mean(tuple(returns_by_date[item_date].values()))
            for item_date in volatility_dates
        )
        annualized_volatility = _sample_standard_deviation(daily_market_returns) * _sqrt(
            Decimal(252)
        )
        drawdown = _maximum_drawdown(daily_market_returns)
        down_fraction = Decimal(1) - latest_positive_share
        volatility_friendliness = Decimal(1) - (
            annualized_volatility / policy.normalization.normal_annualized_volatility
        )
        drawdown_friendliness = Decimal(1) - (
            abs(drawdown) / policy.normalization.normal_drawdown
        )
        downside_friendliness = Decimal(1) - (
            down_fraction / policy.normalization.normal_down_fraction
        )
        stress_normalized = _clamp_unit(
            policy.formula.stress_volatility_weight * volatility_friendliness
            + policy.formula.stress_drawdown_weight * drawdown_friendliness
            + policy.formula.stress_down_fraction_weight * downside_friendliness
        )
        stress_raw = annualized_volatility

        style_spread, style_observations = _style_spread(
            longest_cumulative,
            indicators_by_date[as_of_date],
            cohort_size=policy.minimums.style_cohort_size,
        )
        style_normalized = _clamp_unit(
            Decimal(1) - abs(style_spread) / policy.normalization.style_spread_scale
        )
        hard_stress_values: list[str] = []
        if annualized_volatility >= policy.stress.hard_annualized_volatility:
            hard_stress_values.append("ANNUALIZED_VOLATILITY")
        if drawdown <= policy.stress.hard_drawdown:
            hard_stress_values.append("DRAWDOWN")
        if down_fraction >= policy.stress.hard_down_fraction:
            hard_stress_values.append("DOWN_FRACTION")
        hard_stress = tuple(sorted(hard_stress_values))
        quantum = policy.numeric_quantum
        return _DomesticScores(
            trend_raw=trend_raw,
            trend_normalized=trend_normalized,
            trend_metrics=_metrics(
                {
                    **{
                        f"median_return_{horizon}_sessions": value
                        for horizon, value in trend_medians.items()
                    },
                    **{
                        f"effective_weight_{horizon}_sessions": value
                        for horizon, value in effective_trend_weights.items()
                    },
                    **{
                        f"eligible_symbol_count_{horizon}_sessions": Decimal(
                            len(cumulative_by_horizon[horizon])
                        )
                        for horizon in cumulative_by_horizon
                    },
                    **{
                        f"eligible_symbol_coverage_{horizon}_sessions": value
                        for horizon, value in horizon_symbol_coverage.items()
                    },
                    **{
                        f"observed_start_date_{horizon}_sessions_yyyymmdd": Decimal(
                            dates[-horizon].strftime("%Y%m%d")
                        )
                        for horizon in cumulative_by_horizon
                    },
                    **{
                        f"observed_end_date_{horizon}_sessions_yyyymmdd": Decimal(
                            dates[-1].strftime("%Y%m%d")
                        )
                        for horizon in cumulative_by_horizon
                    },
                    "expected_symbol_count": Decimal(expected_count),
                    "historical_return_daily_coverage_mean": return_daily_mean,
                    "historical_return_daily_coverage_min": return_daily_min,
                    "long_window_complete": Decimal(
                        policy.windows.trend_long_sessions in cumulative_by_horizon
                    ),
                    "medium_window_complete": Decimal(
                        policy.windows.trend_medium_sessions in cumulative_by_horizon
                    ),
                    "short_window_complete": Decimal(1),
                },
                quantum,
            ),
            trend_observations=sum(len(value) for value in cumulative_by_horizon.values()),
            breadth_raw=breadth_raw,
            breadth_normalized=breadth_normalized,
            breadth_metrics=_metrics(
                {
                    "latest_positive_share": latest_positive_share,
                    "latest_weight": policy.formula.breadth_latest_weight,
                    "long_positive_share": long_positive_share,
                    "trailing_weight": policy.formula.breadth_trailing_weight,
                    "trailing_horizon_sessions": Decimal(longest_horizon),
                },
                quantum,
            ),
            breadth_observations=len(latest_return_symbols) + len(longest_cumulative),
            liquidity_raw=liquidity_raw,
            liquidity_normalized=liquidity_normalized,
            liquidity_metrics=_metrics(
                {
                    "market_amount_change": amount_change,
                    "market_amount_weight": policy.formula.liquidity_amount_weight,
                    "historical_bar_daily_coverage_mean": bar_daily_mean,
                    "historical_bar_daily_coverage_min": bar_daily_min,
                    "historical_indicator_daily_coverage_mean": indicator_daily_mean,
                    "historical_indicator_daily_coverage_min": indicator_daily_min,
                    "median_turnover_change": turnover_change,
                    "median_turnover_weight": policy.formula.liquidity_turnover_weight,
                },
                quantum,
            ),
            liquidity_observations=liquidity_observations,
            stress_raw=stress_raw,
            stress_normalized=stress_normalized,
            stress_metrics=_metrics(
                {
                    "annualized_volatility": annualized_volatility,
                    "down_fraction": down_fraction,
                    "down_fraction_weight": policy.formula.stress_down_fraction_weight,
                    "drawdown_weight": policy.formula.stress_drawdown_weight,
                    "historical_return_daily_coverage_mean": return_daily_mean,
                    "historical_return_daily_coverage_min": return_daily_min,
                    "maximum_drawdown": drawdown,
                    "volatility_weight": policy.formula.stress_volatility_weight,
                },
                quantum,
            ),
            stress_observations=len(daily_market_returns),
            style_raw=style_spread,
            style_normalized=style_normalized,
            style_metrics=_metrics(
                {
                    "relative_strength_horizon_sessions": Decimal(longest_horizon),
                    "small_minus_large_return": style_spread,
                },
                quantum,
            ),
            style_observations=style_observations,
            hard_stress_triggers=hard_stress,
            history_session_count=len(dates),
            latest_return_coverage=_clamp_zero_one(latest_return_coverage),
            indicator_coverage=_clamp_zero_one(indicator_coverage),
            minimum_horizon_symbol_coverage=_clamp_zero_one(
                minimum_horizon_symbol_coverage
            ),
            minimum_historical_daily_coverage=_clamp_zero_one(
                minimum_historical_daily_coverage
            ),
        )
    except MarketRegimeError:
        raise
    except (DecimalException, KeyError, OverflowError, TypeError, ValueError) as error:
        raise MarketRegimeIntegrityError(
            "canonical inputs failed deterministic market-regime calculation"
        ) from error


def _return_maps(
    batch: AdjustedDailyReturnBatch,
) -> tuple[dict[date, dict[str, Decimal]], dict[str, dict[date, Decimal]]]:
    by_date: dict[date, dict[str, Decimal]] = {}
    by_symbol: dict[str, dict[date, Decimal]] = {}
    for index, row in enumerate(batch.table.to_pylist()):
        if row.get("return_status") != AdjustedReturnStatus.OK.value:
            continue
        value = row.get("factor_adjusted_close_return")
        trade_date = row.get("trade_date")
        symbol = row.get("symbol")
        if type(value) is not Decimal or type(trade_date) is not date or type(symbol) is not str:
            raise MarketRegimeIntegrityError(f"adjusted return row {index} is invalid")
        _require_finite_decimal(value, field_name=f"adjusted return row {index}")
        if value <= Decimal(-1):
            raise MarketRegimeIntegrityError("adjusted returns must be greater than -1")
        if symbol in by_date.setdefault(trade_date, {}):
            raise MarketRegimeIntegrityError("duplicate adjusted return symbol/date")
        by_date[trade_date][symbol] = value
        by_symbol.setdefault(symbol, {})[trade_date] = value
    if not by_date:
        raise MarketRegimeError("adjusted return input contains no usable returns")
    return by_date, by_symbol


def _daily_bar_maps(feature_input: MarketFeatureInput) -> dict[date, dict[str, Decimal]]:
    by_date: dict[date, dict[str, Decimal]] = {}
    for index, row in enumerate(feature_input.table.select(["trade_date", "symbol", "amount_cny"]).to_pylist()):
        trade_date = row.get("trade_date")
        symbol = row.get("symbol")
        amount = row.get("amount_cny")
        if type(trade_date) is not date or type(symbol) is not str or type(amount) is not Decimal:
            raise MarketRegimeIntegrityError(f"daily-bar row {index} is invalid")
        _require_nonnegative_decimal(amount, field_name=f"daily-bar row {index}.amount_cny")
        if symbol in by_date.setdefault(trade_date, {}):
            raise MarketRegimeIntegrityError("duplicate daily-bar symbol/date")
        by_date[trade_date][symbol] = amount
    return by_date


def _indicator_maps(feature_input: MarketFeatureInput) -> dict[date, dict[str, tuple[Decimal, Decimal]]]:
    by_date: dict[date, dict[str, tuple[Decimal, Decimal]]] = {}
    rows = feature_input.table.select(
        ["trade_date", "symbol", "turnover_rate_pct", "total_market_cap_cny"]
    ).to_pylist()
    for index, row in enumerate(rows):
        trade_date = row.get("trade_date")
        symbol = row.get("symbol")
        turnover = row.get("turnover_rate_pct")
        market_cap = row.get("total_market_cap_cny")
        if type(trade_date) is not date or type(symbol) is not str:
            raise MarketRegimeIntegrityError(f"daily-indicator row {index} is invalid")
        if turnover is None or market_cap is None:
            continue
        if type(turnover) is not Decimal or type(market_cap) is not Decimal:
            raise MarketRegimeIntegrityError(f"daily-indicator row {index} has invalid decimals")
        _require_nonnegative_decimal(turnover, field_name=f"indicator row {index}.turnover")
        _require_positive_decimal(market_cap, field_name=f"indicator row {index}.market_cap")
        if symbol in by_date.setdefault(trade_date, {}):
            raise MarketRegimeIntegrityError("duplicate daily-indicator symbol/date")
        by_date[trade_date][symbol] = (turnover, market_cap)
    return by_date


def _expected_symbol_count(
    symbols: tuple[str, ...] | None,
    returns: Mapping[date, Mapping[str, Decimal]],
    bars: Mapping[date, Mapping[str, Decimal]],
    indicators: Mapping[date, Mapping[str, tuple[Decimal, Decimal]]],
) -> int:
    if symbols is not None:
        if not symbols:
            raise MarketRegimeError("market-regime calculation requires a non-empty symbol scope")
        return len(symbols)
    observed = max(
        (
            *(len(rows) for rows in returns.values()),
            *(len(rows) for rows in bars.values()),
            *(len(rows) for rows in indicators.values()),
        ),
        default=0,
    )
    if observed <= 0:
        raise MarketRegimeError("market-regime calculation has no observed symbols")
    return observed


def _cumulative_returns_by_symbol(
    returns_by_symbol: Mapping[str, Mapping[date, Decimal]],
    window_dates: Sequence[date],
) -> dict[str, Decimal]:
    allowed = frozenset(window_dates)
    output: dict[str, Decimal] = {}
    for symbol in sorted(returns_by_symbol):
        values = tuple(
            value
            for item_date, value in sorted(returns_by_symbol[symbol].items())
            if item_date in allowed
        )
        # A metric named for an N-session horizon must contain every one of
        # those N observations.  Partial histories (new listings, suspensions,
        # or missing rows) are excluded and surfaced through coverage metrics.
        if len(values) != len(window_dates):
            continue
        compounded = Decimal(1)
        for value in values:
            compounded *= Decimal(1) + value
        output[symbol] = compounded - Decimal(1)
    return output


def _daily_coverage_summary(
    rows_by_date: Mapping[date, Mapping[str, object]],
    dates: Sequence[date],
    *,
    expected_count: int,
) -> tuple[Decimal, Decimal]:
    if not dates or expected_count <= 0:
        raise MarketRegimeIntegrityError("historical coverage scope is invalid")
    values = tuple(
        _clamp_zero_one(
            Decimal(len(rows_by_date.get(item_date, {}))) / Decimal(expected_count)
        )
        for item_date in dates
    )
    return min(values), _mean(values)


def _liquidity_changes(
    bars_by_date: Mapping[date, Mapping[str, Decimal]],
    indicators_by_date: Mapping[date, Mapping[str, tuple[Decimal, Decimal]]],
    *,
    as_of_date: date,
    short_sessions: int,
    baseline_sessions: int,
) -> tuple[Decimal, Decimal, int]:
    amount_series = tuple(
        (item_date, sum(rows.values(), Decimal(0)))
        for item_date, rows in sorted(bars_by_date.items())
        if rows
    )
    turnover_series = tuple(
        (item_date, _median(tuple(value[0] for value in rows.values())))
        for item_date, rows in sorted(indicators_by_date.items())
        if rows
    )
    amount_map = dict(amount_series)
    turnover_map = dict(turnover_series)
    if as_of_date not in amount_map or as_of_date not in turnover_map:
        raise MarketRegimeError("liquidity inputs have no usable as-of observation")
    eligible_amounts = tuple(value for item_date, value in amount_series if item_date <= as_of_date)
    eligible_turnovers = tuple(
        value for item_date, value in turnover_series if item_date <= as_of_date
    )
    if len(eligible_amounts) < baseline_sessions or len(eligible_turnovers) < baseline_sessions:
        raise MarketRegimeError("liquidity inputs have no historical baseline")
    baseline_amounts = eligible_amounts[-baseline_sessions:]
    baseline_turnovers = eligible_turnovers[-baseline_sessions:]
    short_amounts = eligible_amounts[-short_sessions:]
    short_turnovers = eligible_turnovers[-short_sessions:]
    amount_baseline = _median(baseline_amounts)
    turnover_baseline = _median(baseline_turnovers)
    if amount_baseline <= 0 or turnover_baseline <= 0:
        raise MarketRegimeError("liquidity baseline must be positive")
    return (
        _median(short_amounts) / amount_baseline - Decimal(1),
        _median(short_turnovers) / turnover_baseline - Decimal(1),
        len(baseline_amounts)
        + len(baseline_turnovers)
        + len(short_amounts)
        + len(short_turnovers),
    )


def _style_spread(
    cumulative_returns: Mapping[str, Decimal],
    latest_indicators: Mapping[str, tuple[Decimal, Decimal]],
    *,
    cohort_size: int,
) -> tuple[Decimal, int]:
    eligible = tuple(
        sorted(
            (
                (latest_indicators[symbol][1], symbol, value)
                for symbol, value in cumulative_returns.items()
                if symbol in latest_indicators
            ),
            key=lambda item: (item[0], item[1]),
        )
    )
    if len(eligible) < cohort_size * 2:
        raise MarketRegimeError("style calculation lacks non-overlapping cap cohorts")
    small = tuple(item[2] for item in eligible[:cohort_size])
    large = tuple(item[2] for item in eligible[-cohort_size:])
    return _mean(small) - _mean(large), len(small) + len(large)


def _effective_weights(
    configured: Mapping[RegimeComponent, Decimal],
    *,
    quantum: Decimal,
) -> dict[RegimeComponent, Decimal]:
    domestic = _COMPONENT_ORDER[:-1]
    denominator = sum((configured[item] for item in domestic), Decimal(0))
    positive = tuple(component for component in domestic if configured[component] > 0)
    output: dict[RegimeComponent, Decimal] = {
        component: Decimal(0) for component in domestic
    }
    running = Decimal(0)
    for component in positive[:-1]:
        value = _quantize(configured[component] / denominator, quantum)
        output[component] = value
        running += value
    output[positive[-1]] = Decimal(1) - running
    output[RegimeComponent.EXTERNAL_RISK] = Decimal(0)
    if any(value < 0 for value in output.values()):
        raise MarketRegimeError("numeric_quantum is too coarse for component weights")
    return output


def _candidate_label(
    composite: Decimal,
    *,
    breadth: Decimal,
    style: Decimal,
    policy: MarketRegimePolicy,
) -> RegimeLabel:
    thresholds = policy.thresholds
    broad_minimum = thresholds.style_agreement_for_broad_risk_on
    if composite >= thresholds.risk_on_min:
        if breadth >= broad_minimum and style >= broad_minimum:
            return RegimeLabel.RISK_ON
        return RegimeLabel.SELECTIVE_RISK_ON
    if composite >= thresholds.selective_risk_on_min:
        return RegimeLabel.SELECTIVE_RISK_ON
    if composite >= thresholds.neutral_min:
        return RegimeLabel.NEUTRAL
    if composite >= thresholds.risk_off_min:
        return RegimeLabel.RISK_OFF
    return RegimeLabel.STRESS


def _apply_hysteresis(
    *,
    candidate: RegimeLabel,
    composite: Decimal,
    breadth: Decimal,
    style: Decimal,
    hard_stress: bool,
    previous: PriorRegimeState | None,
    policy: MarketRegimePolicy,
) -> tuple[RegimeLabel, bool]:
    if hard_stress:
        return RegimeLabel.STRESS, False
    if previous is None or previous.label is candidate:
        return candidate, False
    if previous.label is RegimeLabel.STRESS and composite < policy.hysteresis.stress_exit_score:
        return previous.label, True

    margin = policy.hysteresis.margin
    broad_minimum = policy.thresholds.style_agreement_for_broad_risk_on
    if (
        previous.label is RegimeLabel.RISK_ON
        and candidate is RegimeLabel.SELECTIVE_RISK_ON
        and composite >= policy.thresholds.risk_on_min
    ):
        if min(breadth, style) >= broad_minimum - margin:
            return previous.label, True
        return candidate, False
    if previous.label is RegimeLabel.SELECTIVE_RISK_ON and candidate is RegimeLabel.RISK_ON:
        if composite < policy.thresholds.risk_on_min + margin or min(
            breadth, style
        ) < broad_minimum + margin:
            return previous.label, True
        return candidate, False

    previous_index = _LABEL_ORDER.index(previous.label)
    candidate_index = _LABEL_ORDER.index(candidate)
    if candidate_index > previous_index:
        lower_boundary = _lower_boundary(previous.label, policy.thresholds)
        if lower_boundary is not None and composite >= lower_boundary - margin:
            return previous.label, True
    else:
        entry_boundary = _lower_boundary(candidate, policy.thresholds)
        if entry_boundary is not None and composite < entry_boundary + margin:
            return previous.label, True
    return candidate, False


def _lower_boundary(
    label: RegimeLabel,
    thresholds: RegimeThresholdPolicy,
) -> Decimal | None:
    return {
        RegimeLabel.RISK_ON: thresholds.risk_on_min,
        RegimeLabel.SELECTIVE_RISK_ON: thresholds.selective_risk_on_min,
        RegimeLabel.NEUTRAL: thresholds.neutral_min,
        RegimeLabel.RISK_OFF: thresholds.risk_off_min,
        RegimeLabel.STRESS: None,
    }[label]


def _warnings_and_readiness(
    *,
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    scores: _DomesticScores,
    policy: MarketRegimePolicy,
    hysteresis_retained: bool,
    reference_quality_status: QualityStatus,
) -> tuple[tuple[RegimeWarning, ...], RegimeReadiness]:
    warnings: set[RegimeWarning] = {
        RegimeWarning.EXTERNAL_RISK_UNAVAILABLE,
        RegimeWarning.HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED,
        RegimeWarning.HISTORICAL_SESSION_CALENDAR_UNATTESTED,
    }
    # v1 renormalizes a configured non-zero external weight and evaluates past
    # rows through today's attested symbol scope.  Both limitations are visible
    # and prevent this baseline from claiming production readiness.
    degraded = True
    if expected_universe.coverage_status is not UniverseCoverageStatus.FULL_A_SHARE:
        warnings.add(RegimeWarning.UNIVERSE_COVERAGE_DEGRADED)
        degraded = True
    if adjusted_returns.end_date != expected_universe.trade_date:
        warnings.add(RegimeWarning.MARKET_AS_OF_SESSION_UNATTESTED)
        degraded = True
    if QualityStatus.AMBER in {
        adjusted_returns.quality_status,
        daily_bars.quality_status,
        daily_indicators.quality_status,
        reference_quality_status,
    }:
        warnings.add(RegimeWarning.UPSTREAM_QUALITY_AMBER)
        degraded = True
    if scores.history_session_count < policy.windows.trend_medium_sessions:
        warnings.add(RegimeWarning.INCOMPLETE_MEDIUM_TREND_WINDOW)
        degraded = True
    if scores.history_session_count < policy.windows.trend_long_sessions:
        warnings.add(RegimeWarning.INCOMPLETE_LONG_TREND_WINDOW)
        degraded = True
    if scores.latest_return_coverage < policy.minimums.minimum_latest_return_coverage:
        warnings.add(RegimeWarning.LOW_LATEST_RETURN_COVERAGE)
        degraded = True
    if scores.indicator_coverage < policy.minimums.minimum_indicator_coverage:
        warnings.add(RegimeWarning.LOW_INDICATOR_COVERAGE)
        degraded = True
    if (
        scores.minimum_horizon_symbol_coverage
        < policy.minimums.minimum_horizon_symbol_coverage
    ):
        warnings.add(RegimeWarning.LOW_HORIZON_SYMBOL_COVERAGE)
        degraded = True
    if (
        scores.minimum_historical_daily_coverage
        < policy.minimums.minimum_historical_daily_coverage
    ):
        warnings.add(RegimeWarning.LOW_HISTORICAL_DAILY_COVERAGE)
        degraded = True
    if hysteresis_retained:
        warnings.add(RegimeWarning.REGIME_RETAINED_BY_HYSTERESIS)
    if scores.hard_stress_triggers:
        warnings.add(RegimeWarning.IMMEDIATE_STRESS_TRIGGER)
    canonical = tuple(warning for warning in _WARNING_ORDER if warning in warnings)
    return canonical, RegimeReadiness.DEGRADED if degraded else RegimeReadiness.READY


def _confidence(
    *,
    components: tuple[ComponentScore, ...],
    scores: _DomesticScores,
    composite: Decimal,
    transitioned: bool,
    qualities: tuple[QualityStatus, ...],
    policy: MarketRegimePolicy,
) -> ConfidenceBreakdown:
    history_coverage = min(
        Decimal(scores.history_session_count) / Decimal(policy.windows.trend_long_sessions),
        Decimal(1),
    )
    quality_factor = (
        policy.confidence.quality_amber_multiplier
        if QualityStatus.AMBER in qualities
        else Decimal(1)
    )
    coverage = _clamp_zero_one(
        _mean(
            (
                history_coverage,
                scores.latest_return_coverage,
                scores.indicator_coverage,
                scores.minimum_horizon_symbol_coverage,
                scores.minimum_historical_daily_coverage,
            )
        )
        * quality_factor
    )
    domestic = tuple(
        component.normalized
        for component in components
        if component.availability is ComponentAvailability.AVAILABLE
        and component.normalized is not None
    )
    center = _mean(domestic)
    mean_absolute_deviation = _mean(tuple(abs(value - center) for value in domestic))
    agreement = _clamp_zero_one(Decimal(1) - mean_absolute_deviation / Decimal(1))
    nearest_boundary = min(
        abs(composite - boundary) for boundary in policy.thresholds.composite_boundaries()
    )
    boundary_distance = _clamp_zero_one(
        nearest_boundary / policy.confidence.boundary_full_distance
    )
    transition_stability = Decimal(0) if transitioned else Decimal(1)
    confidence = (
        coverage * policy.confidence.coverage_weight
        + agreement * policy.confidence.agreement_weight
        + boundary_distance * policy.confidence.boundary_distance_weight
    )
    if transitioned:
        confidence -= policy.confidence.transition_penalty
    quantum = policy.numeric_quantum
    return ConfidenceBreakdown(
        coverage=_quantize(coverage, quantum),
        quality_factor=_quantize(quality_factor, quantum),
        agreement=_quantize(agreement, quantum),
        boundary_distance=_quantize(boundary_distance, quantum),
        transition_stability=transition_stability,
        composite=_quantize(_clamp_zero_one(confidence), quantum),
    )


def _lineage(
    expected_universe: ExpectedUniverseSnapshot,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    *,
    reference_quality_status: QualityStatus,
) -> RegimeLineage:
    if adjusted_returns.symbols is None:  # pragma: no cover - checked at the public boundary
        raise MarketRegimeIntegrityError("lineage requires an explicit universe symbol scope")
    scope_hash = _symbol_scope_hash(adjusted_returns.symbols)
    return RegimeLineage(
        adjusted_return_policy_version=adjusted_returns.policy_version,
        history_start_date=adjusted_returns.history_start_date,
        output_start_date=adjusted_returns.output_start_date,
        symbol_scope=adjusted_returns.symbols,
        symbol_scope_hash=scope_hash,
        universe_format_version=expected_universe.format_version,
        universe_hash=expected_universe.universe_hash,
        universe_count=expected_universe.universe_count,
        universe_trade_date=expected_universe.trade_date,
        universe_coverage_status=expected_universe.coverage_status,
        requested_exchanges=expected_universe.requested_exchanges,
        covered_exchanges=expected_universe.covered_exchanges,
        security_master_version=expected_universe.security_master_version,
        calendar_version=expected_universe.calendar_version,
        reference_quality_status=reference_quality_status,
        inputs=(
            _input_lineage(daily_bars.attestation, DAILY_BAR_SPEC.schema_fingerprint),
            _input_lineage(
                adjusted_returns.adjustment_factor_attestation,
                ADJUSTMENT_FACTOR_SPEC.schema_fingerprint,
            ),
            _input_lineage(
                daily_indicators.attestation,
                DAILY_INDICATOR_SPEC.schema_fingerprint,
            ),
        ),
    )


def _symbol_scope_hash(symbols: tuple[str, ...]) -> str:
    return hashlib.sha256(
        b"ashare-decision-engine:regime-symbol-scope:v1\0"
        + _canonical_json_bytes(list(symbols))
    ).hexdigest()


def _input_lineage(
    attestation: MarketCatalogAttestation,
    expected_fingerprint: str,
) -> InputLineage:
    try:
        closed = _closed_attestation(attestation)
        if closed.canonical_schema_fingerprint != expected_fingerprint:
            raise MarketRegimeIntegrityError("input lineage schema fingerprint changed")
        return InputLineage(
            dataset=closed.dataset,
            reference=closed.reference,
            dataset_version=closed.dataset_version,
            dataset_content_hash=closed.dataset_content_hash,
            schema_fingerprint=closed.canonical_schema_fingerprint,
            commit_created_at=closed.commit_created_at,
            projected_row_count=closed.projected_row_count,
            effective_quality_status=closed.effective_quality_status,
        )
    except AttributeError as error:
        raise MarketRegimeIntegrityError("input lineage attestation is incomplete") from error


def _closed_attestation(value: MarketCatalogAttestation) -> _RegimeMarketAttestation:
    if not all(
        hasattr(value, name)
        for name in ("reference", "dataset_version", "dataset_content_hash")
    ):
        raise MarketRegimeIntegrityError(
            "market attestation lacks immutable head identity and content hash"
        )
    return cast(_RegimeMarketAttestation, value)


__all__ = [
    "calculate_market_regime",
    "market_regime_policy_from_config",
]
