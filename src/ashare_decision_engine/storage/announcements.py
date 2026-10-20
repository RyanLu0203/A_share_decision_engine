"""Typed immutable publication and local replay for announcement metadata."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Final

from ashare_decision_engine.data.announcements import (
    AnnouncementAttachmentEvidence,
    AnnouncementAuthority,
    AnnouncementCategory,
    AnnouncementDocumentMetadata,
    AnnouncementDocumentRelation,
    AnnouncementLanguage,
    AnnouncementPublicationTimeBasis,
    AnnouncementRelationType,
    AnnouncementSourceStatus,
    AnnouncementSourceStatusEvidence,
    validate_announcement_metadata_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.silver import (
    ANNOUNCEMENT_METADATA_HISTORY_SPEC,
    PublishedSilverDataset,
    SilverWriteContext,
    load_reference_dataset,
    publish_reference_dataset,
)

_SHA256: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")


def publish_announcement_metadata_history(
    *,
    layout: LakeLayout,
    records: Iterable[AnnouncementDocumentMetadata],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Validate and publish immutable authoritative-document metadata."""

    materialized = tuple(records)
    quality = validate_announcement_metadata_history(materialized)
    rows = tuple(record.model_dump(mode="python") for record in materialized)
    return publish_reference_dataset(
        layout=layout,
        spec=ANNOUNCEMENT_METADATA_HISTORY_SPEC,
        rows=rows,
        quality_report=quality,
        context=context,
    )


def load_announcement_metadata_history(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str,
) -> tuple[AnnouncementDocumentMetadata, ...]:
    """Replay metadata from one explicit lower-case manifest hash pin."""

    _require_explicit_sha256(expected_manifest_sha256)
    table = load_reference_dataset(
        manifest_path,
        ANNOUNCEMENT_METADATA_HISTORY_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    records = tuple(
        _announcement_from_storage_row(row) for row in table.to_pylist()
    )
    validate_announcement_metadata_history(records).raise_for_errors()
    return records


def _announcement_from_storage_row(
    row: Mapping[str, object],
) -> AnnouncementDocumentMetadata:
    """Restore tuples, strict enums, and nested evidence from Arrow values."""

    values = dict(row)
    values["authority"] = AnnouncementAuthority(str(values["authority"]))
    values["category"] = AnnouncementCategory(str(values["category"]))
    values["language"] = AnnouncementLanguage(str(values["language"]))
    values["publication_time_basis"] = AnnouncementPublicationTimeBasis(
        str(values["publication_time_basis"])
    )

    symbols = values.get("symbols")
    if not isinstance(symbols, (list, tuple)):
        raise TypeError("announcement symbols must be a list-like Arrow value")
    values["symbols"] = tuple(symbols)

    raw_attachments = values.get("attachments")
    if not isinstance(raw_attachments, (list, tuple)):
        raise TypeError("announcement attachments must be a list-like Arrow value")
    values["attachments"] = tuple(
        AnnouncementAttachmentEvidence.model_validate(_require_mapping(item))
        for item in raw_attachments
    )

    raw_relations = values.get("relations")
    if not isinstance(raw_relations, (list, tuple)):
        raise TypeError("announcement relations must be a list-like Arrow value")
    relations: list[AnnouncementDocumentRelation] = []
    for raw_relation in raw_relations:
        relation = _require_mapping(raw_relation)
        relation["relation_type"] = AnnouncementRelationType(
            str(relation["relation_type"])
        )
        relations.append(AnnouncementDocumentRelation.model_validate(relation))
    values["relations"] = tuple(relations)

    raw_statuses = values.get("source_status_evidence")
    if not isinstance(raw_statuses, (list, tuple)):
        raise TypeError(
            "announcement source status evidence must be a list-like Arrow value"
        )
    statuses: list[AnnouncementSourceStatusEvidence] = []
    for raw_status in raw_statuses:
        status = _require_mapping(raw_status)
        status["status"] = AnnouncementSourceStatus(str(status["status"]))
        statuses.append(AnnouncementSourceStatusEvidence.model_validate(status))
    values["source_status_evidence"] = tuple(statuses)
    return AnnouncementDocumentMetadata.model_validate(values)


def _require_mapping(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError("announcement nested evidence must be an Arrow struct mapping")
    return dict(value)


def _require_explicit_sha256(value: object) -> None:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise ValueError(
            "expected_manifest_sha256 must be an explicit lower-case SHA-256"
        )


__all__ = [
    "load_announcement_metadata_history",
    "publish_announcement_metadata_history",
]
