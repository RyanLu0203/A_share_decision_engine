from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pydantic
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.fundamentals import (
    FUNDAMENTAL_FACT_EVIDENCE_KIND,
    FUNDAMENTAL_FACT_SCHEMA_VERSION,
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    FundamentalStatementIdentity,
    FundamentalUnit,
    PeriodBasis,
    PublicationTimeBasis,
    RevisionStatus,
    StatementType,
    fundamental_statement_at,
    validate_fundamental_fact_history,
)
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus

_SHANGHAI = ZoneInfo("Asia/Shanghai")


class _OneShotIterable[T]:
    def __init__(self, values: Iterable[T]) -> None:
        self._values = tuple(values)
        self.iteration_count = 0

    def __iter__(self) -> Iterator[T]:
        self.iteration_count += 1
        if self.iteration_count > 1:
            raise AssertionError("one-shot iterable was consumed more than once")
        yield from self._values


def _identity(
    *,
    symbol: str = "600000.SH",
    statement_type: StatementType = StatementType.INCOME_STATEMENT,
    consolidation_scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED,
    filing_type: FilingType = FilingType.FY,
    period_basis: PeriodBasis = PeriodBasis.YEAR_TO_DATE,
    period_start: date = date(2023, 1, 1),
    period_end: date = date(2023, 12, 31),
) -> FundamentalStatementIdentity:
    return FundamentalStatementIdentity(
        symbol=symbol,
        statement_type=statement_type,
        consolidation_scope=consolidation_scope,
        filing_type=filing_type,
        period_basis=period_basis,
        period_start=period_start,
        period_end=period_end,
    )


def _pit(
    *,
    period_end: date = date(2023, 12, 31),
    available_at: datetime | None = datetime(2024, 3, 29, 8, tzinfo=UTC),
    observed_at: datetime | None = None,
    ingested_at: datetime | None = None,
    provider: str = "licensed_fundamentals",
    source_record_id: str | None = "filing-2023-revenue-r0",
    source_updated_at: datetime | None = datetime(2024, 3, 29, 7, tzinfo=UTC),
    revision_id: str | None = "revision-0",
) -> PITMetadata:
    event_time = datetime.combine(period_end, time(15), tzinfo=_SHANGHAI)
    observed = observed_at or available_at or datetime(2024, 3, 29, 8, tzinfo=UTC)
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
        ingestion_run_id="run-fundamentals",
    )


def _fact_values(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "statement_type": StatementType.INCOME_STATEMENT,
        "consolidation_scope": ConsolidationScope.CONSOLIDATED,
        "filing_type": FilingType.FY,
        "period_basis": PeriodBasis.YEAR_TO_DATE,
        "period_start": date(2023, 1, 1),
        "period_end": date(2023, 12, 31),
        "metric": "revenue",
        "value": Decimal("1000000000.25"),
        "unit": FundamentalUnit.CURRENCY,
        "currency": "CNY",
        "source_company_type": "1",
        "revision_id": "revision-0",
        "revision_sequence": 0,
        "revision_status": RevisionStatus.ORIGINAL,
        "published_at": datetime(2024, 3, 29, 7, tzinfo=UTC),
        "publication_time_basis": PublicationTimeBasis.SOURCE_TIMESTAMP,
        "source_document_reference": "licensed://filing/600000/2023/fy/r0",
        "evidence_kind": FUNDAMENTAL_FACT_EVIDENCE_KIND,
        "pit": _pit(),
    }
    values.update(overrides)
    return values


def _fact(**overrides: Any) -> FundamentalFactRecord:
    return FundamentalFactRecord(**_fact_values(**overrides))


def _revision(
    sequence: int,
    *,
    published_at: datetime,
    available_at: datetime,
    metrics: tuple[str, ...] = ("net_profit", "revenue"),
    provider: str = "licensed_fundamentals",
    source_document_reference: str | None = None,
) -> tuple[FundamentalFactRecord, ...]:
    revision_id = f"revision-{sequence}"
    status = RevisionStatus.ORIGINAL if sequence == 0 else RevisionStatus.RESTATED
    document = source_document_reference or (
        f"licensed://filing/600000/2023/fy/r{sequence}"
    )
    return tuple(
        _fact(
            metric=metric,
            value=Decimal("100") + Decimal(sequence),
            revision_id=revision_id,
            revision_sequence=sequence,
            revision_status=status,
            published_at=published_at,
            source_document_reference=document,
            pit=_pit(
                available_at=available_at,
                observed_at=available_at + timedelta(minutes=1),
                ingested_at=available_at + timedelta(minutes=2),
                provider=provider,
                source_record_id=f"filing-r{sequence}-{metric}",
                source_updated_at=published_at,
                revision_id=revision_id,
            ),
        )
        for metric in metrics
    )


def _issue_codes(error: DataQualityError) -> set[str]:
    return {issue.code for issue in error.report.issues}


def _record_with_future_source_update() -> FundamentalFactRecord:
    record = _fact()
    return record.model_copy(
        update={
            "pit": record.pit.model_copy(
                update={
                    "source_updated_at": datetime(2024, 3, 29, 9, tzinfo=UTC)
                }
            )
        }
    )


def test_contract_is_strict_frozen_versioned_and_uses_exact_identity_key() -> None:
    record = _fact()

    assert FUNDAMENTAL_FACT_SCHEMA_VERSION == "fundamental_fact_pit.v1"
    assert FUNDAMENTAL_FACT_EVIDENCE_KIND == "full_statement_snapshot"
    assert record.statement_identity == _identity()
    assert record.primary_key == (*_identity().key, "revenue", "revision-0")
    assert record.source_company_type == "1"

    with pytest.raises(pydantic.ValidationError):
        record.value = Decimal("2")
    with pytest.raises(pydantic.ValidationError):
        _fact(unexpected=True)
    with pytest.raises(pydantic.ValidationError):
        _fact(revision_sequence="0")
    with pytest.raises(pydantic.ValidationError):
        _fact(statement_type="income_statement")


@pytest.mark.parametrize(
    "source_company_type",
    ["", " 1", "1 ", "-1", "type/company", "a" * 65, 1],
)
def test_source_company_type_is_required_strict_and_canonical(
    source_company_type: object,
) -> None:
    with pytest.raises(pydantic.ValidationError):
        _fact(source_company_type=source_company_type)

    missing = _fact_values()
    missing.pop("source_company_type")
    with pytest.raises(pydantic.ValidationError):
        FundamentalFactRecord(**missing)


@pytest.mark.parametrize(
    "value",
    ["1", 1, 1.0, True, Decimal("NaN"), Decimal("Infinity")],
)
def test_value_requires_an_explicit_finite_decimal(value: object) -> None:
    with pytest.raises(pydantic.ValidationError):
        _fact(value=value)


def test_share_values_are_integral_and_revision_sequence_is_int32() -> None:
    assert _fact(
        value=Decimal("100.0"),
        unit=FundamentalUnit.SHARES,
        currency=None,
    ).value == Decimal("100.0")

    with pytest.raises(pydantic.ValidationError):
        _fact(
            value=Decimal("100.5"),
            unit=FundamentalUnit.SHARES,
            currency=None,
        )
    with pytest.raises(pydantic.ValidationError):
        _fact(revision_sequence=2_147_483_648, revision_status=RevisionStatus.RESTATED)


@pytest.mark.parametrize(
    ("overrides", "valid"),
    [
        ({"unit": FundamentalUnit.CURRENCY, "currency": "CNY"}, True),
        ({"unit": FundamentalUnit.CURRENCY_PER_SHARE, "currency": "CNY"}, True),
        (
            {
                "unit": FundamentalUnit.SHARES,
                "currency": None,
                "value": Decimal("100"),
            },
            True,
        ),
        ({"unit": FundamentalUnit.DECIMAL_FRACTION, "currency": None}, True),
        ({"unit": FundamentalUnit.MULTIPLE, "currency": None}, True),
        ({"unit": FundamentalUnit.CURRENCY, "currency": None}, False),
        ({"unit": FundamentalUnit.SHARES, "currency": "CNY"}, False),
    ],
)
def test_unit_currency_pairs_are_closed_and_unambiguous(
    overrides: dict[str, Any],
    valid: bool,
) -> None:
    if valid:
        assert _fact(**overrides).currency == overrides["currency"]
    else:
        with pytest.raises(pydantic.ValidationError):
            _fact(**overrides)


def test_metric_symbol_evidence_and_revision_link_are_canonical_and_required() -> None:
    for metric in ("Revenue", "revenue_", " revenue", "revenue__total"):
        with pytest.raises(pydantic.ValidationError):
            _fact(metric=metric)
    with pytest.raises(pydantic.ValidationError):
        _fact(symbol="600000.sh")

    missing_evidence = _fact_values()
    missing_evidence.pop("evidence_kind")
    with pytest.raises(pydantic.ValidationError):
        FundamentalFactRecord(**missing_evidence)
    with pytest.raises(pydantic.ValidationError):
        _fact(evidence_kind="single_metric_observation")
    with pytest.raises(pydantic.ValidationError):
        _fact(pit=_pit(revision_id="other-revision"))
    with pytest.raises(pydantic.ValidationError):
        _fact(revision_sequence=1, revision_status=RevisionStatus.ORIGINAL)
    with pytest.raises(pydantic.ValidationError):
        _fact(
            pit=_pit(source_updated_at=datetime(2024, 3, 29, 9, tzinfo=UTC))
        )


@pytest.mark.parametrize(
    "identity",
    [
        lambda: _identity(
            statement_type=StatementType.BALANCE_SHEET,
            period_basis=PeriodBasis.INSTANT,
            period_start=date(2023, 12, 31),
        ),
        lambda: _identity(),
        lambda: _identity(
            statement_type=StatementType.CASH_FLOW_STATEMENT,
        ),
        lambda: _identity(
            filing_type=FilingType.Q1,
            period_start=date(2023, 1, 1),
            period_end=date(2023, 3, 31),
        ),
    ],
)
def test_supported_statement_identity_period_shapes(identity: Any) -> None:
    assert isinstance(identity(), FundamentalStatementIdentity)


@pytest.mark.parametrize(
    "overrides",
    [
        {"statement_type": "financial_indicator"},
        {"period_end": date(2023, 12, 30)},
        {
            "statement_type": StatementType.BALANCE_SHEET,
            "period_basis": PeriodBasis.YEAR_TO_DATE,
        },
        {
            "statement_type": StatementType.BALANCE_SHEET,
            "period_basis": PeriodBasis.INSTANT,
            "period_start": date(2023, 1, 1),
        },
        {"period_basis": PeriodBasis.INSTANT},
        {"period_start": date(2023, 1, 2)},
    ],
)
def test_unsupported_or_ambiguous_statement_identity_is_rejected(
    overrides: dict[str, Any],
) -> None:
    values = _identity().model_dump(mode="python")
    values.update(overrides)
    with pytest.raises(pydantic.ValidationError):
        FundamentalStatementIdentity(**values)


def test_publication_time_rules_are_timezone_aware_and_conservative() -> None:
    with pytest.raises(pydantic.ValidationError):
        _fact(published_at=datetime(2024, 3, 29, 7))
    with pytest.raises(pydantic.ValidationError):
        _fact(
            pit=_pit(
                available_at=datetime(2024, 3, 29, 6, tzinfo=UTC),
                observed_at=datetime(2024, 3, 29, 8, tzinfo=UTC),
            )
        )
    with pytest.raises(pydantic.ValidationError):
        _fact(
            pit=_pit(
                period_end=date(2023, 12, 30),
            )
        )

    local_end_of_day = datetime.combine(
        date(2024, 3, 29),
        time.max,
        tzinfo=_SHANGHAI,
    )
    next_midnight = datetime(2024, 3, 30, tzinfo=_SHANGHAI)
    record = _fact(
        published_at=local_end_of_day,
        publication_time_basis=PublicationTimeBasis.SOURCE_DATE_END_OF_DAY,
        pit=_pit(
            available_at=next_midnight,
            observed_at=next_midnight,
            ingested_at=next_midnight + timedelta(minutes=1),
            source_updated_at=local_end_of_day,
        ),
    )
    assert record.published_at == local_end_of_day.astimezone(UTC)

    with pytest.raises(pydantic.ValidationError):
        _fact(
            published_at=datetime(2024, 3, 29, 23, 59, 59, tzinfo=_SHANGHAI),
            publication_time_basis=PublicationTimeBasis.SOURCE_DATE_END_OF_DAY,
        )
    with pytest.raises(pydantic.ValidationError):
        _fact(
            published_at=local_end_of_day,
            publication_time_basis=PublicationTimeBasis.SOURCE_DATE_END_OF_DAY,
            pit=_pit(
                available_at=local_end_of_day,
                observed_at=next_midnight,
                ingested_at=next_midnight + timedelta(minutes=1),
                source_updated_at=local_end_of_day,
            ),
        )


def test_valid_revision_chain_is_green_and_issue_order_is_input_independent() -> None:
    original = _revision(
        0,
        published_at=datetime(2024, 3, 29, 7, tzinfo=UTC),
        available_at=datetime(2024, 3, 29, 8, tzinfo=UTC),
    )
    restated = _revision(
        1,
        published_at=datetime(2024, 5, 1, 7, tzinfo=UTC),
        available_at=datetime(2024, 5, 1, 8, tzinfo=UTC),
    )

    forward = validate_fundamental_fact_history((*original, *restated))
    reverse = validate_fundamental_fact_history(tuple(reversed((*original, *restated))))

    assert forward.status is QualityStatus.GREEN
    assert forward.row_count == 4
    assert forward == reverse


@pytest.mark.parametrize(
    ("records", "expected_code"),
    [
        (lambda: (), "EMPTY_DATASET"),
        (lambda: (_fact(), _fact()), "DUPLICATE_PRIMARY_KEY"),
        (
            lambda: (
                _fact(),
                _fact(value=Decimal("2")),
            ),
            "DUPLICATE_METRIC_IN_REVISION",
        ),
        (
            lambda: (
                _fact(pit=_pit(available_at=None, source_updated_at=None)),
            ),
            "MISSING_AVAILABLE_AT",
        ),
        (
            lambda: (_fact(pit=_pit(source_record_id=None)),),
            "MISSING_SOURCE_RECORD_ID",
        ),
        (
            lambda: (_record_with_future_source_update(),),
            "SOURCE_UPDATED_AFTER_AVAILABILITY",
        ),
    ],
)
def test_base_history_failures_are_red_with_machine_codes(
    records: Any,
    expected_code: str,
) -> None:
    report = validate_fundamental_fact_history(records())

    assert report.status is QualityStatus.RED
    assert expected_code in {issue.code for issue in report.issues}


def test_revision_sequence_status_and_bundle_failures_are_explicit() -> None:
    gap = _revision(
        2,
        published_at=datetime(2024, 5, 1, 7, tzinfo=UTC),
        available_at=datetime(2024, 5, 1, 8, tzinfo=UTC),
    )
    wrong_status = _fact().model_copy(
        update={"revision_status": RevisionStatus.RESTATED}
    )
    duplicate_sequence = _fact(
        metric="net_profit",
        revision_id="other-revision",
        pit=_pit(
            source_record_id="other-net-profit",
            revision_id="other-revision",
        ),
    )
    inconsistent_bundle = _fact(
        metric="net_profit",
        source_document_reference="licensed://different-document",
        pit=_pit(source_record_id="filing-net-profit-r0"),
    )

    gap_report = validate_fundamental_fact_history(gap)
    status_report = validate_fundamental_fact_history((wrong_status,))
    duplicate_report = validate_fundamental_fact_history(
        (_fact(), duplicate_sequence)
    )
    bundle_report = validate_fundamental_fact_history(
        (_fact(), inconsistent_bundle)
    )

    assert "REVISION_SEQUENCE_GAP" in {issue.code for issue in gap_report.issues}
    assert "REVISION_STATUS_MISMATCH" in {
        issue.code for issue in status_report.issues
    }
    assert "DUPLICATE_REVISION_SEQUENCE" in {
        issue.code for issue in duplicate_report.issues
    }
    assert "INCONSISTENT_REVISION_BUNDLE" in {
        issue.code for issue in bundle_report.issues
    }


def test_maximum_int32_revision_sequence_reports_one_bounded_gap() -> None:
    maximum_sequence = _fact(
        revision_sequence=2_147_483_647,
        revision_status=RevisionStatus.RESTATED,
    )

    report = validate_fundamental_fact_history((maximum_sequence,))
    gap = next(
        issue for issue in report.issues if issue.code == "REVISION_SEQUENCE_GAP"
    )

    assert report.status is QualityStatus.RED
    assert gap.record_key[-1] == "0..2147483646"


def test_revision_bundle_published_and_available_metadata_must_match() -> None:
    first = _fact()
    different_published = _fact(
        metric="net_profit",
        published_at=datetime(2024, 3, 29, 7, 30, tzinfo=UTC),
        pit=_pit(
            available_at=datetime(2024, 3, 29, 8, 30, tzinfo=UTC),
            observed_at=datetime(2024, 3, 29, 8, 30, tzinfo=UTC),
            ingested_at=datetime(2024, 3, 29, 8, 31, tzinfo=UTC),
            source_record_id="filing-net-profit-r0",
            source_updated_at=datetime(2024, 3, 29, 7, 30, tzinfo=UTC),
        ),
    )

    report = validate_fundamental_fact_history((first, different_published))

    assert "INCONSISTENT_REVISION_BUNDLE" in {
        issue.code for issue in report.issues
    }


def test_revision_bundle_source_company_type_must_match() -> None:
    report = validate_fundamental_fact_history(
        (
            _fact(),
            _fact(
                metric="net_profit",
                source_company_type="2",
                pit=_pit(source_record_id="filing-net-profit-r0"),
            ),
        )
    )

    assert "INCONSISTENT_REVISION_BUNDLE" in {
        issue.code for issue in report.issues
    }


def test_revision_time_must_not_regress() -> None:
    original = _revision(
        0,
        published_at=datetime(2024, 5, 1, 7, tzinfo=UTC),
        available_at=datetime(2024, 5, 1, 8, tzinfo=UTC),
    )
    restated = _revision(
        1,
        published_at=datetime(2024, 4, 1, 7, tzinfo=UTC),
        available_at=datetime(2024, 4, 1, 8, tzinfo=UTC),
    )

    report = validate_fundamental_fact_history((*original, *restated))

    assert "REVISION_TIME_REGRESSION" in {issue.code for issue in report.issues}


def test_provider_mix_and_metric_semantics_drift_fail_closed() -> None:
    other_provider = _fact(
        symbol="000001.SZ",
        pit=_pit(
            provider="other_fundamentals",
            source_record_id="other-revenue",
        ),
    )
    drift = _fact(
        symbol="000001.SZ",
        value=Decimal("100"),
        unit=FundamentalUnit.SHARES,
        currency=None,
        pit=_pit(source_record_id="same-provider-drift"),
    )

    provider_report = validate_fundamental_fact_history((_fact(), other_provider))
    semantics_report = validate_fundamental_fact_history((_fact(), drift))

    assert "MULTIPLE_PRIMARY_PROVIDERS" in {
        issue.code for issue in provider_report.issues
    }
    assert "METRIC_SEMANTICS_DRIFT" in {
        issue.code for issue in semantics_report.issues
    }


def test_resolver_uses_inclusive_cutoff_and_later_revision_never_leaks_backward() -> None:
    original = _revision(
        0,
        published_at=datetime(2024, 3, 29, 7, tzinfo=UTC),
        available_at=datetime(2024, 3, 29, 8, tzinfo=UTC),
    )
    restated = _revision(
        1,
        published_at=datetime(2024, 5, 1, 7, tzinfo=UTC),
        available_at=datetime(2024, 5, 1, 8, tzinfo=UTC),
    )

    before = fundamental_statement_at(
        original,
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        identity=_identity(),
    )
    before_with_future_history = fundamental_statement_at(
        (*restated, *original),
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        identity=_identity(),
    )
    at_restatement = fundamental_statement_at(
        (*original, *restated),
        datetime(2024, 5, 1, 8, tzinfo=UTC),
        identity=_identity(),
    )

    assert before == before_with_future_history
    assert {record.revision_sequence for record in before} == {0}
    assert {record.revision_sequence for record in at_restatement} == {1}


def test_published_but_unavailable_restatement_keeps_old_atomic_revision() -> None:
    original = _revision(
        0,
        published_at=datetime(2024, 3, 29, 7, tzinfo=UTC),
        available_at=datetime(2024, 3, 29, 8, tzinfo=UTC),
    )
    restated = _revision(
        1,
        published_at=datetime(2024, 5, 1, 7, tzinfo=UTC),
        available_at=datetime(2024, 5, 2, 8, tzinfo=UTC),
    )

    selected = fundamental_statement_at(
        (*original, *restated),
        datetime(2024, 5, 1, 12, tzinfo=UTC),
        identity=_identity(),
    )

    assert {record.revision_sequence for record in selected} == {0}


def test_equal_revision_times_select_highest_sequence_and_expected_subset_allows_extras() -> None:
    shared_published = datetime(2024, 5, 1, 7, tzinfo=UTC)
    shared_available = datetime(2024, 5, 1, 8, tzinfo=UTC)
    original = _revision(
        0,
        published_at=shared_published,
        available_at=shared_available,
    )
    restated = _revision(
        1,
        published_at=shared_published,
        available_at=shared_available,
    )

    selected = fundamental_statement_at(
        (*original, *restated),
        shared_available,
        identity=_identity(),
        expected_metrics=("revenue",),
    )

    assert {record.revision_sequence for record in selected} == {1}
    assert tuple(record.metric for record in selected) == ("net_profit", "revenue")


def test_expected_metrics_fail_on_selected_bundle_without_cross_revision_stitching() -> None:
    original = _revision(
        0,
        published_at=datetime(2024, 3, 29, 7, tzinfo=UTC),
        available_at=datetime(2024, 3, 29, 8, tzinfo=UTC),
        metrics=("net_profit", "revenue"),
    )
    restated = _revision(
        1,
        published_at=datetime(2024, 5, 1, 7, tzinfo=UTC),
        available_at=datetime(2024, 5, 1, 8, tzinfo=UTC),
        metrics=("revenue",),
    )

    with pytest.raises(DataQualityError) as error:
        fundamental_statement_at(
            (*original, *restated),
            datetime(2024, 5, 1, 8, tzinfo=UTC),
            identity=_identity(),
            expected_metrics=("net_profit", "revenue"),
        )

    assert _issue_codes(error.value) == {"EXPECTED_METRIC_MISSING"}


@pytest.mark.parametrize(
    "expected_metrics",
    ["revenue", (), ("revenue", "revenue"), ("Revenue",), (" revenue",)],
)
def test_expected_metrics_must_be_nonempty_unique_canonical_iterable(
    expected_metrics: Any,
) -> None:
    with pytest.raises(ValueError):
        fundamental_statement_at(
            (_fact(),),
            datetime(2024, 3, 29, 8, tzinfo=UTC),
            identity=_identity(),
            expected_metrics=expected_metrics,
        )


def test_scope_absence_and_no_available_revision_are_distinct_failures() -> None:
    with pytest.raises(DataQualityError) as scope_error:
        fundamental_statement_at(
            (_fact(),),
            datetime(2024, 3, 29, 8, tzinfo=UTC),
            identity=_identity(symbol="000001.SZ"),
        )
    assert _issue_codes(scope_error.value) == {"STATEMENT_SCOPE_NOT_FOUND"}

    with pytest.raises(DataQualityError) as availability_error:
        fundamental_statement_at(
            (_fact(),),
            datetime(2024, 3, 28, 8, tzinfo=UTC),
            identity=_identity(),
        )
    assert _issue_codes(availability_error.value) == {
        "NO_AVAILABLE_STATEMENT_REVISION"
    }


def test_resolver_materializes_once_returns_metric_order_and_ignores_ingestion_cutoff() -> None:
    # Retrospective PIT is based on legal availability. A later local ingestion
    # must not make a fact economically unavailable at its earlier decision time.
    revenue = _fact(
        metric="revenue",
        pit=_pit(
            observed_at=datetime(2024, 6, 1, 8, tzinfo=UTC),
            ingested_at=datetime(2024, 6, 1, 9, tzinfo=UTC),
        ),
    )
    net_profit = _fact(
        metric="net_profit",
        pit=_pit(
            observed_at=datetime(2024, 6, 1, 8, tzinfo=UTC),
            ingested_at=datetime(2024, 6, 1, 9, tzinfo=UTC),
            source_record_id="filing-2023-net-profit-r0",
        ),
    )
    records = _OneShotIterable((revenue, net_profit))
    expected = _OneShotIterable(("revenue", "net_profit"))

    selected = fundamental_statement_at(
        records,
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        identity=_identity(),
        expected_metrics=expected,
    )

    assert tuple(record.metric for record in selected) == ("net_profit", "revenue")
    assert records.iteration_count == 1
    assert expected.iteration_count == 1


def test_resolver_returns_the_canonical_rows_validated_from_model_copy_inputs() -> None:
    base = _fact()
    dict_backed_pit = base.model_copy(
        update={"pit": base.pit.model_dump(mode="python")}
    )
    padded_revision = base.model_copy(update={"revision_id": " revision-0 "})

    dict_report = validate_fundamental_fact_history((dict_backed_pit,))
    padded_report = validate_fundamental_fact_history((padded_revision,))
    selected_from_dict = fundamental_statement_at(
        (dict_backed_pit,),
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        identity=_identity(),
    )
    selected_from_padded = fundamental_statement_at(
        (padded_revision,),
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        identity=_identity(),
    )

    assert dict_report.status is QualityStatus.GREEN
    assert padded_report.status is QualityStatus.GREEN
    assert type(selected_from_dict[0].pit) is PITMetadata
    assert selected_from_padded[0].revision_id == "revision-0"
    assert (
        selected_from_padded[0].revision_id
        == selected_from_padded[0].pit.revision_id
    )


def test_defensive_revalidation_rejects_illegal_model_copy_updates() -> None:
    base = _fact()
    revision_mismatch = base.model_copy(
        update={"pit": _pit(revision_id="forged-revision")}
    )
    missing_revision = base.model_copy(
        update={"pit": base.pit.model_copy(update={"revision_id": None})}
    )
    non_decimal = base.model_copy(update={"value": "100"})
    malformed_identity = _identity().model_copy(
        update={"period_end": date(2023, 12, 30)}
    )

    mismatch_report = validate_fundamental_fact_history((revision_mismatch,))
    missing_report = validate_fundamental_fact_history((missing_revision,))
    decimal_report = validate_fundamental_fact_history((non_decimal,))

    assert mismatch_report.status is QualityStatus.RED
    assert "REVISION_ID_MISMATCH" in {
        issue.code for issue in mismatch_report.issues
    }
    assert {"MISSING_REVISION_ID", "REVISION_ID_MISMATCH"} <= {
        issue.code for issue in missing_report.issues
    }
    assert decimal_report.status is QualityStatus.RED
    assert "INVALID_FUNDAMENTAL_RECORD" in {
        issue.code for issue in decimal_report.issues
    }
    with pytest.raises(ValueError):
        fundamental_statement_at(
            (_fact(),),
            datetime(2024, 3, 29, 8, tzinfo=UTC),
            identity=malformed_identity,
        )


def test_invalid_record_issue_order_is_independent_of_input_order() -> None:
    invalid_decimal = _fact().model_copy(update={"value": "not-a-decimal"})
    invalid_revision = _fact().model_copy(
        update={"pit": _pit(revision_id="other-revision")}
    )

    forward = validate_fundamental_fact_history(
        (invalid_decimal, invalid_revision)
    )
    reverse = validate_fundamental_fact_history(
        (invalid_revision, invalid_decimal)
    )

    assert forward == reverse


def test_defensive_revalidation_rejects_same_type_records_with_missing_fields() -> None:
    malformed = FundamentalFactRecord.model_construct()

    report = validate_fundamental_fact_history((malformed,))

    assert report.status is QualityStatus.RED
    assert "INVALID_FUNDAMENTAL_RECORD" in {
        issue.code for issue in report.issues
    }
    with pytest.raises(DataQualityError):
        fundamental_statement_at(
            (malformed,),
            datetime(2024, 3, 29, 8, tzinfo=UTC),
            identity=_identity(),
        )
