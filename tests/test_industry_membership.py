from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pydantic
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.industry_membership import (
    INDUSTRY_MEMBERSHIP_EVIDENCE_KIND,
    INDUSTRY_MEMBERSHIP_SCHEMA_VERSION,
    IndustryMembershipRecord,
    industry_membership_at,
    validate_industry_membership_history,
)
from ashare_decision_engine.data.industry_taxonomy import IndustryTaxonomyNode
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus


class _OneShotIterable[T]:
    """Iterable that makes accidental second-pass consumption observable."""

    def __init__(self, values: Iterable[T]) -> None:
        self._values = tuple(values)
        self.iteration_count = 0

    def __iter__(self) -> Iterator[T]:
        self.iteration_count += 1
        if self.iteration_count > 1:
            raise AssertionError("one-shot iterable was consumed more than once")
        yield from self._values


def _pit(
    *,
    effective_from: date = date(2024, 1, 1),
    available_at: datetime | None = datetime(2023, 12, 31, 8, tzinfo=UTC),
    observed_at: datetime | None = None,
    ingested_at: datetime | None = None,
    provider: str = "licensed_taxonomy",
    source_record_id: str | None = "citic-600000-2024",
    source_updated_at: datetime | None = datetime(2023, 12, 31, 7, tzinfo=UTC),
    revision_id: str | None = "revision-1",
) -> PITMetadata:
    # 16:00 UTC is midnight on effective_from in Asia/Shanghai. This makes the
    # intended market-date boundary explicit instead of relying on UTC dates.
    event_time = datetime.combine(
        effective_from - timedelta(days=1),
        datetime.min.time(),
        tzinfo=UTC,
    ) + timedelta(hours=16)
    observed = observed_at or available_at or event_time
    ingested = ingested_at or observed + timedelta(minutes=1)
    return PITMetadata(
        event_time=event_time,
        available_at=available_at,
        observed_at=observed,
        ingested_at=ingested,
        provider=provider,
        source_record_id=source_record_id,
        source_updated_at=source_updated_at,
        revision_id=revision_id,
        ingestion_run_id="run-industry-membership",
    )


def _record_values(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "taxonomy": "CITIC",
        "taxonomy_version": "2024",
        "level": 1,
        "industry_code": "10",
        "industry_name": "银行",
        "effective_from": date(2024, 1, 1),
        "effective_to": None,
        "published_at": datetime(2023, 12, 31, 7, tzinfo=UTC),
        "source_document_reference": "licensed://citic/2024/600000",
        "evidence_kind": INDUSTRY_MEMBERSHIP_EVIDENCE_KIND,
        "pit": _pit(),
    }
    values.update(overrides)
    return values


def _record(**overrides: Any) -> IndustryMembershipRecord:
    return IndustryMembershipRecord(**_record_values(**overrides))


def _node(
    *,
    taxonomy: str = "CITIC",
    taxonomy_version: str = "2024",
    level: int = 1,
    industry_code: str = "10",
    industry_name: str = "银行",
    effective_from: date = date(2020, 1, 1),
    effective_to: date | None = None,
    available_at: datetime | None = datetime(2019, 12, 31, 8, tzinfo=UTC),
) -> IndustryTaxonomyNode:
    return IndustryTaxonomyNode(
        taxonomy=taxonomy,
        taxonomy_version=taxonomy_version,
        level=level,
        industry_code=industry_code,
        industry_name=industry_name,
        parent_industry_code=None,
        effective_from=effective_from,
        effective_to=effective_to,
        pit=PITMetadata(
            event_time=datetime(2020, 1, 1, tzinfo=UTC),
            available_at=available_at,
            observed_at=available_at or datetime(2020, 1, 1, tzinfo=UTC),
            ingested_at=(available_at or datetime(2020, 1, 1, tzinfo=UTC))
            + timedelta(minutes=1),
            provider="licensed_taxonomy",
            source_record_id=f"node-{taxonomy}-{taxonomy_version}-{industry_code}",
            revision_id="node-revision-1",
            ingestion_run_id="run-industry-taxonomy",
        ),
    )


def _issue_codes(error: DataQualityError) -> set[str]:
    return {issue.code for issue in error.report.issues}


def test_contract_constants_and_primary_key_are_versioned() -> None:
    record = _record()

    assert INDUSTRY_MEMBERSHIP_SCHEMA_VERSION == "industry_membership_history.v1"
    assert INDUSTRY_MEMBERSHIP_EVIDENCE_KIND == "historical_effective_interval"
    assert record.schema_version == INDUSTRY_MEMBERSHIP_SCHEMA_VERSION
    assert record.evidence_kind == INDUSTRY_MEMBERSHIP_EVIDENCE_KIND
    assert record.primary_key == (
        "600000.SH",
        "CITIC",
        "2024",
        1,
        date(2024, 1, 1),
    )


def test_record_is_frozen_strict_and_forbids_extra_fields() -> None:
    record = _record()

    with pytest.raises(pydantic.ValidationError):
        record.industry_name = "changed"
    with pytest.raises(pydantic.ValidationError):
        _record(unexpected=True)
    with pytest.raises(pydantic.ValidationError):
        _record(level="1")


def test_evidence_kind_is_required_and_literal() -> None:
    missing = _record_values()
    missing.pop("evidence_kind")

    with pytest.raises(pydantic.ValidationError):
        IndustryMembershipRecord(**missing)
    with pytest.raises(pydantic.ValidationError):
        _record(evidence_kind="current_snapshot")


def test_record_trims_text_then_requires_canonical_symbol_and_taxonomy() -> None:
    record = _record(
        symbol=" 600000.SH ",
        taxonomy=" CITIC ",
        taxonomy_version=" 2024 ",
        industry_code=" 10 ",
        industry_name=" 银行 ",
        source_document_reference=" licensed://citic/2024/600000 ",
    )

    assert record.symbol == "600000.SH"
    assert record.taxonomy == "CITIC"
    assert record.taxonomy_version == "2024"
    assert record.industry_code == "10"
    assert record.industry_name == "银行"
    assert record.source_document_reference == "licensed://citic/2024/600000"

    for invalid_symbol in ("600000.sh", "60000.SH"):
        with pytest.raises(pydantic.ValidationError):
            _record(symbol=invalid_symbol)
    with pytest.raises(pydantic.ValidationError):
        _record(taxonomy="not valid")
    with pytest.raises(pydantic.ValidationError):
        _record(industry_name="   ")


def test_record_validates_interval_shanghai_event_date_and_publication_order() -> None:
    shanghai_midnight = datetime(2024, 1, 1, tzinfo=timezone(timedelta(hours=8)))
    record = _record(
        published_at=datetime(2023, 12, 31, 15, tzinfo=timezone(timedelta(hours=8))),
        pit=_pit(),
    )

    assert record.pit.event_time == shanghai_midnight.astimezone(UTC)
    assert record.published_at == datetime(2023, 12, 31, 7, tzinfo=UTC)

    with pytest.raises(pydantic.ValidationError):
        _record(effective_to=date(2024, 1, 1))
    with pytest.raises(pydantic.ValidationError):
        _record(
            pit=_pit().model_copy(
                update={"event_time": datetime(2023, 12, 31, 15, 59, tzinfo=UTC)}
            )
        )
    with pytest.raises(pydantic.ValidationError):
        _record(published_at=datetime(2023, 12, 31, 9, tzinfo=UTC))
    with pytest.raises(pydantic.ValidationError):
        _record(published_at=datetime(2023, 12, 31, 7))


def test_valid_history_is_green_and_taxonomy_versions_do_not_collide() -> None:
    version_2024 = _record()
    version_2025 = _record(
        taxonomy_version="2025",
        source_document_reference="licensed://citic/2025/600000",
        pit=_pit(
            source_record_id="citic-600000-2025",
            revision_id="revision-2025",
        ),
    )

    report = validate_industry_membership_history((version_2025, version_2024))

    assert report.status is QualityStatus.GREEN
    assert report.row_count == 2


@pytest.mark.parametrize(
    ("records", "expected_code"),
    [
        (lambda: (), "EMPTY_DATASET"),
        (lambda: (_record(), _record()), "DUPLICATE_PRIMARY_KEY"),
        (
            lambda: (
                _record(effective_to=date(2024, 7, 1)),
                _record(
                    effective_from=date(2024, 6, 1),
                    pit=_pit(
                        effective_from=date(2024, 6, 1),
                        source_record_id="citic-600000-2024-06",
                        revision_id="revision-2",
                    ),
                ),
            ),
            "OVERLAPPING_EFFECTIVE_INTERVAL",
        ),
        (
            lambda: (
                _record(
                    pit=_pit(
                        available_at=None,
                        source_updated_at=None,
                    )
                ),
            ),
            "MISSING_AVAILABLE_AT",
        ),
        (
            lambda: (_record(pit=_pit(source_record_id=None)),),
            "MISSING_SOURCE_RECORD_ID",
        ),
        (
            lambda: (_record(pit=_pit(revision_id=None)),),
            "MISSING_REVISION_ID",
        ),
        (
            lambda: (
                _record(
                    pit=_pit(
                        source_updated_at=datetime(2023, 12, 31, 9, tzinfo=UTC),
                    )
                ),
            ),
            "SOURCE_UPDATED_AFTER_AVAILABILITY",
        ),
        (
            lambda: (
                _record(),
                _record(
                    symbol="000001.SZ",
                    source_document_reference="licensed://other/2024/000001",
                    pit=_pit(
                        provider="other_taxonomy",
                        source_record_id="other-000001-2024",
                        revision_id="other-revision-1",
                    ),
                ),
            ),
            "MULTIPLE_PRIMARY_PROVIDERS",
        ),
    ],
)
def test_history_quality_failures_are_red_with_machine_codes(
    records: Any,
    expected_code: str,
) -> None:
    report = validate_industry_membership_history(records())

    assert report.status is QualityStatus.RED
    assert expected_code in {issue.code for issue in report.issues}


def test_multiple_revisions_of_one_natural_key_fail_explicitly() -> None:
    first = _record()
    revised = _record(
        industry_name="银行业",
        pit=_pit(revision_id="revision-2"),
    )

    report = validate_industry_membership_history((first, revised))

    assert report.status is QualityStatus.RED
    assert "UNSUPPORTED_MULTIPLE_REVISIONS" in {issue.code for issue in report.issues}


def test_half_open_transition_selects_new_membership_at_boundary() -> None:
    old = _record(effective_to=date(2024, 6, 1))
    new = _record(
        industry_code="20",
        industry_name="非银金融",
        effective_from=date(2024, 6, 1),
        published_at=datetime(2024, 5, 31, 7, tzinfo=UTC),
        source_document_reference="licensed://citic/2024/600000-20",
        pit=_pit(
            effective_from=date(2024, 6, 1),
            available_at=datetime(2024, 5, 31, 8, tzinfo=UTC),
            source_record_id="citic-600000-2024-20",
            source_updated_at=datetime(2024, 5, 31, 7, tzinfo=UTC),
            revision_id="revision-2",
        ),
    )
    nodes = (
        _node(industry_code="10", industry_name="银行"),
        _node(industry_code="20", industry_name="非银金融"),
    )

    before = industry_membership_at(
        (new, old),
        nodes,
        datetime(2024, 5, 31, 15, 30, tzinfo=UTC),
        taxonomy="CITIC",
        taxonomy_version="2024",
        level=1,
        expected_symbols=("600000.SH",),
    )
    boundary = industry_membership_at(
        (old, new),
        nodes,
        datetime(2024, 5, 31, 16, 30, tzinfo=UTC),
        taxonomy="CITIC",
        taxonomy_version="2024",
        level=1,
        expected_symbols=("600000.SH",),
    )

    assert before == (old,)
    assert boundary == (new,)


def test_decision_date_uses_shanghai_timezone_and_rejects_naive_time() -> None:
    january_first = _record(effective_to=date(2024, 1, 2))
    january_second = _record(
        effective_from=date(2024, 1, 2),
        published_at=datetime(2024, 1, 1, 7, tzinfo=UTC),
        source_document_reference="licensed://citic/2024/600000-jan-2",
        pit=_pit(
            effective_from=date(2024, 1, 2),
            available_at=datetime(2024, 1, 1, 8, tzinfo=UTC),
            source_record_id="citic-600000-2024-jan-2",
            source_updated_at=datetime(2024, 1, 1, 7, tzinfo=UTC),
            revision_id="revision-2",
        ),
    )

    result = industry_membership_at(
        (january_first, january_second),
        (_node(),),
        datetime(2024, 1, 1, 16, 30, tzinfo=UTC),
        taxonomy="CITIC",
        taxonomy_version="2024",
        level=1,
        expected_symbols=("600000.SH",),
    )

    assert result == (january_second,)
    with pytest.raises(ValueError):
        industry_membership_at(
            (january_first, january_second),
            (_node(),),
            datetime(2024, 1, 2, 8, 30),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=1,
            expected_symbols=("600000.SH",),
        )


def test_future_current_membership_is_not_backfilled_into_history() -> None:
    current = _record(
        effective_from=date(2026, 1, 1),
        published_at=datetime(2025, 12, 31, 7, tzinfo=UTC),
        pit=_pit(
            effective_from=date(2026, 1, 1),
            available_at=datetime(2025, 12, 31, 8, tzinfo=UTC),
            source_record_id="citic-600000-2026",
            source_updated_at=datetime(2025, 12, 31, 7, tzinfo=UTC),
            revision_id="revision-2026",
        ),
    )

    with pytest.raises(DataQualityError) as error:
        industry_membership_at(
            (current,),
            (_node(),),
            datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=1,
            expected_symbols=("600000.SH",),
        )

    assert error.value.report.status is QualityStatus.RED
    assert _issue_codes(error.value) & {
        "NO_EFFECTIVE_MEMBERSHIP",
        "EXPECTED_SYMBOL_MEMBERSHIP_MISSING",
    }


def test_newly_effective_unavailable_membership_never_falls_back() -> None:
    old = _record(effective_to=date(2024, 6, 1))
    unavailable = _record(
        industry_code="20",
        industry_name="非银金融",
        effective_from=date(2024, 6, 1),
        published_at=datetime(2024, 5, 31, 7, tzinfo=UTC),
        source_document_reference="licensed://citic/2024/600000-20",
        pit=_pit(
            effective_from=date(2024, 6, 1),
            available_at=datetime(2024, 6, 1, 1, tzinfo=UTC),
            observed_at=datetime(2024, 6, 1, 1, tzinfo=UTC),
            source_record_id="citic-600000-2024-20",
            source_updated_at=datetime(2024, 5, 31, 7, tzinfo=UTC),
            revision_id="revision-2",
        ),
    )

    with pytest.raises(DataQualityError) as error:
        industry_membership_at(
            (old, unavailable),
            (
                _node(industry_code="10", industry_name="银行"),
                _node(industry_code="20", industry_name="非银金融"),
            ),
            datetime(2024, 5, 31, 16, 30, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=1,
            expected_symbols=("600000.SH",),
        )

    assert "PIT_RECORD_UNAVAILABLE" in _issue_codes(error.value)


@pytest.mark.parametrize(
    ("membership_overrides", "node", "expected_code"),
    [
        ({}, _node(industry_code="20", industry_name="银行"), "EFFECTIVE_TAXONOMY_NODE_MISSING"),
        ({}, _node(industry_name="银行业"), "TAXONOMY_NODE_NAME_MISMATCH"),
        ({}, _node(taxonomy_version="2025"), "EFFECTIVE_TAXONOMY_NODE_MISSING"),
        ({"level": 2}, _node(), "EFFECTIVE_TAXONOMY_NODE_MISSING"),
    ],
)
def test_membership_requires_exact_effective_taxonomy_node(
    membership_overrides: dict[str, Any],
    node: IndustryTaxonomyNode,
    expected_code: str,
) -> None:
    membership = _record(**membership_overrides)

    with pytest.raises(DataQualityError) as error:
        industry_membership_at(
            (membership,),
            (node,),
            datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=membership.level,
            expected_symbols=("600000.SH",),
        )

    assert error.value.report.status is QualityStatus.RED
    assert expected_code in _issue_codes(error.value)


def test_membership_rejects_taxonomy_node_unavailable_at_decision_time() -> None:
    late_node = _node(available_at=datetime(2024, 1, 3, tzinfo=UTC))

    with pytest.raises(DataQualityError) as error:
        industry_membership_at(
            (_record(),),
            (late_node,),
            datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=1,
            expected_symbols=("600000.SH",),
        )

    assert "PIT_TAXONOMY_NODE_UNAVAILABLE" in _issue_codes(error.value)


def test_future_taxonomy_source_update_cannot_validate_membership_query() -> None:
    node = _node()
    future_updated_node = node.model_copy(
        update={
            "pit": node.pit.model_copy(
                update={"source_updated_at": datetime(2024, 1, 3, tzinfo=UTC)}
            )
        }
    )

    with pytest.raises(DataQualityError) as error:
        industry_membership_at(
            (_record(),),
            (future_updated_node,),
            datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=1,
            expected_symbols=("600000.SH",),
        )

    assert "SOURCE_UPDATED_AFTER_AVAILABILITY" in _issue_codes(error.value)


def test_invalid_taxonomy_issue_order_is_independent_of_node_input_order() -> None:
    first = _node(
        industry_code="20",
        industry_name="非银金融",
        available_at=None,
    )
    second = _node(
        industry_code="10",
        industry_name="银行",
        available_at=None,
    )

    def query(nodes: tuple[IndustryTaxonomyNode, ...]) -> DataQualityError:
        with pytest.raises(DataQualityError) as error:
            industry_membership_at(
                (_record(),),
                nodes,
                datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
                taxonomy="CITIC",
                taxonomy_version="2024",
                level=1,
                expected_symbols=("600000.SH",),
            )
        return error.value

    forward = query((first, second))
    reversed_order = query((second, first))

    assert tuple(
        (issue.code, issue.record_key, issue.message)
        for issue in forward.report.issues
    ) == tuple(
        (issue.code, issue.record_key, issue.message)
        for issue in reversed_order.report.issues
    )


def test_expected_symbols_filter_extra_records_and_require_complete_coverage() -> None:
    expected = _record()
    extra = _record(
        symbol="000001.SZ",
        source_document_reference="licensed://citic/2024/000001",
        pit=_pit(
            source_record_id="citic-000001-2024",
            revision_id="revision-000001",
        ),
    )

    selected = industry_membership_at(
        (extra, expected),
        (_node(),),
        datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
        taxonomy="CITIC",
        taxonomy_version="2024",
        level=1,
        expected_symbols=("600000.SH",),
    )

    assert selected == (expected,)
    with pytest.raises(DataQualityError) as error:
        industry_membership_at(
            (expected,),
            (_node(),),
            datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=1,
            expected_symbols=("600000.SH", "000001.SZ"),
        )
    assert "EXPECTED_SYMBOL_MEMBERSHIP_MISSING" in _issue_codes(error.value)


def test_all_expected_symbols_absent_is_coverage_failure_not_missing_scope() -> None:
    with pytest.raises(DataQualityError) as error:
        industry_membership_at(
            (_record(),),
            (_node(),),
            datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=1,
            expected_symbols=("000001.SZ",),
        )

    assert "EXPECTED_SYMBOL_MEMBERSHIP_MISSING" in _issue_codes(error.value)
    assert "MEMBERSHIP_SCOPE_NOT_FOUND" not in _issue_codes(error.value)


@pytest.mark.parametrize(
    "expected_symbols",
    [
        "600000.SH",
        ("600000.SH", "600000.SH"),
        ("600000.sh",),
        (" 600000.SH",),
        ("not-a-symbol",),
    ],
)
def test_expected_symbol_scope_rejects_bare_duplicate_or_noncanonical_values(
    expected_symbols: Any,
) -> None:
    with pytest.raises(ValueError):
        industry_membership_at(
            (_record(),),
            (_node(),),
            datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=1,
            expected_symbols=expected_symbols,
        )


def test_taxonomy_nodes_alone_never_generate_security_membership() -> None:
    with pytest.raises(DataQualityError) as error:
        industry_membership_at(
            (),
            (_node(),),
            datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
            taxonomy="CITIC",
            taxonomy_version="2024",
            level=1,
            expected_symbols=("600000.SH",),
        )

    assert "EMPTY_DATASET" in _issue_codes(error.value)


def test_query_materializes_all_iterables_once_and_returns_stable_symbol_order() -> None:
    sse = _record()
    szse = _record(
        symbol="000001.SZ",
        source_document_reference="licensed://citic/2024/000001",
        pit=_pit(
            source_record_id="citic-000001-2024",
            revision_id="revision-000001",
        ),
    )
    records = _OneShotIterable((sse, szse))
    nodes = _OneShotIterable((_node(),))
    expected = _OneShotIterable(("600000.SH", "000001.SZ"))

    result = industry_membership_at(
        records,
        nodes,
        datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
        taxonomy="CITIC",
        taxonomy_version="2024",
        level=1,
        expected_symbols=expected,
    )

    assert tuple(item.symbol for item in result) == ("000001.SZ", "600000.SH")
    assert records.iteration_count == 1
    assert nodes.iteration_count == 1
    assert expected.iteration_count == 1
