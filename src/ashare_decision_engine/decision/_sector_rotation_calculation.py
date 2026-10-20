"""Private deterministic sector calculations and score finalization."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.decision._sector_rotation_contracts import (
    OptionalEvidenceStatus,
    OptionalSectorEvidence,
    SectorComponentDiagnostic,
    SectorComponentName,
    SectorDiagnostic,
    SectorHorizonDiagnostic,
    SectorRawComponentEvidence,
    SectorRotationPolicy,
    SectorRotationReadiness,
    SectorStage,
    SectorStageEvidence,
)
from ashare_decision_engine.decision._sector_rotation_inputs import (
    _MembershipProjection,
    _PreparedInputs,
)
from ashare_decision_engine.decision._sector_rotation_utils import (
    _ONE,
    _TWO,
    _ZERO,
    SectorRotationError,
    _clamp,
    _clamp01,
    _compound,
    _decimal_row_value,
    _mean,
    _median,
    _population_stddev,
    _quantize,
    _return_value,
    _symmetric_change,
    _terminal_drawdown,
)
from ashare_decision_engine.features.adjusted_returns import AdjustedReturnStatus


@dataclass(frozen=True, slots=True)
class _RawSector:
    industry_code: str
    industry_name: str
    constituent_count: int
    covered_constituent_count: int
    average_coverage: Decimal
    minimum_coverage: Decimal
    horizon_windows: Mapping[int, tuple[date, date]]
    sector_returns: Mapping[int, Decimal]
    benchmark_returns: Mapping[int, Decimal]
    excess_returns: Mapping[int, Decimal]
    weighted_breadth: Decimal
    volume_turnover_score: Decimal
    trend_quality_score: Decimal
    amount_expansion: Decimal
    turnover_expansion: Decimal
    leadership_concentration: Decimal
    positive_session_share: Decimal
    terminal_drawdown: Decimal
    acceleration: Decimal
    short_sector_return: Decimal
    short_volatility_ratio: Decimal
    warnings: tuple[str, ...]


def _calculate_raw_sectors(
    *,
    prepared: _PreparedInputs,
    projection: _MembershipProjection,
    policy: SectorRotationPolicy,
) -> tuple[_RawSector, ...]:
    horizon_dates = {horizon: prepared.return_dates[-horizon:] for horizon in policy.horizons}
    longest_dates = horizon_dates[policy.horizons[-1]]
    benchmark_daily: dict[date, Decimal] = {}
    for trade_date in longest_dates:
        expected_symbols = tuple(
            symbol for symbol in prepared.symbols if (symbol, trade_date) in projection.by_key
        )
        observed = tuple(
            _return_value(prepared.return_rows[(symbol, trade_date)])
            for symbol in expected_symbols
            if (symbol, trade_date) in prepared.return_rows
            and prepared.return_rows[(symbol, trade_date)].get("return_status")
            == AdjustedReturnStatus.OK.value
        )
        if not expected_symbols or not observed:
            raise SectorRotationError("broad benchmark has no eligible daily observations")
        coverage = Decimal(len(observed)) / Decimal(len(expected_symbols))
        if coverage < policy.minimum_daily_benchmark_coverage:
            raise SectorRotationError(
                f"broad benchmark daily coverage is below policy on {trade_date.isoformat()}"
            )
        benchmark_daily[trade_date] = _mean(observed)

    output: list[_RawSector] = []
    for industry_code in sorted(projection.current_by_sector):
        current = projection.current_by_sector[industry_code]
        if len(current) < policy.minimum_sector_constituents:
            raise SectorRotationError(
                f"sector {industry_code!r} has fewer constituents than policy requires"
            )
        daily_sector: dict[date, Decimal] = {}
        daily_breadth: dict[date, Decimal] = {}
        daily_coverage: dict[date, Decimal] = {}
        daily_amount: dict[date, Decimal] = {}
        daily_turnover: dict[date, Decimal] = {}
        recent_amount_by_symbol: dict[str, Decimal] = defaultdict(Decimal)
        for trade_date in longest_dates:
            expected_symbols = projection.expected_by_date_and_sector.get(
                (trade_date, industry_code),
                (),
            )
            if len(expected_symbols) < policy.minimum_sector_constituents:
                raise SectorRotationError(
                    f"sector {industry_code!r} has fewer historical constituents than "
                    f"policy requires on {trade_date.isoformat()}"
                )
            observed_pairs = tuple(
                (symbol, _return_value(prepared.return_rows[(symbol, trade_date)]))
                for symbol in expected_symbols
                if (symbol, trade_date) in prepared.return_rows
                and prepared.return_rows[(symbol, trade_date)].get("return_status")
                == AdjustedReturnStatus.OK.value
            )
            coverage = Decimal(len(observed_pairs)) / Decimal(len(expected_symbols))
            if not observed_pairs or coverage < policy.minimum_sector_coverage:
                raise SectorRotationError(
                    f"sector {industry_code!r} daily coverage is below policy on {trade_date.isoformat()}"
                )
            values = tuple(value for _, value in observed_pairs)
            daily_sector[trade_date] = _mean(values)
            daily_breadth[trade_date] = Decimal(
                sum(value > benchmark_daily[trade_date] for value in values)
            ) / Decimal(len(values))
            daily_coverage[trade_date] = coverage
            amounts = tuple(
                _decimal_row_value(prepared.bar_rows[(symbol, trade_date)], "amount_cny")
                for symbol, _ in observed_pairs
            )
            turnovers = tuple(
                _decimal_row_value(
                    prepared.indicator_rows[(symbol, trade_date)],
                    "turnover_rate_pct",
                )
                for symbol, _ in observed_pairs
            )
            daily_amount[trade_date] = sum(amounts, _ZERO)
            daily_turnover[trade_date] = _median(turnovers)
            if trade_date in horizon_dates[policy.horizons[0]]:
                for symbol, _ in observed_pairs:
                    recent_amount_by_symbol[symbol] += _decimal_row_value(
                        prepared.bar_rows[(symbol, trade_date)],
                        "amount_cny",
                    )

        sector_returns = {
            horizon: _compound(tuple(daily_sector[item] for item in dates))
            for horizon, dates in horizon_dates.items()
        }
        benchmark_returns = {
            horizon: _compound(tuple(benchmark_daily[item] for item in dates))
            for horizon, dates in horizon_dates.items()
        }
        excess_returns = {
            horizon: sector_returns[horizon] - benchmark_returns[horizon]
            for horizon in policy.horizons
        }
        weighted_breadth = sum(
            (
                weight * _mean(tuple(daily_breadth[item] for item in horizon_dates[horizon]))
                for horizon, weight in zip(
                    policy.horizons,
                    policy.horizon_weights,
                    strict=True,
                )
            ),
            _ZERO,
        )
        short = policy.horizons[0]
        prior_dates = longest_dates[-2 * short : -short]
        recent_dates = longest_dates[-short:]
        amount_expansion = _symmetric_change(
            _mean(tuple(daily_amount[item] for item in recent_dates)),
            _mean(tuple(daily_amount[item] for item in prior_dates)),
        )
        turnover_expansion = _symmetric_change(
            _mean(tuple(daily_turnover[item] for item in recent_dates)),
            _mean(tuple(daily_turnover[item] for item in prior_dates)),
        )
        total_recent_amount = sum(recent_amount_by_symbol.values(), _ZERO)
        if total_recent_amount <= _ZERO:
            concentration = _ONE
        else:
            concentration = max(recent_amount_by_symbol.values()) / total_recent_amount
        concentration_score = _clamp(_ONE - _TWO * concentration)
        volume_turnover_score = _mean((amount_expansion, turnover_expansion, concentration_score))
        long_daily = tuple(daily_sector[item] for item in longest_dates)
        persistence = Decimal(sum(value > _ZERO for value in long_daily)) / Decimal(len(long_daily))
        drawdown = _terminal_drawdown(long_daily)
        trend_quality = _mean((_TWO * persistence - _ONE, _clamp(_ONE + _TWO * drawdown)))
        short_daily = tuple(daily_sector[item] for item in recent_dates)
        short_return = sector_returns[short]
        volatility = _population_stddev(short_daily)
        denominator = max(
            volatility * Decimal(short).sqrt(),
            policy.numeric_quantum,
        )
        volatility_ratio = short_return / denominator
        covered_latest = len(
            tuple(
                symbol
                for symbol in (item.symbol for item in current)
                if (symbol, prepared.latest_market_date) in prepared.return_rows
                and prepared.return_rows[(symbol, prepared.latest_market_date)].get("return_status")
                == AdjustedReturnStatus.OK.value
            )
        )
        average_coverage = _mean(tuple(daily_coverage.values()))
        minimum_coverage = min(daily_coverage.values())
        warnings: list[str] = []
        if minimum_coverage < _ONE:
            warnings.append("PARTIAL_SECTOR_HISTORY_COVERAGE")
        output.append(
            _RawSector(
                industry_code=industry_code,
                industry_name=projection.industry_names[industry_code],
                constituent_count=len(current),
                covered_constituent_count=covered_latest,
                average_coverage=average_coverage,
                minimum_coverage=minimum_coverage,
                horizon_windows={
                    horizon: (dates[0], dates[-1])
                    for horizon, dates in horizon_dates.items()
                },
                sector_returns=sector_returns,
                benchmark_returns=benchmark_returns,
                excess_returns=excess_returns,
                weighted_breadth=weighted_breadth,
                volume_turnover_score=volume_turnover_score,
                trend_quality_score=trend_quality,
                amount_expansion=amount_expansion,
                turnover_expansion=turnover_expansion,
                leadership_concentration=concentration,
                positive_session_share=persistence,
                terminal_drawdown=drawdown,
                acceleration=excess_returns[short] - excess_returns[policy.horizons[-1]],
                short_sector_return=short_return,
                short_volatility_ratio=volatility_ratio,
                warnings=tuple(warnings),
            )
        )
    if not output:
        raise SectorRotationError("no current sectors are available")
    return tuple(output)


def _finalize_sectors(
    *,
    raw_sectors: tuple[_RawSector, ...],
    optional_evidence: tuple[OptionalSectorEvidence, ...],
    optional_values: Mapping[SectorComponentName, Mapping[str, Decimal]],
    quality: QualityStatus,
    global_degradation_warnings: tuple[str, ...],
    policy: SectorRotationPolicy,
) -> tuple[SectorDiagnostic, ...]:
    percentile_by_horizon: dict[int, Mapping[str, Decimal]] = {}
    for horizon in policy.horizons:
        percentile_by_horizon[horizon] = _percentile_scores(
            {item.industry_code: item.excess_returns[horizon] for item in raw_sectors}
        )
    optional_by_component: dict[SectorComponentName, OptionalSectorEvidence] = {
        item.component: item for item in optional_evidence
    }
    configured = policy.component_weights.as_mapping()
    available_components = {
        SectorComponentName.RELATIVE_STRENGTH,
        SectorComponentName.BREADTH,
        SectorComponentName.VOLUME_AND_TURNOVER,
        SectorComponentName.TREND_QUALITY,
        *(
            item.component
            for item in optional_evidence
            if item.status is OptionalEvidenceStatus.AVAILABLE
        ),
    }
    available_weight = sum(
        (configured[item] for item in available_components),
        _ZERO,
    )
    effective = {
        component: (
            configured[component] / available_weight if component in available_components else _ZERO
        )
        for component in SectorComponentName
    }
    missing_weight = _ONE - available_weight

    unranked: list[SectorDiagnostic] = []
    for raw in raw_sectors:
        horizon_diagnostics = tuple(
            SectorHorizonDiagnostic(
                sessions=horizon,
                observed_start_date=raw.horizon_windows[horizon][0],
                observed_end_date=raw.horizon_windows[horizon][1],
                configured_weight=weight,
                sector_return=_quantize(raw.sector_returns[horizon], policy),
                benchmark_return=_quantize(raw.benchmark_returns[horizon], policy),
                excess_return=_quantize(raw.excess_returns[horizon], policy),
                cross_sector_percentile_score=_quantize(
                    percentile_by_horizon[horizon][raw.industry_code],
                    policy,
                ),
            )
            for horizon, weight in zip(
                policy.horizons,
                policy.horizon_weights,
                strict=True,
            )
        )
        relative_strength_score = sum(
            (
                diagnostic.configured_weight * diagnostic.cross_sector_percentile_score
                for diagnostic in horizon_diagnostics
            ),
            _ZERO,
        )
        relative_strength_raw = sum(
            (
                weight * raw.excess_returns[horizon]
                for horizon, weight in zip(
                    policy.horizons,
                    policy.horizon_weights,
                    strict=True,
                )
            ),
            _ZERO,
        )
        evidence_breadth = _quantize(raw.weighted_breadth, policy)
        evidence_amount_expansion = _quantize(raw.amount_expansion, policy)
        evidence_turnover_expansion = _quantize(raw.turnover_expansion, policy)
        evidence_concentration = _quantize(raw.leadership_concentration, policy)
        evidence_persistence = _quantize(raw.positive_session_share, policy)
        evidence_drawdown = _quantize(raw.terminal_drawdown, policy)
        reconstructible_volume_score = _mean(
            (
                evidence_amount_expansion,
                evidence_turnover_expansion,
                _clamp(_ONE - _TWO * evidence_concentration),
            )
        )
        reconstructible_trend_score = _mean(
            (
                _TWO * evidence_persistence - _ONE,
                _clamp(_ONE + _TWO * evidence_drawdown),
            )
        )
        component_raw_values: dict[SectorComponentName, Decimal] = {
            SectorComponentName.RELATIVE_STRENGTH: relative_strength_raw,
            SectorComponentName.BREADTH: evidence_breadth,
            SectorComponentName.VOLUME_AND_TURNOVER: reconstructible_volume_score,
            SectorComponentName.TREND_QUALITY: reconstructible_trend_score,
        }
        component_scores: dict[SectorComponentName, Decimal] = {
            SectorComponentName.RELATIVE_STRENGTH: _clamp(relative_strength_score),
            SectorComponentName.BREADTH: _clamp(_TWO * evidence_breadth - _ONE),
            SectorComponentName.VOLUME_AND_TURNOVER: _clamp(reconstructible_volume_score),
            SectorComponentName.TREND_QUALITY: _clamp(reconstructible_trend_score),
        }
        for component, values in optional_values.items():
            if values:
                component_scores[component] = values[raw.industry_code]
                component_raw_values[component] = values[raw.industry_code]

        components: list[SectorComponentDiagnostic] = []
        warnings = [*raw.warnings, *global_degradation_warnings]
        for component in SectorComponentName:
            configured_weight = _quantize(configured[component], policy)
            effective_weight = _quantize(effective[component], policy)
            score = component_scores.get(component)
            if score is None:
                item = optional_by_component[component]
                warning = item.unavailable_reason or "OPTIONAL_EVIDENCE_UNAVAILABLE"
                warnings.append(warning)
                components.append(
                    SectorComponentDiagnostic(
                        component=component,
                        available=False,
                        raw_value=None,
                        normalized_value=None,
                        configured_weight=configured_weight,
                        effective_weight=_ZERO,
                        contribution=_ZERO,
                        warning=warning,
                    )
                )
                continue
            normalized = _quantize(_clamp(score), policy)
            raw_value = _quantize(component_raw_values[component], policy)
            contribution = _quantize(normalized * effective_weight, policy)
            components.append(
                SectorComponentDiagnostic(
                    component=component,
                    available=True,
                    raw_value=raw_value,
                    normalized_value=normalized,
                    configured_weight=configured_weight,
                    effective_weight=effective_weight,
                    contribution=contribution,
                    warning=None,
                )
            )
        _rebalance_rounding(components, policy)
        score = sum((item.contribution for item in components), _ZERO)
        stage = _classify_stage(raw=raw, score=score, policy=policy)
        if quality is QualityStatus.AMBER:
            warnings.append("INPUT_QUALITY_AMBER")
        confidence = raw.average_coverage * (_ONE - missing_weight)
        if quality is QualityStatus.AMBER:
            confidence *= policy.quality_amber_confidence_multiplier
        readiness = SectorRotationReadiness.DEGRADED
        unranked.append(
            SectorDiagnostic(
                rank=1,
                industry_code=raw.industry_code,
                industry_name=raw.industry_name,
                constituent_count=raw.constituent_count,
                covered_constituent_count=raw.covered_constituent_count,
                average_history_coverage=_quantize(raw.average_coverage, policy),
                minimum_daily_history_coverage=_quantize(raw.minimum_coverage, policy),
                horizons=horizon_diagnostics,
                components=tuple(components),
                score=_quantize(score, policy),
                confidence=_quantize(_clamp01(confidence), policy),
                quality_status=quality,
                readiness_status=readiness,
                stage=stage,
                stage_evidence=SectorStageEvidence(
                    short_horizon_excess_return=_quantize(
                        raw.excess_returns[policy.horizons[0]], policy
                    ),
                    long_horizon_excess_return=_quantize(
                        raw.excess_returns[policy.horizons[-1]], policy
                    ),
                    relative_strength_acceleration=_quantize(raw.acceleration, policy),
                    weighted_breadth=_quantize(raw.weighted_breadth, policy),
                    short_horizon_sector_return=_quantize(raw.short_sector_return, policy),
                    short_return_volatility_ratio=_quantize(raw.short_volatility_ratio, policy),
                    fresh_opportunity_eligible=stage
                    in {SectorStage.EMERGING, SectorStage.ADVANCING},
                ),
                raw_component_evidence=SectorRawComponentEvidence(
                    weighted_breadth=evidence_breadth,
                    amount_symmetric_expansion=evidence_amount_expansion,
                    turnover_symmetric_expansion=evidence_turnover_expansion,
                    leadership_concentration=evidence_concentration,
                    positive_session_share=evidence_persistence,
                    terminal_drawdown=evidence_drawdown,
                ),
                warnings=tuple(sorted(set(warnings))),
            )
        )

    ordered = sorted(
        unranked,
        key=lambda item: (-item.score, -item.confidence, item.industry_code),
    )
    return tuple(
        item.model_copy(update={"rank": rank}) for rank, item in enumerate(ordered, start=1)
    )


def _rebalance_rounding(
    components: list[SectorComponentDiagnostic],
    policy: SectorRotationPolicy,
) -> None:
    positive_weight_indices = [
        index
        for index, item in enumerate(components)
        if item.available and item.configured_weight > _ZERO
    ]
    if not positive_weight_indices:
        raise SectorRotationError("no sector components are available")
    weight_delta = _ONE - sum(
        (item.effective_weight for item in components),
        _ZERO,
    )
    if weight_delta:
        index = positive_weight_indices[-1]
        item = components[index]
        new_weight = item.effective_weight + weight_delta
        if item.normalized_value is None:  # pragma: no cover - selected available row
            raise SectorRotationError("available component unexpectedly has no score")
        components[index] = item.model_copy(
            update={
                "effective_weight": new_weight,
                "contribution": _quantize(item.normalized_value * new_weight, policy),
            }
        )


def _classify_stage(
    *,
    raw: _RawSector,
    score: Decimal,
    policy: SectorRotationPolicy,
) -> SectorStage:
    short_excess = raw.excess_returns[policy.horizons[0]]
    long_excess = raw.excess_returns[policy.horizons[-1]]
    if (
        raw.short_sector_return >= policy.overextension_return_floor
        and raw.short_volatility_ratio >= policy.overextension_volatility_ratio_floor
    ):
        return SectorStage.EXTENDED
    if score <= policy.declining_score_ceiling and long_excess <= policy.declining_long_rs_ceiling:
        return SectorStage.DECLINING
    if (
        raw.acceleration <= policy.weakening_acceleration_ceiling
        and raw.weighted_breadth <= policy.weakening_breadth_ceiling
    ):
        return SectorStage.WEAKENING
    if (
        short_excess >= policy.emerging_short_rs_floor
        and raw.acceleration >= policy.emerging_acceleration_floor
    ):
        return SectorStage.EMERGING
    if (
        score >= policy.advancing_score_floor
        and raw.weighted_breadth >= policy.advancing_breadth_floor
    ):
        return SectorStage.ADVANCING
    if (
        long_excess <= policy.declining_long_rs_ceiling
        and raw.weighted_breadth <= policy.weakening_breadth_ceiling
    ):
        return SectorStage.DECLINING
    return SectorStage.WEAKENING


def _percentile_scores(values: Mapping[str, Decimal]) -> Mapping[str, Decimal]:
    ordered = sorted(values.items(), key=lambda item: (item[1], item[0]))
    if len(ordered) == 1:
        return {ordered[0][0]: _ZERO}
    result: dict[str, Decimal] = {}
    index = 0
    denominator = Decimal(len(ordered) - 1)
    while index < len(ordered):
        end = index + 1
        while end < len(ordered) and ordered[end][1] == ordered[index][1]:
            end += 1
        average_rank = Decimal(index + end - 1) / _TWO
        score = _TWO * average_rank / denominator - _ONE
        for position in range(index, end):
            result[ordered[position][0]] = score
        index = end
    return result
