from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pydantic
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.industry_taxonomy import (
    IndustryTaxonomyNode,
    industry_taxonomy_at,
    validate_industry_taxonomy,
)
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus


def _node(**overrides: Any) -> IndustryTaxonomyNode:
    available = datetime(2019, 12, 31, tzinfo=UTC)
    effective_from = overrides.get("effective_from", date(2020, 1, 1))
    pit = overrides.get(
        "pit",
        PITMetadata(
            event_time=datetime.combine(effective_from, datetime.min.time(), tzinfo=UTC),
            available_at=available,
            observed_at=available,
            ingested_at=available + timedelta(minutes=1),
            provider="licensed_taxonomy",
            ingestion_run_id="taxonomy-run",
        ),
    )
    values: dict[str, Any] = {
        "taxonomy": "CITIC",
        "taxonomy_version": "2020",
        "level": 1,
        "industry_code": "10",
        "industry_name": "金融",
        "parent_industry_code": None,
        "effective_from": effective_from,
        "effective_to": None,
        "pit": pit,
    }
    values.update(overrides)
    return IndustryTaxonomyNode(**values)


def test_taxonomy_validates_parent_and_returns_sorted_pit_projection() -> None:
    parent = _node()
    child = _node(
        level=2,
        industry_code="1010",
        industry_name="银行",
        parent_industry_code="10",
    )

    report = validate_industry_taxonomy((child, parent))
    result = industry_taxonomy_at(
        (child, parent),
        datetime(2021, 1, 1, tzinfo=UTC),
        taxonomy="CITIC",
        taxonomy_version="2020",
    )

    assert report.status is QualityStatus.GREEN
    assert result == (parent, child)


def test_taxonomy_rejects_empty_duplicate_overlap_and_missing_parent() -> None:
    assert validate_industry_taxonomy(()).status is QualityStatus.RED
    duplicate = _node()
    overlap = _node(effective_from=date(2021, 1, 1))
    orphan = _node(
        level=2,
        industry_code="9999",
        industry_name="孤儿节点",
        parent_industry_code="missing",
    )

    report = validate_industry_taxonomy((duplicate, duplicate, overlap, orphan))

    assert report.status is QualityStatus.RED
    assert {
        "DUPLICATE_PRIMARY_KEY",
        "OVERLAPPING_EFFECTIVE_INTERVAL",
        "MISSING_EFFECTIVE_PARENT",
    }.issubset({issue.code for issue in report.issues})


def test_taxonomy_missing_or_late_availability_fails_closed() -> None:
    late_time = datetime(2021, 1, 2, tzinfo=UTC)
    late = _node(
        pit=PITMetadata(
            event_time=datetime(2020, 1, 1, tzinfo=UTC),
            available_at=late_time,
            observed_at=late_time,
            ingested_at=late_time + timedelta(minutes=1),
            provider="licensed_taxonomy",
            ingestion_run_id="taxonomy-late",
        )
    )

    with pytest.raises(DataQualityError, match="PIT_RECORD_UNAVAILABLE"):
        industry_taxonomy_at(
            (late,),
            datetime(2021, 1, 1, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2020",
        )

    missing = late.pit.model_copy(update={"available_at": None})
    report = validate_industry_taxonomy((_node(pit=missing),))
    assert {issue.code for issue in report.issues} == {"MISSING_AVAILABLE_AT"}


def test_taxonomy_rejects_misaligned_event_date_and_late_source_update() -> None:
    node = _node()

    with pytest.raises(pydantic.ValidationError, match="Shanghai date"):
        _node(
            pit=node.pit.model_copy(
                update={"event_time": datetime(2019, 12, 31, 15, 59, tzinfo=UTC)}
            )
        )
    with pytest.raises(pydantic.ValidationError, match="source_updated_at"):
        _node(
            pit=node.pit.model_copy(
                update={"source_updated_at": datetime(2020, 1, 2, tzinfo=UTC)}
            )
        )


def test_taxonomy_validator_catches_unvalidated_pit_inconsistency() -> None:
    node = _node()
    wrong_event = node.model_copy(
        update={
            "pit": node.pit.model_copy(
                update={"event_time": datetime(2019, 12, 31, 15, 59, tzinfo=UTC)}
            )
        }
    )
    late_update = node.model_copy(
        update={
            "pit": node.pit.model_copy(
                update={"source_updated_at": datetime(2020, 1, 2, tzinfo=UTC)}
            )
        }
    )

    wrong_event_report = validate_industry_taxonomy((wrong_event,))
    late_update_report = validate_industry_taxonomy((late_update,))

    assert {issue.code for issue in wrong_event_report.issues} == {
        "EVENT_TIME_EFFECTIVE_DATE_MISMATCH"
    }
    assert {issue.code for issue in late_update_report.issues} == {
        "SOURCE_UPDATED_AFTER_AVAILABILITY"
    }


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"effective_to": date(2020, 1, 1)}, "later than effective_from"),
        ({"parent_industry_code": "10"}, "level-one"),
        ({"level": 2, "parent_industry_code": None}, "require a parent"),
        (
            {"level": 2, "industry_code": "10", "parent_industry_code": "10"},
            "own parent",
        ),
    ],
)
def test_taxonomy_node_rejects_invalid_tree_shape(
    overrides: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(pydantic.ValidationError, match=message):
        _node(**overrides)


def test_taxonomy_query_requires_aware_time_and_fails_for_unknown_version() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        industry_taxonomy_at(
            (_node(),),
            datetime(2021, 1, 1),
            taxonomy="CITIC",
            taxonomy_version="2020",
        )

    shanghai = timezone(timedelta(hours=8))
    with pytest.raises(DataQualityError, match="TAXONOMY_VERSION_NOT_FOUND"):
        industry_taxonomy_at(
            (_node(),),
            datetime(2021, 1, 1, 8, 30, tzinfo=shanghai),
            taxonomy="OTHER",
            taxonomy_version="2020",
        )
