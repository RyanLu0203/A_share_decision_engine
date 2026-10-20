from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime
from itertools import pairwise
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")


class IndustryTaxonomyNode(BaseModel):
    """One effective-dated node in a versioned industry classification tree."""

    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)

    schema_version: Literal["industry_taxonomy.v1"] = "industry_taxonomy.v1"
    taxonomy: Annotated[str, Field(min_length=1, pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")]
    taxonomy_version: Annotated[str, Field(min_length=1)]
    level: Annotated[StrictInt, Field(gt=0)]
    industry_code: Annotated[str, Field(min_length=1)]
    industry_name: Annotated[str, Field(min_length=1)]
    parent_industry_code: str | None = None
    effective_from: date
    effective_to: date | None = None
    pit: PITMetadata

    @field_validator(
        "taxonomy_version",
        "industry_code",
        "industry_name",
        "parent_industry_code",
    )
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("taxonomy text fields must not be blank")
        return stripped

    @model_validator(mode="after")
    def validate_tree_shape(self) -> Self:
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be later than effective_from")
        event_date = self.pit.event_time.astimezone(_SHANGHAI).date()
        if event_date != self.effective_from:
            raise ValueError(
                "pit.event_time Shanghai date must equal effective_from"
            )
        if (
            self.pit.available_at is not None
            and self.pit.source_updated_at is not None
            and self.pit.source_updated_at > self.pit.available_at
        ):
            raise ValueError("source_updated_at cannot be later than available_at")
        if self.level == 1 and self.parent_industry_code is not None:
            raise ValueError("level-one taxonomy nodes must not define a parent")
        if self.level > 1 and self.parent_industry_code is None:
            raise ValueError("non-root taxonomy nodes require a parent")
        if self.parent_industry_code == self.industry_code:
            raise ValueError("taxonomy node cannot be its own parent")
        return self

    @property
    def primary_key(self) -> tuple[str, str, str, date]:
        return (
            self.taxonomy,
            self.taxonomy_version,
            self.industry_code,
            self.effective_from,
        )

    def is_effective_on(self, as_of_date: date) -> bool:
        return self.effective_from <= as_of_date and (
            self.effective_to is None or as_of_date < self.effective_to
        )


def validate_industry_taxonomy(
    nodes: Iterable[IndustryTaxonomyNode],
) -> QualityReport:
    """Validate a taxonomy tree without inferring any security memberships."""

    materialized = tuple(nodes)
    issues: list[QualityIssue] = []
    if not materialized:
        issues.append(_issue("EMPTY_DATASET", "industry taxonomy must not be empty"))

    seen: set[tuple[str, str, str, date]] = set()
    histories: dict[tuple[str, str, str], list[IndustryTaxonomyNode]] = defaultdict(list)
    for node in materialized:
        if node.primary_key in seen:
            issues.append(
                _issue(
                    "DUPLICATE_PRIMARY_KEY",
                    "duplicate industry taxonomy node",
                    *map(str, node.primary_key),
                )
            )
        seen.add(node.primary_key)
        histories[(node.taxonomy, node.taxonomy_version, node.industry_code)].append(node)
        if node.pit.available_at is None:
            issues.append(
                _issue(
                    "MISSING_AVAILABLE_AT",
                    "industry taxonomy node has no availability timestamp",
                    node.taxonomy,
                    node.taxonomy_version,
                    node.industry_code,
                )
            )
        event_date = node.pit.event_time.astimezone(_SHANGHAI).date()
        if event_date != node.effective_from:
            issues.append(
                _issue(
                    "EVENT_TIME_EFFECTIVE_DATE_MISMATCH",
                    "taxonomy event_time Shanghai date must equal effective_from",
                    node.taxonomy,
                    node.taxonomy_version,
                    node.industry_code,
                    node.effective_from.isoformat(),
                )
            )
        if (
            node.pit.available_at is not None
            and node.pit.source_updated_at is not None
            and node.pit.source_updated_at > node.pit.available_at
        ):
            issues.append(
                _issue(
                    "SOURCE_UPDATED_AFTER_AVAILABILITY",
                    "source_updated_at cannot be later than available_at",
                    node.taxonomy,
                    node.taxonomy_version,
                    node.industry_code,
                    node.effective_from.isoformat(),
                )
            )

    for key, history in histories.items():
        ordered = sorted(history, key=lambda item: item.effective_from)
        for current, following in pairwise(ordered):
            if current.effective_to is None or following.effective_from < current.effective_to:
                issues.append(
                    _issue(
                        "OVERLAPPING_EFFECTIVE_INTERVAL",
                        "industry taxonomy node has overlapping effective intervals",
                        *key,
                    )
                )

    for node in materialized:
        if node.parent_industry_code is None:
            continue
        parent_history = histories.get(
            (node.taxonomy, node.taxonomy_version, node.parent_industry_code),
            (),
        )
        valid_parent = any(_parent_covers_child(parent, node) for parent in parent_history)
        if not valid_parent:
            issues.append(
                _issue(
                    "MISSING_EFFECTIVE_PARENT",
                    "no level-adjacent parent is effective when the child begins",
                    node.taxonomy,
                    node.taxonomy_version,
                    node.industry_code,
                )
            )

    return QualityReport(
        dataset=DatasetName.INDUSTRY_TAXONOMY,
        row_count=len(materialized),
        issues=tuple(issues),
    )


def industry_taxonomy_at(
    nodes: Iterable[IndustryTaxonomyNode],
    decision_time: datetime,
    *,
    taxonomy: str,
    taxonomy_version: str,
) -> tuple[IndustryTaxonomyNode, ...]:
    """Return one PIT-safe effective taxonomy projection at decision time."""

    if decision_time.tzinfo is None or decision_time.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    normalized = decision_time.astimezone(UTC)
    as_of_date = decision_time.astimezone(_SHANGHAI).date()
    materialized = tuple(nodes)
    validate_industry_taxonomy(materialized).raise_for_errors()

    version_nodes = tuple(
        node
        for node in materialized
        if node.taxonomy == taxonomy and node.taxonomy_version == taxonomy_version
    )
    if not version_nodes:
        QualityReport(
            dataset=DatasetName.INDUSTRY_TAXONOMY,
            row_count=len(materialized),
            issues=(
                _issue(
                    "TAXONOMY_VERSION_NOT_FOUND",
                    "requested taxonomy/version is absent from the accepted dataset",
                    taxonomy,
                    taxonomy_version,
                ),
            ),
        ).raise_for_errors()

    selected = tuple(node for node in version_nodes if node.is_effective_on(as_of_date))
    unavailable = tuple(node for node in selected if not node.pit.is_available_by(normalized))
    if unavailable:
        QualityReport(
            dataset=DatasetName.INDUSTRY_TAXONOMY,
            row_count=len(materialized),
            issues=tuple(
                _issue(
                    "PIT_RECORD_UNAVAILABLE",
                    "effective taxonomy node was unavailable at decision time",
                    node.taxonomy,
                    node.taxonomy_version,
                    node.industry_code,
                )
                for node in unavailable
            ),
        ).raise_for_errors()
    return tuple(sorted(selected, key=lambda item: (item.level, item.industry_code)))


def _issue(code: str, message: str, *record_key: str) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.ERROR,
        message=message,
        record_key=record_key,
    )


def _parent_covers_child(
    parent: IndustryTaxonomyNode,
    child: IndustryTaxonomyNode,
) -> bool:
    if parent.level != child.level - 1 or not parent.is_effective_on(child.effective_from):
        return False
    if child.effective_to is None:
        return parent.effective_to is None
    return parent.effective_to is None or child.effective_to <= parent.effective_to


__all__ = [
    "IndustryTaxonomyNode",
    "industry_taxonomy_at",
    "validate_industry_taxonomy",
]
