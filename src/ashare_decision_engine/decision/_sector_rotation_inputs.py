"""Private storage closure and point-in-time input validation."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Final
from zoneinfo import ZoneInfo

import pyarrow as pa

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.decision_snapshot import DatasetArtifactBinding
from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.industry_membership import (
    IndustryMembershipRecord,
    validate_industry_membership_history,
)
from ashare_decision_engine.data.industry_taxonomy import (
    IndustryTaxonomyNode,
    validate_industry_taxonomy,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.decision._sector_rotation_contracts import (
    DatasetProjectionLineage,
    MarketHeadLineage,
    OptionalEvidenceStatus,
    OptionalSectorEvidence,
    SectorComponentName,
    SectorRotationLineage,
    SectorRotationPolicy,
)
from ashare_decision_engine.decision._sector_rotation_utils import (
    _ZERO,
    SectorRotationError,
    _aware_utc,
    _decimal_row_value,
    _worst_quality,
)
from ashare_decision_engine.features.adjusted_returns import (
    AdjustedDailyReturnBatch,
    AdjustedReturnStatus,
)
from ashare_decision_engine.features.market_inputs import MarketFeatureInput
from ashare_decision_engine.storage.decision_snapshot import LoadedDecisionInputSnapshot
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_io import verify_dataset_commit_history
from ashare_decision_engine.storage.partitioned_manifest import (
    DatasetCommitManifest,
    ManifestRef,
)
from ashare_decision_engine.storage.reference import (
    load_industry_membership_history,
    load_industry_taxonomy,
)

_SHANGHAI: Final = ZoneInfo("Asia/Shanghai")
_CANONICAL_SYMBOL: Final = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")


@dataclass(frozen=True, slots=True)
class _PreparedInputs:
    return_rows: Mapping[tuple[str, date], Mapping[str, object]]
    bar_rows: Mapping[tuple[str, date], Mapping[str, object]]
    indicator_rows: Mapping[tuple[str, date], Mapping[str, object]]
    symbols: tuple[str, ...]
    return_dates: tuple[date, ...]
    latest_market_date: date
    upstream_quality: QualityStatus


@dataclass(frozen=True, slots=True)
class _MembershipProjection:
    by_key: Mapping[tuple[str, date], IndustryMembershipRecord]
    expected_by_date_and_sector: Mapping[tuple[date, str], tuple[str, ...]]
    current_by_sector: Mapping[str, tuple[IndustryMembershipRecord, ...]]
    industry_names: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class _TrustedDecisionClosure:
    snapshot_id: str
    expected_universe: ExpectedUniverseSnapshot
    memberships: tuple[IndustryMembershipRecord, ...]
    taxonomy_nodes: tuple[IndustryTaxonomyNode, ...]
    market_tables: Mapping[DatasetName, pa.Table]
    reference_quality: QualityStatus
    lineage: SectorRotationLineage


def _validate_decision_closure(
    *,
    layout: LakeLayout,
    decision_inputs: LoadedDecisionInputSnapshot,
    expected_universe: ExpectedUniverseSnapshot,
    decision_time: datetime,
    policy: SectorRotationPolicy,
) -> _TrustedDecisionClosure:
    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(decision_inputs, LoadedDecisionInputSnapshot):
        raise TypeError("decision_inputs must be a storage-loaded decision snapshot")
    if not isinstance(expected_universe, ExpectedUniverseSnapshot):
        raise TypeError("expected_universe must be an ExpectedUniverseSnapshot")
    try:
        decision_inputs.require_storage_attestation(layout)
        expected_universe.require_manifest_attestation()
    except (TypeError, ValueError) as error:
        raise SectorRotationError(
            "sector inputs require storage- and manifest-attested source closures"
        ) from error
    snapshot = decision_inputs.snapshot
    replay = decision_inputs.replay
    if snapshot.decision_time != decision_time or expected_universe.decision_time != decision_time:
        raise SectorRotationError("decision snapshot, universe and calculation cutoff must agree")
    if (
        replay.expected_universe.model_dump(mode="json")
        != expected_universe.model_dump(mode="json")
        or snapshot.expected_universe.universe_hash != expected_universe.universe_hash
        or snapshot.expected_universe.universe_count != expected_universe.universe_count
    ):
        raise SectorRotationError("expected universe differs from the replayed decision closure")
    if not expected_universe.symbols:
        raise SectorRotationError("sector rotation requires a non-empty expected universe")

    bindings = {item.dataset: item for item in snapshot.datasets}
    industry_membership_binding = bindings[DatasetName.INDUSTRY_MEMBERSHIP]
    industry_taxonomy_binding = bindings[DatasetName.INDUSTRY_TAXONOMY]
    for binding in (industry_membership_binding, industry_taxonomy_binding):
        scope = binding.projection.scope
        if (
            scope.taxonomy != policy.taxonomy
            or scope.taxonomy_version != policy.taxonomy_version
            or scope.industry_level != policy.industry_level
        ):
            raise SectorRotationError("sector policy differs from the snapshot industry scope")

    try:
        memberships_all = load_industry_membership_history(
            layout.silver / industry_membership_binding.manifest_path,
            expected_manifest_sha256=industry_membership_binding.manifest_sha256,
        )
        taxonomy_nodes = load_industry_taxonomy(
            layout.silver / industry_taxonomy_binding.manifest_path,
            expected_manifest_sha256=industry_taxonomy_binding.manifest_sha256,
        )
    except (OSError, TypeError, ValueError) as error:
        raise SectorRotationError("industry histories failed exact manifest replay") from error
    symbol_set = frozenset(expected_universe.symbols)
    memberships = tuple(
        record
        for record in memberships_all
        if record.symbol in symbol_set
        and record.taxonomy == policy.taxonomy
        and record.taxonomy_version == policy.taxonomy_version
        and record.level == policy.industry_level
    )
    if not memberships:
        raise SectorRotationError("replayed membership history has no policy-scope records")

    replay_projections = {item.dataset: item for item in replay.projections}
    current_membership_rows = replay_projections[DatasetName.INDUSTRY_MEMBERSHIP].rows
    if not isinstance(current_membership_rows, tuple) or any(
        not isinstance(item, IndustryMembershipRecord) for item in current_membership_rows
    ):
        raise SectorRotationError("snapshot membership projection has invalid typed rows")
    typed_current_memberships = tuple(
        item for item in current_membership_rows if isinstance(item, IndustryMembershipRecord)
    )
    current_symbols = tuple(sorted(item.symbol for item in typed_current_memberships))
    if current_symbols != expected_universe.symbols:
        raise SectorRotationError(
            "snapshot membership projection must exactly cover the expected universe without extras"
        )

    market_tables: dict[DatasetName, pa.Table] = {}
    for dataset in (
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.DAILY_BAR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.SUSPENSION,
    ):
        rows = replay_projections[dataset].rows
        if not isinstance(rows, pa.Table):
            raise SectorRotationError(
                f"snapshot market projection {dataset.value} is not an Arrow table"
            )
        market_tables[dataset] = rows

    industry_sources = tuple(
        _dataset_projection_lineage(bindings[dataset])
        for dataset in (
            DatasetName.INDUSTRY_MEMBERSHIP,
            DatasetName.INDUSTRY_TAXONOMY,
        )
    )
    market_heads = tuple(
        _market_head_lineage(layout=layout, binding=bindings[dataset])
        for dataset in (
            DatasetName.ADJUSTMENT_FACTOR,
            DatasetName.DAILY_BAR,
            DatasetName.DAILY_INDICATOR,
            DatasetName.SUSPENSION,
        )
    )
    lineage = SectorRotationLineage(
        decision_snapshot_reference_path=decision_inputs.reference.path,
        decision_snapshot_reference_sha256=decision_inputs.reference.sha256,
        decision_snapshot_id=snapshot.snapshot_id,
        expected_universe_artifact_path=snapshot.expected_universe.artifact_path,
        expected_universe_artifact_sha256=snapshot.expected_universe.artifact_sha256,
        expected_universe_hash=expected_universe.universe_hash,
        expected_universe_count=expected_universe.universe_count,
        expected_universe_symbols=expected_universe.symbols,
        industry_sources=industry_sources,  # type: ignore[arg-type]
        market_heads=market_heads,  # type: ignore[arg-type]
    )
    return _TrustedDecisionClosure(
        snapshot_id=snapshot.snapshot_id,
        expected_universe=expected_universe,
        memberships=memberships,
        taxonomy_nodes=taxonomy_nodes,
        market_tables=market_tables,
        reference_quality=_worst_quality(
            *(
                bindings[dataset].effective_quality
                for dataset in (
                    DatasetName.SECURITY_MASTER,
                    DatasetName.TRADING_CALENDAR,
                    DatasetName.INDUSTRY_MEMBERSHIP,
                    DatasetName.INDUSTRY_TAXONOMY,
                )
            )
        ),
        lineage=lineage,
    )


def _dataset_projection_lineage(
    binding: DatasetArtifactBinding,
) -> DatasetProjectionLineage:
    return DatasetProjectionLineage(
        dataset=binding.dataset,  # type: ignore[arg-type]
        manifest_path=binding.manifest_path,
        manifest_sha256=binding.manifest_sha256,
        dataset_version=binding.dataset_version,
        schema_version=binding.schema_version,
        effective_quality=binding.effective_quality,
        projected_row_count=binding.projection.projected_row_count,
        projected_content_sha256=binding.projection.projected_content_sha256,
    )


def _market_head_lineage(
    *,
    layout: LakeLayout,
    binding: DatasetArtifactBinding,
) -> MarketHeadLineage:
    try:
        history = verify_dataset_commit_history(
            layout.silver,
            ManifestRef(path=binding.manifest_path, sha256=binding.manifest_sha256),
        )
        manifest = history.generations[0].commit.manifest
    except (OSError, TypeError, ValueError) as error:
        raise SectorRotationError(
            f"market head {binding.dataset.value} failed manifest replay"
        ) from error
    if not isinstance(manifest, DatasetCommitManifest):
        raise SectorRotationError("market head is not a dataset commit manifest")
    if (
        manifest.dataset is not binding.dataset
        or manifest.dataset_version != binding.dataset_version
        or manifest.created_at != binding.artifact_created_at
        or manifest.schema_version != binding.schema_version
    ):
        raise SectorRotationError("market head manifest differs from snapshot binding")
    return MarketHeadLineage(
        dataset=binding.dataset,  # type: ignore[arg-type]
        manifest_path=binding.manifest_path,
        manifest_sha256=binding.manifest_sha256,
        dataset_version=binding.dataset_version,
        dataset_content_hash=manifest.dataset_content_hash,
        schema_version=manifest.schema_version,
        canonical_schema_fingerprint=manifest.canonical_schema_fingerprint,
        commit_created_at=manifest.created_at,
        decision_time=binding.projection.decision_time,
        effective_quality=binding.effective_quality,
        projected_row_count=binding.projection.projected_row_count,
        projected_content_sha256=binding.projection.projected_content_sha256,
    )


def _normalize_optional_evidence(
    values: Iterable[OptionalSectorEvidence],
    decision_time: datetime,
) -> tuple[OptionalSectorEvidence, ...]:
    if isinstance(values, (str, bytes)):
        raise TypeError("optional_evidence must be an iterable of typed evidence")
    materialized = tuple(values)
    if any(not isinstance(item, OptionalSectorEvidence) for item in materialized):
        raise TypeError("optional_evidence must contain OptionalSectorEvidence values")
    expected = (
        SectorComponentName.EARNINGS_MOMENTUM,
        SectorComponentName.VALUATION,
        SectorComponentName.CATALYST_EVIDENCE,
    )
    if tuple(item.component for item in materialized) != expected:
        raise SectorRotationError(
            "optional_evidence must explicitly contain earnings, valuation and catalyst in canonical order"
        )
    for item in materialized:
        if item.status is OptionalEvidenceStatus.AVAILABLE:
            raise SectorRotationError(
                "sector-rotation v1 cannot admit optional values until their derived feature artifact is storage-attested"
            )
        if item.available_at is not None and item.available_at > decision_time:
            raise SectorRotationError(
                f"optional evidence {item.component.value} is unavailable at decision_time"
            )
    return materialized


def _prepare_inputs(
    *,
    adjusted_returns: AdjustedDailyReturnBatch,
    daily_bars: MarketFeatureInput,
    daily_indicators: MarketFeatureInput,
    expected_symbols: tuple[str, ...],
    market_lineage: tuple[
        MarketHeadLineage,
        MarketHeadLineage,
        MarketHeadLineage,
        MarketHeadLineage,
    ],
    replay_market_tables: Mapping[DatasetName, pa.Table],
    decision_time: datetime,
    policy: SectorRotationPolicy,
) -> _PreparedInputs:
    if not isinstance(adjusted_returns, AdjustedDailyReturnBatch):
        raise TypeError("adjusted_returns must be an AdjustedDailyReturnBatch")
    if not isinstance(daily_bars, MarketFeatureInput) or not isinstance(
        daily_indicators,
        MarketFeatureInput,
    ):
        raise TypeError("daily market inputs must be loader-created MarketFeatureInput values")
    if daily_bars.dataset is not DatasetName.DAILY_BAR:
        raise SectorRotationError("daily_bars has the wrong dataset")
    if daily_indicators.dataset is not DatasetName.DAILY_INDICATOR:
        raise SectorRotationError("daily_indicators has the wrong dataset")
    if any(
        item.decision_time != decision_time
        for item in (adjusted_returns, daily_bars, daily_indicators)
    ):
        raise SectorRotationError("all feature inputs must use the exact decision_time")
    if adjusted_returns.output_start_date != adjusted_returns.history_start_date:
        raise SectorRotationError(
            "adjusted return output must include the complete requested history"
        )
    if (
        daily_bars.start_date != adjusted_returns.history_start_date
        or daily_indicators.start_date != adjusted_returns.history_start_date
        or daily_bars.end_date != adjusted_returns.end_date
        or daily_indicators.end_date != adjusted_returns.end_date
    ):
        raise SectorRotationError("market feature date scopes must match adjusted returns")
    symbols = adjusted_returns.symbols
    if symbols is None or not symbols:
        raise SectorRotationError("sector calculation requires an explicit non-empty symbol scope")
    if symbols != expected_symbols:
        raise SectorRotationError(
            "adjusted-return symbols must exactly equal the manifest-attested expected universe"
        )
    if daily_bars.symbols != symbols or daily_indicators.symbols != symbols:
        raise SectorRotationError("market feature symbol scopes must match adjusted returns")
    if _attestation_identity(daily_bars.attestation) != _attestation_identity(
        adjusted_returns.daily_bar_attestation
    ):
        raise SectorRotationError("daily-bar input does not match adjusted-return lineage")
    lineage_by_dataset = {item.dataset: item for item in market_lineage}
    _require_attestation_matches_lineage(
        daily_bars.attestation,
        lineage_by_dataset[DatasetName.DAILY_BAR],
    )
    _require_attestation_matches_lineage(
        daily_indicators.attestation,
        lineage_by_dataset[DatasetName.DAILY_INDICATOR],
    )
    _require_attestation_matches_lineage(
        adjusted_returns.adjustment_factor_attestation,
        lineage_by_dataset[DatasetName.ADJUSTMENT_FACTOR],
    )
    replayed_bars = replay_market_tables.get(DatasetName.DAILY_BAR)
    replayed_indicators = replay_market_tables.get(DatasetName.DAILY_INDICATOR)
    replayed_factors = replay_market_tables.get(DatasetName.ADJUSTMENT_FACTOR)
    if (
        not isinstance(replayed_bars, pa.Table)
        or not daily_bars.table.equals(replayed_bars, check_metadata=True)
        or not isinstance(replayed_indicators, pa.Table)
        or not daily_indicators.table.equals(replayed_indicators, check_metadata=True)
        or not isinstance(replayed_factors, pa.Table)
    ):
        raise SectorRotationError(
            "market feature tables must exactly equal the replayed snapshot projections"
        )
    _require_adjusted_factor_projection(adjusted_returns, replayed_factors)

    return_rows = _index_rows(
        adjusted_returns.table.to_pylist(),
        kind="adjusted return",
        expected_provider_field="price_provider",
    )
    bar_rows = _index_rows(
        daily_bars.table.to_pylist(),
        kind="daily bar",
        expected_provider_field="provider",
    )
    indicator_rows = _index_rows(
        daily_indicators.table.to_pylist(),
        kind="daily indicator",
        expected_provider_field="provider",
    )
    if (
        not return_rows
        or set(return_rows) != set(bar_rows)
        or set(return_rows) != set(indicator_rows)
    ):
        raise SectorRotationError(
            "adjusted returns, daily bars and daily indicators must have identical symbol/date keys"
        )
    _validate_joined_rows(return_rows, bar_rows, indicator_rows, decision_time)

    return_dates = tuple(
        sorted(
            {
                key[1]
                for key, row in return_rows.items()
                if row.get("return_status") == AdjustedReturnStatus.OK.value
            }
        )
    )
    if len(return_dates) < policy.horizons[-1]:
        raise SectorRotationError(
            "adjusted-return history has fewer sessions than the longest policy horizon"
        )
    latest_market_date = return_dates[-1]
    stale_days = (decision_time.astimezone(_SHANGHAI).date() - latest_market_date).days
    if stale_days < 0 or stale_days > policy.maximum_stale_calendar_days:
        raise SectorRotationError(
            "latest market observation violates the explicit staleness policy"
        )
    quality = _worst_quality(
        adjusted_returns.quality_status,
        daily_bars.quality_status,
        daily_indicators.quality_status,
    )
    return _PreparedInputs(
        return_rows=return_rows,
        bar_rows=bar_rows,
        indicator_rows=indicator_rows,
        symbols=symbols,
        return_dates=return_dates,
        latest_market_date=latest_market_date,
        upstream_quality=quality,
    )


def _index_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    kind: str,
    expected_provider_field: str,
) -> dict[tuple[str, date], Mapping[str, object]]:
    indexed: dict[tuple[str, date], Mapping[str, object]] = {}
    for index, row in enumerate(rows):
        symbol = row.get("symbol")
        trade_date = row.get("trade_date")
        provider = row.get(expected_provider_field)
        if (
            type(symbol) is not str
            or _CANONICAL_SYMBOL.fullmatch(symbol) is None
            or type(trade_date) is not date
            or provider != "tushare"
        ):
            raise SectorRotationError(f"{kind} row {index} has invalid identity/provider")
        key = (symbol, trade_date)
        if key in indexed:
            raise SectorRotationError(f"duplicate {kind} key {key!r}")
        indexed[key] = row
    return indexed


def _validate_joined_rows(
    returns: Mapping[tuple[str, date], Mapping[str, object]],
    bars: Mapping[tuple[str, date], Mapping[str, object]],
    indicators: Mapping[tuple[str, date], Mapping[str, object]],
    decision_time: datetime,
) -> None:
    previous_by_symbol: dict[str, date] = {}
    for key in sorted(returns, key=lambda item: (item[0], item[1])):
        symbol, trade_date = key
        return_row = returns[key]
        bar = bars[key]
        indicator = indicators[key]
        if return_row.get("close_cny") != bar.get("close"):
            raise SectorRotationError(f"adjusted return and daily bar close differ for {key!r}")
        status = return_row.get("return_status")
        if status not in {item.value for item in AdjustedReturnStatus}:
            raise SectorRotationError(f"invalid adjusted-return status for {key!r}")
        previous_date = previous_by_symbol.get(symbol)
        if previous_date is None:
            if status != AdjustedReturnStatus.NO_PREVIOUS_INPUT_BAR.value:
                raise SectorRotationError(
                    f"first adjusted-return row must declare no previous bar: {key!r}"
                )
        elif (
            status != AdjustedReturnStatus.OK.value
            or return_row.get("previous_trade_date") != previous_date
            or not isinstance(return_row.get("factor_adjusted_close_return"), Decimal)
        ):
            raise SectorRotationError(f"adjusted-return history is incomplete for {key!r}")
        previous_by_symbol[symbol] = trade_date
        amount = bar.get("amount_cny")
        turnover = indicator.get("turnover_rate_pct")
        if (
            not isinstance(amount, Decimal)
            or not amount.is_finite()
            or amount < _ZERO
            or not isinstance(turnover, Decimal)
            or not turnover.is_finite()
            or turnover < _ZERO
        ):
            raise SectorRotationError(f"volume/turnover evidence is missing or invalid for {key!r}")
        for row in (return_row, bar, indicator):
            _require_row_cutoff(row, trade_date=trade_date, decision_time=decision_time)


def _require_row_cutoff(
    row: Mapping[str, object],
    *,
    trade_date: date,
    decision_time: datetime,
) -> None:
    if "pit" in row:
        pit = row.get("pit")
        if not isinstance(pit, Mapping):
            raise SectorRotationError("market row PIT metadata is invalid")
        values = tuple(
            pit.get(name) for name in ("event_time", "available_at", "observed_at", "ingested_at")
        )
        source_updated = pit.get("source_updated_at")
        if source_updated is not None:
            values += (source_updated,)
    else:
        values = tuple(
            row.get(name) for name in ("event_time", "available_at", "observed_at", "ingested_at")
        )
    if any(not isinstance(value, datetime) for value in values):
        raise SectorRotationError("market row has incomplete PIT clocks")
    normalized = tuple(_aware_utc(value, field_name="market PIT clock") for value in values)  # type: ignore[arg-type]
    if any(value > decision_time for value in normalized):
        raise SectorRotationError("market row contains future information")
    event_time = normalized[0]
    if event_time.astimezone(_SHANGHAI).date() != trade_date:
        raise SectorRotationError("market event_time does not match trade_date")


def _resolve_membership_history(
    *,
    records: tuple[IndustryMembershipRecord, ...],
    nodes: tuple[IndustryTaxonomyNode, ...],
    symbols: tuple[str, ...],
    market_dates: tuple[date, ...],
    observed_keys: frozenset[tuple[str, date]],
    decision_time: datetime,
    policy: SectorRotationPolicy,
) -> _MembershipProjection:
    validate_industry_membership_history(records).raise_for_errors()
    validate_industry_taxonomy(nodes).raise_for_errors()
    symbol_set = frozenset(symbols)
    scoped_records = tuple(
        record
        for record in records
        if record.taxonomy == policy.taxonomy
        and record.taxonomy_version == policy.taxonomy_version
        and record.level == policy.industry_level
    )
    scoped_nodes = tuple(
        node
        for node in nodes
        if node.taxonomy == policy.taxonomy
        and node.taxonomy_version == policy.taxonomy_version
        and node.level == policy.industry_level
    )
    if not scoped_records or not scoped_nodes:
        raise SectorRotationError("configured taxonomy/version/level scope is absent")
    if any(record.symbol not in symbol_set for record in scoped_records):
        raise SectorRotationError("membership scope contains a symbol outside the market inputs")

    for record in scoped_records:
        if (
            record.pit.available_at is None
            or not record.pit.is_available_by(decision_time)
            or record.published_at > decision_time
        ):
            raise SectorRotationError("industry membership contains decision-unavailable evidence")
    for node in scoped_nodes:
        if node.pit.available_at is None or not node.pit.is_available_by(decision_time):
            raise SectorRotationError("industry taxonomy contains decision-unavailable evidence")

    records_by_symbol: dict[str, list[IndustryMembershipRecord]] = defaultdict(list)
    for record in scoped_records:
        records_by_symbol[record.symbol].append(record)
    nodes_by_code: dict[str, list[IndustryTaxonomyNode]] = defaultdict(list)
    for node in scoped_nodes:
        nodes_by_code[node.industry_code].append(node)

    by_key: dict[tuple[str, date], IndustryMembershipRecord] = {}
    expected: dict[tuple[date, str], list[str]] = defaultdict(list)
    names: dict[str, str] = {}
    for trade_date in market_dates:
        for symbol in symbols:
            candidates = tuple(
                record
                for record in records_by_symbol.get(symbol, ())
                if record.is_effective_on(trade_date)
            )
            key = (symbol, trade_date)
            if not candidates:
                if key in observed_keys:
                    raise SectorRotationError(
                        f"market row has no exact effective industry membership: {key!r}"
                    )
                continue
            if len(candidates) != 1:
                raise SectorRotationError(f"multiple effective industry memberships: {key!r}")
            record = candidates[0]
            matching_nodes = tuple(
                node
                for node in nodes_by_code.get(record.industry_code, ())
                if node.is_effective_on(trade_date) and node.industry_name == record.industry_name
            )
            if len(matching_nodes) != 1:
                raise SectorRotationError(
                    f"membership lacks one exact effective taxonomy node: {key!r}"
                )
            by_key[key] = record
            expected[(trade_date, record.industry_code)].append(symbol)
            prior_name = names.setdefault(record.industry_code, record.industry_name)
            if prior_name != record.industry_name:
                raise SectorRotationError(
                    "one industry code has inconsistent names inside the calculation window"
                )

    current_by_sector: dict[str, list[IndustryMembershipRecord]] = defaultdict(list)
    latest_date = market_dates[-1]
    for symbol in symbols:
        current_record = by_key.get((symbol, latest_date))
        if current_record is None:
            raise SectorRotationError(
                f"input symbol lacks decision-effective industry membership: {symbol!r}"
            )
        current_by_sector[current_record.industry_code].append(current_record)

    return _MembershipProjection(
        by_key=by_key,
        expected_by_date_and_sector={key: tuple(sorted(value)) for key, value in expected.items()},
        current_by_sector={
            key: tuple(sorted(value, key=lambda item: item.symbol))
            for key, value in current_by_sector.items()
        },
        industry_names=names,
    )


def _validate_optional_scope(
    *,
    evidence: tuple[OptionalSectorEvidence, ...],
    projection: _MembershipProjection,
) -> tuple[
    Mapping[SectorComponentName, Mapping[str, Decimal]],
    QualityStatus,
    tuple[str, ...],
]:
    sector_codes = frozenset(projection.current_by_sector)
    values: dict[SectorComponentName, dict[str, Decimal]] = {}
    statuses: list[QualityStatus] = []
    warnings: list[str] = []
    for item in evidence:
        if item.status is OptionalEvidenceStatus.UNAVAILABLE:
            values[item.component] = {}
            warnings.append(item.unavailable_reason or "OPTIONAL_EVIDENCE_UNAVAILABLE")
            continue
        by_code = {value.industry_code: value for value in item.values}
        if frozenset(by_code) != sector_codes:
            raise SectorRotationError(
                f"available {item.component.value} evidence must cover every exact current sector"
            )
        for code, value in by_code.items():
            if value.industry_name != projection.industry_names[code]:
                raise SectorRotationError(f"optional evidence industry name mismatch for {code!r}")
        values[item.component] = {code: value.score for code, value in by_code.items()}
        if item.quality_status is None:  # model validation makes this defensive only
            raise SectorRotationError("available optional evidence has no quality status")
        statuses.append(item.quality_status)
    return values, _worst_quality(*statuses), tuple(sorted(set(warnings)))


def _attestation_identity(value: object) -> tuple[object, ...]:
    try:
        reference = value.reference  # type: ignore[attr-defined]
        if not isinstance(reference, ManifestRef):
            raise SectorRotationError("market attestation has no exact ManifestRef")
        return (
            value.dataset,  # type: ignore[attr-defined]
            reference.path,
            reference.sha256,
            value.dataset_version,  # type: ignore[attr-defined]
            value.dataset_content_hash,  # type: ignore[attr-defined]
            value.canonical_schema_fingerprint,  # type: ignore[attr-defined]
            value.commit_created_at,  # type: ignore[attr-defined]
            value.decision_time,  # type: ignore[attr-defined]
            value.projected_row_count,  # type: ignore[attr-defined]
            value.effective_quality_status,  # type: ignore[attr-defined]
        )
    except AttributeError as error:
        raise SectorRotationError("market attestation is incomplete") from error


def _require_attestation_matches_lineage(
    attestation: object,
    lineage: MarketHeadLineage,
) -> None:
    identity = _attestation_identity(attestation)
    observed_head = (*identity[:8], identity[9])
    expected_head = (
        lineage.dataset,
        lineage.manifest_path,
        lineage.manifest_sha256,
        lineage.dataset_version,
        lineage.dataset_content_hash,
        lineage.canonical_schema_fingerprint,
        lineage.commit_created_at,
        lineage.decision_time,
        lineage.effective_quality,
    )
    if observed_head != expected_head:
        raise SectorRotationError(
            f"{lineage.dataset.value} feature attestation differs from decision snapshot lineage"
        )


def _require_adjusted_factor_projection(
    adjusted_returns: AdjustedDailyReturnBatch,
    factor_table: pa.Table,
) -> None:
    factors: dict[tuple[str, date], Decimal] = {}
    for row in factor_table.to_pylist():
        symbol = row.get("symbol")
        trade_date = row.get("trade_date")
        if (
            type(symbol) is not str
            or type(trade_date) is not date
            or row.get("provider") != "tushare"
        ):
            raise SectorRotationError("replayed adjustment-factor identity is invalid")
        key = (symbol, trade_date)
        if key in factors:
            raise SectorRotationError("replayed adjustment-factor projection has duplicates")
        factors[key] = _decimal_row_value(row, "adjustment_factor")
    adjusted_rows = adjusted_returns.table.to_pylist()
    adjusted_keys = {(row.get("symbol"), row.get("trade_date")) for row in adjusted_rows}
    if adjusted_keys != set(factors):
        raise SectorRotationError(
            "adjusted returns do not use the exact replayed adjustment-factor scope"
        )
    for row in adjusted_rows:
        key = (row.get("symbol"), row.get("trade_date"))
        if row.get("adjustment_factor") != factors[key]:
            raise SectorRotationError(
                "adjusted return contains a factor outside the replayed snapshot"
            )
