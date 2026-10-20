"""Research return adapter selected from replay-verified normalization epochs.

The legacy Tushare factory stays strict and byte-compatible. The public-provider
branch preserves its price-change semantics in a separate canonical schema and
policy version; neither branch attests investor returns or source acceptance.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

import pyarrow as pa

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.features.adjusted_returns import (
    _FACTORY_TOKEN,
    PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA,
    PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA_VERSION,
    AdjustedDailyReturnBatch,
    derive_factor_adjusted_daily_returns,
)
from ashare_decision_engine.features.market_inputs import VerifiedMarketCatalog
from ashare_decision_engine.features.provider_price_returns import (
    POLICY,
    derive_provider_price_returns,
)

PUBLIC_PRICE_NORMALIZER = "baostock.sdk17.observed-unadjusted.primary-in-scope.v1"
PUBLIC_FACTOR_NORMALIZER = "baostock.sdk17.observed-back-factor.primary-in-scope.v1"


def derive_registered_adjusted_returns(
    catalog: VerifiedMarketCatalog,
    *,
    history_start_date: date,
    output_start_date: date,
    end_date: date,
    symbols: Iterable[str] | None = None,
) -> AdjustedDailyReturnBatch:
    """Use only the exact supported public epoch or the unchanged legacy factory.

    Provider names alone never select the public branch. The catalog reports
    normalization versions from its fully verified history, including partitions
    and batches; mixed or unknown public histories fail through the legacy guard.
    """
    versions = getattr(catalog, "normalizer_versions", None)
    public = callable(versions) and (
        versions(DatasetName.DAILY_BAR) == (PUBLIC_PRICE_NORMALIZER,)
        and versions(DatasetName.ADJUSTMENT_FACTOR) == (PUBLIC_FACTOR_NORMALIZER,)
    )
    if not public:
        return derive_factor_adjusted_daily_returns(
            catalog,
            history_start_date=history_start_date,
            output_start_date=output_start_date,
            end_date=end_date,
            symbols=symbols,
        )
    observed = derive_provider_price_returns(
        catalog,
        history_start_date=history_start_date,
        output_start_date=output_start_date,
        end_date=end_date,
        symbols=symbols,
    )
    rows = []
    for original in observed.table.to_pylist():
        row = dict(original)
        row["schema_version"] = PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA_VERSION
        row["adjustment_factor"] = row.pop("back_price_factor")
        row["previous_adjustment_factor"] = row.pop("previous_back_price_factor")
        row["factor_adjusted_close_return"] = row.pop("provider_adjusted_price_return")
        rows.append(row)
    return AdjustedDailyReturnBatch(
        policy_version=POLICY,
        decision_time=observed.decision_time,
        history_start_date=observed.history_start_date,
        output_start_date=observed.output_start_date,
        end_date=observed.end_date,
        symbols=observed.symbols,
        daily_bar_attestation=observed.daily_bar_attestation,
        adjustment_factor_attestation=observed.adjustment_factor_attestation,
        table=pa.Table.from_pylist(rows, schema=PROVIDER_ADJUSTED_PRICE_RETURN_SCHEMA),
        _factory_token=_FACTORY_TOKEN,
    )
