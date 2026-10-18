"""Typed immutable publication and local replay for corporate-action history."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Final

from ashare_decision_engine.data.corporate_actions import (
    AnnouncementTimeBasis,
    CapitalizationTerm,
    CashDividendTerm,
    ConsolidationTerm,
    CorporateActionKind,
    CorporateActionLifecycleStatus,
    CorporateActionRecord,
    CorporateActionRevisionKind,
    CorporateActionSchedule,
    CorporateActionSourceAuthority,
    RightsIssueTerm,
    SplitTerm,
    StockDividendTerm,
    validate_corporate_action_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.silver import (
    CORPORATE_ACTION_HISTORY_SPEC,
    PublishedSilverDataset,
    SilverWriteContext,
    load_reference_dataset,
    publish_reference_dataset,
)

_SHA256: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_TERM_TYPES: Final[dict[str, type[Any]]] = {
    "cash_dividend": CashDividendTerm,
    "stock_dividend": StockDividendTerm,
    "capitalization": CapitalizationTerm,
    "rights_issue": RightsIssueTerm,
    "split": SplitTerm,
    "consolidation": ConsolidationTerm,
}
_TERM_FIELDS: Final[dict[str, frozenset[str]]] = {
    "cash_dividend": frozenset(
        {"term_type", "gross_cash_per_share_cny", "amount_basis", "currency"}
    ),
    "stock_dividend": frozenset({"term_type", "shares_per_existing_share"}),
    "capitalization": frozenset({"term_type", "shares_per_existing_share"}),
    "rights_issue": frozenset(
        {
            "term_type",
            "rights_per_existing_share",
            "subscription_price_per_share_cny",
            "currency",
        }
    ),
    "split": frozenset(
        {"term_type", "post_event_shares_per_pre_event_share"}
    ),
    "consolidation": frozenset(
        {"term_type", "post_event_shares_per_pre_event_share"}
    ),
}


def publish_corporate_action_history(
    *,
    layout: LakeLayout,
    records: Iterable[CorporateActionRecord],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Validate and publish one immutable complete corporate-action history."""

    materialized = tuple(records)
    quality = validate_corporate_action_history(materialized)
    rows = tuple(record.model_dump(mode="python") for record in materialized)
    return publish_reference_dataset(
        layout=layout,
        spec=CORPORATE_ACTION_HISTORY_SPEC,
        rows=rows,
        quality_report=quality,
        context=context,
    )


def load_corporate_action_history(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str,
) -> tuple[CorporateActionRecord, ...]:
    """Replay corporate actions from one explicit lower-case hash pin."""

    _require_explicit_sha256(expected_manifest_sha256)
    table = load_reference_dataset(
        manifest_path,
        CORPORATE_ACTION_HISTORY_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    records = tuple(
        _corporate_action_from_storage_row(row) for row in table.to_pylist()
    )
    validate_corporate_action_history(records).raise_for_errors()
    return records


def _corporate_action_from_storage_row(
    row: Mapping[str, object],
) -> CorporateActionRecord:
    """Restore strict enums and remove only Arrow's null union padding."""
    values = _action_values_from_storage_row(row)
    raw_schedule = values.get("schedule")
    if not isinstance(raw_schedule, Mapping):
        raise TypeError("corporate-action schedule must be an Arrow struct mapping")
    values["schedule"] = CorporateActionSchedule.model_validate(dict(raw_schedule))
    return CorporateActionRecord.model_validate(values)


def _action_values_from_storage_row(row: Mapping[str, object]) -> dict[str, Any]:
    """Restore shared exact scalar/term types without selecting a schema epoch."""
    values = dict(row)
    values["action_kind"] = CorporateActionKind(str(values["action_kind"]))
    values["lifecycle_status"] = CorporateActionLifecycleStatus(
        str(values["lifecycle_status"])
    )
    values["revision_kind"] = CorporateActionRevisionKind(
        str(values["revision_kind"])
    )
    values["announcement_time_basis"] = AnnouncementTimeBasis(
        str(values["announcement_time_basis"])
    )
    values["source_authority"] = CorporateActionSourceAuthority(
        str(values["source_authority"])
    )

    raw_terms = values.get("terms")
    if not isinstance(raw_terms, (list, tuple)):
        raise TypeError("corporate-action terms must be a list-like Arrow value")
    restored_terms: list[Any] = []
    for raw_term in raw_terms:
        if not isinstance(raw_term, Mapping):
            raise TypeError("corporate-action term must be an Arrow struct mapping")
        term = dict(raw_term)
        term_type = str(term.get("term_type"))
        model_type = _TERM_TYPES.get(term_type)
        allowed_fields = _TERM_FIELDS.get(term_type)
        if model_type is None or allowed_fields is None:
            raise ValueError("unsupported corporate-action term_type")
        for field_name in tuple(term):
            if field_name not in allowed_fields and term[field_name] is None:
                del term[field_name]
        restored_terms.append(model_type.model_validate(term))
    values["terms"] = tuple(restored_terms)

    return values


def _require_explicit_sha256(value: object) -> None:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise ValueError(
            "expected_manifest_sha256 must be an explicit lower-case SHA-256"
        )


__all__ = [
    "load_corporate_action_history",
    "publish_corporate_action_history",
]
