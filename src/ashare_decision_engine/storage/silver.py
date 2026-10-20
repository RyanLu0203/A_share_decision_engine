"""Immutable Parquet publication for canonical reference datasets."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import shutil
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, cast

import duckdb
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import (
    QualityReport,
    QualitySeverity,
    QualityStatus,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    LoadedManifest,
    ManifestFile,
    ManifestIntegrityError,
    ManifestQualitySummary,
    SilverManifest,
    load_manifest,
    sha256_file,
    write_manifest,
)

_PART_FILE: Final[str] = "part-00000.parquet"
_MANIFEST_FILE: Final[str] = "manifest.json"

# Reference price-rule decimals use one deliberately generous fixed contract:
# Decimal128(38, 18).  It retains 18 fractional digits and up to 20 integer
# digits.  Arrow conversion is authoritative and fails closed when an input is
# non-Decimal, non-finite, exceeds that precision, or needs scale truncation.
_REFERENCE_DECIMAL_PRECISION: Final[int] = 38
_REFERENCE_DECIMAL_SCALE: Final[int] = 18
_REFERENCE_DECIMAL_TYPE: Final[pa.DataType] = pa.decimal128(
    _REFERENCE_DECIMAL_PRECISION,
    _REFERENCE_DECIMAL_SCALE,
)

_FUNDAMENTAL_DECIMAL_PRECISION: Final[int] = 38
_FUNDAMENTAL_DECIMAL_SCALE: Final[int] = 12
_FUNDAMENTAL_DECIMAL_TYPE: Final[pa.DataType] = pa.decimal128(
    _FUNDAMENTAL_DECIMAL_PRECISION,
    _FUNDAMENTAL_DECIMAL_SCALE,
)

# Corporate-action terms are source-declared ratios and cash amounts rather
# than computed floating-point factors.  Keep the same wide, fixed-point
# boundary used by reference rules so Parquet replay cannot silently round a
# Python ``Decimal``.
_CORPORATE_ACTION_DECIMAL_TYPE: Final[pa.DataType] = pa.decimal128(
    _REFERENCE_DECIMAL_PRECISION,
    _REFERENCE_DECIMAL_SCALE,
)


def _require_nonblank(name: str, value: str) -> None:
    if not value.strip():
        raise ValueError(f"{name} must not be blank")


def _canonical_lineage_values(name: str, values: tuple[str, ...]) -> tuple[str, ...]:
    if not values or any(not value.strip() for value in values):
        raise ValueError(f"{name} must contain nonblank values")
    return tuple(sorted(set(values)))


class SilverStorageError(ValueError):
    """Raised before an invalid canonical batch can become a Silver version."""


class SilverVersionConflictError(SilverStorageError):
    """Raised when an existing immutable version disagrees with its content ID."""


@dataclass(frozen=True, slots=True)
class ReferenceDatasetSpec:
    """Explicit Arrow and key contract for one small canonical Silver table."""

    dataset: DatasetName
    table: str
    schema_version: str
    normalizer_version: str
    arrow_schema: pa.Schema
    primary_key: tuple[str, ...]
    date_column: str

    def __post_init__(self) -> None:
        if re.fullmatch(r"[a-z][a-z0-9_]*", self.table) is None:
            raise ValueError("table must be a lower-case snake-case identifier")
        _require_nonblank("schema_version", self.schema_version)
        _require_nonblank("normalizer_version", self.normalizer_version)
        if not isinstance(self.arrow_schema, pa.Schema):
            raise TypeError("arrow_schema must be an explicit pyarrow.Schema")
        if len(self.arrow_schema.names) != len(set(self.arrow_schema.names)):
            raise ValueError("arrow_schema field names must be unique")
        if not self.primary_key or len(self.primary_key) != len(set(self.primary_key)):
            raise ValueError("primary_key must contain unique column names")
        missing_keys = set(self.primary_key).difference(self.arrow_schema.names)
        if missing_keys:
            raise ValueError(f"primary_key columns are absent from schema: {sorted(missing_keys)}")
        if self.date_column not in self.arrow_schema.names:
            raise ValueError("date_column is absent from schema")
        date_type = self.arrow_schema.field(self.date_column).type
        if not (pa.types.is_date(date_type) or pa.types.is_timestamp(date_type)):
            raise ValueError("date_column must use an Arrow date or timestamp type")

    @property
    def schema_fingerprint(self) -> str:
        """Hash the exact Arrow schema, including field and schema metadata."""

        return hashlib.sha256(self.arrow_schema.serialize().to_pybytes()).hexdigest()


@dataclass(frozen=True, slots=True)
class SilverWriteContext:
    """Run lineage embedded in the first publication of a content version."""

    run_ids: tuple[str, ...]
    providers: tuple[str, ...]
    request_fingerprints: tuple[str, ...]
    source_schema_fingerprints: tuple[str, ...]
    code_commit: str
    config_hash: str
    created_at: datetime

    def __post_init__(self) -> None:
        for name in ("code_commit", "config_hash"):
            _require_nonblank(name, str(getattr(self, name)))
        for name in (
            "run_ids",
            "providers",
            "request_fingerprints",
            "source_schema_fingerprints",
        ):
            values = _canonical_lineage_values(name, getattr(self, name))
            object.__setattr__(self, name, values)
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))


@dataclass(frozen=True, slots=True)
class PublishedSilverDataset:
    """The verified immutable version selected by a publication attempt."""

    version_directory: Path
    parquet_path: Path
    manifest_path: Path
    manifest: SilverManifest
    manifest_sha256: str
    created: bool


_PIT_TYPE: Final[pa.StructType] = pa.struct(
    [
        pa.field("event_time", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("available_at", pa.timestamp("us", tz="UTC")),
        pa.field("observed_at", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("ingested_at", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("provider", pa.string(), nullable=False),
        pa.field("source_record_id", pa.string()),
        pa.field("source_updated_at", pa.timestamp("us", tz="UTC")),
        pa.field("revision_id", pa.string()),
        pa.field("ingestion_run_id", pa.string(), nullable=False),
    ]
)

SECURITY_MASTER_HISTORY_SPEC: Final[ReferenceDatasetSpec] = ReferenceDatasetSpec(
    dataset=DatasetName.SECURITY_MASTER,
    table="security_master_history",
    schema_version="security_master.v1",
    normalizer_version="security_master.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field(
                "provider_symbols",
                pa.list_(
                    pa.field(
                        "element",
                        pa.struct(
                            [
                                pa.field("provider", pa.string(), nullable=False),
                                pa.field("symbol", pa.string(), nullable=False),
                            ]
                        ),
                    )
                ),
                nullable=False,
            ),
            pa.field("exchange", pa.string(), nullable=False),
            pa.field("board", pa.string(), nullable=False),
            pa.field("security_type", pa.string(), nullable=False),
            pa.field("currency", pa.string(), nullable=False),
            pa.field("list_date", pa.date32(), nullable=False),
            pa.field("delist_date", pa.date32()),
            pa.field("effective_name", pa.string(), nullable=False),
            pa.field("listing_status", pa.string(), nullable=False),
            pa.field("risk_warning_status", pa.string(), nullable=False),
            pa.field("lot_size", pa.int64(), nullable=False),
            pa.field("effective_from", pa.date32(), nullable=False),
            pa.field("effective_to", pa.date32()),
            pa.field("pit", _PIT_TYPE, nullable=False),
        ],
        metadata={b"canonical_schema": b"security_master.v1"},
    ),
    primary_key=("symbol", "effective_from"),
    date_column="effective_from",
)

INDUSTRY_TAXONOMY_SPEC: Final[ReferenceDatasetSpec] = ReferenceDatasetSpec(
    dataset=DatasetName.INDUSTRY_TAXONOMY,
    table="industry_taxonomy",
    schema_version="industry_taxonomy.v1",
    normalizer_version="industry_taxonomy.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("taxonomy", pa.string(), nullable=False),
            pa.field("taxonomy_version", pa.string(), nullable=False),
            pa.field("level", pa.int64(), nullable=False),
            pa.field("industry_code", pa.string(), nullable=False),
            pa.field("industry_name", pa.string(), nullable=False),
            pa.field("parent_industry_code", pa.string()),
            pa.field("effective_from", pa.date32(), nullable=False),
            pa.field("effective_to", pa.date32()),
            pa.field("pit", _PIT_TYPE, nullable=False),
        ],
        metadata={b"canonical_schema": b"industry_taxonomy.v1"},
    ),
    primary_key=("taxonomy", "taxonomy_version", "industry_code", "effective_from"),
    date_column="effective_from",
)

INDUSTRY_MEMBERSHIP_HISTORY_SPEC: Final[ReferenceDatasetSpec] = ReferenceDatasetSpec(
    dataset=DatasetName.INDUSTRY_MEMBERSHIP,
    table="industry_membership_history",
    schema_version="industry_membership_history.v1",
    normalizer_version="industry_membership_history.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field("taxonomy", pa.string(), nullable=False),
            pa.field("taxonomy_version", pa.string(), nullable=False),
            pa.field("level", pa.int64(), nullable=False),
            pa.field("industry_code", pa.string(), nullable=False),
            pa.field("industry_name", pa.string(), nullable=False),
            pa.field("effective_from", pa.date32(), nullable=False),
            pa.field("effective_to", pa.date32()),
            pa.field("published_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("source_document_reference", pa.string(), nullable=False),
            pa.field("evidence_kind", pa.string(), nullable=False),
            pa.field("pit", _PIT_TYPE, nullable=False),
        ],
        metadata={
            b"canonical_schema": b"industry_membership_history.v1",
            b"effective_interval": b"[effective_from,effective_to)",
            b"current_snapshot_backfill": b"forbidden",
        },
    ),
    primary_key=(
        "symbol",
        "taxonomy",
        "taxonomy_version",
        "level",
        "effective_from",
    ),
    date_column="effective_from",
)

FUNDAMENTAL_FACT_PIT_SPEC: Final[ReferenceDatasetSpec] = ReferenceDatasetSpec(
    dataset=DatasetName.FUNDAMENTAL_PIT,
    table="fundamental_fact_pit",
    schema_version="fundamental_fact_pit.v1",
    normalizer_version="fundamental_fact_pit.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field("statement_type", pa.string(), nullable=False),
            pa.field("consolidation_scope", pa.string(), nullable=False),
            pa.field("filing_type", pa.string(), nullable=False),
            pa.field("period_basis", pa.string(), nullable=False),
            pa.field("period_start", pa.date32(), nullable=False),
            pa.field("period_end", pa.date32(), nullable=False),
            pa.field("metric", pa.string(), nullable=False),
            pa.field("value", _FUNDAMENTAL_DECIMAL_TYPE, nullable=False),
            pa.field("unit", pa.string(), nullable=False),
            pa.field("currency", pa.string()),
            pa.field("source_company_type", pa.string(), nullable=False),
            pa.field("revision_id", pa.string(), nullable=False),
            pa.field("revision_sequence", pa.int32(), nullable=False),
            pa.field("revision_status", pa.string(), nullable=False),
            pa.field("published_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("publication_time_basis", pa.string(), nullable=False),
            pa.field("source_document_reference", pa.string(), nullable=False),
            pa.field("evidence_kind", pa.string(), nullable=False),
            pa.field("pit", _PIT_TYPE, nullable=False),
        ],
        metadata={
            b"canonical_schema": b"fundamental_fact_pit.v1",
            b"revision_semantics": b"atomic_full_statement_snapshot",
            b"point_in_time_cutoff": b"published_at_and_available_at",
            b"metric_completeness": b"requires_external_versioned_dictionary",
            b"source_company_type": b"provider_normalized_opaque_code",
            b"decimal_policy": b"reject_out_of_scale_or_range",
        },
    ),
    primary_key=(
        "symbol",
        "statement_type",
        "consolidation_scope",
        "filing_type",
        "period_basis",
        "period_start",
        "period_end",
        "metric",
        "revision_id",
    ),
    date_column="period_end",
)

_CORPORATE_ACTION_TERM_TYPE: Final[pa.StructType] = pa.struct(
    [
        pa.field("term_type", pa.string(), nullable=False),
        pa.field("gross_cash_per_share_cny", _CORPORATE_ACTION_DECIMAL_TYPE),
        pa.field("amount_basis", pa.string()),
        pa.field("currency", pa.string()),
        pa.field("shares_per_existing_share", _CORPORATE_ACTION_DECIMAL_TYPE),
        pa.field("rights_per_existing_share", _CORPORATE_ACTION_DECIMAL_TYPE),
        pa.field(
            "subscription_price_per_share_cny",
            _CORPORATE_ACTION_DECIMAL_TYPE,
        ),
        pa.field(
            "post_event_shares_per_pre_event_share",
            _CORPORATE_ACTION_DECIMAL_TYPE,
        ),
    ]
)

_CORPORATE_ACTION_SCHEDULE_TYPE: Final[pa.StructType] = pa.struct(
    [
        pa.field("entitlement_record_date", pa.date32()),
        pa.field("ex_entitlement_date", pa.date32()),
        pa.field("cash_payment_date", pa.date32()),
        pa.field("shares_credit_date", pa.date32()),
        pa.field("shares_listing_date", pa.date32()),
        pa.field("rights_subscription_start_date", pa.date32()),
        pa.field("rights_subscription_end_date", pa.date32()),
        pa.field("conversion_effective_date", pa.date32()),
    ]
)

CORPORATE_ACTION_HISTORY_SPEC: Final[ReferenceDatasetSpec] = ReferenceDatasetSpec(
    dataset=DatasetName.CORPORATE_ACTION,
    table="corporate_action_history",
    schema_version="corporate_action_pit.v1",
    normalizer_version="corporate_action_pit.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field("security_class", pa.string(), nullable=False),
            pa.field("source_action_id", pa.string(), nullable=False),
            pa.field("action_kind", pa.string(), nullable=False),
            pa.field("lifecycle_status", pa.string(), nullable=False),
            pa.field("revision_id", pa.string(), nullable=False),
            pa.field("revision_sequence", pa.int32(), nullable=False),
            pa.field("revision_kind", pa.string(), nullable=False),
            pa.field("supersedes_revision_id", pa.string()),
            pa.field("announced_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("announcement_time_basis", pa.string(), nullable=False),
            pa.field("source_authority", pa.string(), nullable=False),
            pa.field("source_document_id", pa.string(), nullable=False),
            pa.field("source_document_reference", pa.string(), nullable=False),
            pa.field("source_document_sha256", pa.string(), nullable=False),
            pa.field("source_document_hash_basis", pa.string(), nullable=False),
            pa.field("source_document_media_type", pa.string(), nullable=False),
            pa.field("source_document_byte_size", pa.int64(), nullable=False),
            pa.field("evidence_kind", pa.string(), nullable=False),
            pa.field("term_application_basis", pa.string(), nullable=False),
            pa.field("entitlement_exclusions", pa.string(), nullable=False),
            pa.field("adjustment_factor_treatment", pa.string(), nullable=False),
            pa.field(
                "terms",
                pa.list_(
                    pa.field(
                        "element",
                        _CORPORATE_ACTION_TERM_TYPE,
                        nullable=False,
                    )
                ),
                nullable=False,
            ),
            pa.field("schedule", _CORPORATE_ACTION_SCHEDULE_TYPE, nullable=False),
            pa.field("pit", _PIT_TYPE, nullable=False),
        ],
        metadata={
            b"canonical_schema": b"corporate_action_pit.v1",
            b"revision_semantics": b"atomic_full_action_snapshot",
            b"point_in_time_cutoff": b"announced_at_and_available_at",
            b"execution_authority": b"forbidden",
            b"decimal_policy": b"reject_out_of_scale_or_range",
        },
    ),
    primary_key=("symbol", "source_action_id", "revision_id"),
    date_column="announced_at",
)

_ANNOUNCEMENT_ATTACHMENT_TYPE: Final[pa.StructType] = pa.struct(
    [
        pa.field("attachment_id", pa.string(), nullable=False),
        pa.field("source_reference", pa.string(), nullable=False),
        pa.field("content_sha256", pa.string(), nullable=False),
        pa.field("hash_basis", pa.string(), nullable=False),
        pa.field("media_type", pa.string(), nullable=False),
        pa.field("byte_size", pa.int64(), nullable=False),
    ]
)

_ANNOUNCEMENT_RELATION_TYPE: Final[pa.StructType] = pa.struct(
    [
        pa.field("relation_type", pa.string(), nullable=False),
        pa.field("target_document_id", pa.string(), nullable=False),
        pa.field("assertion_basis", pa.string(), nullable=False),
    ]
)

_ANNOUNCEMENT_STATUS_EVIDENCE_TYPE: Final[pa.StructType] = pa.struct(
    [
        pa.field("status_evidence_id", pa.string(), nullable=False),
        pa.field("status", pa.string(), nullable=False),
        pa.field("source_reference", pa.string(), nullable=False),
        pa.field("evidence_sha256", pa.string(), nullable=False),
        pa.field("hash_basis", pa.string(), nullable=False),
        pa.field(
            "first_observed_at",
            pa.timestamp("us", tz="UTC"),
            nullable=False,
        ),
        pa.field("time_basis", pa.string(), nullable=False),
        pa.field("pit", _PIT_TYPE, nullable=False),
    ]
)

ANNOUNCEMENT_METADATA_HISTORY_SPEC: Final[ReferenceDatasetSpec] = ReferenceDatasetSpec(
    dataset=DatasetName.ANNOUNCEMENT,
    table="announcement_metadata_history",
    schema_version="announcement_document_metadata.v1",
    normalizer_version="announcement_document_metadata.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("document_id", pa.string(), nullable=False),
            pa.field("source_announcement_id", pa.string(), nullable=False),
            pa.field("authority", pa.string(), nullable=False),
            pa.field(
                "symbols",
                pa.list_(pa.field("element", pa.string(), nullable=False)),
                nullable=False,
            ),
            pa.field("category", pa.string(), nullable=False),
            pa.field("source_document_type_raw", pa.string(), nullable=False),
            pa.field("language", pa.string(), nullable=False),
            pa.field("title", pa.string(), nullable=False),
            pa.field("source_document_reference", pa.string(), nullable=False),
            pa.field("document_sha256", pa.string(), nullable=False),
            pa.field("document_hash_basis", pa.string(), nullable=False),
            pa.field("retention_policy", pa.string(), nullable=False),
            pa.field("media_type", pa.string(), nullable=False),
            pa.field("byte_size", pa.int64(), nullable=False),
            pa.field(
                "attachments",
                pa.list_(
                    pa.field(
                        "element",
                        _ANNOUNCEMENT_ATTACHMENT_TYPE,
                        nullable=False,
                    )
                ),
                nullable=False,
            ),
            pa.field(
                "relations",
                pa.list_(
                    pa.field(
                        "element",
                        _ANNOUNCEMENT_RELATION_TYPE,
                        nullable=False,
                    )
                ),
                nullable=False,
            ),
            pa.field(
                "source_status_evidence",
                pa.list_(
                    pa.field(
                        "element",
                        _ANNOUNCEMENT_STATUS_EVIDENCE_TYPE,
                        nullable=False,
                    )
                ),
                nullable=False,
            ),
            pa.field("published_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("publication_time_basis", pa.string(), nullable=False),
            pa.field("pit", _PIT_TYPE, nullable=False),
        ],
        metadata={
            b"canonical_schema": b"announcement_document_metadata.v1",
            b"document_retention": b"metadata_hash_reference_only",
            b"document_mutation": b"forbidden_new_document_relation_required",
            b"point_in_time_cutoff": b"published_at_and_available_at",
            b"nested_status_evidence": b"immutable_ordered_history",
        },
    ),
    primary_key=("document_id",),
    date_column="published_at",
)

_REGISTERED_DOMAIN_SPECS: Final[dict[DatasetName, ReferenceDatasetSpec]] = {
    DatasetName.INDUSTRY_MEMBERSHIP: INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
    DatasetName.FUNDAMENTAL_PIT: FUNDAMENTAL_FACT_PIT_SPEC,
    DatasetName.CORPORATE_ACTION: CORPORATE_ACTION_HISTORY_SPEC,
    DatasetName.ANNOUNCEMENT: ANNOUNCEMENT_METADATA_HISTORY_SPEC,
}
_REGISTERED_DOMAIN_SPEC_NAMES: Final[dict[DatasetName, str]] = {
    DatasetName.INDUSTRY_MEMBERSHIP: "INDUSTRY_MEMBERSHIP_HISTORY_SPEC",
    DatasetName.FUNDAMENTAL_PIT: "FUNDAMENTAL_FACT_PIT_SPEC",
    DatasetName.CORPORATE_ACTION: "CORPORATE_ACTION_HISTORY_SPEC",
    DatasetName.ANNOUNCEMENT: "ANNOUNCEMENT_METADATA_HISTORY_SPEC",
}

TRADING_CALENDAR_SPEC: Final[ReferenceDatasetSpec] = ReferenceDatasetSpec(
    dataset=DatasetName.TRADING_CALENDAR,
    table="trading_calendar",
    schema_version="trading_calendar.v1",
    normalizer_version="trading_calendar.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("exchange", pa.string(), nullable=False),
            pa.field("session_date", pa.date32(), nullable=False),
            pa.field("is_open", pa.bool_(), nullable=False),
            pa.field("previous_open_session", pa.date32()),
            pa.field("next_open_session", pa.date32()),
            pa.field("open_time", pa.time64("us")),
            pa.field("close_time", pa.time64("us")),
            pa.field("timezone", pa.string(), nullable=False),
            pa.field(
                "special_session_flags",
                pa.list_(pa.field("element", pa.string())),
                nullable=False,
            ),
            pa.field("rule_version", pa.string(), nullable=False),
            pa.field("pit", _PIT_TYPE, nullable=False),
        ],
        metadata={b"canonical_schema": b"trading_calendar.v1"},
    ),
    primary_key=("exchange", "session_date"),
    date_column="session_date",
)

MARKET_RULE_HISTORY_SPEC: Final[ReferenceDatasetSpec] = ReferenceDatasetSpec(
    dataset=DatasetName.MARKET_RULE,
    table="market_rule_history",
    schema_version="market_rule_history.v1",
    normalizer_version="market_rule_history.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("exchange", pa.string(), nullable=False),
            pa.field("board", pa.string(), nullable=False),
            pa.field("risk_warning_status", pa.string(), nullable=False),
            pa.field("upper_limit_ratio", _REFERENCE_DECIMAL_TYPE, nullable=False),
            pa.field("lower_limit_ratio", _REFERENCE_DECIMAL_TYPE, nullable=False),
            pa.field("tick_size", _REFERENCE_DECIMAL_TYPE, nullable=False),
            pa.field("minimum_limit_ticks", pa.int64(), nullable=False),
            pa.field("minimum_price", _REFERENCE_DECIMAL_TYPE, nullable=False),
            pa.field("rounding_mode", pa.string(), nullable=False),
            pa.field("effective_from", pa.date32(), nullable=False),
            pa.field("effective_to", pa.date32()),
            pa.field("source_document_reference", pa.string(), nullable=False),
            pa.field("pit", _PIT_TYPE, nullable=False),
        ],
        metadata={
            b"canonical_schema": b"market_rule_history.v1",
            b"effective_interval": b"[effective_from,effective_to)",
        },
    ),
    primary_key=(
        "exchange",
        "board",
        "risk_warning_status",
        "effective_from",
    ),
    date_column="effective_from",
)

SECURITY_TRADING_EVENT_HISTORY_SPEC: Final[ReferenceDatasetSpec] = ReferenceDatasetSpec(
    dataset=DatasetName.SECURITY_TRADING_EVENT,
    table="security_trading_event_history",
    schema_version="security_trading_event.v1",
    normalizer_version="security_trading_event.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field("event_type", pa.string(), nullable=False),
            pa.field("event_date", pa.date32(), nullable=False),
            pa.field("effective_from", pa.date32(), nullable=False),
            pa.field("effective_to", pa.date32()),
            pa.field("price_limit_effect", pa.string(), nullable=False),
            pa.field("source_document_reference", pa.string(), nullable=False),
            pa.field("pit", _PIT_TYPE, nullable=False),
        ],
        metadata={
            b"canonical_schema": b"security_trading_event.v1",
            b"effective_interval": b"[effective_from,effective_to)",
        },
    ),
    primary_key=("symbol", "event_type", "event_date", "effective_from"),
    date_column="effective_from",
)


def publish_reference_dataset(
    *,
    layout: LakeLayout,
    spec: ReferenceDatasetSpec,
    rows: Iterable[Mapping[str, object]],
    quality_report: QualityReport,
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Stage, verify, and atomically publish one content-addressed version.

    Existing versions are never replaced. Re-running identical content returns
    the already verified version, even when the new run metadata differs.
    """

    _require_registered_domain_spec(spec)
    if quality_report.dataset is not spec.dataset:
        raise SilverStorageError("quality report dataset does not match dataset spec")
    if quality_report.status is QualityStatus.RED:
        raise SilverStorageError("RED quality batches cannot be published to Silver")

    table = _canonical_table(rows, spec)
    if quality_report.row_count != table.num_rows:
        raise SilverStorageError("quality report row_count does not match canonical rows")
    _validate_registered_domain_semantics(
        spec,
        table,
        supplied_quality_report=quality_report,
        expected_providers=context.providers,
        expected_run_ids=context.run_ids,
        artifact_created_at=context.created_at,
    )
    layout.ensure()
    quality_summary = _quality_summary(quality_report)
    dataset_version = _dataset_version(table, spec, quality_summary)
    target_directory = (
        layout.silver / f"dataset={spec.dataset.value}" / f"version={dataset_version}"
    )
    if target_directory.exists():
        return _load_existing_version(target_directory, spec, dataset_version)

    target_parent = target_directory.parent
    target_parent.mkdir(parents=True, exist_ok=True)
    if target_parent.is_symlink():
        raise SilverStorageError("Silver dataset directory must not be a symbolic link")
    if not target_parent.resolve().is_relative_to(layout.silver.resolve()):
        raise SilverStorageError("Silver dataset directory escapes the managed Silver root")
    staging_directory = layout.staging / (
        f"silver-{spec.dataset.value}-{dataset_version[:12]}-{uuid.uuid4().hex}"
    )
    staging_directory.mkdir(parents=False, exist_ok=False)
    try:
        _require_same_filesystem(layout.staging, target_parent)
        parquet_path = staging_directory / _PART_FILE
        pq.write_table(
            table,
            parquet_path,
            compression="zstd",
            data_page_version="2.0",
            use_dictionary=False,
            version="2.6",
            write_statistics=True,
        )
        _fsync_file(parquet_path)
        _verify_parquet(parquet_path, spec, table.num_rows)

        min_date, max_date = _date_bounds(table, spec.date_column)
        parquet_entry = ManifestFile(
            path=_PART_FILE,
            size_bytes=parquet_path.stat().st_size,
            row_count=table.num_rows,
            sha256=sha256_file(parquet_path),
        )
        manifest = SilverManifest(
            dataset=spec.dataset,
            table=spec.table,
            schema_version=spec.schema_version,
            normalizer_version=spec.normalizer_version,
            canonical_schema_fingerprint=spec.schema_fingerprint,
            dataset_version=dataset_version,
            created_at=context.created_at,
            run_ids=context.run_ids,
            providers=context.providers,
            request_fingerprints=context.request_fingerprints,
            source_schema_fingerprints=context.source_schema_fingerprints,
            primary_key=spec.primary_key,
            row_count=table.num_rows,
            date_column=spec.date_column,
            min_date=min_date,
            max_date=max_date,
            files=(parquet_entry,),
            quality=quality_summary,
            code_commit=context.code_commit,
            config_hash=context.config_hash,
        )
        manifest_path = staging_directory / _MANIFEST_FILE
        manifest_sha256 = write_manifest(manifest_path, manifest)
        _fsync_directory(staging_directory)
        loaded = load_manifest(
            manifest_path,
            expected_sha256=manifest_sha256,
            verify_files=True,
        )
        _verify_loaded_manifest(loaded, spec, dataset_version)
        _verify_parquet(parquet_path, spec, table.num_rows)

        try:
            staging_directory.rename(target_directory)
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOTEMPTY} or not target_directory.exists():
                raise
            return _load_existing_version(target_directory, spec, dataset_version)
        _fsync_directory(target_parent)
        return PublishedSilverDataset(
            version_directory=target_directory,
            parquet_path=target_directory / _PART_FILE,
            manifest_path=target_directory / _MANIFEST_FILE,
            manifest=manifest,
            manifest_sha256=manifest_sha256,
            created=True,
        )
    finally:
        if staging_directory.exists():
            shutil.rmtree(staging_directory)


def _require_registered_domain_spec(spec: ReferenceDatasetSpec) -> None:
    """Reject shadow specs for datasets with a registered domain validator."""

    official = _REGISTERED_DOMAIN_SPECS.get(spec.dataset)
    if spec.dataset is DatasetName.CORPORATE_ACTION and spec is not official:
        from ashare_decision_engine.storage.qualified_cash_actions import (
            QUALIFIED_CASH_ACTION_HISTORY_SPEC,
        )

        if spec is QUALIFIED_CASH_ACTION_HISTORY_SPEC:
            return
    if official is not None and spec is not official:
        raise SilverStorageError(
            f"{spec.dataset.value} storage requires "
            f"{_REGISTERED_DOMAIN_SPEC_NAMES[spec.dataset]}"
        )


def _validate_registered_domain_semantics(
    spec: ReferenceDatasetSpec,
    table: pa.Table,
    *,
    supplied_quality_report: QualityReport | None = None,
    expected_providers: tuple[str, ...] | None = None,
    expected_run_ids: tuple[str, ...] | None = None,
    artifact_created_at: datetime | None = None,
) -> QualityReport | None:
    """Recompute registered domain evidence from canonical Arrow values.

    A registered dataset returns its recomputed report. Unregistered datasets
    return ``None``. Domain-model failures, RED reports, shadow specs, and any
    supplied-report mismatch, and declared-lineage contradictions fail closed
    as :class:`SilverStorageError`.
    """

    _require_registered_domain_spec(spec)
    if spec.dataset is DatasetName.INDUSTRY_MEMBERSHIP:
        # Keep domain dependencies behind their registered dataset branches so
        # unrelated storage users do not acquire eager model imports.
        from pydantic import ValidationError

        from ashare_decision_engine.data.industry_membership import (
            IndustryMembershipRecord,
            validate_industry_membership_history,
        )

        try:
            membership_records = tuple(
                IndustryMembershipRecord.model_validate(row)
                for row in table.to_pylist()
            )
        except ValidationError:
            raise SilverStorageError(
                "industry_membership rows failed canonical domain validation"
            ) from None
        _require_domain_rows_are_canonical(
            table,
            membership_records,
            spec,
            dataset_label="industry_membership",
        )
        recomputed_report = validate_industry_membership_history(membership_records)
        return _verify_registered_domain_result(
            records=membership_records,
            recomputed_report=recomputed_report,
            supplied_quality_report=supplied_quality_report,
            expected_providers=expected_providers,
            expected_run_ids=expected_run_ids,
            artifact_created_at=artifact_created_at,
            dataset_label="industry_membership",
        )

    if spec.dataset is DatasetName.FUNDAMENTAL_PIT:
        from pydantic import ValidationError

        from ashare_decision_engine.data.fundamentals import (
            validate_fundamental_fact_history,
        )
        from ashare_decision_engine.storage.fundamentals import (
            _fundamental_fact_from_storage_row,
        )

        try:
            fundamental_records = tuple(
                _fundamental_fact_from_storage_row(row)
                for row in table.to_pylist()
            )
        except (TypeError, ValidationError, ValueError):
            raise SilverStorageError(
                "fundamental_pit rows failed canonical domain validation"
            ) from None
        _require_domain_rows_are_canonical(
            table,
            fundamental_records,
            spec,
            dataset_label="fundamental_pit",
        )
        recomputed_report = validate_fundamental_fact_history(fundamental_records)
        return _verify_registered_domain_result(
            records=fundamental_records,
            recomputed_report=recomputed_report,
            supplied_quality_report=supplied_quality_report,
            expected_providers=expected_providers,
            expected_run_ids=expected_run_ids,
            artifact_created_at=artifact_created_at,
            dataset_label="fundamental_pit",
        )

    if spec.dataset is DatasetName.CORPORATE_ACTION:
        from pydantic import ValidationError

        from ashare_decision_engine.data.qualified_cash_actions import (
            validate_qualified_cash_history,
        )
        from ashare_decision_engine.storage.qualified_cash_actions import (
            QUALIFIED_CASH_ACTION_HISTORY_SPEC,
            qualified_cash_from_storage_row,
        )

        if spec is QUALIFIED_CASH_ACTION_HISTORY_SPEC:
            try:
                qualified_records = tuple(qualified_cash_from_storage_row(row) for row in table.to_pylist())
            except (KeyError, TypeError, ValidationError, ValueError):
                raise SilverStorageError("qualified cash rows failed canonical domain validation") from None
            _require_domain_rows_are_canonical(table, qualified_records, spec, dataset_label="qualified_cash_action")
            return _verify_registered_domain_result(
                records=qualified_records,
                recomputed_report=validate_qualified_cash_history(qualified_records),
                supplied_quality_report=supplied_quality_report,
                expected_providers=expected_providers,
                expected_run_ids=expected_run_ids,
                artifact_created_at=artifact_created_at,
                dataset_label="qualified_cash_action",
            )

        from ashare_decision_engine.data.corporate_actions import (
            validate_corporate_action_history,
        )
        from ashare_decision_engine.storage.corporate_actions import (
            _corporate_action_from_storage_row,
        )

        try:
            corporate_action_records = tuple(
                _corporate_action_from_storage_row(row)
                for row in table.to_pylist()
            )
        except (KeyError, TypeError, ValidationError, ValueError):
            raise SilverStorageError(
                "corporate_action rows failed canonical domain validation"
            ) from None
        _require_domain_rows_are_canonical(
            table,
            corporate_action_records,
            spec,
            dataset_label="corporate_action",
        )
        recomputed_report = validate_corporate_action_history(
            corporate_action_records
        )
        return _verify_registered_domain_result(
            records=corporate_action_records,
            recomputed_report=recomputed_report,
            supplied_quality_report=supplied_quality_report,
            expected_providers=expected_providers,
            expected_run_ids=expected_run_ids,
            artifact_created_at=artifact_created_at,
            dataset_label="corporate_action",
        )

    if spec.dataset is DatasetName.ANNOUNCEMENT:
        from pydantic import ValidationError

        from ashare_decision_engine.data.announcements import (
            validate_announcement_metadata_history,
        )
        from ashare_decision_engine.storage.announcements import (
            _announcement_from_storage_row,
        )

        try:
            announcement_records = tuple(
                _announcement_from_storage_row(row)
                for row in table.to_pylist()
            )
        except (KeyError, TypeError, ValidationError, ValueError):
            raise SilverStorageError(
                "announcement rows failed canonical domain validation"
            ) from None
        _require_domain_rows_are_canonical(
            table,
            announcement_records,
            spec,
            dataset_label="announcement",
        )
        recomputed_report = validate_announcement_metadata_history(
            announcement_records
        )
        return _verify_registered_domain_result(
            records=announcement_records,
            recomputed_report=recomputed_report,
            supplied_quality_report=supplied_quality_report,
            expected_providers=expected_providers,
            expected_run_ids=expected_run_ids,
            artifact_created_at=artifact_created_at,
            dataset_label="announcement",
        )

    return None


def _require_domain_rows_are_canonical(
    table: pa.Table,
    records: tuple[object, ...],
    spec: ReferenceDatasetSpec,
    *,
    dataset_label: str,
) -> None:
    rows: list[dict[str, object]] = []
    for record in records:
        model_dump = getattr(record, "model_dump", None)
        if not callable(model_dump):
            raise SilverStorageError(
                f"{dataset_label} domain record cannot be canonically serialized"
            )
        dumped = model_dump(mode="python")
        if not isinstance(dumped, dict):
            raise SilverStorageError(
                f"{dataset_label} domain record cannot be canonically serialized"
            )
        rows.append(dumped)
    try:
        canonical_table = pa.Table.from_pylist(rows, schema=spec.arrow_schema)
    except (ArrowError, TypeError, ValueError):
        raise SilverStorageError(
            f"{dataset_label} canonical domain rows do not fit the official schema"
        ) from None
    if not table.equals(canonical_table, check_metadata=True):
        raise SilverStorageError(
            f"{dataset_label} Arrow rows differ from canonical domain values"
        )


def _verify_registered_domain_result(
    *,
    records: tuple[object, ...],
    recomputed_report: QualityReport,
    supplied_quality_report: QualityReport | None,
    expected_providers: tuple[str, ...] | None,
    expected_run_ids: tuple[str, ...] | None,
    artifact_created_at: datetime | None,
    dataset_label: str,
) -> QualityReport:
    if recomputed_report.status is QualityStatus.RED:
        raise SilverStorageError(
            f"{dataset_label} rows failed recomputed RED quality validation"
        )
    if (
        supplied_quality_report is not None
        and recomputed_report != supplied_quality_report
    ):
        raise SilverStorageError(
            f"{dataset_label} quality report does not exactly match "
            "the recomputed canonical report"
        )

    pits = _registered_domain_pits(records)
    if any(pit is None for pit in pits):
        raise SilverStorageError(f"{dataset_label} rows have no canonical PIT lineage")
    canonical_pits = cast(tuple[Any, ...], pits)
    if expected_providers is not None and {
        pit.provider for pit in canonical_pits
    } != set(expected_providers):
        raise SilverStorageError(
            f"{dataset_label} row providers do not exactly match declared providers"
        )
    if expected_run_ids is not None and any(
        pit.ingestion_run_id not in expected_run_ids for pit in canonical_pits
    ):
        raise SilverStorageError(
            f"{dataset_label} row ingestion_run_id is absent from declared run_ids"
        )
    if artifact_created_at is not None and any(
        pit.ingested_at > artifact_created_at for pit in canonical_pits
    ):
        raise SilverStorageError(
            f"{dataset_label} row ingestion time is later than artifact creation"
        )
    return recomputed_report


def _registered_domain_pits(records: tuple[object, ...]) -> tuple[object, ...]:
    """Collect top-level and nested evidence PIT lineage for admission checks."""

    pits: list[object] = []
    for record in records:
        pits.append(getattr(record, "pit", None))
        nested_statuses = getattr(record, "source_status_evidence", ())
        if not isinstance(nested_statuses, tuple):
            pits.append(None)
            continue
        pits.extend(getattr(item, "pit", None) for item in nested_statuses)
    return tuple(pits)


def load_reference_dataset(
    manifest_path: Path,
    spec: ReferenceDatasetSpec,
    *,
    expected_manifest_sha256: str | None = None,
) -> pa.Table:
    """Replay a manifest-pinned reference table using local files only."""

    _require_registered_domain_spec(spec)
    if spec.dataset in {
        DatasetName.CORPORATE_ACTION,
        DatasetName.ANNOUNCEMENT,
    } and (
        type(expected_manifest_sha256) is not str
        or re.fullmatch(r"[0-9a-f]{64}", expected_manifest_sha256) is None
    ):
        raise SilverStorageError(
            "event dataset replay requires an explicit lower-case manifest SHA-256"
        )
    loaded = load_manifest(
        manifest_path,
        expected_sha256=expected_manifest_sha256,
        verify_files=True,
    )
    _verify_loaded_manifest(loaded, spec, loaded.manifest.dataset_version)
    if spec.dataset in _REGISTERED_DOMAIN_SPECS:
        _verify_registered_manifest_location(loaded, spec)
    tables = [
        pq.ParquetFile(loaded.path.parent / file.path).read() for file in loaded.manifest.files
    ]
    table = tables[0] if len(tables) == 1 else pa.concat_tables(tables)
    _verify_table(table, spec, loaded.manifest.row_count)
    if _dataset_version(table, spec, loaded.manifest.quality) != loaded.manifest.dataset_version:
        raise ManifestIntegrityError("Parquet content does not match dataset_version")
    domain_report = _validate_registered_domain_semantics(
        spec,
        table,
        expected_providers=loaded.manifest.providers,
        expected_run_ids=loaded.manifest.run_ids,
        artifact_created_at=loaded.manifest.created_at,
    )
    if (
        domain_report is not None
        and _quality_summary(domain_report) != loaded.manifest.quality
    ):
        raise SilverStorageError(
            "registered dataset quality does not match the manifest summary"
        )
    min_date, max_date = _date_bounds(table, spec.date_column)
    if (min_date, max_date) != (loaded.manifest.min_date, loaded.manifest.max_date):
        raise ManifestIntegrityError("Parquet date bounds do not match manifest")
    return table


def _canonical_table(
    rows: Iterable[Mapping[str, object]],
    spec: ReferenceDatasetSpec,
) -> pa.Table:
    materialized: list[dict[str, object]] = []
    expected_columns = set(spec.arrow_schema.names)
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise SilverStorageError(f"row {index} must be a canonical mapping")
        keys = set(row)
        if any(not isinstance(key, str) for key in keys):
            raise SilverStorageError(f"row {index} contains a non-string column name")
        missing = expected_columns.difference(keys)
        extra = keys.difference(expected_columns)
        if missing:
            raise SilverStorageError(f"row {index} is missing canonical columns: {sorted(missing)}")
        if extra:
            raise SilverStorageError(f"row {index} has non-canonical columns: {sorted(extra)}")
        materialized.append({name: row[name] for name in spec.arrow_schema.names})
    if not materialized:
        raise SilverStorageError("empty canonical datasets cannot be published")

    _validate_registered_domain_input_rows(materialized, spec)
    _validate_decimal_inputs(materialized, spec)

    try:
        table = pa.Table.from_pylist(materialized, schema=spec.arrow_schema)
    except (ArrowError, TypeError, ValueError) as error:
        raise SilverStorageError(f"rows do not conform to the Arrow schema: {error}") from error
    _validate_primary_key(table, spec.primary_key)
    indices = pc.sort_indices(
        table,
        sort_keys=[(column, "ascending") for column in spec.primary_key],
    )
    sorted_table = table.take(indices)
    _verify_table(sorted_table, spec, len(materialized))
    return sorted_table


def _validate_registered_domain_input_rows(
    rows: list[dict[str, object]],
    spec: ReferenceDatasetSpec,
) -> None:
    """Reject coercible or normalized mappings before Arrow can erase evidence.

    Arrow deliberately projects mappings onto a declared schema.  Without this
    pre-projection check an unknown nested key, a list supplied where the domain
    contract emits a tuple, or text normalized by Pydantic could disappear before
    the registered validator sees it.  Registered datasets therefore require the
    caller's mapping to equal a fresh ``model_dump(mode="python")`` exactly.
    """

    if spec.dataset not in _REGISTERED_DOMAIN_SPECS:
        return

    from pydantic import BaseModel, ValidationError

    model_type: type[BaseModel]
    if spec.dataset is DatasetName.INDUSTRY_MEMBERSHIP:
        from ashare_decision_engine.data.industry_membership import (
            IndustryMembershipRecord,
        )

        model_type = IndustryMembershipRecord
    elif spec.dataset is DatasetName.FUNDAMENTAL_PIT:
        from ashare_decision_engine.data.fundamentals import FundamentalFactRecord

        model_type = FundamentalFactRecord
    elif spec.dataset is DatasetName.CORPORATE_ACTION:
        from ashare_decision_engine.data.corporate_actions import CorporateActionRecord
        from ashare_decision_engine.data.qualified_cash_actions import QualifiedCashActionRecord
        from ashare_decision_engine.storage.qualified_cash_actions import (
            QUALIFIED_CASH_ACTION_HISTORY_SPEC,
        )

        model_type = QualifiedCashActionRecord if spec is QUALIFIED_CASH_ACTION_HISTORY_SPEC else CorporateActionRecord
    else:
        from ashare_decision_engine.data.announcements import (
            AnnouncementDocumentMetadata,
        )

        model_type = AnnouncementDocumentMetadata

    for index, row in enumerate(rows):
        try:
            canonical_record = model_type.model_validate(row)
        except (TypeError, ValidationError, ValueError):
            raise SilverStorageError(
                f"row {index} failed canonical {spec.dataset.value} domain validation"
            ) from None
        canonical_row = canonical_record.model_dump(mode="python")
        if row != canonical_row:
            raise SilverStorageError(
                f"{spec.dataset.value} row {index} values differ from "
                "canonical domain values"
            )


def _dataset_version(
    table: pa.Table,
    spec: ReferenceDatasetSpec,
    quality: ManifestQualitySummary,
) -> str:
    descriptor = json.dumps(
        {
            "dataset": spec.dataset.value,
            "normalizer_version": spec.normalizer_version,
            "quality": quality.model_dump(mode="json"),
            "schema_fingerprint": spec.schema_fingerprint,
            "table": spec.table,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    canonical_rows = json.dumps(
        _canonical_json_value(table.to_pylist()),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    digest = hashlib.sha256()
    digest.update(descriptor)
    digest.update(b"\x00")
    digest.update(canonical_rows)
    return digest.hexdigest()


def _canonical_json_value(value: object) -> object:
    """Convert Arrow Python scalars into storage-roundtrip-stable JSON values."""

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise SilverStorageError("canonical Decimal values must be finite")
        # The tagged fixed-point string cannot collide with ordinary JSON
        # numbers and preserves Arrow's declared scale across replay.
        return {"$decimal": format(value, "f")}
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SilverStorageError("canonical rows must not contain NaN or Infinity")
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise SilverStorageError("canonical datetimes must be timezone-aware")
        return (
            value.astimezone(UTC)
            .isoformat(timespec="microseconds")
            .replace(
                "+00:00",
                "Z",
            )
        )
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        if value.utcoffset() is not None:
            raise SilverStorageError("canonical time values must be naive wall clocks")
        return value.isoformat(timespec="microseconds")
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise SilverStorageError("canonical nested mapping keys must be strings")
        return {key: _canonical_json_value(item) for key, item in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_canonical_json_value(item) for item in value]
    raise SilverStorageError(
        f"canonical content hashing does not support value type {type(value).__name__}"
    )


def _validate_decimal_inputs(
    rows: list[dict[str, object]],
    spec: ReferenceDatasetSpec,
) -> None:
    """Require explicit finite Decimals and exact declared input width."""

    decimal_fields = tuple(field for field in spec.arrow_schema if pa.types.is_decimal(field.type))
    for row_index, row in enumerate(rows):
        for field in decimal_fields:
            value = row[field.name]
            if value is None and field.nullable:
                continue
            if isinstance(value, (bool, float)):
                raise SilverStorageError(
                    f"row {row_index} decimal column {field.name!r} must be an explicit Decimal"
                )
            if not isinstance(value, Decimal):
                raise SilverStorageError(
                    f"row {row_index} decimal column {field.name!r} must be an explicit Decimal"
                )
            if not value.is_finite():
                raise SilverStorageError(
                    f"row {row_index} decimal column {field.name!r} must be finite"
                )
            if spec is FUNDAMENTAL_FACT_PIT_SPEC:
                decimal_type = field.type
                if not isinstance(decimal_type, pa.Decimal128Type):
                    raise SilverStorageError(
                        "fundamental Decimal field does not use Decimal128"
                    )
                exponent = value.as_tuple().exponent
                if not isinstance(exponent, int):
                    raise SilverStorageError(
                        f"row {row_index} decimal column {field.name!r} is not finite"
                    )
                fractional_digits = max(-exponent, 0)
                integer_digits = 0 if value.is_zero() else max(value.adjusted() + 1, 0)
                if fractional_digits > decimal_type.scale:
                    raise SilverStorageError(
                        f"row {row_index} decimal column {field.name!r} exceeds "
                        f"the declared scale {decimal_type.scale}"
                    )
                integer_capacity = decimal_type.precision - decimal_type.scale
                if integer_digits > integer_capacity:
                    raise SilverStorageError(
                        f"row {row_index} decimal column {field.name!r} exceeds "
                        f"the declared integer width {integer_capacity}"
                    )


def _verify_parquet(path: Path, spec: ReferenceDatasetSpec, expected_rows: int) -> None:
    table = pq.ParquetFile(path).read()
    _verify_table(table, spec, expected_rows)
    with duckdb.connect(database=":memory:") as connection:
        result = connection.execute(
            "SELECT count(*) FROM read_parquet(?)",
            [str(path)],
        ).fetchone()
    if result is None or result[0] != expected_rows:
        raise SilverStorageError("DuckDB post-write row count does not match staged batch")


def _verify_table(table: pa.Table, spec: ReferenceDatasetSpec, expected_rows: int) -> None:
    if not table.schema.equals(spec.arrow_schema, check_metadata=True):
        raise SilverStorageError("Parquet schema does not exactly match ReferenceDatasetSpec")
    if table.num_rows != expected_rows:
        raise SilverStorageError("Parquet row count does not match staged batch")
    _validate_primary_key(table, spec.primary_key)
    sorted_indices = pc.sort_indices(
        table,
        sort_keys=[(column, "ascending") for column in spec.primary_key],
    )
    if not table.equals(table.take(sorted_indices), check_metadata=True):
        raise SilverStorageError("Parquet rows are not stably sorted by primary key")


def _validate_primary_key(table: pa.Table, primary_key: tuple[str, ...]) -> None:
    columns = [table.column(column).combine_chunks() for column in primary_key]
    for name, column in zip(primary_key, columns, strict=True):
        if column.null_count:
            raise SilverStorageError(f"primary-key column {name!r} contains null values")
    keys = tuple(zip(*(column.to_pylist() for column in columns), strict=True))
    try:
        unique_count = len(set(keys))
    except TypeError as error:
        raise SilverStorageError("primary-key values must be scalar and hashable") from error
    if unique_count != len(keys):
        raise SilverStorageError("duplicate canonical primary key")


def _date_bounds(table: pa.Table, column_name: str) -> tuple[date, date]:
    raw_values = table.column(column_name).combine_chunks().to_pylist()
    if not raw_values or any(value is None for value in raw_values):
        raise SilverStorageError("date column must contain a non-null value for every row")
    values = tuple(value.date() if isinstance(value, datetime) else value for value in raw_values)
    if any(not isinstance(value, date) for value in values):
        raise SilverStorageError("date column produced a non-date value")
    return min(values), max(values)


def _quality_summary(report: QualityReport) -> ManifestQualitySummary:
    return ManifestQualitySummary(
        status=report.status,
        warning_count=sum(issue.severity is QualitySeverity.WARNING for issue in report.issues),
        error_count=sum(issue.severity is QualitySeverity.ERROR for issue in report.issues),
        issue_codes=tuple(sorted({issue.code for issue in report.issues})),
    )


def _load_existing_version(
    target_directory: Path,
    spec: ReferenceDatasetSpec,
    dataset_version: str,
) -> PublishedSilverDataset:
    if target_directory.is_symlink() or not target_directory.is_dir():
        raise SilverVersionConflictError(
            "immutable Silver version target is not a regular directory"
        )
    manifest_path = target_directory / _MANIFEST_FILE
    try:
        loaded = load_manifest(manifest_path, verify_files=True)
        _verify_loaded_manifest(loaded, spec, dataset_version)
        load_reference_dataset(
            manifest_path,
            spec,
            expected_manifest_sha256=loaded.sha256,
        )
    except (ManifestIntegrityError, SilverStorageError) as error:
        raise SilverVersionConflictError(
            f"existing immutable Silver version failed verification: {error}"
        ) from error
    return PublishedSilverDataset(
        version_directory=target_directory,
        parquet_path=target_directory / _PART_FILE,
        manifest_path=manifest_path,
        manifest=loaded.manifest,
        manifest_sha256=loaded.sha256,
        created=False,
    )


def _verify_loaded_manifest(
    loaded: LoadedManifest,
    spec: ReferenceDatasetSpec,
    dataset_version: str,
) -> None:
    manifest = loaded.manifest
    expected = (
        manifest.dataset is spec.dataset
        and manifest.table == spec.table
        and manifest.schema_version == spec.schema_version
        and manifest.normalizer_version == spec.normalizer_version
        and manifest.canonical_schema_fingerprint == spec.schema_fingerprint
        and manifest.dataset_version == dataset_version
        and manifest.primary_key == spec.primary_key
        and manifest.date_column == spec.date_column
    )
    if not expected:
        raise ManifestIntegrityError("manifest does not match the requested dataset spec")


def _verify_registered_manifest_location(
    loaded: LoadedManifest,
    spec: ReferenceDatasetSpec,
) -> None:
    expected_version_directory = f"version={loaded.manifest.dataset_version}"
    expected_dataset_directory = f"dataset={spec.dataset.value}"
    path = loaded.path.absolute()
    if (
        path.name != _MANIFEST_FILE
        or path.parent.name != expected_version_directory
        or path.parent.parent.name != expected_dataset_directory
    ):
        raise SilverStorageError(
            "registered dataset manifest is outside its content-addressed location"
        )


def _require_same_filesystem(staging_root: Path, target_parent: Path) -> None:
    if staging_root.stat().st_dev != target_parent.stat().st_dev:
        raise SilverStorageError("staging and Silver targets must share one filesystem")


def _fsync_file(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


ArrowError = pa.ArrowException


__all__ = [
    "ANNOUNCEMENT_METADATA_HISTORY_SPEC",
    "CORPORATE_ACTION_HISTORY_SPEC",
    "FUNDAMENTAL_FACT_PIT_SPEC",
    "INDUSTRY_MEMBERSHIP_HISTORY_SPEC",
    "INDUSTRY_TAXONOMY_SPEC",
    "MARKET_RULE_HISTORY_SPEC",
    "SECURITY_MASTER_HISTORY_SPEC",
    "SECURITY_TRADING_EVENT_HISTORY_SPEC",
    "TRADING_CALENDAR_SPEC",
    "PublishedSilverDataset",
    "ReferenceDatasetSpec",
    "SilverStorageError",
    "SilverVersionConflictError",
    "SilverWriteContext",
    "load_reference_dataset",
    "publish_reference_dataset",
]
