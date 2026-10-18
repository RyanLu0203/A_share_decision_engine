"""Deterministic replay from exact primary Bronze bytes to canonical market rows.

The durable ``normalizer_version`` is a complete invocation and selection
profile.  Version 1 deliberately has only one policy: normalize the exact
primary Tushare result, select every normalized row that is already inside the
exact request/batch scope, and never mix supporting-source rows into the
canonical output.

Each later observed-source binding explicitly declares its retained options.
The public SDK17 binding also freezes a separate later ingestion clock; older
bindings keep their original observed-equals-ingested PIT behavior.

Successful and deterministic-failure paths share the same strict preflight.
Failure persistence itself lives in ``market_normalization_failure`` so a
failed invocation can never be mistaken for a successful batch manifest.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Final, Literal, cast

import pyarrow as pa
from pydantic import ValidationError

from ashare_decision_engine.data.contracts import DatasetName, ProviderResult
from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.market_data import DailyBarRecord
from ashare_decision_engine.data.market_reconciliation import (
    DAILY_BAR_RECONCILIATION_POLICY_V1,
    DailyBarReconciliationReport,
    DailyBarReconciliationResult,
    DailyBarReconciliationScope,
    daily_bar_source_content_sha256,
    reconcile_daily_bars,
)
from ashare_decision_engine.data.normalizers.baostock import (
    BAOSTOCK_DAILY_CROSS_CHECK_ALL_IN_SCOPE_V1,
    BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
    normalize_baostock_daily_bars,
)
from ashare_decision_engine.data.normalizers.baostock_factors import (
    NORMALIZER as BAOSTOCK_OBSERVED_BACK_FACTOR_V1,
)
from ashare_decision_engine.data.normalizers.baostock_factors import normalize_back_factors
from ashare_decision_engine.data.normalizers.baostock_indicators import (
    NORMALIZER as BAOSTOCK_OBSERVED_INDICATOR_V1,
)
from ashare_decision_engine.data.normalizers.baostock_indicators import (
    normalize_daily_indicators as normalize_public_indicators,
)
from ashare_decision_engine.data.normalizers.baostock_observed import (
    NORMALIZER as BAOSTOCK_OBSERVED_DAILY_V1,
)
from ashare_decision_engine.data.normalizers.baostock_observed import normalize_observed_bars
from ashare_decision_engine.data.normalizers.common import (
    NormalizationError,
    NormalizedBatch,
    ProviderSchemaError,
)
from ashare_decision_engine.data.normalizers.csmar_market import (
    CSMAR_DAILY_OBSERVED_V1,
    CSMAR_SUSPENSION_OBSERVED_V1,
    normalize_csmar_daily_bars,
    normalize_csmar_suspensions,
)
from ashare_decision_engine.data.normalizers.csmar_measures import (
    FACTOR_VERSION as CSMAR_MEASURES_FACTOR_V1,
)
from ashare_decision_engine.data.normalizers.csmar_measures import (
    INDICATOR_VERSION as CSMAR_MEASURES_INDICATOR_V1,
)
from ashare_decision_engine.data.normalizers.csmar_measures import (
    normalize_adjustment_factors as normalize_csmar_measures_factors,
)
from ashare_decision_engine.data.normalizers.csmar_measures import (
    normalize_daily_indicators as normalize_csmar_measures_indicators,
)
from ashare_decision_engine.data.normalizers.tushare_market import (
    TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
    normalize_tushare_adjustment_factors,
    normalize_tushare_daily_bars,
    normalize_tushare_daily_indicators,
    normalize_tushare_suspensions,
)
from ashare_decision_engine.data.providers.baostock_observed import (
    source_clock as public_source_clock,
)
from ashare_decision_engine.data.quality import DataQualityError
from ashare_decision_engine.storage.bronze import LoadedBronzeResult
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    MarketRecord,
    MarketStorageError,
    canonical_market_table_content_hash,
    market_records_to_arrow_table,
    market_table_to_records,
    strict_cast_market_table,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    BatchScope,
    ManifestRef,
    SourceRunLineage,
)

type NormalizationOutcome = Literal["success", "normalization_failed"]
type NormalizationFailureStage = Literal["normalizer_invocation"]
type NormalizationFailureKind = Literal[
    "provider_schema",
    "provider_value_or_semantics",
    "canonical_record_validation",
    "canonical_batch_quality",
]
type _MarketNormalizer = Callable[[ProviderResult], NormalizedBatch[object]]


class MarketNormalizationIntegrityError(ValueError):
    """Raised when a market batch cannot be reproduced from exact Bronze."""


class MarketNormalizationDidNotFailError(MarketNormalizationIntegrityError):
    """Raised when a caller attempts to attest a successful run as a failure."""


@dataclass(frozen=True, slots=True)
class ReplayedMarketNormalization:
    """One deterministic primary-source normalization attestation."""

    primary_run_id: str
    primary_source: LoadedBronzeResult
    table: pa.Table
    observed_rows: int
    outcome: NormalizationOutcome
    accepted_content_hash: str


@dataclass(frozen=True, slots=True)
class ReplayedReconciledDailyBarNormalization:
    """Exact two-Bronze replay retaining primary-only accepted rows."""

    primary: ReplayedMarketNormalization
    secondary_source: LoadedBronzeResult
    secondary_records: tuple[DailyBarRecord, ...]
    result: DailyBarReconciliationResult
    report: DailyBarReconciliationReport

    def __post_init__(self) -> None:
        if not isinstance(self.primary, ReplayedMarketNormalization):
            raise TypeError("primary must be a ReplayedMarketNormalization")
        if not isinstance(self.secondary_source, LoadedBronzeResult):
            raise TypeError("secondary_source must be a LoadedBronzeResult")
        if type(self.secondary_records) is not tuple or any(
            type(record) is not DailyBarRecord for record in self.secondary_records
        ):
            raise TypeError("secondary_records must contain exact DailyBarRecord values")
        if not isinstance(self.result, DailyBarReconciliationResult):
            raise TypeError("result must be a DailyBarReconciliationResult")
        if not isinstance(self.report, DailyBarReconciliationReport):
            raise TypeError("report must be a DailyBarReconciliationReport")
        if self.report != self.result.report:
            raise ValueError("report must exactly equal result.report")
        if self.result.accepted_records != _daily_bar_records(self.primary.table):
            raise ValueError("result accepted records must exactly equal primary replay rows")
        if self.secondary_source.result.provider != "baostock":
            raise ValueError("secondary_source must remain BaoStock lineage")
        if any(record.pit.provider != "baostock" for record in self.secondary_records):
            raise ValueError("secondary_records must remain BaoStock observations")
        if self.secondary_records != tuple(
            sorted(
                self.secondary_records,
                key=lambda record: (record.trade_date, record.symbol),
            )
        ):
            raise ValueError("secondary_records must use canonical order")
        if len(self.secondary_records) != len(self.secondary_source.result.rows):
            raise ValueError("secondary_records must retain every secondary source row")
        if len(self.secondary_records) != self.report.secondary_row_count:
            raise ValueError("secondary_records count must match the report")
        if (
            daily_bar_source_content_sha256(
                self.secondary_records,
                provider="baostock",
            )
            != self.report.secondary_content_sha256
        ):
            raise ValueError("secondary_records content must match the report")

    @property
    def secondary_normalizer_version(self) -> str:
        """Return the sole immutable secondary invocation profile."""

        return BAOSTOCK_DAILY_CROSS_CHECK_ALL_IN_SCOPE_V1


@dataclass(frozen=True, slots=True)
class PreparedMarketNormalization:
    """Strictly preflighted inputs, with no normalizer code executed yet."""

    spec: MarketDatasetSpec
    normalizer_version: str
    primary_run_id: str
    source_runs: tuple[SourceRunLineage, ...]
    bronze_results: tuple[LoadedBronzeResult, ...]
    scope: BatchScope
    expected_universe: ExpectedUniverseSnapshot | None
    primary_source: LoadedBronzeResult


@dataclass(frozen=True, slots=True)
class DerivedMarketNormalizationFailure:
    """Safe classification fingerprint for one whitelisted domain failure.

    Exact invocation identity comes from the Bronze references and frozen
    profile. ``diagnostic_sha256`` intentionally identifies only the controlled
    non-sensitive classification; it is not a hash of raw exception text or an
    exact failure-site fingerprint.
    """

    primary_run_id: str
    primary_source: LoadedBronzeResult
    observed_rows: int
    outcome: NormalizationOutcome
    stage: NormalizationFailureStage
    kind: NormalizationFailureKind
    exception_type: str
    diagnostic_sha256: str


@dataclass(frozen=True, slots=True)
class _NormalizerBinding:
    version: str
    spec: MarketDatasetSpec
    provider: str
    normalize: _MarketNormalizer
    retained_source_options: bool = False


def _normalizer(function: Callable[..., object]) -> _MarketNormalizer:
    """Narrow known pure normalizers to their common one-argument profile."""

    return cast(_MarketNormalizer, function)


# A tuple of frozen bindings is intentional: runtime callers cannot register a
# new implementation for a persisted identifier or mutate an existing one.
_NORMALIZER_BINDINGS: Final[tuple[_NormalizerBinding, ...]] = (
    _NormalizerBinding(
        version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
        spec=DAILY_BAR_SPEC,
        provider="tushare",
        normalize=_normalizer(normalize_tushare_daily_bars),
    ),
    _NormalizerBinding(
        version=TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
        spec=DAILY_INDICATOR_SPEC,
        provider="tushare",
        normalize=_normalizer(normalize_tushare_daily_indicators),
    ),
    _NormalizerBinding(
        version=TUSHARE_ADJUSTMENT_FACTOR_PRIMARY_ALL_IN_SCOPE_V1,
        spec=ADJUSTMENT_FACTOR_SPEC,
        provider="tushare",
        normalize=_normalizer(normalize_tushare_adjustment_factors),
    ),
    _NormalizerBinding(
        version=TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
        spec=SUSPENSION_SPEC,
        provider="tushare",
        normalize=_normalizer(normalize_tushare_suspensions),
    ),
    _NormalizerBinding(
        version=CSMAR_DAILY_OBSERVED_V1,
        spec=DAILY_BAR_SPEC,
        provider="csmar",
        normalize=_normalizer(normalize_csmar_daily_bars),
        retained_source_options=True,
    ),
    _NormalizerBinding(
        version=CSMAR_SUSPENSION_OBSERVED_V1,
        spec=SUSPENSION_SPEC,
        provider="csmar",
        normalize=_normalizer(normalize_csmar_suspensions),
        retained_source_options=True,
    ),
    _NormalizerBinding(
        version=CSMAR_MEASURES_FACTOR_V1,
        spec=ADJUSTMENT_FACTOR_SPEC,
        provider="csmar",
        normalize=_normalizer(normalize_csmar_measures_factors),
        retained_source_options=True,
    ),
    _NormalizerBinding(
        version=CSMAR_MEASURES_INDICATOR_V1,
        spec=DAILY_INDICATOR_SPEC,
        provider="csmar",
        normalize=_normalizer(normalize_csmar_measures_indicators),
        retained_source_options=True,
    ),
    _NormalizerBinding(
        version=BAOSTOCK_OBSERVED_DAILY_V1,
        spec=DAILY_BAR_SPEC,
        provider="baostock",
        normalize=_normalizer(normalize_observed_bars),
        retained_source_options=True,
    ),
    _NormalizerBinding(
        version=BAOSTOCK_OBSERVED_BACK_FACTOR_V1,
        spec=ADJUSTMENT_FACTOR_SPEC,
        provider="baostock",
        normalize=_normalizer(normalize_back_factors),
        retained_source_options=True,
    ),
    _NormalizerBinding(
        version=BAOSTOCK_OBSERVED_INDICATOR_V1,
        spec=DAILY_INDICATOR_SPEC,
        provider="baostock",
        normalize=_normalizer(normalize_public_indicators),
        retained_source_options=True,
    ),
)


def derive_daily_bar_reconciliation(
    *,
    primary_run_id: str,
    secondary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
    created_at: datetime,
) -> ReplayedReconciledDailyBarNormalization:
    """Replay exact Tushare/BaoStock daily bars and compare without I/O.

    The canonical table is derived exclusively from the exact Tushare primary
    run under its existing immutable normalization profile.  The one exact
    BaoStock run is normalized independently and may only corroborate those
    primary symbols.  A substantive conflict is returned as a RED report; this
    pure helper never publishes, filters, substitutes, or mutates rows.
    """

    if not isinstance(secondary_run_id, str) or not secondary_run_id:
        raise TypeError("secondary_run_id must be a nonblank string")
    if primary_run_id == secondary_run_id:
        raise MarketNormalizationIntegrityError(
            "primary_run_id and secondary_run_id must be distinct"
        )
    if not isinstance(scope, BatchScope):
        raise TypeError("scope must be a BatchScope")
    if scope.start_date != scope.end_date:
        raise MarketNormalizationIntegrityError(
            "daily-bar reconciliation requires an exact single-day BatchScope"
        )
    normalized_created_at = _aware_utc(created_at, field_name="created_at")

    primary = derive_primary_market_normalization(
        spec=DAILY_BAR_SPEC,
        normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
        primary_run_id=primary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
        created_at=normalized_created_at,
        expected_universe_reference=scope.expected_universe_snapshot,
    )
    _require_exact_reconciliation_roles(
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
    )
    sources = _bind_exact_bronze_sources(
        dataset=DatasetName.DAILY_BAR,
        source_runs=source_runs,
        bronze_results=bronze_results,
    )
    secondary_lineage = next(
        lineage for lineage in source_runs if lineage.run_id == secondary_run_id
    )
    secondary_source = sources[secondary_lineage.source_manifest]
    if (
        secondary_lineage.provider != "baostock"
        or secondary_source.manifest.provider != "baostock"
        or secondary_source.result.provider != "baostock"
    ):
        raise MarketNormalizationIntegrityError(
            "secondary reconciliation run must be exact BaoStock lineage"
        )
    if (
        secondary_source.manifest.source_schema_version != BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION
        or secondary_source.result.source_schema_version != BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION
    ):
        raise MarketNormalizationIntegrityError(
            "secondary Bronze source schema is not the immutable BaoStock daily schema"
        )

    primary_records = _daily_bar_records(primary.table)
    primary_symbols = tuple(record.symbol for record in primary_records)
    if primary_symbols != tuple(sorted(set(primary_symbols))):
        raise MarketNormalizationIntegrityError(
            "replayed primary daily-bar symbols must be sorted and unique"
        )
    _verify_secondary_raw_request_scope(
        secondary_source.result,
        scope=scope,
        primary_symbols=primary_symbols,
    )
    try:
        normalized_secondary = normalize_baostock_daily_bars(secondary_source.result)
        _verify_normalized_batch_binding(
            cast(NormalizedBatch[object], normalized_secondary),
            primary=secondary_source,
        )
        secondary_records = tuple(normalized_secondary.records)
        if any(type(record) is not DailyBarRecord for record in secondary_records):
            raise MarketNormalizationIntegrityError(
                "BaoStock normalizer did not return exact DailyBarRecord values"
            )
        if len(secondary_records) != len(secondary_source.result.rows):
            raise MarketNormalizationIntegrityError(
                "BaoStock cross-check profile must retain one record per source row"
            )
        reconciliation_scope = DailyBarReconciliationScope(
            trade_date=scope.start_date,
            decision_time=normalized_created_at,
            symbols=primary_symbols,
        )
        result = reconcile_daily_bars(
            primary_bars=primary_records,
            secondary_bars=secondary_records,
            scope=reconciliation_scope,
            policy=DAILY_BAR_RECONCILIATION_POLICY_V1,
        )
    except MarketNormalizationIntegrityError:
        raise
    except (TypeError, ValueError) as error:
        raise MarketNormalizationIntegrityError(
            "deterministic BaoStock daily-bar reconciliation replay failed"
        ) from error

    return ReplayedReconciledDailyBarNormalization(
        primary=primary,
        secondary_source=secondary_source,
        secondary_records=secondary_records,
        result=result,
        report=result.report,
    )


def derive_primary_market_normalization(
    *,
    spec: MarketDatasetSpec,
    normalizer_version: str,
    primary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
    created_at: datetime | None = None,
    expected_universe_reference: ManifestRef | None = None,
) -> ReplayedMarketNormalization:
    """Derive every canonical row from one exactly covered primary Bronze run.

    Supporting runs remain mandatory exact lineage evidence, but version 1
    never selects their normalized rows. Original profiles pin canonical
    ``ingested_at`` to Bronze ``observed_at``. The observed public SDK17 profile
    instead replays the explicit normalization clock retained in its closure.
    """

    prepared = preflight_primary_market_normalization(
        spec=spec,
        normalizer_version=normalizer_version,
        primary_run_id=primary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
        created_at=created_at,
        expected_universe_reference=expected_universe_reference,
    )
    binding = _binding_for(prepared.normalizer_version, spec=prepared.spec)
    primary = prepared.primary_source

    try:
        normalized = binding.normalize(primary.result)
        _verify_normalized_batch_binding(normalized, primary=primary)
        table = market_records_to_arrow_table(
            cast(tuple[MarketRecord, ...], normalized.records),
            spec=spec,
        )
    except MarketNormalizationIntegrityError:
        raise
    except (MarketStorageError, TypeError, ValueError) as error:
        raise MarketNormalizationIntegrityError(
            f"primary Bronze normalization failed under {normalizer_version}: {error}"
        ) from error

    _verify_derived_scope(
        table,
        spec=spec,
        scope=scope,
        expected_universe=expected_universe,
        primary_provider=primary.result.provider,
        public_pit=_observed_public_pit(binding, primary.result),
    )
    if table.num_rows != len(primary.result.rows):
        raise MarketNormalizationIntegrityError(
            "success profile must select exactly one canonical row for every primary source row"
        )
    accepted_content_hash = canonical_market_table_content_hash(table, spec=spec)
    return ReplayedMarketNormalization(
        primary_run_id=primary_run_id,
        primary_source=primary,
        table=table,
        observed_rows=len(primary.result.rows),
        outcome="success",
        accepted_content_hash=accepted_content_hash,
    )


def preflight_primary_market_normalization(
    *,
    spec: MarketDatasetSpec,
    normalizer_version: str,
    primary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
    created_at: datetime | None = None,
    expected_universe_reference: ManifestRef | None = None,
) -> PreparedMarketNormalization:
    """Validate every lineage, scope, universe and clock input before invocation.

    ``created_at`` and ``expected_universe_reference`` are mandatory for a
    durable failure artifact.  They remain optional here so existing pure
    success derivations keep their stable API; batch verification supplies the
    persisted creation clock separately.
    """

    _validate_derive_inputs(
        spec=spec,
        normalizer_version=normalizer_version,
        primary_run_id=primary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
    )
    binding = _binding_for(normalizer_version, spec=spec)
    sources = _bind_exact_bronze_sources(
        dataset=spec.dataset,
        source_runs=source_runs,
        bronze_results=bronze_results,
    )
    primary_lineages = tuple(item for item in source_runs if item.run_id == primary_run_id)
    if len(primary_lineages) != 1:
        raise MarketNormalizationIntegrityError(
            "primary_run_id must uniquely identify one declared source lineage"
        )
    primary = sources[primary_lineages[0].source_manifest]
    if primary.result.provider != binding.provider:
        raise MarketNormalizationIntegrityError(
            "primary Bronze provider is not registered for the immutable normalizer version"
        )
    _verify_raw_request_scope(primary.result, scope=scope, retained_source_options=binding.retained_source_options)
    _verify_expected_universe_preflight(
        scope=scope,
        expected_universe=expected_universe,
        expected_universe_reference=expected_universe_reference,
    )
    normalized_created_at: datetime | None = None
    if created_at is not None:
        normalized_created_at = _aware_utc(created_at, field_name="created_at")
        for loaded in bronze_results:
            if loaded.manifest.observed_at > normalized_created_at:
                raise MarketNormalizationIntegrityError(
                    "normalization created_at precedes a declared Bronze observation"
                )
        if (
            expected_universe is not None
            and expected_universe.decision_time > normalized_created_at
        ):
            raise MarketNormalizationIntegrityError(
                "expected-universe decision_time is later than normalization created_at"
            )
    return PreparedMarketNormalization(
        spec=spec,
        normalizer_version=normalizer_version,
        primary_run_id=primary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
        primary_source=primary,
    )


def derive_primary_market_normalization_failure(
    *,
    spec: MarketDatasetSpec,
    normalizer_version: str,
    primary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
    created_at: datetime,
    expected_universe_reference: ManifestRef | None,
) -> DerivedMarketNormalizationFailure:
    """Replay and safely describe one deterministic domain normalization failure.

    Only explicit domain exceptions are evidence. Plain ``TypeError``/
    ``ValueError``, Arrow/storage errors, I/O errors and implementation errors
    propagate and must never become durable failure artifacts. Exception text,
    traceback frames and provider-native values are not retained or hashed.
    """

    if scope.full_expected_universe and expected_universe_reference is None:
        raise MarketNormalizationIntegrityError(
            "durable full-universe failure replay requires its exact snapshot reference"
        )
    prepared = preflight_primary_market_normalization(
        spec=spec,
        normalizer_version=normalizer_version,
        primary_run_id=primary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=expected_universe,
        created_at=created_at,
        expected_universe_reference=expected_universe_reference,
    )
    binding = _binding_for(normalizer_version, spec=spec)
    try:
        normalized = binding.normalize(prepared.primary_source.result)
    except ProviderSchemaError as error:
        return _derived_failure(prepared, error=error, kind="provider_schema")
    except NormalizationError as error:
        return _derived_failure(
            prepared,
            error=error,
            kind="provider_value_or_semantics",
        )
    except DataQualityError as error:
        return _derived_failure(prepared, error=error, kind="canonical_batch_quality")
    except ValidationError as error:
        return _derived_failure(prepared, error=error, kind="canonical_record_validation")

    # A forged failure declaration must also cross the complete success
    # boundary. Integrity/storage exceptions deliberately propagate.
    _verify_normalized_batch_binding(normalized, primary=prepared.primary_source)
    table = market_records_to_arrow_table(
        cast(tuple[MarketRecord, ...], normalized.records),
        spec=spec,
    )
    _verify_derived_scope(
        table,
        spec=spec,
        scope=scope,
        expected_universe=expected_universe,
        primary_provider=prepared.primary_source.result.provider,
        public_pit=_observed_public_pit(binding, prepared.primary_source.result),
    )
    if table.num_rows != len(prepared.primary_source.result.rows):
        raise MarketNormalizationIntegrityError(
            "success profile must select exactly one canonical row for every primary source row"
        )
    raise MarketNormalizationDidNotFailError(
        "primary Bronze normalization succeeded; a failure artifact is forbidden"
    )


def verify_market_batch_normalization(
    *,
    spec: MarketDatasetSpec,
    batch_reference: ManifestRef,
    manifest: BatchManifest,
    bronze_results: tuple[LoadedBronzeResult, ...],
    expected_universe: ExpectedUniverseSnapshot | None,
    supplied_table: pa.Table | None = None,
) -> ReplayedMarketNormalization:
    """Replay and verify one exact BatchManifest's successful normalization.

    When ``supplied_table`` is present, it must be the exact canonical logical
    table derived here.  Hash equality alone is not used as a substitute for
    row equality.  A normalizer exception is not yet replayable and always
    fails rather than accepting a filtered table.  A separately computed RED
    quality status may still describe a successfully derived table; commit
    publication enforces that quality gate.
    """

    if not isinstance(manifest, BatchManifest):
        raise TypeError("manifest must be a BatchManifest")
    if not isinstance(batch_reference, ManifestRef):
        raise TypeError("batch_reference must be a ManifestRef")
    _verify_manifest_spec(manifest, spec=spec)
    primary_run_id = _primary_run_id_from_reference(
        batch_reference,
        dataset=manifest.dataset,
        expected_sha256=manifest.batch_version,
    )
    replayed = derive_primary_market_normalization(
        spec=spec,
        normalizer_version=manifest.normalizer_version,
        primary_run_id=primary_run_id,
        source_runs=manifest.source_runs,
        bronze_results=bronze_results,
        scope=manifest.scope,
        expected_universe=expected_universe,
        created_at=manifest.created_at,
        expected_universe_reference=manifest.scope.expected_universe_snapshot,
    )

    if replayed.observed_rows != manifest.quality.observed_rows:
        raise MarketNormalizationIntegrityError(
            "batch quality observed_rows differs from exact primary Bronze rows"
        )
    if manifest.quality.rejected_rows != 0:
        raise MarketNormalizationIntegrityError(
            "successful all-primary-rows profile requires zero rejected rows"
        )
    if replayed.table.num_rows != manifest.quality.accepted_rows:
        raise MarketNormalizationIntegrityError(
            "batch quality accepted_rows differs from replayed canonical rows"
        )
    if replayed.accepted_content_hash != manifest.accepted_content_hash:
        raise MarketNormalizationIntegrityError(
            "batch accepted_content_hash differs from deterministic normalization replay"
        )
    if manifest.created_at < replayed.primary_source.manifest.observed_at:
        raise MarketNormalizationIntegrityError(
            "batch created_at precedes its primary Bronze observation"
        )
    if expected_universe is not None and expected_universe.decision_time > manifest.created_at:
        raise MarketNormalizationIntegrityError(
            "expected-universe decision_time is later than batch created_at"
        )

    if supplied_table is not None:
        try:
            canonical = strict_cast_market_table(supplied_table, spec=spec)
            supplied_hash = canonical_market_table_content_hash(canonical, spec=spec)
        except (MarketStorageError, TypeError, ValueError) as error:
            raise MarketNormalizationIntegrityError(
                f"supplied canonical table failed strict verification: {error}"
            ) from error
        if canonical.num_rows != replayed.table.num_rows:
            raise MarketNormalizationIntegrityError(
                "supplied canonical table row count differs from normalization replay"
            )
        if supplied_hash != replayed.accepted_content_hash:
            raise MarketNormalizationIntegrityError(
                "supplied canonical table content hash/lineage differs from normalization replay"
            )
        if not canonical.equals(replayed.table, check_metadata=True):
            raise MarketNormalizationIntegrityError(
                "supplied canonical table rows differ from normalization replay"
            )
    return replayed


def _validate_derive_inputs(
    *,
    spec: MarketDatasetSpec,
    normalizer_version: str,
    primary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
) -> None:
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if not isinstance(normalizer_version, str) or not normalizer_version:
        raise TypeError("normalizer_version must be a nonblank string")
    if not isinstance(primary_run_id, str) or not primary_run_id:
        raise TypeError("primary_run_id must be a nonblank string")
    if not isinstance(source_runs, tuple) or not source_runs:
        raise TypeError("source_runs must be a non-empty tuple")
    if any(not isinstance(item, SourceRunLineage) for item in source_runs):
        raise TypeError("source_runs must contain only SourceRunLineage values")
    if source_runs != tuple(sorted(source_runs, key=lambda item: item.sort_key)):
        raise MarketNormalizationIntegrityError("source_runs must be in canonical order")
    if not isinstance(bronze_results, tuple) or not bronze_results:
        raise TypeError("bronze_results must be a non-empty tuple")
    if any(not isinstance(item, LoadedBronzeResult) for item in bronze_results):
        raise TypeError("bronze_results must contain only LoadedBronzeResult values")
    if not isinstance(scope, BatchScope):
        raise TypeError("scope must be a BatchScope")
    if expected_universe is not None and not isinstance(
        expected_universe, ExpectedUniverseSnapshot
    ):
        raise TypeError("expected_universe must be an ExpectedUniverseSnapshot or None")


def _binding_for(normalizer_version: str, *, spec: MarketDatasetSpec) -> _NormalizerBinding:
    matches = tuple(item for item in _NORMALIZER_BINDINGS if item.version == normalizer_version)
    if len(matches) != 1:
        raise MarketNormalizationIntegrityError(
            f"unknown immutable market normalizer version: {normalizer_version!r}"
        )
    binding = matches[0]
    if spec is not binding.spec:
        raise MarketNormalizationIntegrityError(
            "normalizer version is not registered for the supplied market spec"
        )
    return binding


def _derived_failure(
    prepared: PreparedMarketNormalization,
    *,
    error: NormalizationError | DataQualityError | ValidationError,
    kind: NormalizationFailureKind,
) -> DerivedMarketNormalizationFailure:
    diagnostic, exception_type = _safe_failure_diagnostic(
        prepared,
        error=error,
        kind=kind,
    )
    return DerivedMarketNormalizationFailure(
        primary_run_id=prepared.primary_run_id,
        primary_source=prepared.primary_source,
        observed_rows=len(prepared.primary_source.result.rows),
        outcome="normalization_failed",
        stage="normalizer_invocation",
        kind=kind,
        exception_type=exception_type,
        diagnostic_sha256=sha256_bytes(
            json.dumps(
                diagnostic,
                allow_nan=False,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ),
    )


def _safe_failure_diagnostic(
    prepared: PreparedMarketNormalization,
    *,
    error: NormalizationError | DataQualityError | ValidationError,
    kind: NormalizationFailureKind,
) -> tuple[dict[str, object], str]:
    """Return a controlled descriptor with no message, input or traceback data."""

    exception_type = {
        "provider_schema": "ProviderSchemaError",
        "provider_value_or_semantics": "NormalizationError",
        "canonical_record_validation": "CanonicalRecordValidationError",
        "canonical_batch_quality": "DataQualityError",
    }[kind]
    descriptor: dict[str, object] = {
        "descriptor_version": "market-normalization-diagnostic.v1",
        "exception_type": exception_type,
        "kind": kind,
        "stage": "normalizer_invocation",
    }
    if isinstance(error, ValidationError):
        descriptor["contract_errors"] = _validated_contract_errors(prepared, error)
    elif isinstance(error, DataQualityError):
        report = error.report
        if (
            report.dataset is not prepared.spec.dataset
            or report.row_count != len(prepared.primary_source.result.rows)
            or not report.issues
            or any(
                issue.severity.value != "error" or issue.code != "DUPLICATE_PRIMARY_KEY"
                for issue in report.issues
            )
        ):
            raise MarketNormalizationIntegrityError(
                "normalizer raised a non-whitelisted data-quality failure"
            ) from error
        descriptor["issue_codes"] = ("DUPLICATE_PRIMARY_KEY",)
    else:
        descriptor["code"] = _normalization_error_code(error)
    return descriptor, exception_type


def _normalization_error_code(error: NormalizationError) -> str:
    """Map current domain messages to fixed codes without retaining their text."""

    if isinstance(error, ProviderSchemaError):
        message = str(error)
        provider_categories = (
            ("expected source_schema_version", "source_schema_version_drift"),
            ("source header differs from the accepted schema", "source_header_drift"),
            ("provider batch must contain at least one row", "empty_batch"),
        )
        for fragment, code in provider_categories:
            if fragment in message:
                return code
        raise MarketNormalizationIntegrityError(
            "normalizer raised a non-whitelisted provider-schema failure"
        ) from error
    message = str(error)
    value_categories = (
        ("was observed before", "observed_before_event"),
        ("available_at cannot precede", "available_before_event"),
        ("must be strictly positive", "not_strictly_positive"),
        ("must not be negative", "negative_value"),
        ("must not be NaN or Infinity", "non_finite_value"),
        ("must be finite", "non_finite_value"),
        ("must be a numeric provider scalar", "invalid_numeric_scalar"),
        ("must be an exact numeric provider scalar", "inexact_numeric_scalar"),
        ("must convert to an integral number of shares", "fractional_share_count"),
        ("must be an exact YYYYMMDD string", "invalid_trade_date_format"),
        ("is not a valid YYYYMMDD date", "invalid_trade_date"),
        ("must use exact dddddd.SH/SZ/BJ form", "invalid_symbol_format"),
        ("Tushare symbol must use exact dddddd.SH", "invalid_symbol_format"),
        ("must be exactly", "invalid_enumeration"),
        ("must be null or exact HH:MM-HH:MM", "invalid_suspension_window"),
        ("must be null", "unexpected_non_null"),
        ("must not be null", "unexpected_null"),
        ("start must precede end", "invalid_interval"),
        ("has no accepted explicit exchange suffix", "invalid_exchange_suffix"),
    )
    for fragment, code in value_categories:
        if fragment in message:
            return code
    raise MarketNormalizationIntegrityError(
        "normalizer raised a non-whitelisted value/semantics failure"
    ) from error


def _validated_contract_errors(
    prepared: PreparedMarketNormalization,
    error: ValidationError,
) -> tuple[dict[str, object], ...]:
    items = error.errors(
        include_url=False,
        include_context=False,
        include_input=False,
    )
    if not items:
        raise MarketNormalizationIntegrityError(
            "normalizer raised an empty canonical-record validation failure"
        ) from error
    allowed_bar_root_messages = {
        "Value error, low cannot be greater than high": "invalid_ohlc_range",
        "Value error, open must be between low and high": "open_outside_range",
        "Value error, close must be between low and high": "close_outside_range",
        (
            "Value error, volume_shares and amount_cny must either both be zero or both be positive"
        ): "inconsistent_zero_volume_amount",
        (
            "Value error, amount_cny must be within the daily low/high "
            "price-times-shares bounds using the daily_bar.v1 absolute CNY "
            "rounding tolerance"
        ): "amount_outside_price_volume_bounds",
    }
    allowed_indicator_root_messages = {
        "Value error, circulating_shares cannot exceed total_shares": (
            "circulating_shares_exceed_total"
        ),
        "Value error, free_float_shares cannot exceed circulating_shares": (
            "free_float_shares_exceed_circulating"
        ),
        "Value error, free_float_shares cannot exceed total_shares": (
            "free_float_shares_exceed_total"
        ),
        "Value error, circulating_market_cap_cny cannot exceed total_market_cap_cny": (
            "circulating_cap_exceeds_total"
        ),
    }
    safe: list[dict[str, object]] = []
    for item in items:
        raw_location = item.get("loc", ())
        location = tuple(raw_location) if isinstance(raw_location, tuple) else ()
        error_type = item.get("type")
        message = item.get("msg")
        code: str | None = None
        if (
            prepared.spec is DAILY_BAR_SPEC
            and error.title == "DailyBarRecord"
            and error_type == "greater_than"
            and len(location) == 1
            and location[0] in {"open", "high", "low", "close", "pre_close"}
        ):
            code = "non_positive_price"
        elif (
            prepared.spec is DAILY_BAR_SPEC
            and error.title == "DailyBarRecord"
            and error_type == "value_error"
            and location == ()
            and isinstance(message, str)
        ):
            code = allowed_bar_root_messages.get(message)
        elif (
            prepared.spec is DAILY_INDICATOR_SPEC
            and error.title == "DailyIndicatorRecord"
            and error_type == "value_error"
            and location == ()
            and isinstance(message, str)
        ):
            code = allowed_indicator_root_messages.get(message)
        if code is None:
            raise MarketNormalizationIntegrityError(
                "normalizer raised a non-whitelisted canonical-record validation failure"
            ) from error
        safe.append(
            {
                "code": code,
                "location": tuple(str(component) for component in location),
                "type": str(error_type),
            }
        )
    return tuple(sorted(safe, key=lambda item: (item["code"], item["location"])))


def _bind_exact_bronze_sources(
    *,
    dataset: DatasetName,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
) -> dict[ManifestRef, LoadedBronzeResult]:
    declared_by_ref: dict[ManifestRef, SourceRunLineage] = {}
    for lineage in source_runs:
        if lineage.source_manifest in declared_by_ref:
            raise MarketNormalizationIntegrityError(
                "source_runs contain a duplicate Bronze manifest reference"
            )
        declared_by_ref[lineage.source_manifest] = lineage

    loaded_by_ref: dict[ManifestRef, LoadedBronzeResult] = {}
    for loaded in bronze_results:
        if loaded.reference in loaded_by_ref:
            raise MarketNormalizationIntegrityError(
                "bronze_results contain a duplicate exact manifest reference"
            )
        loaded_by_ref[loaded.reference] = loaded
    if set(loaded_by_ref) != set(declared_by_ref):
        raise MarketNormalizationIntegrityError(
            "verified Bronze results must exactly cover every declared source run"
        )

    for reference, lineage in declared_by_ref.items():
        loaded = loaded_by_ref[reference]
        if loaded.reference != reference or loaded.source_lineage != lineage:
            raise MarketNormalizationIntegrityError(
                "loaded Bronze lineage does not exactly equal its declared source run"
            )
        manifest = loaded.manifest
        result = loaded.result
        if (
            manifest.dataset is not dataset
            or result.dataset is not dataset
            or manifest.provider != lineage.provider
            or result.provider != lineage.provider
            or manifest.run_id != lineage.run_id
            or result.request_id != lineage.run_id
            or manifest.request_fingerprint != lineage.request_fingerprint
            or result.request_fingerprint != lineage.request_fingerprint
            or manifest.source_schema_fingerprint != lineage.source_schema_fingerprint
            or manifest.source_schema_version != result.source_schema_version
            or manifest.source_columns != result.source_columns
            or manifest.source_header_evidence is not result.source_header_evidence
            or manifest.observed_at != result.observed_at
            or manifest.row_count != len(result.rows)
        ):
            raise MarketNormalizationIntegrityError(
                "loaded Bronze result does not exactly reproduce declared source lineage"
            )
    return loaded_by_ref


def _verify_expected_universe_preflight(
    *,
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
    expected_universe_reference: ManifestRef | None,
) -> None:
    if scope.full_expected_universe:
        if expected_universe is None:
            raise MarketNormalizationIntegrityError(
                "full-universe BatchScope requires a manifest-attested expected universe"
            )
        if expected_universe_reference is not None and (
            expected_universe_reference != scope.expected_universe_snapshot
        ):
            raise MarketNormalizationIntegrityError(
                "expected-universe reference does not exactly equal BatchScope"
            )
        try:
            expected_universe.require_manifest_attestation()
        except ValueError as error:
            raise MarketNormalizationIntegrityError(
                "expected-universe snapshot is not manifest-attested"
            ) from error
        if not (scope.start_date == scope.end_date == expected_universe.trade_date):
            raise MarketNormalizationIntegrityError(
                "full-universe BatchScope must equal the expected-universe trade date"
            )
    elif expected_universe is not None or expected_universe_reference is not None:
        raise MarketNormalizationIntegrityError(
            "bounded BatchScope must not carry expected-universe data"
        )


def _verify_raw_request_scope(result: ProviderResult, *, scope: BatchScope, retained_source_options: bool) -> None:
    request = result.request
    if request.start_date != scope.start_date or request.end_date != scope.end_date:
        raise MarketNormalizationIntegrityError(
            "primary raw request dates must exactly equal BatchScope dates"
        )
    if request.as_of is not None:
        raise MarketNormalizationIntegrityError("market normalization profile requires as_of=None")
    # Only exact immutable bindings opt into retained source closures. The
    # older Tushare and BaoStock cross-check profiles keep their old contracts.
    if dict(request.options) and not retained_source_options:
        raise MarketNormalizationIntegrityError(
            "market normalization profile requires empty provider options"
        )
    if scope.full_expected_universe:
        if request.symbols:
            raise MarketNormalizationIntegrityError(
                "full-universe BatchScope requires an empty raw request symbol list"
            )
    elif request.symbols != scope.symbols:
        raise MarketNormalizationIntegrityError(
            "bounded BatchScope symbols must exactly equal raw request symbols"
        )


def _require_exact_reconciliation_roles(
    *,
    primary_run_id: str,
    secondary_run_id: str,
    source_runs: tuple[SourceRunLineage, ...],
    bronze_results: tuple[LoadedBronzeResult, ...],
) -> None:
    if len(source_runs) != 2 or len(bronze_results) != 2:
        raise MarketNormalizationIntegrityError(
            "daily-bar reconciliation requires exactly two Bronze source runs"
        )
    declared_ids = tuple(lineage.run_id for lineage in source_runs)
    if len(set(declared_ids)) != 2 or set(declared_ids) != {
        primary_run_id,
        secondary_run_id,
    }:
        raise MarketNormalizationIntegrityError(
            "reconciliation run ids must uniquely and exactly cover source_runs"
        )
    by_run_id = {lineage.run_id: lineage for lineage in source_runs}
    if by_run_id[primary_run_id].provider != "tushare":
        raise MarketNormalizationIntegrityError(
            "primary reconciliation run must be exact Tushare lineage"
        )
    if by_run_id[secondary_run_id].provider != "baostock":
        raise MarketNormalizationIntegrityError(
            "secondary reconciliation run must be exact BaoStock lineage"
        )


def _verify_secondary_raw_request_scope(
    result: ProviderResult,
    *,
    scope: BatchScope,
    primary_symbols: tuple[str, ...],
) -> None:
    request = result.request
    if request.start_date != scope.start_date or request.end_date != scope.end_date:
        raise MarketNormalizationIntegrityError(
            "secondary raw request dates must exactly equal BatchScope dates"
        )
    if request.as_of is not None:
        raise MarketNormalizationIntegrityError(
            "secondary reconciliation request requires as_of=None"
        )
    if request.symbols != primary_symbols:
        raise MarketNormalizationIntegrityError(
            "secondary raw request symbols must exactly equal sorted replayed primary symbols"
        )
    if dict(request.options) != {"adjustflag": "3", "frequency": "d"}:
        raise MarketNormalizationIntegrityError(
            "secondary request options must be exactly frequency='d' and adjustflag='3'"
        )


def _daily_bar_records(table: pa.Table) -> tuple[DailyBarRecord, ...]:
    try:
        records = market_table_to_records(table, spec=DAILY_BAR_SPEC)
    except (MarketStorageError, TypeError, ValueError) as error:
        raise MarketNormalizationIntegrityError(
            "replayed primary table is not the exact canonical daily_bar contract"
        ) from error
    if any(type(record) is not DailyBarRecord for record in records):
        raise MarketNormalizationIntegrityError(
            "replayed primary table did not contain exact DailyBarRecord values"
        )
    return cast(tuple[DailyBarRecord, ...], records)


def _verify_normalized_batch_binding(
    normalized: NormalizedBatch[object],
    *,
    primary: LoadedBronzeResult,
) -> None:
    result = primary.result
    lineage = primary.source_lineage
    if (
        normalized.provider != result.provider
        or normalized.dataset is not result.dataset
        or normalized.request_id != result.request_id
        or normalized.request != result.request
        or normalized.request_fingerprint != result.request_fingerprint
        or normalized.source_schema_version != result.source_schema_version
        or normalized.source_columns != result.source_columns
        or normalized.source_header_evidence is not result.source_header_evidence
        or normalized.schema_fingerprint != lineage.source_schema_fingerprint
    ):
        raise MarketNormalizationIntegrityError(
            "normalized batch does not exactly retain primary Bronze lineage"
        )


def _observed_public_pit(binding: _NormalizerBinding, result: ProviderResult) -> tuple[datetime, datetime, str] | None:
    # The new observed profile freezes its actual later normalization clock in
    # Bronze. Every pre-existing immutable profile retains observed==ingested.
    if binding.version not in (BAOSTOCK_OBSERVED_DAILY_V1, BAOSTOCK_OBSERVED_BACK_FACTOR_V1, BAOSTOCK_OBSERVED_INDICATOR_V1):
        return None
    return result.observed_at, public_source_clock(result.request.options["normalized_at"]), result.request_id


def _verify_derived_scope(
    table: pa.Table,
    *,
    spec: MarketDatasetSpec,
    scope: BatchScope,
    expected_universe: ExpectedUniverseSnapshot | None,
    primary_provider: str,
    public_pit: tuple[datetime, datetime, str] | None = None,
) -> None:
    if scope.full_expected_universe:
        if expected_universe is None:  # guaranteed by the strict preflight
            raise AssertionError("full-universe preflight did not retain a snapshot")
        allowed_symbols = set(expected_universe.symbols)
    else:
        if expected_universe is not None or scope.expected_universe_snapshot is not None:
            raise MarketNormalizationIntegrityError(
                "bounded BatchScope must not carry expected-universe data"
            )
        allowed_symbols = set(scope.symbols)

    rows = table.select((spec.date_column, "symbol", "provider", "pit")).to_pylist()
    for index, row in enumerate(rows):
        event_date = row[spec.date_column]
        symbol = row["symbol"]
        if not scope.start_date <= event_date <= scope.end_date:
            raise MarketNormalizationIntegrityError(
                f"replayed row {index} event date lies outside BatchScope"
            )
        if not any(partition.contains(event_date) for partition in scope.affected_partitions):
            raise MarketNormalizationIntegrityError(
                f"replayed row {index} is absent from affected_partitions"
            )
        if symbol not in allowed_symbols:
            raise MarketNormalizationIntegrityError(
                f"replayed row {index} symbol is outside the declared universe"
            )
        pit = row["pit"]
        if not isinstance(pit, Mapping):
            raise MarketNormalizationIntegrityError(
                f"replayed row {index} PIT lineage is not a mapping"
            )
        valid_clocks = pit.get("observed_at") == pit.get("ingested_at")
        if public_pit is not None:
            observed, ingested, run_id = public_pit
            valid_clocks = (pit.get("observed_at") == observed and pit.get("available_at") == observed
                            and pit.get("ingested_at") == ingested and pit.get("ingestion_run_id") == run_id)
        if (
            row["provider"] != primary_provider
            or pit.get("ingestion_run_id") is None
            or not valid_clocks
        ):
            raise MarketNormalizationIntegrityError(
                f"replayed row {index} violates the deterministic primary PIT profile"
            )


def _verify_manifest_spec(manifest: BatchManifest, *, spec: MarketDatasetSpec) -> None:
    if not isinstance(spec, MarketDatasetSpec):
        raise TypeError("spec must be a MarketDatasetSpec")
    if (
        manifest.dataset is not spec.dataset
        or manifest.table != spec.table
        or manifest.schema_version != spec.schema_version
        or manifest.canonical_schema_fingerprint != spec.schema_fingerprint
    ):
        raise MarketNormalizationIntegrityError(
            "BatchManifest does not match the supplied canonical market spec"
        )


def _primary_run_id_from_reference(
    reference: ManifestRef,
    *,
    dataset: DatasetName,
    expected_sha256: str,
) -> str:
    if reference.sha256 != expected_sha256:
        raise MarketNormalizationIntegrityError(
            "batch reference SHA-256 does not equal the BatchManifest version"
        )
    parts = PurePosixPath(reference.path).parts
    expected_prefix = (
        "_metadata",
        f"dataset={dataset.value}",
        "batches",
    )
    if len(parts) != 5 or parts[:3] != expected_prefix or parts[4] != "manifest.json":
        raise MarketNormalizationIntegrityError(
            "batch reference path is not the exact canonical primary-run path"
        )
    run_component = parts[3]
    if not run_component.startswith("run_id="):
        raise MarketNormalizationIntegrityError(
            "batch reference path does not bind a primary run_id"
        )
    primary_run_id = run_component.removeprefix("run_id=")
    if not primary_run_id:
        raise MarketNormalizationIntegrityError("batch reference primary run_id is blank")
    return primary_run_id


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise MarketNormalizationIntegrityError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


__all__ = [
    "DerivedMarketNormalizationFailure",
    "MarketNormalizationDidNotFailError",
    "MarketNormalizationIntegrityError",
    "NormalizationFailureKind",
    "NormalizationFailureStage",
    "NormalizationOutcome",
    "PreparedMarketNormalization",
    "ReplayedMarketNormalization",
    "ReplayedReconciledDailyBarNormalization",
    "derive_daily_bar_reconciliation",
    "derive_primary_market_normalization",
    "derive_primary_market_normalization_failure",
    "preflight_primary_market_normalization",
    "verify_market_batch_normalization",
]
