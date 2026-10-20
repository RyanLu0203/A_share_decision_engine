from __future__ import annotations

import copy
from dataclasses import replace
from decimal import Decimal

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.features.adjusted_returns import (
    ADJUSTED_DAILY_RETURN_POLICY_VERSION,
    ADJUSTED_DAILY_RETURN_SCHEMA,
    PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA,
    AdjustedDailyReturnError,
    derive_factor_adjusted_daily_returns,
)
from ashare_decision_engine.features.portfolio_risk import (
    PortfolioRiskIntegrityError,
    PortfolioRiskPolicy,
    calculate_portfolio_risk,
)
from ashare_decision_engine.features.provider_price_returns import POLICY
from ashare_decision_engine.features.registered_returns import (
    PUBLIC_FACTOR_NORMALIZER,
    PUBLIC_PRICE_NORMALIZER,
    derive_registered_adjusted_returns,
)
from test_adjusted_returns import _catalog
from test_provider_price_returns import FIRST, THIRD, inputs


class EpochCatalog:
    def __init__(self, inner, bar=(PUBLIC_PRICE_NORMALIZER,), factor=(PUBLIC_FACTOR_NORMALIZER,)):
        self.inner = inner
        self.epochs = {DatasetName.DAILY_BAR: bar, DatasetName.ADJUSTMENT_FACTOR: factor}

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def normalizer_versions(self, dataset):
        return self.epochs[dataset]


def derive(catalog=None):
    if catalog is None:
        bars, factors = inputs()
        catalog = EpochCatalog(_catalog(bars, factors))
    return derive_registered_adjusted_returns(
        catalog, history_start_date=FIRST, output_start_date=FIRST, end_date=THIRD
    )


def test_public_epoch_preserves_provider_prices_anchor_and_distinct_semantics():
    result = derive()
    assert result.policy_version == POLICY
    assert result.table.schema.equals(PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA, check_metadata=True)
    assert not result.table.schema.equals(ADJUSTED_DAILY_RETURN_SCHEMA, check_metadata=True)
    assert b"not_investor_total_return" in result.table.schema.metadata[b"semantics"]
    rows = result.table.to_pylist()
    assert len(rows) == 3 and rows[0]["factor_adjusted_close_return"] is None
    assert str(rows[1]["factor_adjusted_close_return"]) == "0.009800000000"
    assert all(row["price_provider"] == row["factor_provider"] == "baostock" for row in rows)
    bars, factors = inputs()
    with pytest.raises(AdjustedDailyReturnError):
        derive_factor_adjusted_daily_returns(
            _catalog(bars, factors),
            history_start_date=FIRST,
            output_start_date=FIRST,
            end_date=THIRD,
        )


@pytest.mark.parametrize(
    "bar,factor",
    [
        ((PUBLIC_PRICE_NORMALIZER, "legacy.v1"), (PUBLIC_FACTOR_NORMALIZER,)),
        ((PUBLIC_PRICE_NORMALIZER,), ("unknown.v1",)),
        (("unknown.v1",), (PUBLIC_FACTOR_NORMALIZER,)),
    ],
)
def test_provider_name_or_head_label_cannot_hide_mixed_or_unknown_epochs(bar, factor):
    bars, factors = inputs()
    with pytest.raises(AdjustedDailyReturnError):
        derive(EpochCatalog(_catalog(bars, factors), bar, factor))


def test_legacy_tushare_factory_is_byte_compatible():
    bars, factors = inputs()
    bars = [
        row.model_copy(update={"pit": row.pit.model_copy(update={"provider": "tushare"})})
        for row in bars
    ]
    factors = [
        row.model_copy(update={"pit": row.pit.model_copy(update={"provider": "tushare"})})
        for row in factors
    ]
    catalog = _catalog(bars, factors)
    result = derive(catalog)
    original = derive_factor_adjusted_daily_returns(
        catalog, history_start_date=FIRST, output_start_date=FIRST, end_date=THIRD
    )
    assert result.policy_version == ADJUSTED_DAILY_RETURN_POLICY_VERSION
    assert result.table.equals(original.table, check_metadata=True)
    assert result.table.schema.equals(ADJUSTED_DAILY_RETURN_SCHEMA, check_metadata=True)


def test_public_returns_are_consumable_by_existing_research_risk_with_version_bound():
    batch = derive()
    policy = PortfolioRiskPolicy(
        lookback_sessions=2, minimum_symbol_observations=2, minimum_pair_overlap=2
    )
    result = calculate_portfolio_risk(batch, policy=policy)
    assert result.input_policy_version == POLICY
    assert result.symbol_metrics[0].observation_count == 2
    assert result.symbol_metrics[0].annualized_volatility is not None
    tampered = copy.copy(batch)
    object.__setattr__(tampered, "policy_version", ADJUSTED_DAILY_RETURN_POLICY_VERSION)
    with pytest.raises(PortfolioRiskIntegrityError):
        calculate_portfolio_risk(tampered, policy=policy)


def test_public_returns_reach_market_regime_without_relabeling_the_epoch():
    from ashare_decision_engine.features.market_inputs import load_market_feature_input
    from test_market_regime import _build_fixture, _calculate, _Catalog

    fixture = _build_fixture()
    bars = fixture.daily_bars.table.to_pylist()
    for row in bars:
        row["provider"] = "baostock"
        row["pit"]["provider"] = "baostock"
    prices = pa.Table.from_pylist(bars, schema=fixture.daily_bars.table.schema)
    from ashare_decision_engine.storage.market import (
        ADJUSTMENT_FACTOR_SPEC,
        market_records_to_arrow_table,
    )
    from test_market_regime import AdjustmentFactorRecord, _pit

    factors = [
        AdjustmentFactorRecord(
            symbol=row["symbol"],
            exchange=Exchange(row["exchange"]),
            trade_date=row["trade_date"],
            adjustment_factor=Decimal("1"),
            pit=_pit(row["trade_date"], dataset=DatasetName.ADJUSTMENT_FACTOR).model_copy(
                update={"provider": "baostock"}
            ),
        )
        for row in bars
    ]
    inner = _Catalog(
        decision_time=fixture.universe.decision_time,
        tables={
            DatasetName.DAILY_BAR: prices,
            DatasetName.ADJUSTMENT_FACTOR: market_records_to_arrow_table(
                factors, spec=ADJUSTMENT_FACTOR_SPEC
            ),
        },
    )
    catalog = EpochCatalog(inner)
    batch = derive_registered_adjusted_returns(
        catalog,
        history_start_date=fixture.adjusted_returns.history_start_date,
        output_start_date=fixture.adjusted_returns.output_start_date,
        end_date=fixture.adjusted_returns.end_date,
        symbols=fixture.adjusted_returns.symbols,
    )
    public_bars = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_BAR,
        start_date=batch.history_start_date,
        end_date=batch.end_date,
        symbols=batch.symbols,
    )
    result = _calculate(replace(fixture, adjusted_returns=batch, daily_bars=public_bars))
    assert result.lineage.adjusted_return_policy_version == POLICY
