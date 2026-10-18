"""PIT-safe effective-dated industry-membership contracts and queries."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Annotated, Any, Final, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.industry_taxonomy import (
    IndustryTaxonomyNode,
    validate_industry_taxonomy,
)
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)

INDUSTRY_MEMBERSHIP_SCHEMA_VERSION: Final[
    Literal["industry_membership_history.v1"]
] = "industry_membership_history.v1"
INDUSTRY_MEMBERSHIP_EVIDENCE_KIND: Final[
    Literal["historical_effective_interval"]
] = "historical_effective_interval"

_CANONICAL_SYMBOL = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_TAXONOMY = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_SHANGHAI = ZoneInfo("Asia/Shanghai")


class IndustryMembershipRecord(BaseModel):
    """One source-backed, effective-dated security-to-industry membership."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    schema_version: Literal["industry_membership_history.v1"] = (
        INDUSTRY_MEMBERSHIP_SCHEMA_VERSION
    )
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    taxonomy: Annotated[
        str,
        Field(min_length=1, pattern=r"^[A-Za-z][A-Za-z0-9_-]*$"),
    ]
    taxonomy_version: Annotated[str, Field(min_length=1)]
    level: Annotated[StrictInt, Field(gt=0)]
    industry_code: Annotated[str, Field(min_length=1)]
    industry_name: Annotated[str, Field(min_length=1)]
    effective_from: date
    effective_to: date | None = None
    published_at: datetime
    source_document_reference: Annotated[str, Field(min_length=1)]
    evidence_kind: Literal["historical_effective_interval"]
    pit: PITMetadata

    @field_validator(
        "symbol",
        "taxonomy",
        "taxonomy_version",
        "industry_code",
        "industry_name",
        "source_document_reference",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: Any, info: ValidationInfo) -> Any:
        if not isinstance(value, str):
            return value
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{info.field_name} must not be blank")
        return stripped

    @field_validator("published_at")
    @classmethod
    def normalize_published_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("published_at must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_effective_interval_and_pit(self) -> Self:
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be later than effective_from")
        event_date = self.pit.event_time.astimezone(_SHANGHAI).date()
        if event_date != self.effective_from:
            raise ValueError(
                "pit.event_time Shanghai date must equal effective_from"
            )
        if (
            self.pit.available_at is not None
            and self.published_at > self.pit.available_at
        ):
            raise ValueError("published_at cannot be later than pit.available_at")
        return self

    @property
    def primary_key(self) -> tuple[str, str, str, int, date]:
        return (
            self.symbol,
            self.taxonomy,
            self.taxonomy_version,
            self.level,
            self.effective_from,
        )

    def is_effective_on(self, as_of_date: date) -> bool:
        return self.effective_from <= as_of_date and (
            self.effective_to is None or as_of_date < self.effective_to
        )


def validate_industry_membership_history(
    records: Iterable[IndustryMembershipRecord],
) -> QualityReport:
    """Validate immutable membership evidence without choosing a revision."""

    materialized = tuple(records)
    issues: list[QualityIssue] = []
    if not materialized:
        issues.append(
            _issue(
                "EMPTY_DATASET",
                "industry membership history must not be empty",
            )
        )

    by_primary_key: dict[
        tuple[str, str, str, int, date],
        list[IndustryMembershipRecord],
    ] = defaultdict(list)
    histories: dict[
        tuple[str, str, str, int],
        list[IndustryMembershipRecord],
    ] = defaultdict(list)
    providers_by_taxonomy: dict[tuple[str, str], set[str]] = defaultdict(set)

    for record in materialized:
        by_primary_key[record.primary_key].append(record)
        histories[
            (
                record.symbol,
                record.taxonomy,
                record.taxonomy_version,
                record.level,
            )
        ].append(record)
        providers_by_taxonomy[(record.taxonomy, record.taxonomy_version)].add(
            record.pit.provider
        )

    for primary_key in sorted(by_primary_key, key=_primary_key_sort_key):
        revisions = by_primary_key[primary_key]
        if len(revisions) <= 1:
            continue
        record_key = _primary_key_record_key(primary_key)
        issues.append(
            _issue(
                "DUPLICATE_PRIMARY_KEY",
                "duplicate industry membership primary key",
                *record_key,
            )
        )
        revision_ids = {
            _normalized_optional_text(record.pit.revision_id) for record in revisions
        }
        if len(revision_ids) > 1:
            issues.append(
                _issue(
                    "UNSUPPORTED_MULTIPLE_REVISIONS",
                    "multiple revisions for one membership key are unsupported",
                    *record_key,
                )
            )

    for record in sorted(materialized, key=_record_sort_key):
        record_key = _primary_key_record_key(record.primary_key)
        if record.pit.available_at is None:
            issues.append(
                _issue(
                    "MISSING_AVAILABLE_AT",
                    "industry membership has no availability timestamp",
                    *record_key,
                )
            )
        if not _is_nonblank(record.pit.source_record_id):
            issues.append(
                _issue(
                    "MISSING_SOURCE_RECORD_ID",
                    "industry membership requires a nonblank source_record_id",
                    *record_key,
                )
            )
        if not _is_nonblank(record.pit.revision_id):
            issues.append(
                _issue(
                    "MISSING_REVISION_ID",
                    "industry membership requires a nonblank revision_id",
                    *record_key,
                )
            )
        if (
            record.pit.available_at is not None
            and record.pit.source_updated_at is not None
            and record.pit.source_updated_at > record.pit.available_at
        ):
            issues.append(
                _issue(
                    "SOURCE_UPDATED_AFTER_AVAILABILITY",
                    "source_updated_at cannot be later than available_at",
                    *record_key,
                )
            )

    for history_key in sorted(histories):
        ordered = sorted(histories[history_key], key=_interval_sort_key)
        for index, current in enumerate(ordered):
            for following in ordered[index + 1 :]:
                if (
                    current.effective_to is not None
                    and current.effective_to <= following.effective_from
                ):
                    break
                issues.append(
                    _issue(
                        "OVERLAPPING_EFFECTIVE_INTERVAL",
                        "industry membership has overlapping effective intervals",
                        *_history_record_key(history_key),
                        current.effective_from.isoformat(),
                        following.effective_from.isoformat(),
                    )
                )

    for taxonomy_key in sorted(providers_by_taxonomy):
        providers = tuple(sorted(providers_by_taxonomy[taxonomy_key]))
        if len(providers) > 1:
            issues.append(
                _issue(
                    "MULTIPLE_PRIMARY_PROVIDERS",
                    "one taxonomy/version must have exactly one primary provider",
                    *taxonomy_key,
                    *providers,
                )
            )

    return QualityReport(
        dataset=DatasetName.INDUSTRY_MEMBERSHIP,
        row_count=len(materialized),
        issues=tuple(sorted(issues, key=_issue_sort_key)),
    )


def industry_membership_at(
    records: Iterable[IndustryMembershipRecord],
    taxonomy_nodes: Iterable[IndustryTaxonomyNode],
    decision_time: datetime,
    *,
    taxonomy: str,
    taxonomy_version: str,
    level: int,
    expected_symbols: Iterable[str] | None = None,
) -> tuple[IndustryMembershipRecord, ...]:
    """Return an exact PIT-safe membership projection for one taxonomy level."""

    normalized_decision_time = _require_aware_utc(decision_time)
    normalized_taxonomy = _validate_query_taxonomy(taxonomy)
    normalized_taxonomy_version = _validate_query_taxonomy_version(taxonomy_version)
    normalized_level = _validate_query_level(level)
    normalized_expected_symbols = _materialize_expected_symbols(expected_symbols)

    materialized_records = tuple(records)
    materialized_nodes = tuple(taxonomy_nodes)
    ordered_nodes = tuple(sorted(materialized_nodes, key=_taxonomy_node_sort_key))
    validate_industry_membership_history(materialized_records).raise_for_errors()
    taxonomy_quality = validate_industry_taxonomy(ordered_nodes)
    QualityReport(
        dataset=taxonomy_quality.dataset,
        row_count=taxonomy_quality.row_count,
        issues=tuple(sorted(taxonomy_quality.issues, key=_issue_sort_key)),
    ).raise_for_errors()

    decision_date = normalized_decision_time.astimezone(_SHANGHAI).date()
    expected_set = (
        set(normalized_expected_symbols)
        if normalized_expected_symbols is not None
        else None
    )
    complete_scope = tuple(
        record
        for record in materialized_records
        if record.taxonomy == normalized_taxonomy
        and record.taxonomy_version == normalized_taxonomy_version
        and record.level == normalized_level
    )
    if not complete_scope:
        _raise_query_issues(
            len(materialized_records),
            (
                _issue(
                    "MEMBERSHIP_SCOPE_NOT_FOUND",
                    "requested membership taxonomy/version/level scope is absent",
                    normalized_taxonomy,
                    normalized_taxonomy_version,
                    str(normalized_level),
                ),
            ),
        )
    scoped = tuple(
        record
        for record in complete_scope
        if expected_set is None or record.symbol in expected_set
    )

    effective = tuple(record for record in scoped if record.is_effective_on(decision_date))
    query_issues: list[QualityIssue] = []
    selected: list[IndustryMembershipRecord] = []

    if normalized_expected_symbols is not None:
        effective_by_symbol: dict[str, list[IndustryMembershipRecord]] = defaultdict(list)
        for record in effective:
            effective_by_symbol[record.symbol].append(record)
        for symbol in normalized_expected_symbols:
            candidates = effective_by_symbol.get(symbol, [])
            if not candidates:
                query_issues.append(
                    _issue(
                        "EXPECTED_SYMBOL_MEMBERSHIP_MISSING",
                        "expected symbol has no effective industry membership",
                        symbol,
                        decision_date.isoformat(),
                    )
                )
                continue
            if len(candidates) != 1:
                query_issues.append(
                    _issue(
                        "MULTIPLE_EFFECTIVE_MEMBERSHIPS",
                        "expected symbol has multiple effective memberships",
                        symbol,
                        decision_date.isoformat(),
                    )
                )
                continue
            selected.append(candidates[0])
    else:
        selected.extend(effective)

    if not effective and not query_issues:
        query_issues.append(
            _issue(
                "NO_EFFECTIVE_MEMBERSHIP",
                "requested membership scope has no effective rows",
                normalized_taxonomy,
                normalized_taxonomy_version,
                str(normalized_level),
                decision_date.isoformat(),
            )
        )

    for record in selected:
        if not record.pit.is_available_by(normalized_decision_time):
            query_issues.append(
                _issue(
                    "PIT_RECORD_UNAVAILABLE",
                    "effective industry membership was unavailable at decision time",
                    *_primary_key_record_key(record.primary_key),
                )
            )

    if query_issues:
        _raise_query_issues(len(materialized_records), query_issues)

    taxonomy_issues = _validate_selected_taxonomy_join(
        selected,
        ordered_nodes,
        normalized_decision_time,
        decision_date,
    )
    if taxonomy_issues:
        _raise_query_issues(len(materialized_records), taxonomy_issues)

    return tuple(
        sorted(
            selected,
            key=lambda item: (
                item.symbol,
                item.taxonomy,
                item.taxonomy_version,
                item.level,
            ),
        )
    )


def _validate_selected_taxonomy_join(
    selected: Iterable[IndustryMembershipRecord],
    taxonomy_nodes: tuple[IndustryTaxonomyNode, ...],
    decision_time: datetime,
    decision_date: date,
) -> tuple[QualityIssue, ...]:
    issues: list[QualityIssue] = []
    for record in selected:
        effective_nodes = tuple(
            node
            for node in taxonomy_nodes
            if node.taxonomy == record.taxonomy
            and node.taxonomy_version == record.taxonomy_version
            and node.level == record.level
            and node.industry_code == record.industry_code
            and node.is_effective_on(decision_date)
        )
        record_key = _primary_key_record_key(record.primary_key)
        if not effective_nodes:
            issues.append(
                _issue(
                    "EFFECTIVE_TAXONOMY_NODE_MISSING",
                    "membership has no matching decision-effective taxonomy node",
                    *record_key,
                    record.industry_code,
                )
            )
            continue
        if len(effective_nodes) != 1:
            issues.append(
                _issue(
                    "MULTIPLE_EFFECTIVE_TAXONOMY_NODES",
                    "membership matches multiple decision-effective taxonomy nodes",
                    *record_key,
                    record.industry_code,
                )
            )
            continue

        node = effective_nodes[0]
        if node.industry_name != record.industry_name:
            issues.append(
                _issue(
                    "TAXONOMY_NODE_NAME_MISMATCH",
                    "membership industry name does not exactly match taxonomy node",
                    *record_key,
                    record.industry_code,
                )
            )
        if not node.pit.is_available_by(decision_time):
            issues.append(
                _issue(
                    "PIT_TAXONOMY_NODE_UNAVAILABLE",
                    "matching taxonomy node was unavailable at decision time",
                    *record_key,
                    record.industry_code,
                )
            )
    return tuple(sorted(issues, key=_issue_sort_key))


def _validate_query_taxonomy(value: str) -> str:
    if type(value) is not str:
        raise ValueError("taxonomy must be a string")
    normalized = value.strip()
    if not normalized or _TAXONOMY.fullmatch(normalized) is None:
        raise ValueError("taxonomy must match ^[A-Za-z][A-Za-z0-9_-]*$")
    return normalized


def _validate_query_taxonomy_version(value: str) -> str:
    if type(value) is not str:
        raise ValueError("taxonomy_version must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError("taxonomy_version must not be blank")
    return normalized


def _validate_query_level(value: int) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("level must be a strict positive integer")
    return value


def _materialize_expected_symbols(
    expected_symbols: Iterable[str] | None,
) -> tuple[str, ...] | None:
    if expected_symbols is None:
        return None
    if isinstance(expected_symbols, str):
        raise ValueError("expected_symbols must be an iterable of canonical symbols")
    try:
        materialized = tuple(expected_symbols)
    except TypeError as error:
        raise ValueError(
            "expected_symbols must be an iterable of canonical symbols"
        ) from error
    if any(
        type(symbol) is not str or _CANONICAL_SYMBOL.fullmatch(symbol) is None
        for symbol in materialized
    ):
        raise ValueError("expected_symbols must contain only canonical symbols")
    if len(materialized) != len(set(materialized)):
        raise ValueError("expected_symbols must contain unique symbols")
    return tuple(sorted(materialized))


def _require_aware_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("decision_time must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    return value.astimezone(UTC)


def _raise_query_issues(
    row_count: int,
    issues: Iterable[QualityIssue],
) -> None:
    QualityReport(
        dataset=DatasetName.INDUSTRY_MEMBERSHIP,
        row_count=row_count,
        issues=tuple(sorted(issues, key=_issue_sort_key)),
    ).raise_for_errors()


def _issue(code: str, message: str, *record_key: str) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.ERROR,
        message=message,
        record_key=record_key,
    )


def _issue_sort_key(issue: QualityIssue) -> tuple[str, tuple[str, ...], str]:
    return (issue.code, issue.record_key, issue.message)


def _primary_key_sort_key(
    primary_key: tuple[str, str, str, int, date],
) -> tuple[str, str, str, int, date]:
    return primary_key


def _primary_key_record_key(
    primary_key: tuple[str, str, str, int, date],
) -> tuple[str, ...]:
    symbol, taxonomy, taxonomy_version, level, effective_from = primary_key
    return (
        symbol,
        taxonomy,
        taxonomy_version,
        str(level),
        effective_from.isoformat(),
    )


def _history_record_key(
    history_key: tuple[str, str, str, int],
) -> tuple[str, ...]:
    symbol, taxonomy, taxonomy_version, level = history_key
    return (symbol, taxonomy, taxonomy_version, str(level))


def _record_sort_key(
    record: IndustryMembershipRecord,
) -> tuple[str, str, str, int, date, str, str, str]:
    return (
        record.symbol,
        record.taxonomy,
        record.taxonomy_version,
        record.level,
        record.effective_from,
        record.pit.provider,
        record.pit.source_record_id or "",
        record.pit.revision_id or "",
    )


def _interval_sort_key(
    record: IndustryMembershipRecord,
) -> tuple[date, date, str, str, str]:
    return (
        record.effective_from,
        record.effective_to or date.max,
        record.industry_code,
        record.pit.provider,
        record.pit.revision_id or "",
    )


def _taxonomy_node_sort_key(
    node: IndustryTaxonomyNode,
) -> tuple[str, str, str, date, int, str, str, date, str, str, str]:
    return (
        node.taxonomy,
        node.taxonomy_version,
        node.industry_code,
        node.effective_from,
        node.level,
        node.industry_name,
        node.parent_industry_code or "",
        node.effective_to or date.max,
        node.pit.provider,
        node.pit.source_record_id or "",
        node.pit.revision_id or "",
    )


def _normalized_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip()


def _is_nonblank(value: str | None) -> bool:
    return value is not None and bool(value.strip())


__all__ = [
    "INDUSTRY_MEMBERSHIP_EVIDENCE_KIND",
    "INDUSTRY_MEMBERSHIP_SCHEMA_VERSION",
    "IndustryMembershipRecord",
    "industry_membership_at",
    "validate_industry_membership_history",
]
