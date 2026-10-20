from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal, Inexact, Rounded, localcontext
from zoneinfo import ZoneInfo

import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.fundamental_metrics import (
    FundamentalMetricDefinition,
    FundamentalMetricDictionary,
    FundamentalMetricProfile,
    FundamentalSourceProjection,
)
from ashare_decision_engine.data.fundamentals import (
    ConsolidationScope,
    FilingType,
    FundamentalUnit,
    PeriodBasis,
    RevisionStatus,
    StatementType,
)
from ashare_decision_engine.data.normalizers.common import (
    NormalizationError,
    ProviderSchemaError,
    schema_fingerprint,
)
from ashare_decision_engine.data.normalizers.tushare_fundamentals import (
    TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS,
    normalize_tushare_fundamentals,
    require_fundamental_profile_completeness,
)
from ashare_decision_engine.data.quality import DataQualityError

SHANGHAI = ZoneInfo("Asia/Shanghai")
PROFILE_ID = "core-income.v1"
OBSERVED_AT = datetime(2024, 3, 30, tzinfo=SHANGHAI).astimezone(UTC)
SOURCE_SCHEMA_VERSION = "tushare.income.source.v1"
METRIC_FIELDS = ("n_income", "revenue")
SOURCE_COLUMNS = (*TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS, *METRIC_FIELDS)


def metric_dictionary(
    *,
    comp_type: str = "1",
    effective_from: date = date(2000, 1, 1),
) -> FundamentalMetricDictionary:
    sorted_columns = tuple(sorted(SOURCE_COLUMNS))
    projection = FundamentalSourceProjection(
        statement_type=StatementType.INCOME_STATEMENT,
        comp_type=comp_type,
        source_endpoint="income",
        source_schema_version=SOURCE_SCHEMA_VERSION,
        source_columns=sorted_columns,
        nullable_columns=METRIC_FIELDS,
        metric_fields=METRIC_FIELDS,
        source_schema_fingerprint=schema_fingerprint(
            provider="tushare",
            dataset=DatasetName.FUNDAMENTAL_PIT,
            source_schema_version=SOURCE_SCHEMA_VERSION,
            columns=sorted_columns,
        ),
    )
    profile = FundamentalMetricProfile(
        profile_id=PROFILE_ID,
        comp_type=comp_type,
        statement_types=(StatementType.INCOME_STATEMENT,),
        filing_types=tuple(sorted(FilingType, key=lambda item: item.value)),
        consolidation_scopes=tuple(
            sorted(ConsolidationScope, key=lambda item: item.value)
        ),
    )
    definitions = (
        FundamentalMetricDefinition(
            statement_type=StatementType.INCOME_STATEMENT,
            comp_type=comp_type,
            source_field="n_income",
            metric="net_income",
            unit=FundamentalUnit.CURRENCY,
            currency="CNY",
            period_basis=PeriodBasis.YEAR_TO_DATE,
            source_scale=Decimal("1"),
        ),
        FundamentalMetricDefinition(
            statement_type=StatementType.INCOME_STATEMENT,
            comp_type=comp_type,
            source_field="revenue",
            metric="revenue",
            unit=FundamentalUnit.CURRENCY,
            currency="CNY",
            period_basis=PeriodBasis.YEAR_TO_DATE,
            source_scale=Decimal("1000"),
            required_for_profiles=(PROFILE_ID,),
        ),
    )
    return FundamentalMetricDictionary.build(
        dictionary_version="tushare-income-general.v1",
        provider="tushare",
        effective_from=effective_from,
        effective_to=None,
        source_projections=(projection,),
        profiles=(profile,),
        definitions=definitions,
    )


def cross_company_metric_dictionary() -> FundamentalMetricDictionary:
    base = metric_dictionary()
    base_projection = base.source_projections[0]
    company_two_projection = FundamentalSourceProjection(
        statement_type=base_projection.statement_type,
        comp_type="2",
        source_endpoint=base_projection.source_endpoint,
        source_schema_version=base_projection.source_schema_version,
        source_columns=base_projection.source_columns,
        nullable_columns=base_projection.nullable_columns,
        metric_fields=base_projection.metric_fields,
        source_schema_fingerprint=base_projection.source_schema_fingerprint,
    )
    company_two_definitions = tuple(
        FundamentalMetricDefinition(
            statement_type=definition.statement_type,
            comp_type="2",
            source_field=definition.source_field,
            metric=definition.metric,
            unit=definition.unit,
            currency=definition.currency,
            period_basis=definition.period_basis,
            source_scale=definition.source_scale,
            required_for_profiles=(),
        )
        for definition in base.definitions
    )
    return FundamentalMetricDictionary.build(
        dictionary_version="tushare-income-cross-company.v1",
        provider=base.provider,
        effective_from=base.effective_from,
        effective_to=base.effective_to,
        source_projections=(base_projection, company_two_projection),
        profiles=base.profiles,
        definitions=(*base.definitions, *company_two_definitions),
    )


def source_row(**updates: object) -> dict[str, object]:
    row: dict[str, object] = {
        "ts_code": "600000.SH",
        "ann_date": "20240328",
        "f_ann_date": "20240329",
        "end_date": "20231231",
        "report_type": "1",
        "comp_type": "1",
        "end_type": "4",
        "update_flag": "0",
        "n_income": None,
        "revenue": "123.45",
    }
    row.update(updates)
    return row


def provider_result(
    rows: tuple[dict[str, object], ...] | None = None,
    *,
    dictionary: FundamentalMetricDictionary | None = None,
    observed_at: datetime = OBSERVED_AT,
    report_type: str = "1",
    comp_type: str = "1",
    source_columns: tuple[str, ...] = SOURCE_COLUMNS,
) -> ProviderResult:
    resolved_dictionary = dictionary or metric_dictionary(comp_type=comp_type)
    request = DataRequest(
        dataset=DatasetName.FUNDAMENTAL_PIT,
        request_id="fundamental-run-001",
        start_date=date(2024, 1, 1),
        end_date=date(2024, 12, 31),
        symbols=("600000.SH",),
        options={
            "statement_type": StatementType.INCOME_STATEMENT.value,
            "report_type": report_type,
            "comp_type": comp_type,
            "metric_dictionary_version": resolved_dictionary.dictionary_version,
            "metric_dictionary_fingerprint": resolved_dictionary.fingerprint,
        },
    )
    actual_rows = (source_row(report_type=report_type, comp_type=comp_type),) if rows is None else rows
    return ProviderResult(
        provider="tushare",
        dataset=DatasetName.FUNDAMENTAL_PIT,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=source_columns,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=actual_rows,
        request_id="fundamental-run-001",
        source_schema_version=SOURCE_SCHEMA_VERSION,
    )


def test_original_income_row_normalizes_wide_to_long_with_conservative_pit() -> None:
    dictionary = metric_dictionary()

    batch = normalize_tushare_fundamentals(
        provider_result(dictionary=dictionary),
        metric_dictionary=dictionary,
    )

    assert len(batch.records) == 1
    fact = batch.records[0]
    assert fact.statement_type is StatementType.INCOME_STATEMENT
    assert fact.consolidation_scope is ConsolidationScope.CONSOLIDATED
    assert fact.filing_type is FilingType.FY
    assert fact.period_basis is PeriodBasis.YEAR_TO_DATE
    assert fact.period_start == date(2023, 1, 1)
    assert fact.period_end == date(2023, 12, 31)
    assert fact.metric == "revenue"
    assert fact.value == Decimal("123450.00")
    assert fact.source_company_type == "1"
    assert fact.revision_sequence == 0
    assert fact.revision_status is RevisionStatus.ORIGINAL
    assert fact.published_at == datetime.combine(
        date(2024, 3, 29), time.max, tzinfo=SHANGHAI
    ).astimezone(UTC)
    assert fact.pit.available_at == OBSERVED_AT
    assert fact.pit.observed_at == OBSERVED_AT
    assert fact.pit.ingested_at == OBSERVED_AT
    assert fact.revision_id == fact.pit.source_record_id == fact.pit.revision_id
    assert set(fact.revision_id.removeprefix("{").removesuffix("}").split(","))
    assert "revenue" not in fact.revision_id

    assert require_fundamental_profile_completeness(
        batch.records,
        metric_dictionary=dictionary,
        profile_id=PROFILE_ID,
        source_comp_type="1",
    ) == batch.records


def test_report_type_6_maps_only_to_parent_company_scope() -> None:
    dictionary = metric_dictionary()
    result = provider_result(
        rows=(source_row(report_type="6"),),
        dictionary=dictionary,
        report_type="6",
    )

    fact = normalize_tushare_fundamentals(
        result,
        metric_dictionary=dictionary,
    ).records[0]

    assert fact.consolidation_scope is ConsolidationScope.PARENT_COMPANY


@pytest.mark.parametrize(
    ("statement_type", "endpoint", "source_schema_version", "period_basis"),
    [
        (
            StatementType.BALANCE_SHEET,
            "balancesheet",
            "tushare.balancesheet.source.v1",
            PeriodBasis.INSTANT,
        ),
        (
            StatementType.CASH_FLOW_STATEMENT,
            "cashflow",
            "tushare.cashflow.source.v1",
            PeriodBasis.YEAR_TO_DATE,
        ),
    ],
)
def test_balance_sheet_and_cash_flow_use_their_exact_period_semantics(
    statement_type: StatementType,
    endpoint: str,
    source_schema_version: str,
    period_basis: PeriodBasis,
) -> None:
    metric_field = "total_assets" if period_basis is PeriodBasis.INSTANT else "n_cashflow_act"
    canonical_metric = (
        "total_assets" if period_basis is PeriodBasis.INSTANT else "operating_cash_flow"
    )
    source_columns = (*TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS, metric_field)
    projection_columns = tuple(sorted(source_columns))
    projection = FundamentalSourceProjection(
        statement_type=statement_type,
        comp_type="1",
        source_endpoint=endpoint,
        source_schema_version=source_schema_version,
        source_columns=projection_columns,
        nullable_columns=(metric_field,),
        metric_fields=(metric_field,),
        source_schema_fingerprint=schema_fingerprint(
            provider="tushare",
            dataset=DatasetName.FUNDAMENTAL_PIT,
            source_schema_version=source_schema_version,
            columns=projection_columns,
        ),
    )
    profile = FundamentalMetricProfile(
        profile_id="core-statement.v1",
        comp_type="1",
        statement_types=(statement_type,),
        filing_types=(FilingType.FY,),
        consolidation_scopes=(ConsolidationScope.CONSOLIDATED,),
    )
    definition = FundamentalMetricDefinition(
        statement_type=statement_type,
        comp_type="1",
        source_field=metric_field,
        metric=canonical_metric,
        unit=FundamentalUnit.CURRENCY,
        currency="CNY",
        period_basis=period_basis,
        source_scale=Decimal("1"),
        required_for_profiles=(profile.profile_id,),
    )
    dictionary = FundamentalMetricDictionary.build(
        dictionary_version=f"tushare-{endpoint}.v1",
        provider="tushare",
        effective_from=date(2000, 1, 1),
        effective_to=None,
        source_projections=(projection,),
        profiles=(profile,),
        definitions=(definition,),
    )
    request = DataRequest(
        dataset=DatasetName.FUNDAMENTAL_PIT,
        request_id=f"{endpoint}-run-001",
        start_date=date(2024, 1, 1),
        end_date=date(2024, 12, 31),
        symbols=("600000.SH",),
        options={
            "statement_type": statement_type.value,
            "report_type": "1",
            "comp_type": "1",
            "metric_dictionary_version": dictionary.dictionary_version,
            "metric_dictionary_fingerprint": dictionary.fingerprint,
        },
    )
    row = source_row()
    del row["n_income"]
    del row["revenue"]
    row[metric_field] = "8"
    result = ProviderResult(
        provider="tushare",
        dataset=DatasetName.FUNDAMENTAL_PIT,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=OBSERVED_AT,
        source_columns=source_columns,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=(row,),
        request_id=request.request_id,
        source_schema_version=source_schema_version,
    )

    fact = normalize_tushare_fundamentals(
        result,
        metric_dictionary=dictionary,
    ).records[0]

    assert fact.statement_type is statement_type
    assert fact.period_basis is period_basis
    assert fact.period_start == (
        fact.period_end if period_basis is PeriodBasis.INSTANT else date(2023, 1, 1)
    )
    assert fact.metric == canonical_metric


def test_source_scale_is_applied_but_null_optional_metric_is_not_filled() -> None:
    dictionary = metric_dictionary()
    result = provider_result(
        rows=(source_row(n_income=None, revenue=2),),
        dictionary=dictionary,
    )

    records = normalize_tushare_fundamentals(
        result,
        metric_dictionary=dictionary,
    ).records

    assert [(record.metric, record.value) for record in records] == [
        ("revenue", Decimal("2000"))
    ]


def test_source_scale_multiplication_ignores_low_precision_ambient_context() -> None:
    dictionary = metric_dictionary()
    result = provider_result(
        rows=(source_row(n_income=None, revenue="123.456789"),),
        dictionary=dictionary,
    )

    with localcontext() as ambient:
        ambient.prec = 2
        ambient.traps[Inexact] = True
        ambient.traps[Rounded] = True
        records = normalize_tushare_fundamentals(
            result,
            metric_dictionary=dictionary,
        ).records

    assert records[0].value == Decimal("123456.789000")


def test_revision_and_source_ids_do_not_depend_on_metric_value() -> None:
    dictionary = metric_dictionary()
    first = normalize_tushare_fundamentals(
        provider_result(rows=(source_row(revenue="1"),), dictionary=dictionary),
        metric_dictionary=dictionary,
    ).records[0]
    second = normalize_tushare_fundamentals(
        provider_result(rows=(source_row(revenue="999"),), dictionary=dictionary),
        metric_dictionary=dictionary,
    ).records[0]

    assert first.revision_id == second.revision_id
    assert first.pit.source_record_id == second.pit.source_record_id


@pytest.mark.parametrize("update_flag", ["1", 0, 1, "2"])
def test_non_original_or_non_string_update_flag_fails_closed(update_flag: object) -> None:
    dictionary = metric_dictionary()
    result = provider_result(
        rows=(source_row(update_flag=update_flag),),
        dictionary=dictionary,
    )

    with pytest.raises(NormalizationError, match="original-only"):
        normalize_tushare_fundamentals(result, metric_dictionary=dictionary)


def test_duplicate_provider_identity_and_canonical_identity_fail_closed() -> None:
    dictionary = metric_dictionary()
    duplicate = provider_result(
        rows=(source_row(), source_row()),
        dictionary=dictionary,
    )
    ambiguous = provider_result(
        rows=(source_row(), source_row(end_type="different")),
        dictionary=dictionary,
    )

    with pytest.raises(NormalizationError, match="duplicate provider-native"):
        normalize_tushare_fundamentals(duplicate, metric_dictionary=dictionary)
    with pytest.raises(NormalizationError, match="canonical original statement"):
        normalize_tushare_fundamentals(ambiguous, metric_dictionary=dictionary)


def test_observation_before_next_shanghai_midnight_fails_closed() -> None:
    dictionary = metric_dictionary()
    too_early = datetime(2024, 3, 29, 23, 59, 59, tzinfo=SHANGHAI)
    result = provider_result(dictionary=dictionary, observed_at=too_early)

    with pytest.raises(NormalizationError, match="later than observed_at"):
        normalize_tushare_fundamentals(result, metric_dictionary=dictionary)


def test_request_dictionary_and_source_header_are_exact_bindings() -> None:
    dictionary = metric_dictionary()
    other_dictionary = metric_dictionary(effective_from=date(2001, 1, 1))
    result = provider_result(dictionary=dictionary)
    reordered_header = provider_result(
        dictionary=dictionary,
        source_columns=tuple(reversed(SOURCE_COLUMNS)),
    )

    with pytest.raises(ProviderSchemaError, match="fingerprint"):
        normalize_tushare_fundamentals(
            result,
            metric_dictionary=other_dictionary,
        )
    with pytest.raises(ProviderSchemaError, match="adapter projection order"):
        normalize_tushare_fundamentals(
            reordered_header,
            metric_dictionary=dictionary,
        )


def test_dictionary_effectivity_and_profile_completeness_are_explicit_gates() -> None:
    not_effective = metric_dictionary(effective_from=date(2024, 4, 1))
    with pytest.raises(NormalizationError, match="not effective"):
        normalize_tushare_fundamentals(
            provider_result(dictionary=not_effective),
            metric_dictionary=not_effective,
        )

    dictionary = metric_dictionary()
    incomplete = normalize_tushare_fundamentals(
        provider_result(
            rows=(source_row(n_income="1", revenue=None),),
            dictionary=dictionary,
        ),
        metric_dictionary=dictionary,
    )
    with pytest.raises(DataQualityError):
        require_fundamental_profile_completeness(
            incomplete.records,
            metric_dictionary=dictionary,
            profile_id=PROFILE_ID,
            source_comp_type="1",
        )


def test_profile_company_type_must_match_exact_source_request() -> None:
    dictionary = cross_company_metric_dictionary()
    batch = normalize_tushare_fundamentals(
        provider_result(dictionary=dictionary, comp_type="2"),
        metric_dictionary=dictionary,
    )
    assert {record.source_company_type for record in batch.records} == {"2"}

    with pytest.raises(NormalizationError, match="exact Bronze request comp_type"):
        require_fundamental_profile_completeness(
            batch.records,
            metric_dictionary=dictionary,
            profile_id=PROFILE_ID,
            source_comp_type="2",
        )
