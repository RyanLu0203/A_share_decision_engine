"""Explicit observed-provider adjusted-price changes, without investor returns.

This separate feature epoch does not extend or reinterpret the Tushare v1
factory. It consumes canonical verified inputs only, never native API rows.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import InitVar, dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from typing import Any, Final

import pyarrow as pa

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.features.market_inputs import (
    MarketCatalogAttestation,
    VerifiedMarketCatalog,
    load_market_feature_input,
)

POLICY: Final = "baostock-observed-back-price-ratio.v1"
SCHEMA_VERSION: Final = "provider_adjusted_price_return.v1"
FORMULA: Final = "(close_t*back_factor_t)/(previous_actual_close*previous_back_factor)-1"
POLICY_PARAMETERS: Final = (
    ("provider", "baostock"),
    ("formula", FORMULA),
    ("rounding", "1e-12_round_half_even_precision64"),
    ("previous", "previous_actual_input_bar_same_symbol"),
    ("missing_history", "null_anchor_no_zero_fill"),
    ("semantics", "provider_adjusted_price_change_not_investor_total_return"),
    ("pre_close", "unused"),
    ("mixed_or_unmatched_inputs", "reject_whole_batch"),
)
_TOKEN: Final = object()
_DECIMAL = pa.decimal128(24, 12)
_TIMESTAMP = pa.timestamp("us", tz="UTC")
SCHEMA: Final = pa.schema(
    [
        pa.field("schema_version", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("exchange", pa.string(), nullable=False),
        pa.field("trade_date", pa.date32(), nullable=False),
        pa.field("previous_trade_date", pa.date32()),
        pa.field("price_provider", pa.string(), nullable=False),
        pa.field("factor_provider", pa.string(), nullable=False),
        pa.field("close_cny", pa.decimal128(20, 6), nullable=False),
        pa.field("previous_close_cny", pa.decimal128(20, 6)),
        pa.field("back_price_factor", _DECIMAL, nullable=False),
        pa.field("previous_back_price_factor", _DECIMAL),
        pa.field("provider_adjusted_price_return", _DECIMAL),
        pa.field("return_status", pa.string(), nullable=False),
        *[
            pa.field(k, _TIMESTAMP, nullable=False)
            for k in ("event_time", "available_at", "observed_at", "ingested_at")
        ],
    ],
    metadata={
        b"schema_version": SCHEMA_VERSION.encode(),
        b"policy_version": POLICY.encode(),
        **{k.encode(): v.encode() for k, v in POLICY_PARAMETERS},
    },
)


class ProviderPriceReturnError(ValueError):
    """The complete request cannot satisfy the explicit price-change policy."""


@dataclass(frozen=True, slots=True)
class ProviderPriceReturnBatch:
    """Factory-only Arrow result; no decision or investor-return authority."""

    policy_version: str
    decision_time: datetime
    history_start_date: date
    output_start_date: date
    end_date: date
    symbols: tuple[str, ...] | None
    daily_bar_attestation: MarketCatalogAttestation
    adjustment_factor_attestation: MarketCatalogAttestation
    table: pa.Table
    _factory_token: InitVar[object] = None

    def __post_init__(self, _factory_token: object) -> None:
        if _factory_token is not _TOKEN or self.policy_version != POLICY:
            raise ProviderPriceReturnError("price-change batches require the exact factory")
        if not self.table.schema.equals(SCHEMA, check_metadata=True):
            raise ProviderPriceReturnError("price-change batch schema differs")

    @property
    def quality_status(self) -> QualityStatus:
        statuses = (
            self.daily_bar_attestation.effective_quality_status,
            self.adjustment_factor_attestation.effective_quality_status,
        )
        return QualityStatus.AMBER if QualityStatus.AMBER in statuses else QualityStatus.GREEN

    @property
    def investor_total_return_attested(self) -> bool:
        return False

    @property
    def policy_use_authorized(self) -> bool:
        return False


def _ratio(
    close: Decimal, factor: Decimal, previous_close: Decimal, previous_factor: Decimal
) -> Decimal:
    if any(
        type(v) is not Decimal or not v.is_finite() or v <= 0
        for v in (close, factor, previous_close, previous_factor)
    ):
        raise ProviderPriceReturnError("price-change inputs must be finite positive Decimals")
    try:
        with localcontext() as ctx:
            ctx.prec = 64
            ctx.rounding = ROUND_HALF_EVEN
            result = ((close * factor) / (previous_close * previous_factor) - Decimal(1)).quantize(
                Decimal("0.000000000001"), rounding=ROUND_HALF_EVEN
            )
    except DecimalException as error:
        raise ProviderPriceReturnError("price-change arithmetic is not representable") from error
    if not result.is_finite() or result.copy_abs() >= Decimal("1e12"):
        raise ProviderPriceReturnError("price change exceeds decimal128(24,12)")
    return Decimal("0.000000000000") if result == 0 else result


def _key(row: dict[str, Any], *, factor: bool) -> tuple[str, date]:
    value = row["adjustment_factor" if factor else "close"]
    if row["provider"] != "baostock":
        raise ProviderPriceReturnError("price-change policy requires one exact baostock provider")
    if type(value) is not Decimal or not value.is_finite() or value <= 0:
        raise ProviderPriceReturnError("all history prices and factors must be positive Decimals")
    return row["symbol"], row["trade_date"]


def derive_provider_price_returns(
    catalog: VerifiedMarketCatalog,
    *,
    history_start_date: date,
    output_start_date: date,
    end_date: date,
    symbols: Iterable[str] | None = None,
) -> ProviderPriceReturnBatch:
    """Join exact same-day pairs and compare adjacent actual observations.

    Gaps retain their actual previous date. This factory alone does not attest
    official-session completeness; the source-bound publisher replays that
    independent calendar through its closed observed source profile.
    """
    if any(type(d) is not date for d in (history_start_date, output_start_date, end_date)):
        raise ProviderPriceReturnError("price-change bounds must be dates")
    if not history_start_date <= output_start_date <= end_date:
        raise ProviderPriceReturnError("price-change date bounds are reversed")
    if isinstance(symbols, (str, bytes)):
        raise ProviderPriceReturnError("symbols must be a canonical symbol collection")
    selected = None if symbols is None else tuple(symbols)
    bars = load_market_feature_input(
        catalog,
        dataset=DatasetName.DAILY_BAR,
        start_date=history_start_date,
        end_date=end_date,
        symbols=selected,
    )
    factors = load_market_feature_input(
        catalog,
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        start_date=history_start_date,
        end_date=end_date,
        symbols=selected,
    )
    if bars.decision_time != factors.decision_time:
        raise ProviderPriceReturnError("price/factor knowledge cutoffs differ")
    factor_map = {}
    for row in factors.table.to_pylist():
        key = _key(row, factor=True)
        if key in factor_map:
            raise ProviderPriceReturnError("duplicate price factor")
        factor_map[key] = row
    bar_map = {}
    for row in bars.table.to_pylist():
        key = _key(row, factor=False)
        if key in bar_map:
            raise ProviderPriceReturnError("duplicate unadjusted price")
        bar_map[key] = row
    if set(factor_map) != set(bar_map):
        raise ProviderPriceReturnError("prices and factors require identical symbol/date keys")
    previous: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    rows = []
    for key in sorted(bar_map, key=lambda k: (k[1], k[0])):
        bar, factor = bar_map[key], factor_map[key]
        if bar["exchange"] != factor["exchange"]:
            raise ProviderPriceReturnError("price/factor exchanges differ")
        prior = previous.get(key[0])
        sources = [bar, factor] + ([] if prior is None else list(prior))
        if key[1] >= output_start_date:
            rows.append(
                {
                    "schema_version": SCHEMA_VERSION,
                    "symbol": key[0],
                    "exchange": bar["exchange"],
                    "trade_date": key[1],
                    "previous_trade_date": None if prior is None else prior[0]["trade_date"],
                    "price_provider": "baostock",
                    "factor_provider": "baostock",
                    "close_cny": bar["close"],
                    "previous_close_cny": None if prior is None else prior[0]["close"],
                    "back_price_factor": factor["adjustment_factor"],
                    "previous_back_price_factor": None
                    if prior is None
                    else prior[1]["adjustment_factor"],
                    "provider_adjusted_price_return": None
                    if prior is None
                    else _ratio(
                        bar["close"],
                        factor["adjustment_factor"],
                        prior[0]["close"],
                        prior[1]["adjustment_factor"],
                    ),
                    "return_status": "NO_PREVIOUS_INPUT_BAR" if prior is None else "OK",
                    "event_time": bar["pit"]["event_time"],
                    **{
                        clock: max(source["pit"][clock] for source in sources)
                        for clock in ("available_at", "observed_at", "ingested_at")
                    },
                }
            )
        previous[key[0]] = (bar, factor)
    table = pa.Table.from_pylist(rows, schema=SCHEMA)
    return ProviderPriceReturnBatch(
        policy_version=POLICY,
        decision_time=bars.decision_time,
        history_start_date=history_start_date,
        output_start_date=output_start_date,
        end_date=end_date,
        symbols=bars.symbols,
        daily_bar_attestation=bars.attestation,
        adjustment_factor_attestation=factors.attestation,
        table=table,
        _factory_token=_TOKEN,
    )
