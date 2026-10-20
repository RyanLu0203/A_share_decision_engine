"""Immutable bounded master histories; legacy master publication is unchanged."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pyarrow as pa

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.observed_security_master import (
    OBSERVED_SECURITY_MASTER_SCHEMA,
    ObservedSecurityMasterRecord,
    observed_master_records_at,
    validate_observed_master_history,
)
from ashare_decision_engine.data.quality import QualityReport
from ashare_decision_engine.data.security_master import SecurityMasterRecord
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import load_manifest
from ashare_decision_engine.storage.silver import (
    SECURITY_MASTER_HISTORY_SPEC,
    PublishedSilverDataset,
    ReferenceDatasetSpec,
    SilverWriteContext,
    load_reference_dataset,
    publish_reference_dataset,
)

OBSERVED_SECURITY_MASTER_SPEC = ReferenceDatasetSpec(
    dataset=DatasetName.SECURITY_MASTER,
    table="security_master_observed_history",
    schema_version=OBSERVED_SECURITY_MASTER_SCHEMA,
    normalizer_version="security_master.observed-full-history.normalizer.v1",
    arrow_schema=pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field("effective_from", pa.date32(), nullable=False),
            pa.field("observed_through", pa.date32(), nullable=False),
            pa.field("source_profile_sha256", pa.string(), nullable=False),
            pa.field(
                "record", pa.struct(list(SECURITY_MASTER_HISTORY_SPEC.arrow_schema)), nullable=False
            ),
            pa.field(
                "pit", SECURITY_MASTER_HISTORY_SPEC.arrow_schema.field("pit").type, nullable=False
            ),
        ],
        metadata={b"canonical_schema": OBSERVED_SECURITY_MASTER_SCHEMA.encode()},
    ),
    primary_key=("symbol", "effective_from"),
    date_column="observed_through",
)


def publish_observed_master_history(
    *,
    layout: LakeLayout,
    records: tuple[ObservedSecurityMasterRecord, ...],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    validate_observed_master_history(records)
    _validate_lineage(records, context.providers, context.run_ids, context.created_at)
    return publish_reference_dataset(
        layout=layout,
        spec=OBSERVED_SECURITY_MASTER_SPEC,
        rows=tuple(row.model_dump(mode="python") for row in records),
        quality_report=QualityReport(dataset=DatasetName.SECURITY_MASTER, row_count=len(records)),
        context=context,
    )


def load_observed_master_history(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> tuple[ObservedSecurityMasterRecord, ...]:
    table = load_reference_dataset(
        manifest_path,
        OBSERVED_SECURITY_MASTER_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    # Arrow dictionary strings/dates reconstruct nested canonical enums through
    # their registered record model; the wrapper itself retains strict clocks.
    records = []
    for value in table.to_pylist():
        value["record"] = SecurityMasterRecord.model_validate(value["record"])
        records.append(ObservedSecurityMasterRecord.model_validate(value))
    result = tuple(records)
    validate_observed_master_history(result)
    manifest = load_manifest(
        manifest_path, expected_sha256=expected_manifest_sha256, verify_files=True
    ).manifest
    _validate_lineage(result, manifest.providers, manifest.run_ids, manifest.created_at)
    return result


def _validate_lineage(
    records: tuple[ObservedSecurityMasterRecord, ...],
    providers: tuple[str, ...],
    run_ids: tuple[str, ...],
    created_at: datetime,
) -> None:
    pits = tuple(pit for row in records for pit in (row.pit, row.record.pit))
    if {pit.provider for pit in pits} != set(providers):
        raise ValueError("observed master providers differ from artifact lineage")
    for pit in pits:
        if pit.ingestion_run_id not in run_ids or pit.ingested_at > created_at:
            raise ValueError("observed master ingestion differs from artifact lineage")
        if pit.source_updated_at is not None and pit.source_updated_at > created_at:
            raise ValueError("observed master source update postdates its artifact")


def load_security_master_for_decision(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str,
    decision_time: datetime,
) -> tuple[SecurityMasterRecord, ...]:
    manifest = load_manifest(
        manifest_path, expected_sha256=expected_manifest_sha256, verify_files=True
    ).manifest
    if manifest.schema_version == OBSERVED_SECURITY_MASTER_SCHEMA:
        if manifest.created_at > decision_time:
            raise ValueError("security master artifact postdates decision time")
        return observed_master_records_at(
            load_observed_master_history(
                manifest_path, expected_manifest_sha256=expected_manifest_sha256
            ),
            decision_time=decision_time,
        )
    from ashare_decision_engine.storage.reference import load_security_master_history

    return load_security_master_history(
        manifest_path, expected_manifest_sha256=expected_manifest_sha256
    )
