"""Fail-closed Tushare statement normalization for original filing snapshots.

This module intentionally accepts only Tushare ``report_type`` 1/6 rows whose
``update_flag`` is 0.  Tushare's binary update flag cannot prove an ordered
multi-revision chain, so revised/latest rows are never assigned a fabricated
revision sequence.  A wider or revised-source contract requires a new,
evidence-backed normalizer version.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    Context,
    Decimal,
    DecimalException,
    Inexact,
    InvalidOperation,
    Rounded,
)
from math import isfinite
from typing import TYPE_CHECKING, Final
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata, ProviderResult
from ashare_decision_engine.data.fundamentals import (
    FUNDAMENTAL_FACT_EVIDENCE_KIND,
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    FundamentalStatementIdentity,
    PeriodBasis,
    PublicationTimeBasis,
    RevisionStatus,
    StatementType,
    validate_fundamental_fact_history,
)
from ashare_decision_engine.data.normalizers.common import (
    NormalizationError,
    NormalizedBatch,
    ProviderSchemaError,
    parse_compact_date,
    require_aware_utc,
    validate_source_batch,
)

if TYPE_CHECKING:
    from ashare_decision_engine.data.fundamental_metrics import (
        FundamentalMetricDefinition,
        FundamentalMetricDictionary,
    )

TUSHARE_FUNDAMENTAL_ORIGINAL_ONLY_V1: Final[str] = (
    "tushare.financial-statements.original-only-wide-to-long.v1"
)
TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS: Final[tuple[str, ...]] = (
    "ts_code",
    "ann_date",
    "f_ann_date",
    "end_date",
    "report_type",
    "comp_type",
    "end_type",
    "update_flag",
)

_REQUEST_OPTION_KEYS = frozenset(
    {
        "statement_type",
        "report_type",
        "comp_type",
        "metric_dictionary_version",
        "metric_dictionary_fingerprint",
    }
)
_ENDPOINT_BY_STATEMENT = {
    StatementType.BALANCE_SHEET: "balancesheet",
    StatementType.INCOME_STATEMENT: "income",
    StatementType.CASH_FLOW_STATEMENT: "cashflow",
}
_SOURCE_SCHEMA_BY_STATEMENT = {
    StatementType.BALANCE_SHEET: "tushare.balancesheet.source.v1",
    StatementType.INCOME_STATEMENT: "tushare.income.source.v1",
    StatementType.CASH_FLOW_STATEMENT: "tushare.cashflow.source.v1",
}
_SCOPE_BY_REPORT_TYPE = {
    "1": ConsolidationScope.CONSOLIDATED,
    "6": ConsolidationScope.PARENT_COMPANY,
}
_FILING_BY_PERIOD_BOUNDARY = {
    (3, 31): FilingType.Q1,
    (6, 30): FilingType.H1,
    (9, 30): FilingType.Q3,
    (12, 31): FilingType.FY,
}
_CANONICAL_SYMBOL = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def normalize_tushare_fundamentals(
    result: ProviderResult,
    *,
    metric_dictionary: FundamentalMetricDictionary,
    ingested_at: datetime | None = None,
) -> NormalizedBatch[FundamentalFactRecord]:
    """Convert one exact wide Tushare statement projection into PIT facts.

    Nullable metric values are omitted rather than filled.  This function does
    not claim that an omitted metric is complete; callers must invoke
    :func:`require_fundamental_profile_completeness` for an explicit dictionary
    profile before promotion.
    """

    statement_type, report_type, comp_type = _validated_request_binding(
        result,
        metric_dictionary=metric_dictionary,
    )
    try:
        projection = metric_dictionary.projection_for(statement_type, comp_type)
    except ValueError as error:
        raise ProviderSchemaError(
            "metric dictionary has no exact statement/company-type projection"
        ) from error
    expected_endpoint = _ENDPOINT_BY_STATEMENT[statement_type]
    expected_source_schema = _SOURCE_SCHEMA_BY_STATEMENT[statement_type]
    if projection.source_endpoint != expected_endpoint:
        raise ProviderSchemaError(
            "metric dictionary projection endpoint does not match statement_type"
        )
    if projection.source_schema_version != expected_source_schema:
        raise ProviderSchemaError(
            "metric dictionary projection source_schema_version is not accepted"
        )
    expected_projection_columns = frozenset(TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS).union(
        projection.metric_fields
    )
    if frozenset(projection.source_columns) != expected_projection_columns:
        raise ProviderSchemaError(
            "metric dictionary projection does not exactly cover identity and metric fields"
        )
    expected_adapter_header = (
        *TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS,
        *tuple(sorted(projection.metric_fields)),
    )
    if result.source_columns != expected_adapter_header:
        raise ProviderSchemaError(
            "source columns differ from the exact adapter projection order"
        )

    fingerprint = validate_source_batch(
        result,
        provider="tushare",
        dataset=DatasetName.FUNDAMENTAL_PIT,
        source_schema_version=projection.source_schema_version,
        columns=frozenset(projection.source_columns),
        nullable_columns=frozenset(projection.nullable_columns),
    )
    if fingerprint != projection.source_schema_fingerprint:
        raise ProviderSchemaError(
            "source schema fingerprint differs from the metric dictionary projection"
        )

    definitions = tuple(
        metric_dictionary.definitions_for_statement(statement_type, comp_type)
    )
    _validate_definition_projection(definitions, metric_fields=projection.metric_fields)
    observed_at = require_aware_utc(result.observed_at, field_name="observed_at")
    resolved_ingested_at = require_aware_utc(
        observed_at if ingested_at is None else ingested_at,
        field_name="ingested_at",
    )
    if resolved_ingested_at < observed_at:
        raise NormalizationError("ingested_at cannot precede observed_at")

    statement_keys: set[tuple[object, ...]] = set()
    source_identities: set[str] = set()
    records: list[FundamentalFactRecord] = []
    for index, row in enumerate(result.rows):
        parsed = _parse_statement_row(
            row,
            row_index=index,
            result=result,
            statement_type=statement_type,
            report_type=report_type,
            comp_type=comp_type,
            observed_at=observed_at,
        )
        if parsed.source_identity in source_identities:
            raise NormalizationError(
                "duplicate provider-native statement identity in one source batch"
            )
        source_identities.add(parsed.source_identity)
        if parsed.identity.key in statement_keys:
            raise NormalizationError(
                "multiple source rows map to one canonical original statement identity"
            )
        statement_keys.add(parsed.identity.key)
        source_publication_date = parsed.published_at.astimezone(_SHANGHAI).date()
        if not metric_dictionary.is_effective_on(source_publication_date):
            raise NormalizationError(
                "metric dictionary is not effective on the source publication date"
            )

        for definition in definitions:
            raw_value = row[definition.source_field]
            if raw_value is None:
                continue
            source_value = _parse_provider_decimal(
                raw_value,
                field_name=f"rows[{index}].{definition.source_field}",
            )
            value = _multiply_provider_value_exact(
                source_value,
                definition.source_scale,
                field_name=f"rows[{index}].{definition.source_field}",
            )
            records.append(
                FundamentalFactRecord(
                    symbol=parsed.identity.symbol,
                    statement_type=parsed.identity.statement_type,
                    consolidation_scope=parsed.identity.consolidation_scope,
                    filing_type=parsed.identity.filing_type,
                    period_basis=parsed.identity.period_basis,
                    period_start=parsed.identity.period_start,
                    period_end=parsed.identity.period_end,
                    metric=definition.metric,
                    value=value,
                    unit=definition.unit,
                    currency=definition.currency,
                    source_company_type=comp_type,
                    revision_id=parsed.source_identity,
                    revision_sequence=0,
                    revision_status=RevisionStatus.ORIGINAL,
                    published_at=parsed.published_at,
                    publication_time_basis=(
                        PublicationTimeBasis.SOURCE_DATE_END_OF_DAY
                    ),
                    source_document_reference=(
                        f"tushare://{expected_endpoint}?{parsed.source_identity}"
                    ),
                    evidence_kind=FUNDAMENTAL_FACT_EVIDENCE_KIND,
                    pit=PITMetadata(
                        event_time=datetime.combine(
                            parsed.identity.period_end,
                            time(15),
                            tzinfo=_SHANGHAI,
                        ).astimezone(UTC),
                        available_at=parsed.available_at,
                        observed_at=observed_at,
                        ingested_at=resolved_ingested_at,
                        provider="tushare",
                        source_record_id=parsed.source_identity,
                        source_updated_at=None,
                        revision_id=parsed.source_identity,
                        ingestion_run_id=result.request_id,
                    ),
                )
            )

    canonical = tuple(sorted(records, key=_fact_sort_key))
    validate_fundamental_fact_history(canonical).raise_for_errors()
    return NormalizedBatch.from_provider_result(
        result,
        schema_fingerprint=fingerprint,
        records=canonical,
    )


def require_fundamental_profile_completeness(
    records: Iterable[FundamentalFactRecord],
    *,
    metric_dictionary: FundamentalMetricDictionary,
    profile_id: str,
    source_comp_type: str,
) -> tuple[FundamentalFactRecord, ...]:
    """Require every normalized statement to satisfy one explicit profile.

    The returned tuple is the canonical record order.  No zero/null fill,
    cross-statement substitution, or cross-revision stitching is permitted.
    """

    from ashare_decision_engine.data.fundamental_metrics import (
        FundamentalMetricDictionary,
        validate_fundamental_revision_completeness,
    )

    if not isinstance(metric_dictionary, FundamentalMetricDictionary):
        raise TypeError("metric_dictionary must be a FundamentalMetricDictionary")
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise TypeError("profile_id must be a nonblank string")
    if not isinstance(source_comp_type, str) or source_comp_type not in {
        "1",
        "2",
        "3",
        "4",
    }:
        raise TypeError("source_comp_type must be exactly '1', '2', '3', or '4'")
    try:
        profile = metric_dictionary.profile_for(profile_id)
    except ValueError as error:
        raise NormalizationError("metric profile is unavailable") from error
    if profile.comp_type != source_comp_type:
        raise NormalizationError(
            "metric profile comp_type differs from the exact Bronze request comp_type"
        )
    canonical = tuple(sorted(records, key=_fact_sort_key))
    if canonical and {
        record.source_company_type for record in canonical
    } != {source_comp_type}:
        raise NormalizationError(
            "normalized source_company_type differs from the exact Bronze request comp_type"
        )
    validate_fundamental_revision_completeness(
        canonical,
        dictionaries=(metric_dictionary,),
        profile_id=profile_id,
    ).raise_for_errors()
    return canonical


class _ParsedStatementRow:
    __slots__ = ("available_at", "identity", "published_at", "source_identity")

    def __init__(
        self,
        *,
        identity: FundamentalStatementIdentity,
        published_at: datetime,
        available_at: datetime,
        source_identity: str,
    ) -> None:
        self.identity = identity
        self.published_at = published_at
        self.available_at = available_at
        self.source_identity = source_identity


def _validated_request_binding(
    result: ProviderResult,
    *,
    metric_dictionary: FundamentalMetricDictionary,
) -> tuple[StatementType, str, str]:
    from ashare_decision_engine.data.fundamental_metrics import (
        FundamentalMetricDictionary,
    )

    if not isinstance(metric_dictionary, FundamentalMetricDictionary):
        raise TypeError("metric_dictionary must be a FundamentalMetricDictionary")
    if metric_dictionary.provider != "tushare":
        raise ProviderSchemaError("fundamental metric dictionary provider must be tushare")
    request = result.request
    if request.dataset is not DatasetName.FUNDAMENTAL_PIT:
        raise ProviderSchemaError("fundamental normalizer requires a fundamental_pit request")
    if request.as_of is not None:
        raise ProviderSchemaError("Tushare statement request must not contain as_of")
    if request.start_date is None or request.end_date is None:
        raise ProviderSchemaError("Tushare statement request must have bounded dates")
    if len(request.symbols) != 1 or _CANONICAL_SYMBOL.fullmatch(request.symbols[0]) is None:
        raise ProviderSchemaError("Tushare statement request requires one canonical symbol")
    if set(request.options) != set(_REQUEST_OPTION_KEYS):
        raise ProviderSchemaError("Tushare statement request options are not exact")

    raw_statement_type = request.options["statement_type"]
    raw_report_type = request.options["report_type"]
    raw_comp_type = request.options["comp_type"]
    if not isinstance(raw_statement_type, str):
        raise ProviderSchemaError("statement_type must be an exact string")
    try:
        statement_type = StatementType(raw_statement_type)
    except ValueError as error:
        raise ProviderSchemaError("statement_type is unsupported") from error
    if not isinstance(raw_report_type, str) or raw_report_type not in _SCOPE_BY_REPORT_TYPE:
        raise ProviderSchemaError("report_type must be exactly '1' or '6'")
    if not isinstance(raw_comp_type, str) or raw_comp_type not in {"1", "2", "3", "4"}:
        raise ProviderSchemaError("comp_type must be exactly '1', '2', '3', or '4'")
    if request.options["metric_dictionary_version"] != metric_dictionary.dictionary_version:
        raise ProviderSchemaError(
            "request metric_dictionary_version differs from the injected dictionary"
        )
    if request.options["metric_dictionary_fingerprint"] != metric_dictionary.fingerprint:
        raise ProviderSchemaError(
            "request metric_dictionary_fingerprint differs from the injected dictionary"
        )
    return statement_type, raw_report_type, raw_comp_type


def _validate_definition_projection(
    definitions: tuple[FundamentalMetricDefinition, ...],
    *,
    metric_fields: tuple[str, ...],
) -> None:
    if not definitions:
        raise ProviderSchemaError("metric dictionary projection has no definitions")
    source_fields = tuple(definition.source_field for definition in definitions)
    metrics = tuple(definition.metric for definition in definitions)
    if Counter(source_fields) != Counter(metric_fields):
        raise ProviderSchemaError(
            "metric dictionary definitions do not exactly cover projection metric_fields"
        )
    if len(source_fields) != len(set(source_fields)) or len(metrics) != len(set(metrics)):
        raise ProviderSchemaError("metric dictionary definitions are ambiguous")


def _parse_statement_row(
    row: Mapping[str, object],
    *,
    row_index: int,
    result: ProviderResult,
    statement_type: StatementType,
    report_type: str,
    comp_type: str,
    observed_at: datetime,
) -> _ParsedStatementRow:
    symbol = row["ts_code"]
    if symbol != result.request.symbols[0] or not isinstance(symbol, str):
        raise NormalizationError(f"rows[{row_index}].ts_code escaped request scope")
    if row["report_type"] != report_type or row["report_type"] not in _SCOPE_BY_REPORT_TYPE:
        raise NormalizationError(f"rows[{row_index}].report_type is not the requested 1/6")
    if row["comp_type"] != comp_type:
        raise NormalizationError(f"rows[{row_index}].comp_type escaped request scope")
    if row["update_flag"] != "0":
        raise NormalizationError(
            f"rows[{row_index}].update_flag is not original-only '0' evidence"
        )
    end_type = row["end_type"]
    if not isinstance(end_type, str) or not end_type:
        raise NormalizationError(f"rows[{row_index}].end_type must be a nonblank string")

    announcement_date = parse_compact_date(
        row["ann_date"], field_name=f"rows[{row_index}].ann_date"
    )
    actual_announcement_date = parse_compact_date(
        row["f_ann_date"], field_name=f"rows[{row_index}].f_ann_date"
    )
    request_start = result.request.start_date
    request_end = result.request.end_date
    assert request_start is not None
    assert request_end is not None
    if not request_start <= announcement_date <= request_end:
        raise NormalizationError(f"rows[{row_index}].ann_date escaped request scope")
    period_end = parse_compact_date(
        row["end_date"], field_name=f"rows[{row_index}].end_date"
    )
    try:
        filing_type = _FILING_BY_PERIOD_BOUNDARY[(period_end.month, period_end.day)]
    except KeyError as error:
        raise NormalizationError(
            f"rows[{row_index}].end_date is not a canonical filing boundary"
        ) from error
    period_basis = (
        PeriodBasis.INSTANT
        if statement_type is StatementType.BALANCE_SHEET
        else PeriodBasis.YEAR_TO_DATE
    )
    period_start = (
        period_end
        if period_basis is PeriodBasis.INSTANT
        else date(period_end.year, 1, 1)
    )
    identity = FundamentalStatementIdentity(
        symbol=symbol,
        statement_type=statement_type,
        consolidation_scope=_SCOPE_BY_REPORT_TYPE[report_type],
        filing_type=filing_type,
        period_basis=period_basis,
        period_start=period_start,
        period_end=period_end,
    )

    publication_date = max(announcement_date, actual_announcement_date)
    published_at = datetime.combine(
        publication_date,
        time.max,
        tzinfo=_SHANGHAI,
    ).astimezone(UTC)
    available_at = datetime.combine(
        publication_date + timedelta(days=1),
        time.min,
        tzinfo=_SHANGHAI,
    ).astimezone(UTC)
    if available_at > observed_at:
        raise NormalizationError(
            f"rows[{row_index}] conservative availability is later than observed_at"
        )

    native_identity = {
        field: row[field] for field in TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS
    }
    source_identity = json.dumps(
        native_identity,
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return _ParsedStatementRow(
        identity=identity,
        published_at=published_at,
        available_at=available_at,
        source_identity=source_identity,
    )


def _parse_provider_decimal(value: object, *, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise NormalizationError(f"{field_name} must be a numeric provider scalar")
    if type(value) is int:
        parsed = Decimal(value)
    elif type(value) is float:
        if not isfinite(value):
            raise NormalizationError(f"{field_name} must be finite")
        parsed = Decimal(str(value))
    elif isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, str):
        if not value or not value.isascii() or value != value.strip():
            raise NormalizationError(f"{field_name} must be an exact numeric provider scalar")
        try:
            parsed = Decimal(value)
        except InvalidOperation as error:
            raise NormalizationError(
                f"{field_name} must be an exact numeric provider scalar"
            ) from error
    else:
        raise NormalizationError(f"{field_name} must be a numeric provider scalar")
    if not parsed.is_finite():
        raise NormalizationError(f"{field_name} must be finite")
    return parsed


def _multiply_provider_value_exact(
    source_value: Decimal,
    source_scale: Decimal,
    *,
    field_name: str,
) -> Decimal:
    """Multiply two finite Decimals exactly without ambient-context rounding."""

    precision = max(
        1,
        len(source_value.as_tuple().digits) + len(source_scale.as_tuple().digits),
    )
    try:
        context = Context(
            prec=precision,
            Emin=MIN_EMIN,
            Emax=MAX_EMAX,
        )
        context.clear_traps()
        for signal in (InvalidOperation, Inexact, Rounded):
            context.traps[signal] = True
        return context.multiply(source_value, source_scale)
    except (DecimalException, ValueError) as error:
        raise NormalizationError(
            f"{field_name} cannot be scaled exactly by the metric dictionary"
        ) from error


def _fact_sort_key(record: FundamentalFactRecord) -> tuple[object, ...]:
    identity = record.statement_identity
    return (
        identity.symbol,
        identity.statement_type.value,
        identity.consolidation_scope.value,
        identity.period_end,
        record.metric,
        record.revision_id,
    )


__all__ = [
    "TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS",
    "TUSHARE_FUNDAMENTAL_ORIGINAL_ONLY_V1",
    "normalize_tushare_fundamentals",
    "require_fundamental_profile_completeness",
]
