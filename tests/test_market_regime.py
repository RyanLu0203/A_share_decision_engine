from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.expected_universe import (
    ExpectedUniverseSnapshot,
    _create_manifest_attested_snapshot,
)
from ashare_decision_engine.data.market_data import (
    AdjustmentFactorRecord,
    DailyBarRecord,
    DailyIndicatorRecord,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.decision.market_regime import (
    EXPOSURE_BAND_SEMANTICS,
    ComponentAvailability,
    MarketRegimeError,
    MarketRegimeIntegrityError,
    MarketRegimePolicy,
    MarketRegimeResult,
    RegimeComponent,
    RegimeLabel,
    RegimeReadiness,
    RegimeThresholdPolicy,
    RegimeWarning,
    RegimeWeightPolicy,
    calculate_market_regime,
    market_regime_policy_from_config,
    prior_regime_state,
)
from ashare_decision_engine.features.adjusted_returns import (
    AdjustedDailyReturnBatch,
    AdjustedDailyReturnIntegrityError,
    derive_factor_adjusted_daily_returns,
)
from ashare_decision_engine.features.market_inputs import (
    MarketFeatureInput,
    load_market_feature_input,
)
from ashare_decision_engine.storage.analytics_catalog import MarketCatalogAttestation
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    MarketDatasetSpec,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

SHANGHAI = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parents[1]
SYMBOLS = ("000001.SZ", "000002.SZ", "600000.SH", "600001.SH")
CAPS = {
    "000001.SZ": Decimal("100000000"),
    "000002.SZ": Decimal("200000000"),
    "600000.SH": Decimal("1000000000"),
    "600001.SH": Decimal("2000000000"),
}


@dataclass(frozen=True, slots=True)
class _Fixture:
    universe: ExpectedUniverseSnapshot
    adjusted_returns: AdjustedDailyReturnBatch
    daily_bars: MarketFeatureInput
    daily_indicators: MarketFeatureInput


class _Catalog:
    def __init__(
        self,
        *,
        decision_time: datetime,
        tables: Mapping[DatasetName, pa.Table],
        qualities: Mapping[DatasetName, QualityStatus] | None = None,
    ) -> None:
        self._decision_time = decision_time
        self._tables = dict(tables)
        self._attestations = {
            dataset: _attestation(
                dataset,
                table,
                decision_time=decision_time,
                quality=(qualities or {}).get(dataset, QualityStatus.GREEN),
            )
            for dataset, table in self._tables.items()
        }

    @property
    def decision_time(self) -> datetime:
        return self._decision_time

    def attestation(self, dataset: DatasetName) -> MarketCatalogAttestation:
        return self._attestations[dataset]

    def table_arrow(self, dataset: DatasetName) -> pa.Table:
        return self._tables[dataset]

    def view_name(self, dataset: DatasetName) -> str:
        return {
            DatasetName.DAILY_BAR: "market_daily_bar",
            DatasetName.DAILY_INDICATOR: "market_daily_indicator",
            DatasetName.ADJUSTMENT_FACTOR: "market_adjustment_factor",
        }[dataset]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _spec(dataset: DatasetName) -> MarketDatasetSpec:
    return {
        DatasetName.DAILY_BAR: DAILY_BAR_SPEC,
        DatasetName.DAILY_INDICATOR: DAILY_INDICATOR_SPEC,
        DatasetName.ADJUSTMENT_FACTOR: ADJUSTMENT_FACTOR_SPEC,
    }[dataset]


def _attestation(
    dataset: DatasetName,
    table: pa.Table,
    *,
    decision_time: datetime,
    quality: QualityStatus,
) -> MarketCatalogAttestation:
    digest = _sha(f"manifest:{dataset.value}")
    reference = ManifestRef(
        path=f"_metadata/commits/dataset={dataset.value}/{digest}/manifest.json",
        sha256=digest,
    )
    return MarketCatalogAttestation(
        dataset=dataset,
        reference=reference,
        dataset_version=digest,
        dataset_content_hash=_sha(f"content:{dataset.value}"),
        canonical_schema_fingerprint=_spec(dataset).schema_fingerprint,
        commit_created_at=decision_time - timedelta(minutes=30),
        decision_time=decision_time,
        head_row_count=table.num_rows,
        projected_row_count=table.num_rows,
        commit_status=quality,
        partition_status=quality,
        batch_status=quality,
        reconciliation_status=None,
        effective_status=quality,
    )


def _exchange(symbol: str) -> Exchange:
    return Exchange.SSE if symbol.endswith(".SH") else Exchange.SZSE


def _pit(
    item_date: date,
    *,
    dataset: DatasetName,
    future: bool = False,
) -> PITMetadata:
    event_clock = time() if dataset is DatasetName.ADJUSTMENT_FACTOR else time(15)
    event_time = datetime.combine(item_date, event_clock, tzinfo=SHANGHAI)
    available_at = event_time + timedelta(minutes=1)
    observed_at = available_at + timedelta(minutes=1)
    ingested_at = observed_at + timedelta(minutes=1)
    if future:
        available_at += timedelta(days=2)
        observed_at += timedelta(days=2)
        ingested_at += timedelta(days=2)
    return PITMetadata(
        event_time=event_time,
        available_at=available_at,
        observed_at=observed_at,
        ingested_at=ingested_at,
        provider="tushare",
        source_record_id=f"{dataset.value}:{item_date.isoformat()}",
        source_updated_at=None,
        revision_id=None,
        ingestion_run_id=f"run-{dataset.value}-{item_date.isoformat()}",
    )


def _security(symbol: str) -> SecurityMasterRecord:
    exchange = _exchange(symbol)
    event_date = date(2020, 1, 1)
    return SecurityMasterRecord(
        symbol=symbol,
        provider_symbols=(ProviderSymbol(provider="fixture", symbol=symbol),),
        exchange=exchange,
        board=Board.MAIN,
        list_date=event_date,
        effective_name=f"测试-{symbol}",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=RiskWarningStatus.NORMAL,
        lot_size=100,
        effective_from=event_date,
        pit=PITMetadata(
            event_time=datetime.combine(event_date, time(), tzinfo=SHANGHAI),
            available_at=datetime.combine(event_date, time(), tzinfo=SHANGHAI),
            observed_at=datetime.combine(event_date, time(), tzinfo=SHANGHAI),
            ingested_at=datetime.combine(event_date, time(), tzinfo=SHANGHAI),
            provider="fixture",
            ingestion_run_id=f"security-{symbol}",
        ),
    )


def _universe(
    *,
    decision_time: datetime,
    trade_date: date,
    symbols: Sequence[str] = SYMBOLS,
) -> ExpectedUniverseSnapshot:
    security_sha = _sha("security-manifest")
    calendar_sha = _sha("calendar-manifest")
    exchanges = tuple(sorted({_exchange(symbol) for symbol in symbols}, key=lambda item: item.value))
    return _create_manifest_attested_snapshot(
        decision_time=decision_time,
        trade_date=trade_date,
        requested_exchanges=exchanges,
        covered_exchanges=exchanges,
        unsupported_exchanges=(),
        open_exchanges=exchanges,
        security_master_version=security_sha,
        calendar_version=calendar_sha,
        records=tuple(_security(symbol) for symbol in symbols),
        security_master_manifest_sha256=security_sha,
        calendar_manifest_sha256=calendar_sha,
    )


def _build_fixture(
    *,
    sessions: int = 121,
    end_date: date = date(2026, 8, 31),
    universe_trade_date: date | None = None,
    rate: Decimal = Decimal("0.001"),
    last_rate: Decimal | None = None,
    selected_symbols: Sequence[str] = SYMBOLS,
    universe_symbols: Sequence[str] = SYMBOLS,
    missing_latest: Sequence[str] = (),
    missing_historical_bars: Sequence[str] = (),
    missing_historical_indicators: Sequence[str] = (),
    future_last_bar: bool = False,
    qualities: Mapping[DatasetName, QualityStatus] | None = None,
) -> _Fixture:
    universe_date = universe_trade_date or end_date
    decision_time = datetime.combine(universe_date, time(16), tzinfo=SHANGHAI).astimezone(UTC)
    dates = tuple(end_date - timedelta(days=offset) for offset in reversed(range(sessions)))
    bars: list[DailyBarRecord] = []
    factors: list[AdjustmentFactorRecord] = []
    indicators: list[DailyIndicatorRecord] = []
    close_by_symbol = {symbol: Decimal("10.000000") for symbol in SYMBOLS}
    missing = frozenset(missing_latest)
    historical_gap_date = dates[-10]
    missing_bars = frozenset(missing_historical_bars)
    missing_indicators = frozenset(missing_historical_indicators)
    for day_index, item_date in enumerate(dates):
        for symbol_index, symbol in enumerate(SYMBOLS):
            if item_date == end_date and symbol in missing:
                continue
            previous_close = close_by_symbol[symbol]
            symbol_rate = rate + Decimal(symbol_index) * Decimal("0.00002")
            if item_date == end_date and last_rate is not None:
                symbol_rate = last_rate
            close = (previous_close * (Decimal(1) + symbol_rate)).quantize(
                Decimal("0.000001")
            )
            close_by_symbol[symbol] = close
            recent_liquidity = day_index >= sessions - 5
            volume = 2_000 if recent_liquidity else 1_000
            bar = DailyBarRecord(
                    symbol=symbol,
                    exchange=_exchange(symbol),
                    trade_date=item_date,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    pre_close=previous_close,
                    volume_shares=volume,
                    amount_cny=close * volume,
                    pit=_pit(
                        item_date,
                        dataset=DatasetName.DAILY_BAR,
                        future=future_last_bar and item_date == end_date,
                    ),
                )
            if item_date != historical_gap_date or symbol not in missing_bars:
                bars.append(bar)
            factors.append(
                AdjustmentFactorRecord(
                    symbol=symbol,
                    exchange=_exchange(symbol),
                    trade_date=item_date,
                    adjustment_factor=Decimal(1),
                    pit=_pit(item_date, dataset=DatasetName.ADJUSTMENT_FACTOR),
                )
            )
            indicator = DailyIndicatorRecord(
                    symbol=symbol,
                    exchange=_exchange(symbol),
                    trade_date=item_date,
                    turnover_rate_pct=(
                        Decimal("2.0") if recent_liquidity else Decimal("1.0")
                    ),
                    total_market_cap_cny=CAPS[symbol],
                    pit=_pit(item_date, dataset=DatasetName.DAILY_INDICATOR),
                )
            if item_date != historical_gap_date or symbol not in missing_indicators:
                indicators.append(indicator)
    tables = {
        DatasetName.DAILY_BAR: market_records_to_arrow_table(bars, spec=DAILY_BAR_SPEC),
        DatasetName.ADJUSTMENT_FACTOR: market_records_to_arrow_table(
            factors,
            spec=ADJUSTMENT_FACTOR_SPEC,
        ),
        DatasetName.DAILY_INDICATOR: market_records_to_arrow_table(
            indicators,
            spec=DAILY_INDICATOR_SPEC,
        ),
    }
    catalog = _Catalog(
        decision_time=decision_time,
        tables=tables,
        qualities=qualities,
    )
    start_date = dates[0]
    symbols = tuple(selected_symbols)
    adjusted = derive_factor_adjusted_daily_returns(
        catalog,
        history_start_date=start_date,
        output_start_date=start_date,
        end_date=end_date,
        symbols=symbols,
    )
    daily_bars = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_BAR,
        start_date=start_date,
        end_date=end_date,
        symbols=symbols,
    )
    daily_indicators = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_INDICATOR,
        start_date=start_date,
        end_date=end_date,
        symbols=symbols,
    )
    return _Fixture(
        universe=_universe(
            decision_time=decision_time,
            trade_date=universe_date,
            symbols=universe_symbols,
        ),
        adjusted_returns=adjusted,
        daily_bars=daily_bars,
        daily_indicators=daily_indicators,
    )


def _calculate(
    fixture: _Fixture,
    *,
    policy: MarketRegimePolicy | None = None,
    previous: object = None,
    reference_quality_status: QualityStatus = QualityStatus.GREEN,
) -> MarketRegimeResult:
    return calculate_market_regime(
        expected_universe=fixture.universe,
        adjusted_returns=fixture.adjusted_returns,
        daily_bars=fixture.daily_bars,
        daily_indicators=fixture.daily_indicators,
        policy=policy or MarketRegimePolicy(),
        previous=previous,  # type: ignore[arg-type]
        reference_quality_status=reference_quality_status,
    )


def test_default_config_maps_field_by_field_to_decimal_policy() -> None:
    config = load_settings(ROOT / "configs/default.yaml").market_regime

    policy = market_regime_policy_from_config(config)

    assert policy.version == "regime_baseline.v1"
    assert policy.windows.trend_short_sessions == 20
    assert policy.windows.trend_medium_sessions == 60
    assert policy.windows.trend_long_sessions == 120
    assert policy.weights.trend == Decimal("0.25")
    assert policy.formula.version == "market-regime-formula.v1"
    assert policy.formula.trend_short_weight == Decimal("0.20")
    assert policy.formula.trend_medium_weight == Decimal("0.30")
    assert policy.formula.trend_long_weight == Decimal("0.50")
    assert policy.formula.breadth_latest_weight == Decimal("0.50")
    assert policy.formula.breadth_trailing_weight == Decimal("0.50")
    assert policy.formula.liquidity_amount_weight == Decimal("0.50")
    assert policy.formula.liquidity_turnover_weight == Decimal("0.50")
    assert policy.formula.stress_volatility_weight == Decimal("0.50")
    assert policy.formula.stress_drawdown_weight == Decimal("0.35")
    assert policy.formula.stress_down_fraction_weight == Decimal("0.15")
    assert policy.hysteresis.maximum_prior_gap_days == 7
    assert policy.confidence.quality_amber_multiplier == Decimal("0.80")
    assert policy.minimums.minimum_horizon_symbol_coverage == Decimal("0.60")
    assert policy.minimums.minimum_historical_daily_coverage == Decimal("0.60")
    assert policy.numeric_quantum == Decimal("0.000000000001")
    assert len(policy.policy_sha256) == 64
    changed_formula = replace(
        policy,
        formula=replace(
            policy.formula,
            trend_short_weight=Decimal("0.21"),
            trend_medium_weight=Decimal("0.29"),
        ),
    )
    assert changed_formula.policy_sha256 != policy.policy_sha256
    assert replace(
        policy,
        minimums=replace(
            policy.minimums,
            minimum_horizon_symbol_coverage=Decimal("0.61"),
        ),
    ).policy_sha256 != policy.policy_sha256


def test_result_is_deterministic_attributed_and_non_executional() -> None:
    fixture = _build_fixture()

    first = _calculate(fixture)
    second = _calculate(fixture)

    assert first == second
    assert first.regime_id == second.regime_id
    assert first.semantic_bytes() == second.semantic_bytes()
    assert first.label is RegimeLabel.RISK_ON
    assert first.readiness is RegimeReadiness.DEGRADED
    assert first.exposure_band.semantics == EXPOSURE_BAND_SEMANTICS
    assert tuple(item.component for item in first.components) == tuple(RegimeComponent)
    assert sum((item.effective_weight for item in first.components), Decimal(0)) == 1
    assert sum((item.contribution for item in first.components), Decimal(0)) == first.composite
    external = first.components[-1]
    assert external.availability is ComponentAvailability.UNAVAILABLE
    assert external.effective_weight == 0
    assert external.contribution == 0
    assert RegimeWarning.EXTERNAL_RISK_UNAVAILABLE in first.warnings
    assert RegimeWarning.HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED in first.warnings
    assert RegimeWarning.HISTORICAL_SESSION_CALENDAR_UNATTESTED in first.warnings
    trend_metrics = {metric.name for metric in first.components[0].metrics}
    assert {
        "median_return_20_sessions",
        "median_return_60_sessions",
        "median_return_120_sessions",
    } <= trend_metrics
    metric_values = {item.name: item.value for item in first.components[0].metrics}
    assert metric_values["observed_end_date_120_sessions_yyyymmdd"] == Decimal(
        "20260831"
    )
    assert metric_values["observed_start_date_120_sessions_yyyymmdd"] == Decimal(
        "20260504"
    )
    assert first.lineage.universe_hash == fixture.universe.universe_hash
    assert first.lineage.universe_count == len(SYMBOLS)
    assert all(item.reference.sha256 == item.dataset_version for item in first.lineage.inputs)
    assert all(len(item.dataset_content_hash) == 64 for item in first.lineage.inputs)
    with pytest.raises(FrozenInstanceError):
        first.label = RegimeLabel.NEUTRAL  # type: ignore[misc]


def test_zero_configured_component_never_receives_rounding_residual() -> None:
    policy = replace(
        MarketRegimePolicy(),
        weights=RegimeWeightPolicy(
            trend=Decimal("0.10"),
            breadth=Decimal("0.20"),
            liquidity=Decimal("0.30"),
            volatility_stress=Decimal("0.30"),
            style_relative_strength=Decimal("0.00"),
            external_risk=Decimal("0.10"),
        ),
    )

    result = _calculate(_build_fixture(), policy=policy)
    style = result.components[
        tuple(RegimeComponent).index(RegimeComponent.STYLE_RELATIVE_STRENGTH)
    ]

    assert style.effective_weight == 0
    assert style.contribution == 0
    assert sum((item.effective_weight for item in result.components), Decimal(0)) == 1


def test_incomplete_60_and_120_session_trend_windows_are_not_fabricated() -> None:
    result = _calculate(_build_fixture(sessions=41))

    metric_names = {metric.name for metric in result.components[0].metrics}
    assert "median_return_20_sessions" in metric_names
    assert "median_return_60_sessions" not in metric_names
    assert "median_return_120_sessions" not in metric_names
    assert RegimeWarning.INCOMPLETE_MEDIUM_TREND_WINDOW in result.warnings
    assert RegimeWarning.INCOMPLETE_LONG_TREND_WINDOW in result.warnings
    assert result.readiness is RegimeReadiness.DEGRADED


def test_full_horizon_and_historical_daily_coverage_are_explicit() -> None:
    full = _calculate(_build_fixture())
    policy = replace(
        MarketRegimePolicy(),
        minimums=replace(
            MarketRegimePolicy().minimums,
            minimum_horizon_symbol_coverage=Decimal("0.90"),
            minimum_historical_daily_coverage=Decimal("0.90"),
        ),
    )
    partial = _calculate(
        _build_fixture(
            missing_historical_bars=(SYMBOLS[-1],),
            missing_historical_indicators=SYMBOLS[1:],
        ),
        policy=policy,
    )

    trend_metrics = {item.name: item.value for item in partial.components[0].metrics}
    liquidity_metrics = {
        item.name: item.value for item in partial.components[2].metrics
    }
    assert trend_metrics["eligible_symbol_count_120_sessions"] == Decimal(3)
    assert trend_metrics["eligible_symbol_coverage_120_sessions"] == Decimal(
        "0.750000000000"
    )
    assert trend_metrics["historical_return_daily_coverage_min"] == Decimal(
        "0.750000000000"
    )
    assert liquidity_metrics["historical_bar_daily_coverage_min"] == Decimal(
        "0.750000000000"
    )
    assert liquidity_metrics["historical_indicator_daily_coverage_min"] == Decimal(
        "0.250000000000"
    )
    assert RegimeWarning.LOW_HORIZON_SYMBOL_COVERAGE in partial.warnings
    assert RegimeWarning.LOW_HISTORICAL_DAILY_COVERAGE in partial.warnings
    assert partial.confidence.coverage < full.confidence.coverage


def test_unattested_or_cherry_picked_universe_fails_closed() -> None:
    fixture = _build_fixture()
    unattested = ExpectedUniverseSnapshot.model_validate(
        fixture.universe.model_dump(mode="python"),
        strict=True,
    )
    with pytest.raises(MarketRegimeIntegrityError, match="manifest attestation"):
        calculate_market_regime(
            expected_universe=unattested,
            adjusted_returns=fixture.adjusted_returns,
            daily_bars=fixture.daily_bars,
            daily_indicators=fixture.daily_indicators,
            policy=MarketRegimePolicy(),
        )

    subset = _build_fixture(selected_symbols=SYMBOLS[:-1])
    with pytest.raises(MarketRegimeIntegrityError, match="exactly match"):
        _calculate(subset)


def test_future_pit_row_is_rejected_before_regime_calculation() -> None:
    with pytest.raises(AdjustedDailyReturnIntegrityError, match="verified market inputs"):
        _build_fixture(future_last_bar=True)


def test_hard_stress_immediately_overrides_previous_risk_on() -> None:
    policy = MarketRegimePolicy()
    prior_result = _calculate(
        _build_fixture(end_date=date(2026, 8, 30)),
        policy=policy,
    )
    previous = prior_regime_state(prior_result)
    stressed = _calculate(
        _build_fixture(
            end_date=date(2026, 8, 31),
            rate=Decimal("-0.03"),
        ),
        policy=policy,
        previous=previous,
    )

    assert prior_result.label is RegimeLabel.RISK_ON
    assert stressed.label is RegimeLabel.STRESS
    assert stressed.hysteresis_retained is False
    assert "DOWN_FRACTION" in stressed.stress_triggers
    assert RegimeWarning.IMMEDIATE_STRESS_TRIGGER in stressed.warnings


def test_hysteresis_keeps_label_stable_across_a_small_boundary_perturbation() -> None:
    policy = replace(
        MarketRegimePolicy(),
        thresholds=replace(
            MarketRegimePolicy().thresholds,
            risk_on_min=Decimal("0.9913"),
        ),
    )
    prior = _calculate(
        _build_fixture(end_date=date(2026, 8, 30)),
        policy=policy,
    )
    current = _calculate(
        _build_fixture(
            end_date=date(2026, 8, 31),
            last_rate=Decimal("0.0005"),
        ),
        policy=policy,
        previous=prior_regime_state(prior),
    )

    assert prior.composite >= policy.thresholds.risk_on_min
    assert current.composite < policy.thresholds.risk_on_min
    assert current.label is RegimeLabel.RISK_ON
    assert current.hysteresis_retained is True
    assert RegimeWarning.REGIME_RETAINED_BY_HYSTERESIS in current.warnings


def test_all_five_threshold_labels_are_reachable_and_versioned() -> None:
    fixture = _build_fixture()
    default = MarketRegimePolicy()
    policies = {
        RegimeLabel.RISK_ON: default,
        RegimeLabel.SELECTIVE_RISK_ON: replace(
            default,
            thresholds=RegimeThresholdPolicy(
                risk_on_min=Decimal("0.999"),
                selective_risk_on_min=Decimal("0.50"),
                neutral_min=Decimal("0.00"),
                risk_off_min=Decimal("-0.50"),
            ),
        ),
        RegimeLabel.NEUTRAL: replace(
            default,
            thresholds=RegimeThresholdPolicy(
                risk_on_min=Decimal("0.9999"),
                selective_risk_on_min=Decimal("0.999"),
                neutral_min=Decimal("0.50"),
                risk_off_min=Decimal("0.00"),
            ),
        ),
        RegimeLabel.RISK_OFF: replace(
            default,
            thresholds=RegimeThresholdPolicy(
                risk_on_min=Decimal("0.99999"),
                selective_risk_on_min=Decimal("0.9999"),
                neutral_min=Decimal("0.999"),
                risk_off_min=Decimal("0.50"),
            ),
        ),
        RegimeLabel.STRESS: replace(
            default,
            thresholds=RegimeThresholdPolicy(
                risk_on_min=Decimal("0.99999"),
                selective_risk_on_min=Decimal("0.9999"),
                neutral_min=Decimal("0.9998"),
                risk_off_min=Decimal("0.9997"),
            ),
        ),
    }

    for expected, policy in policies.items():
        result = _calculate(fixture, policy=policy)
        assert result.label is expected
        assert result.policy_sha256 == policy.policy_sha256
        assert result.formula_version == policy.formula.version


def test_tiny_input_perturbation_does_not_flip_a_label() -> None:
    baseline = _calculate(_build_fixture(last_rate=Decimal("0.0005000")))
    perturbed = _calculate(_build_fixture(last_rate=Decimal("0.0005001")))

    assert baseline.label is perturbed.label
    assert abs(baseline.composite - perturbed.composite) < Decimal("0.0001")


def test_prior_state_must_be_trusted_earlier_and_same_full_policy() -> None:
    fixture = _build_fixture()
    policy = MarketRegimePolicy()
    result = _calculate(fixture, policy=policy)
    same_day = prior_regime_state(result)
    with pytest.raises(MarketRegimeIntegrityError, match="precede the current cutoff"):
        _calculate(fixture, policy=policy, previous=same_day)

    prior_fixture = _build_fixture(end_date=date(2026, 8, 30))
    prior = prior_regime_state(_calculate(prior_fixture, policy=policy))
    changed_policy = replace(
        policy,
        thresholds=replace(policy.thresholds, risk_on_min=Decimal("0.46")),
    )
    assert changed_policy.version == policy.version
    assert changed_policy.policy_sha256 != policy.policy_sha256
    with pytest.raises(MarketRegimeIntegrityError, match="policy hash"):
        _calculate(fixture, policy=changed_policy, previous=prior)

    stale = prior_regime_state(
        _calculate(
            _build_fixture(end_date=date(2026, 8, 1)),
            policy=policy,
        )
    )
    with pytest.raises(MarketRegimeIntegrityError, match="too stale"):
        _calculate(fixture, policy=policy, previous=stale)

    future_cutoff_prior = prior_regime_state(
        _calculate(
            _build_fixture(
                end_date=date(2026, 8, 30),
                universe_trade_date=date(2026, 9, 1),
            ),
            policy=policy,
        )
    )
    with pytest.raises(MarketRegimeIntegrityError, match="precede the current cutoff"):
        _calculate(fixture, policy=policy, previous=future_cutoff_prior)

    equal_cutoff_prior = prior_regime_state(
        _calculate(
            _build_fixture(
                end_date=date(2026, 8, 30),
                universe_trade_date=date(2026, 8, 31),
            ),
            policy=policy,
        )
    )
    with pytest.raises(MarketRegimeIntegrityError, match="precede the current cutoff"):
        _calculate(fixture, policy=policy, previous=equal_cutoff_prior)

    narrow_policy = replace(
        policy,
        minimums=replace(policy.minimums, cross_section_size=2),
    )
    sh_symbols = ("600000.SH", "600001.SH")
    foreign_scope_prior = prior_regime_state(
        _calculate(
            _build_fixture(
                end_date=date(2026, 8, 30),
                selected_symbols=sh_symbols,
                universe_symbols=sh_symbols,
            ),
            policy=narrow_policy,
        )
    )
    with pytest.raises(MarketRegimeIntegrityError, match="universe/symbol scope"):
        _calculate(fixture, policy=narrow_policy, previous=foreign_scope_prior)


def test_stale_market_as_of_is_explicitly_degraded() -> None:
    fixture = _build_fixture(
        end_date=date(2026, 8, 30),
        universe_trade_date=date(2026, 8, 31),
    )

    result = _calculate(fixture)

    assert RegimeWarning.MARKET_AS_OF_SESSION_UNATTESTED in result.warnings
    assert result.readiness is RegimeReadiness.DEGRADED


def test_low_coverage_and_amber_quality_reduce_confidence_and_readiness() -> None:
    full = _calculate(_build_fixture())
    degraded = _calculate(
        _build_fixture(
            missing_latest=SYMBOLS[-1:],
            qualities={DatasetName.DAILY_INDICATOR: QualityStatus.AMBER},
        )
    )

    assert RegimeWarning.UPSTREAM_QUALITY_AMBER in degraded.warnings
    assert degraded.confidence.quality_factor == Decimal("0.800000000000")
    assert degraded.confidence.coverage < full.confidence.coverage
    assert degraded.readiness is RegimeReadiness.DEGRADED

    reference_amber = _calculate(
        _build_fixture(),
        reference_quality_status=QualityStatus.AMBER,
    )
    assert RegimeWarning.UPSTREAM_QUALITY_AMBER in reference_amber.warnings
    assert reference_amber.lineage.reference_quality_status is QualityStatus.AMBER
    assert reference_amber.confidence.quality_factor == Decimal("0.800000000000")
    assert reference_amber.confidence.coverage < full.confidence.coverage
    assert reference_amber.regime_id != full.regime_id


def test_policy_and_result_contracts_reject_invalid_or_forged_values() -> None:
    with pytest.raises(MarketRegimeError, match="strictly descending"):
        RegimeThresholdPolicy(
            risk_on_min=Decimal("0.10"),
            selective_risk_on_min=Decimal("0.20"),
        )
    with pytest.raises(MarketRegimeIntegrityError, match="created by"):
        MarketRegimeResult(  # type: ignore[call-arg]
            schema_version="market_regime.v1",
            policy_version="forged",
            policy_sha256="0" * 64,
            formula_version="market-regime-formula.v1",
            regime_id="0" * 64,
            decision_time=datetime.now(UTC),
            as_of_date=date.today(),
            readiness=RegimeReadiness.DEGRADED,
            components=(),
            composite=Decimal(0),
            label=RegimeLabel.NEUTRAL,
            exposure_band=MarketRegimePolicy().exposure_bands.neutral,
            confidence=None,  # type: ignore[arg-type]
            previous_label=None,
            previous_as_of_date=None,
            previous_regime_id=None,
            previous_decision_time=None,
            previous_universe_hash=None,
            previous_symbol_scope_hash=None,
            previous_requested_exchanges=None,
            previous_covered_exchanges=None,
            hysteresis_retained=False,
            stress_triggers=(),
            warnings=(),
            lineage=None,  # type: ignore[arg-type]
        )
