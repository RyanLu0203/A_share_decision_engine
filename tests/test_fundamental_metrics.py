from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pydantic
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.fundamental_metrics import (
    FundamentalMetricDefinition,
    FundamentalMetricDictionary,
    FundamentalMetricProfile,
    FundamentalSourceProjection,
    FundamentalSuppliedScopeCompletenessReport,
    FundamentalSuppliedScopeStatus,
    assess_fundamental_supplied_scope_completeness,
    canonical_fundamental_metric_dictionary_bytes,
    fundamental_metric_dictionary_at,
    fundamental_statement_at_profile,
    validate_fundamental_metric_dictionary_set,
    validate_fundamental_revision_completeness,
)
from ashare_decision_engine.data.fundamentals import (
    FUNDAMENTAL_FACT_EVIDENCE_KIND,
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    FundamentalStatementIdentity,
    FundamentalUnit,
    PeriodBasis,
    PublicationTimeBasis,
    RevisionStatus,
    StatementType,
)
from ashare_decision_engine.data.normalizers.common import schema_fingerprint
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_PROFILE = "core_income.v1"
_SOURCE_SCHEMA_VERSION = "tushare.income.v1"
_SOURCE_COLUMNS = (
    "ann_date",
    "basic_eps",
    "comp_type",
    "end_date",
    "net_profit",
    "revenue",
    "ts_code",
)


def _identity(
    *,
    symbol: str = "600000.SH",
    filing_type: FilingType = FilingType.FY,
    consolidation_scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED,
    period_start: date = date(2023, 1, 1),
    period_end: date = date(2023, 12, 31),
) -> FundamentalStatementIdentity:
    return FundamentalStatementIdentity(
        symbol=symbol,
        statement_type=StatementType.INCOME_STATEMENT,
        consolidation_scope=consolidation_scope,
        filing_type=filing_type,
        period_basis=PeriodBasis.YEAR_TO_DATE,
        period_start=period_start,
        period_end=period_end,
    )


def _projection(
    *,
    fingerprint: str | None = None,
    metric_fields: tuple[str, ...] = ("basic_eps", "net_profit", "revenue"),
    source_columns: tuple[str, ...] = _SOURCE_COLUMNS,
) -> FundamentalSourceProjection:
    return FundamentalSourceProjection(
        statement_type=StatementType.INCOME_STATEMENT,
        comp_type="1",
        source_endpoint="income",
        source_schema_version=_SOURCE_SCHEMA_VERSION,
        source_columns=source_columns,
        nullable_columns=("basic_eps",),
        metric_fields=metric_fields,
        source_schema_fingerprint=(
            schema_fingerprint(
                provider="tushare",
                dataset=DatasetName.FUNDAMENTAL_PIT,
                source_schema_version=_SOURCE_SCHEMA_VERSION,
                columns=source_columns,
            )
            if fingerprint is None
            else fingerprint
        ),
    )


def _profile(
    *,
    profile_id: str = _PROFILE,
    filing_types: tuple[FilingType, ...] = (FilingType.FY,),
) -> FundamentalMetricProfile:
    return FundamentalMetricProfile(
        profile_id=profile_id,
        comp_type="1",
        statement_types=(StatementType.INCOME_STATEMENT,),
        filing_types=filing_types,
        consolidation_scopes=(ConsolidationScope.CONSOLIDATED,),
    )


def _definition(
    metric: str,
    *,
    required: bool = True,
    source_field: str | None = None,
    unit: FundamentalUnit | None = None,
    currency: Literal["CNY"] | None = "CNY",
    period_basis: PeriodBasis = PeriodBasis.YEAR_TO_DATE,
    source_scale: Decimal = Decimal("1"),
) -> FundamentalMetricDefinition:
    actual_unit = (
        FundamentalUnit.CURRENCY_PER_SHARE
        if metric == "basic_eps"
        else FundamentalUnit.CURRENCY
        if unit is None
        else unit
    )
    return FundamentalMetricDefinition(
        statement_type=StatementType.INCOME_STATEMENT,
        comp_type="1",
        source_field=source_field or metric,
        metric=metric,
        unit=actual_unit,
        currency=currency,
        period_basis=period_basis,
        source_scale=source_scale,
        required_for_profiles=(_PROFILE,) if required else (),
    )


def _dictionary(
    *,
    version: str = "tushare.statement.2020.v1",
    effective_from: date = date(2020, 1, 1),
    effective_to: date | None = None,
    required_metrics: tuple[str, ...] = ("net_profit", "revenue"),
    profile: FundamentalMetricProfile | None = None,
    source_scale: Decimal = Decimal("1"),
) -> FundamentalMetricDictionary:
    definitions = tuple(
        sorted(
            (
                _definition("basic_eps", required="basic_eps" in required_metrics),
                _definition(
                    "net_profit",
                    required="net_profit" in required_metrics,
                    source_scale=source_scale,
                ),
                _definition("revenue", required="revenue" in required_metrics),
            ),
            key=lambda item: (
                item.statement_type.value,
                item.comp_type,
                item.source_field,
                item.metric,
            ),
        )
    )
    return FundamentalMetricDictionary.build(
        dictionary_version=version,
        provider="tushare",
        effective_from=effective_from,
        effective_to=effective_to,
        source_projections=(_projection(),),
        profiles=(profile or _profile(),),
        definitions=definitions,
    )


def _pit(
    *,
    period_end: date,
    available_at: datetime,
    revision_id: str,
    metric: str,
) -> PITMetadata:
    return PITMetadata(
        event_time=datetime.combine(period_end, time(15), tzinfo=_SHANGHAI),
        available_at=available_at,
        observed_at=available_at + timedelta(minutes=1),
        ingested_at=available_at + timedelta(minutes=2),
        provider="tushare",
        source_record_id=f"{revision_id}-{metric}",
        source_updated_at=available_at - timedelta(minutes=30),
        revision_id=revision_id,
        ingestion_run_id="run-fundamental-metrics",
    )


def _fact(
    metric: str,
    *,
    sequence: int = 0,
    identity: FundamentalStatementIdentity | None = None,
    published_at: datetime = datetime(2024, 3, 29, 7, tzinfo=UTC),
    available_at: datetime = datetime(2024, 3, 29, 8, tzinfo=UTC),
    unit: FundamentalUnit | None = None,
    currency: Literal["CNY"] | None = "CNY",
    source_company_type: str = "1",
) -> FundamentalFactRecord:
    actual_identity = identity or _identity()
    revision_id = f"revision-{sequence}"
    actual_unit = (
        FundamentalUnit.CURRENCY_PER_SHARE
        if metric == "basic_eps"
        else FundamentalUnit.CURRENCY
        if unit is None
        else unit
    )
    return FundamentalFactRecord(
        symbol=actual_identity.symbol,
        statement_type=actual_identity.statement_type,
        consolidation_scope=actual_identity.consolidation_scope,
        filing_type=actual_identity.filing_type,
        period_basis=actual_identity.period_basis,
        period_start=actual_identity.period_start,
        period_end=actual_identity.period_end,
        metric=metric,
        value=Decimal("100") + Decimal(sequence),
        unit=actual_unit,
        currency=currency,
        source_company_type=source_company_type,
        revision_id=revision_id,
        revision_sequence=sequence,
        revision_status=(RevisionStatus.ORIGINAL if sequence == 0 else RevisionStatus.RESTATED),
        published_at=published_at,
        publication_time_basis=PublicationTimeBasis.SOURCE_TIMESTAMP,
        source_document_reference=f"tushare://income/2023/revision-{sequence}",
        evidence_kind=FUNDAMENTAL_FACT_EVIDENCE_KIND,
        pit=_pit(
            period_end=actual_identity.period_end,
            available_at=available_at,
            revision_id=revision_id,
            metric=metric,
        ),
    )


def _revision(
    sequence: int,
    *,
    metrics: tuple[str, ...] = ("net_profit", "revenue"),
    identity: FundamentalStatementIdentity | None = None,
    published_at: datetime | None = None,
    available_at: datetime | None = None,
    source_company_type: str = "1",
) -> tuple[FundamentalFactRecord, ...]:
    published = published_at or datetime(2024, 3, 29 + sequence, 7, tzinfo=UTC)
    available = available_at or datetime(2024, 3, 29 + sequence, 8, tzinfo=UTC)
    return tuple(
        _fact(
            metric,
            sequence=sequence,
            identity=identity,
            published_at=published,
            available_at=available,
            source_company_type=source_company_type,
        )
        for metric in metrics
    )


def _issue_codes(report: Any) -> set[str]:
    return {item.code for item in report.issues}


def test_dictionary_builds_stable_fingerprint_and_strict_json_round_trip() -> None:
    dictionary = _dictionary()

    payload = canonical_fundamental_metric_dictionary_bytes(dictionary)
    replayed = FundamentalMetricDictionary.model_validate_json(payload, strict=True)

    assert replayed == dictionary
    assert replayed.fingerprint == replayed.dictionary_fingerprint
    assert len(replayed.fingerprint) == 64
    assert payload == canonical_fundamental_metric_dictionary_bytes(replayed)
    assert replayed.source_fields_for(StatementType.INCOME_STATEMENT, "1") == (
        "basic_eps",
        "net_profit",
        "revenue",
    )
    assert replayed.profile_for(_PROFILE) == _profile()
    assert tuple(
        definition.metric
        for definition in replayed.definitions_for_statement(
            StatementType.INCOME_STATEMENT,
            "1",
        )
    ) == ("basic_eps", "net_profit", "revenue")


def test_dictionary_fingerprint_changes_with_semantic_body() -> None:
    baseline = _dictionary()
    changed_version = _dictionary(version="tushare.statement.2020.v2")
    changed_scale = _dictionary(source_scale=Decimal("1000"))

    assert len({baseline.fingerprint, changed_version.fingerprint, changed_scale.fingerprint}) == 3


def test_source_scale_uses_fixed_point_canonical_json_for_exponent_input() -> None:
    exponent_form = _dictionary(source_scale=Decimal("1E+3"))
    fixed_form = _dictionary(source_scale=Decimal("1000"))

    payload = canonical_fundamental_metric_dictionary_bytes(exponent_form)

    assert b'"source_scale":"1000"' in payload
    assert exponent_form.fingerprint == fixed_form.fingerprint
    assert FundamentalMetricDictionary.model_validate_json(payload, strict=True) == exponent_form


def test_dictionary_rejects_forged_or_stale_fingerprint() -> None:
    dictionary = _dictionary()
    with pytest.raises(pydantic.ValidationError, match="dictionary_fingerprint"):
        FundamentalMetricDictionary.model_validate(
            dictionary.model_dump(mode="python") | {"dictionary_fingerprint": "0" * 64}
        )

    bypassed = dictionary.model_copy(update={"dictionary_version": "forged.v1"})
    with pytest.raises(ValueError, match="dictionary_fingerprint"):
        canonical_fundamental_metric_dictionary_bytes(bypassed)


@pytest.mark.parametrize(
    ("field", "value", "match"),
    (
        (
            "source_columns",
            tuple(reversed(_SOURCE_COLUMNS)),
            "sorted and unique",
        ),
        ("nullable_columns", ("unknown",), "subset"),
        ("metric_fields", ("net_profit", "unknown"), "subset"),
    ),
)
def test_projection_rejects_noncanonical_or_unbound_field_sets(
    field: str,
    value: tuple[str, ...],
    match: str,
) -> None:
    values = _projection().model_dump(mode="python") | {field: value}
    with pytest.raises(pydantic.ValidationError, match=match):
        FundamentalSourceProjection.model_validate(values)


def test_dictionary_rejects_source_schema_fingerprint_drift() -> None:
    projection = _projection(fingerprint="0" * 64)
    with pytest.raises(pydantic.ValidationError, match="source_schema_fingerprint"):
        FundamentalMetricDictionary.build(
            dictionary_version="bad-schema.v1",
            provider="tushare",
            effective_from=date(2020, 1, 1),
            effective_to=None,
            source_projections=(projection,),
            profiles=(_profile(),),
            definitions=tuple(
                sorted(
                    (
                        _definition("basic_eps", required=False),
                        _definition("net_profit"),
                        _definition("revenue"),
                    ),
                    key=lambda item: item.source_field,
                )
            ),
        )


def test_dictionary_requires_exact_projection_mapping_and_bijection() -> None:
    baseline = _dictionary()
    missing = baseline.definitions[:-1]
    with pytest.raises(pydantic.ValidationError, match="exactly equal"):
        FundamentalMetricDictionary.build(
            dictionary_version="missing-map.v1",
            provider="tushare",
            effective_from=date(2020, 1, 1),
            effective_to=None,
            source_projections=baseline.source_projections,
            profiles=baseline.profiles,
            definitions=missing,
        )

    duplicate_metric = _definition(
        "revenue",
        source_field="basic_eps",
        unit=FundamentalUnit.CURRENCY,
    )
    definitions = tuple(
        sorted(
            (duplicate_metric, _definition("net_profit"), _definition("revenue")),
            key=lambda item: item.source_field,
        )
    )
    with pytest.raises(pydantic.ValidationError, match="canonical metric maps more than once"):
        FundamentalMetricDictionary.build(
            dictionary_version="duplicate-map.v1",
            provider="tushare",
            effective_from=date(2020, 1, 1),
            effective_to=None,
            source_projections=baseline.source_projections,
            profiles=baseline.profiles,
            definitions=definitions,
        )


@pytest.mark.parametrize(
    "values",
    (
        {"source_scale": 1},
        {"source_scale": Decimal("NaN")},
        {"source_scale": Decimal("0")},
        {"period_basis": PeriodBasis.INSTANT},
        {"unit": FundamentalUnit.SHARES, "currency": "CNY"},
    ),
)
def test_definition_rejects_implicit_scale_and_invalid_semantics(
    values: dict[str, Any],
) -> None:
    baseline = _definition("revenue").model_dump(mode="python")
    with pytest.raises(pydantic.ValidationError):
        FundamentalMetricDefinition.model_validate(baseline | values)


def test_profile_references_and_required_sets_are_strict() -> None:
    baseline = _dictionary()
    unknown = baseline.definitions[0].model_copy(update={"required_for_profiles": ("unknown.v1",)})
    definitions = (unknown, *baseline.definitions[1:])
    with pytest.raises(pydantic.ValidationError, match="unknown profile"):
        FundamentalMetricDictionary.build(
            dictionary_version="unknown-profile.v1",
            provider="tushare",
            effective_from=date(2020, 1, 1),
            effective_to=None,
            source_projections=baseline.source_projections,
            profiles=baseline.profiles,
            definitions=definitions,
        )

    with pytest.raises(pydantic.ValidationError, match="requires at least one metric"):
        _dictionary(required_metrics=())


def test_required_metrics_rejects_nonapplicable_or_unknown_profile() -> None:
    dictionary = _dictionary()
    assert dictionary.required_metrics(
        _PROFILE,
        _identity(),
        source_company_type="1",
    ) == (
        "net_profit",
        "revenue",
    )

    with pytest.raises(ValueError, match="PROFILE_NOT_APPLICABLE"):
        dictionary.required_metrics(
            _PROFILE,
            _identity(
                filing_type=FilingType.Q3,
                period_end=date(2023, 9, 30),
            ),
            source_company_type="1",
        )
    with pytest.raises(ValueError, match="UNKNOWN_METRIC_PROFILE"):
        dictionary.required_metrics(
            "unknown.v1",
            _identity(),
            source_company_type="1",
        )


def test_dictionary_epoch_selection_is_half_open_and_rejects_gap_or_overlap() -> None:
    first = _dictionary(
        version="epoch.one.v1",
        effective_to=date(2024, 4, 1),
    )
    second = _dictionary(
        version="epoch.two.v1",
        effective_from=date(2024, 4, 1),
    )
    assert (
        fundamental_metric_dictionary_at(
            (first, second),
            provider="tushare",
            source_publication_date=date(2024, 3, 31),
        )
        == first
    )
    assert (
        fundamental_metric_dictionary_at(
            (first, second),
            provider="tushare",
            source_publication_date=date(2024, 4, 1),
        )
        == second
    )

    gap_second = _dictionary(
        version="epoch.gap.v1",
        effective_from=date(2024, 4, 2),
    )
    with pytest.raises(ValueError, match="no unique metric dictionary"):
        fundamental_metric_dictionary_at(
            (first, gap_second),
            provider="tushare",
            source_publication_date=date(2024, 4, 1),
        )

    overlapping = _dictionary(
        version="epoch.overlap.v1",
        effective_from=date(2024, 3, 31),
    )
    with pytest.raises(ValueError, match="overlap"):
        validate_fundamental_metric_dictionary_set((first, overlapping))


def test_dictionary_set_rejects_semantics_profile_or_requirement_drift() -> None:
    first = _dictionary(
        version="epoch.one.v1",
        effective_to=date(2024, 4, 1),
    )
    changed_requirements = _dictionary(
        version="epoch.requirements.v1",
        effective_from=date(2024, 4, 1),
        required_metrics=("revenue",),
    )
    with pytest.raises(ValueError, match="required metric set drifts"):
        validate_fundamental_metric_dictionary_set((first, changed_requirements))

    changed_profile = _dictionary(
        version="epoch.profile.v1",
        effective_from=date(2024, 4, 1),
        profile=_profile(
            filing_types=(FilingType.FY, FilingType.Q3),
        ),
    )
    with pytest.raises(ValueError, match="profile applicability drifts"):
        validate_fundamental_metric_dictionary_set((first, changed_profile))

    changed_definition = _dictionary(
        version="epoch.semantic.v1",
        effective_from=date(2024, 4, 1),
    )
    changed_values = changed_definition.model_dump(mode="python")
    changed_values["definitions"] = tuple(
        definition.model_copy(update={"unit": FundamentalUnit.SHARES, "currency": None})
        if definition.metric == "revenue"
        else definition
        for definition in changed_definition.definitions
    )
    changed_values["dictionary_fingerprint"] = "0" * 64
    semantically_changed = FundamentalMetricDictionary.build(
        dictionary_version="epoch.semantic.v1",
        provider="tushare",
        effective_from=date(2024, 4, 1),
        effective_to=None,
        source_projections=changed_definition.source_projections,
        profiles=changed_definition.profiles,
        definitions=changed_values["definitions"],
    )
    with pytest.raises(ValueError, match="semantics drift"):
        validate_fundamental_metric_dictionary_set((first, semantically_changed))


def test_revision_completeness_checks_every_revision_not_only_latest() -> None:
    records = (
        *_revision(0, metrics=("revenue",)),
        *_revision(1),
    )
    report = validate_fundamental_revision_completeness(
        records,
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )

    assert report.status is QualityStatus.RED
    assert _issue_codes(report) == {"PROFILE_REQUIRED_METRIC_MISSING"}
    assert any("revision-0" in issue.record_key for issue in report.issues)


def test_revision_completeness_allows_mapped_optional_metric() -> None:
    records = _revision(0, metrics=("basic_eps", "net_profit", "revenue"))
    report = validate_fundamental_revision_completeness(
        records,
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )
    assert report.status is QualityStatus.GREEN


def test_revision_completeness_rejects_unknown_metric_and_semantics_mismatch() -> None:
    unknown = _revision(0, metrics=("net_profit", "revenue", "unknown_metric"))
    unknown_report = validate_fundamental_revision_completeness(
        unknown,
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )
    assert "METRIC_NOT_IN_DICTIONARY" in _issue_codes(unknown_report)

    mismatched = (
        _fact(
            "net_profit",
            unit=FundamentalUnit.SHARES,
            currency=None,
        ),
        _fact("revenue"),
    )
    mismatch_report = validate_fundamental_revision_completeness(
        mismatched,
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )
    assert _issue_codes(mismatch_report) == {"METRIC_DICTIONARY_SEMANTICS_MISMATCH"}


def test_profile_apis_reject_fact_source_company_type_mismatch() -> None:
    records = _revision(0, source_company_type="2")
    completeness = validate_fundamental_revision_completeness(
        records,
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )

    assert completeness.status is QualityStatus.RED
    assert "PROFILE_COMP_TYPE_MISMATCH" in _issue_codes(completeness)

    with pytest.raises(DataQualityError, match="PROFILE_COMP_TYPE_MISMATCH"):
        fundamental_statement_at_profile(
            records,
            datetime(2024, 3, 29, 8, tzinfo=UTC),
            identity=_identity(),
            dictionaries=(_dictionary(),),
            profile_id=_PROFILE,
        )

    supplied_scope = assess_fundamental_supplied_scope_completeness(
        records,
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        expected_identities=(_identity(),),
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )
    assert supplied_scope.status is FundamentalSuppliedScopeStatus.INCOMPLETE_SUPPLIED_SCOPE
    assert supplied_scope.incomplete_identities == (_identity(),)
    assert "PROFILE_COMP_TYPE_MISMATCH" in supplied_scope.issue_codes


def test_profile_resolver_never_stitches_an_incomplete_restatement() -> None:
    records = (
        *_revision(0),
        *_revision(1, metrics=("revenue",)),
    )
    with pytest.raises(DataQualityError, match="PROFILE_REQUIRED_METRIC_MISSING"):
        fundamental_statement_at_profile(
            records,
            datetime(2024, 4, 1, tzinfo=UTC),
            identity=_identity(),
            dictionaries=(_dictionary(),),
            profile_id=_PROFILE,
        )


def test_profile_resolver_preserves_atomic_availability_switch() -> None:
    restated_available = datetime(2024, 4, 5, 8, tzinfo=UTC)
    records = (
        *_revision(0),
        *_revision(
            1,
            published_at=datetime(2024, 4, 5, 7, tzinfo=UTC),
            available_at=restated_available,
        ),
    )

    before = fundamental_statement_at_profile(
        records,
        restated_available - timedelta(microseconds=1),
        identity=_identity(),
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )
    at_boundary = fundamental_statement_at_profile(
        records,
        restated_available,
        identity=_identity(),
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )

    assert {item.revision_sequence for item in before} == {0}
    assert {item.revision_sequence for item in at_boundary} == {1}
    assert tuple(item.metric for item in at_boundary) == ("net_profit", "revenue")


def test_profile_resolver_scopes_company_type_check_to_requested_identity() -> None:
    target = _identity(symbol="600000.SH")
    unrelated = _identity(symbol="600001.SH")
    records = (
        *_revision(0, identity=target),
        *_revision(0, identity=unrelated, source_company_type="2"),
    )

    selected = fundamental_statement_at_profile(
        records,
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        identity=target,
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )

    assert {record.statement_identity for record in selected} == {target}
    assert {record.source_company_type for record in selected} == {"1"}


def test_supplied_scope_completeness_never_claims_history_coverage() -> None:
    report = assess_fundamental_supplied_scope_completeness(
        _revision(0),
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        expected_identities=(_identity(),),
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )

    assert report.status is FundamentalSuppliedScopeStatus.COMPLETE_SUPPLIED_SCOPE
    assert report.denominator_kind == "caller_supplied_identities"
    assert report.history_coverage_claim is False
    assert report.source_horizon_verified is False
    assert report.fact_artifact_attested is False
    assert report.profile_company_type == "1"
    assert len(report.records_fingerprint) == 64
    assert len(report.expected_scope_fingerprint) == 64
    assert report.complete_identity_count == report.expected_identity_count == 1
    assert not report.issue_codes

    values = report.model_dump(mode="python") | {"history_coverage_claim": True}
    with pytest.raises(pydantic.ValidationError):
        FundamentalSuppliedScopeCompletenessReport.model_validate(values)


def test_coverage_classifies_missing_unavailable_and_incomplete_identities() -> None:
    complete_identity = _identity(symbol="600000.SH")
    unavailable_identity = _identity(symbol="600001.SH")
    incomplete_identity = _identity(symbol="600002.SH")
    missing_identity = _identity(symbol="600003.SH")
    records = (
        *_revision(0, identity=complete_identity),
        *_revision(
            0,
            identity=unavailable_identity,
            published_at=datetime(2024, 3, 29, 7, tzinfo=UTC),
            available_at=datetime(2024, 3, 30, 8, tzinfo=UTC),
        ),
        *_revision(0, metrics=("revenue",), identity=incomplete_identity),
    )
    expected = tuple(
        sorted(
            (
                complete_identity,
                unavailable_identity,
                incomplete_identity,
                missing_identity,
            ),
            key=lambda item: item.key,
        )
    )

    report = assess_fundamental_supplied_scope_completeness(
        records,
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        expected_identities=expected,
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )

    assert report.status is FundamentalSuppliedScopeStatus.INCOMPLETE_SUPPLIED_SCOPE
    assert report.complete_identities == (complete_identity,)
    assert report.missing_identities == (missing_identity,)
    assert report.unavailable_identities == (unavailable_identity,)
    assert report.incomplete_identities == (incomplete_identity,)
    assert {
        "EXPECTED_STATEMENT_IDENTITY_MISSING",
        "NO_AVAILABLE_STATEMENT_REVISION",
        "PROFILE_REQUIRED_METRIC_MISSING",
    } <= set(report.issue_codes)


def test_coverage_rejects_empty_data_and_cannot_shrink_or_reorder_denominator() -> None:
    first = _identity(symbol="600000.SH")
    second = _identity(symbol="600001.SH")
    empty = assess_fundamental_supplied_scope_completeness(
        (),
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        expected_identities=(first, second),
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )
    assert empty.status is FundamentalSuppliedScopeStatus.INCOMPLETE_SUPPLIED_SCOPE
    assert empty.missing_identities == (first, second)
    assert "EMPTY_DATASET" in empty.issue_codes

    with pytest.raises(ValueError, match="key-sorted and unique"):
        assess_fundamental_supplied_scope_completeness(
            _revision(0),
            datetime(2024, 3, 29, 8, tzinfo=UTC),
            expected_identities=(second, first),
            dictionaries=(_dictionary(),),
            profile_id=_PROFILE,
        )
    with pytest.raises(ValueError, match="key-sorted and unique"):
        assess_fundamental_supplied_scope_completeness(
            _revision(0),
            datetime(2024, 3, 29, 8, tzinfo=UTC),
            expected_identities=(first, first),
            dictionaries=(_dictionary(),),
            profile_id=_PROFILE,
        )


def test_coverage_report_rejects_forged_counts_status_or_classification() -> None:
    report = assess_fundamental_supplied_scope_completeness(
        _revision(0),
        datetime(2024, 3, 29, 8, tzinfo=UTC),
        expected_identities=(_identity(),),
        dictionaries=(_dictionary(),),
        profile_id=_PROFILE,
    )
    attacks = (
        {"expected_identity_count": 2},
        {"complete_identity_count": 0},
        {"expected_scope_fingerprint": "0" * 64},
        {"status": FundamentalSuppliedScopeStatus.INCOMPLETE_SUPPLIED_SCOPE},
        {"complete_identities": (), "missing_identities": ()},
    )
    for attack in attacks:
        with pytest.raises(pydantic.ValidationError):
            FundamentalSuppliedScopeCompletenessReport.model_validate(
                report.model_dump(mode="python") | attack
            )


def test_public_functions_defensively_revalidate_model_copy_bypasses() -> None:
    dictionary = _dictionary()
    forged = dictionary.model_copy(update={"effective_to": date(2019, 1, 1)})
    with pytest.raises(pydantic.ValidationError, match="effective_to"):
        validate_fundamental_metric_dictionary_set((forged,))

    identity = _identity()
    forged_identity = identity.model_copy(update={"filing_type": "fy"})
    with pytest.raises((pydantic.ValidationError, ValueError)):
        dictionary.required_metrics(
            _PROFILE,
            forged_identity,
            source_company_type="1",
        )
