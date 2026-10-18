"""Typed immutable publication and replay for fundamental PIT facts."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from ashare_decision_engine.data.fundamentals import (
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    FundamentalUnit,
    PeriodBasis,
    PublicationTimeBasis,
    RevisionStatus,
    StatementType,
    validate_fundamental_fact_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.silver import (
    FUNDAMENTAL_FACT_PIT_SPEC,
    PublishedSilverDataset,
    SilverWriteContext,
    load_reference_dataset,
    publish_reference_dataset,
)


def publish_fundamental_fact_history(
    *,
    layout: LakeLayout,
    records: Iterable[FundamentalFactRecord],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Validate and publish one immutable full fundamental-fact history."""

    materialized = tuple(records)
    quality = validate_fundamental_fact_history(materialized)
    rows = tuple(record.model_dump(mode="python") for record in materialized)
    return publish_reference_dataset(
        layout=layout,
        spec=FUNDAMENTAL_FACT_PIT_SPEC,
        rows=rows,
        quality_report=quality,
        context=context,
    )


def load_fundamental_fact_history(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str,
) -> tuple[FundamentalFactRecord, ...]:
    """Replay fundamental facts from one externally hash-pinned manifest."""

    if (
        type(expected_manifest_sha256) is not str
        or re.fullmatch(r"[0-9a-f]{64}", expected_manifest_sha256) is None
    ):
        raise ValueError(
            "expected_manifest_sha256 must be an explicit lower-case SHA-256"
        )
    table = load_reference_dataset(
        manifest_path,
        FUNDAMENTAL_FACT_PIT_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    records = tuple(
        _fundamental_fact_from_storage_row(row) for row in table.to_pylist()
    )
    validate_fundamental_fact_history(records).raise_for_errors()
    return records


def _fundamental_fact_from_storage_row(
    row: Mapping[str, object],
) -> FundamentalFactRecord:
    """Restore strict enums emitted by Arrow as strings before model validation."""

    values = dict(row)
    values["statement_type"] = StatementType(str(values["statement_type"]))
    values["consolidation_scope"] = ConsolidationScope(
        str(values["consolidation_scope"])
    )
    values["filing_type"] = FilingType(str(values["filing_type"]))
    values["period_basis"] = PeriodBasis(str(values["period_basis"]))
    values["unit"] = FundamentalUnit(str(values["unit"]))
    values["revision_status"] = RevisionStatus(str(values["revision_status"]))
    values["publication_time_basis"] = PublicationTimeBasis(
        str(values["publication_time_basis"])
    )
    return FundamentalFactRecord.model_validate(values)


__all__ = [
    "load_fundamental_fact_history",
    "publish_fundamental_fact_history",
]
