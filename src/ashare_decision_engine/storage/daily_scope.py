"""Read-only per-symbol coverage of exact daily input pins, before P3 closure.

This diagnostic can inspect an incomplete source set. It grants neither source
acceptance nor universe membership, and never registers a snapshot or watermark.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.decision_snapshot import P3_DECISION_INPUT_DATASETS
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.data.trading_calendar import TradingSessionRecord
from ashare_decision_engine.storage._decision_snapshot_io import aware_utc
from ashare_decision_engine.storage._decision_snapshot_replay import (
    _MARKET_SPECS,
    _load_silver_input,
    _nested_pit_values,
)
from ashare_decision_engine.storage.analytics_catalog import (
    MarketHeadBinding,
    open_verified_market_catalog,
)
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionProjectionProfile,
    DecisionSnapshotSource,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

_DENSE = (DatasetName.DAILY_BAR, DatasetName.ADJUSTMENT_FACTOR, DatasetName.DAILY_INDICATOR)
_GLOBAL = {DatasetName.TRADING_CALENDAR, DatasetName.INDUSTRY_TAXONOMY}
_EXCHANGES = {"SZ": Exchange.SZSE, "SH": Exchange.SSE, "BJ": Exchange.BSE}


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SymbolSourceCoverage(_Frozen):
    symbol: str
    eligible_history_rows: int
    session_dates: tuple[date, ...] = ()


class DatasetScopeCoverage(_Frozen):
    dataset: DatasetName
    reference: ManifestRef | None
    state: Literal["MISSING_SOURCE", "OBSERVED_ROWS"]
    created_at: datetime | None = None
    quality_status: str | None = None
    eligible_history_rows: int = 0
    symbols: tuple[SymbolSourceCoverage, ...] = ()


class DenseScopeCoverage(_Frozen):
    symbol: str
    exchange: Exchange
    calendar_missing_dates: tuple[date, ...]
    known_open_sessions: tuple[date, ...]
    joint_observed_sessions: tuple[date, ...]
    missing_bar_sessions: tuple[date, ...]
    missing_factor_sessions: tuple[date, ...]
    missing_indicator_sessions: tuple[date, ...]


class DailyScopeAudit(_Frozen):
    format_version: Literal["daily-scope-audit.v1"] = "daily-scope-audit.v1"
    status: Literal["DIAGNOSTIC_ONLY"] = "DIAGNOSTIC_ONLY"
    decision_time: datetime
    market_start_date: date
    market_end_date: date
    symbols: tuple[str, ...]
    code_version: str
    datasets: tuple[DatasetScopeCoverage, ...]
    dense_coverage: tuple[DenseScopeCoverage, ...]
    source_acceptance_granted: Literal[False] = False
    expected_universe_attested: Literal[False] = False
    event_population_attested: Literal[False] = False
    listing_and_suspension_adjusted: Literal[False] = False


def inspect_daily_scope(
    *,
    layout: LakeLayout,
    sources: tuple[DecisionSnapshotSource, ...],
    profile: DecisionProjectionProfile,
    decision_time: datetime,
    symbols: tuple[str, ...],
    code_version: str,
) -> DailyScopeAudit:
    """Replay provided roots and count rows without requiring a security master.

    Silver counts mean PIT-eligible *history*, not resolved current facts. Market
    rows come from the verified logical head, never a union of old partitions.
    Missing dates use known official open sessions; listing/suspension and event
    population completeness still require the normal P3/source acceptance path.
    """
    cutoff = aware_utc(decision_time, field_name="decision_time")
    local_day = cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
    if cutoff > datetime.now(UTC):
        raise ValueError("scope audit cutoff is in the future")
    if max(profile.market_end_date, profile.symbol_history_end_date) > local_day:
        raise ValueError("scope audit history exceeds cutoff")
    if (
        type(symbols) is not tuple
        or not symbols
        or any(
            type(symbol) is not str or re.fullmatch(r"[0-9]{6}\.(SZ|SH|BJ)", symbol) is None
            for symbol in symbols
        )
        or len(symbols) != len(set(symbols))
    ):
        raise ValueError("scope must contain unique canonical symbols")
    if not code_version.strip():
        raise ValueError("code_version is required")
    if len({source.dataset for source in sources}) != len(sources) or any(
        source.dataset not in P3_DECISION_INPUT_DATASETS for source in sources
    ):
        raise ValueError("scope audit sources must be unique P3 datasets")
    symbols = tuple(sorted(symbols))
    coverage: dict[DatasetName, DatasetScopeCoverage] = {}
    dates: dict[tuple[DatasetName, str], set[date]] = {}
    calendar: dict[tuple[Exchange, date], bool] = {}
    heads = tuple(
        MarketHeadBinding(source.dataset, source.reference)
        for source in sorted(sources, key=lambda item: item.dataset.value)
        if source.dataset in _MARKET_SPECS
    )
    if heads:
        with open_verified_market_catalog(layout.root, heads, decision_time=cutoff) as catalog:
            for head in heads:
                table = catalog.select_arrow(
                    head.dataset,
                    start_date=profile.market_start_date,
                    end_date=profile.market_end_date,
                    symbols=symbols,
                )
                rows = table.select(["symbol", "trade_date"]).to_pylist()
                per_symbol = []
                for symbol in symbols:
                    selected = [row for row in rows if row["symbol"] == symbol]
                    observed = {row["trade_date"] for row in selected}
                    dates[(head.dataset, symbol)] = observed
                    per_symbol.append(
                        SymbolSourceCoverage(
                            symbol=symbol,
                            eligible_history_rows=len(selected),
                            session_dates=tuple(sorted(observed)),
                        )
                    )
                attestation = catalog.attestation(head.dataset)
                coverage[head.dataset] = DatasetScopeCoverage(
                    dataset=head.dataset,
                    reference=head.reference,
                    state="OBSERVED_ROWS",
                    created_at=attestation.commit_created_at,
                    quality_status=attestation.effective_status.value,
                    eligible_history_rows=len(rows),
                    symbols=tuple(per_symbol),
                )
    for source in sources:
        if source.dataset in _MARKET_SPECS:
            continue
        loaded = _load_silver_input(layout=layout, source=source, decision_time=cutoff)
        eligible = []
        for record in loaded.records:
            pits = _nested_pit_values(record)
            if not pits:
                raise ValueError("canonical source has no PIT metadata")
            if all(pit.is_available_by(cutoff) for pit in pits):
                eligible.append(record)
        if source.dataset is DatasetName.TRADING_CALENDAR:
            for record in eligible:
                if not isinstance(record, TradingSessionRecord):
                    raise ValueError("calendar record type differs from contract")
                key = record.exchange, record.session_date
                if key in calendar:
                    raise ValueError("calendar has ambiguous duplicate dates")
                calendar[key] = record.is_open
        per_symbol = []
        if source.dataset not in _GLOBAL:
            per_symbol = [
                SymbolSourceCoverage(
                    symbol=symbol,
                    eligible_history_rows=sum(
                        getattr(record, "symbol", None) == symbol for record in eligible
                    ),
                )
                for symbol in symbols
            ]
        coverage[source.dataset] = DatasetScopeCoverage(
            dataset=source.dataset,
            reference=source.reference,
            state="OBSERVED_ROWS",
            created_at=loaded.manifest.created_at,
            quality_status=loaded.manifest.quality.status.value,
            eligible_history_rows=len(eligible),
            symbols=tuple(per_symbol),
        )
    dense = []
    natural_dates = tuple(
        profile.market_start_date + timedelta(days=offset)
        for offset in range((profile.market_end_date - profile.market_start_date).days + 1)
    )
    for symbol in symbols:
        exchange = _EXCHANGES[symbol[-2:]]
        known = {day for day in natural_dates if calendar.get((exchange, day)) is True}
        bar, factor, indicator = (dates.get((dataset, symbol), set()) for dataset in _DENSE)
        dense.append(
            DenseScopeCoverage(
                symbol=symbol,
                exchange=exchange,
                calendar_missing_dates=tuple(
                    day for day in natural_dates if (exchange, day) not in calendar
                ),
                known_open_sessions=tuple(sorted(known)),
                joint_observed_sessions=tuple(sorted(known & bar & factor & indicator)),
                missing_bar_sessions=tuple(sorted(known - bar)),
                missing_factor_sessions=tuple(sorted(known - factor)),
                missing_indicator_sessions=tuple(sorted(known - indicator)),
            )
        )
    return DailyScopeAudit(
        decision_time=cutoff,
        market_start_date=profile.market_start_date,
        market_end_date=profile.market_end_date,
        symbols=symbols,
        code_version=code_version,
        datasets=tuple(
            coverage.get(
                dataset,
                DatasetScopeCoverage(dataset=dataset, reference=None, state="MISSING_SOURCE"),
            )
            for dataset in P3_DECISION_INPUT_DATASETS
        ),
        dense_coverage=tuple(dense),
    )
