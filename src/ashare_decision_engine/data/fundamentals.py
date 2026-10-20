"""Strict PIT contracts for source-asserted atomic statement revisions."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from typing import Annotated, Any, Final, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)

FUNDAMENTAL_FACT_SCHEMA_VERSION: Final[Literal["fundamental_fact_pit.v1"]] = (
    "fundamental_fact_pit.v1"
)
FUNDAMENTAL_FACT_EVIDENCE_KIND: Final[Literal["full_statement_snapshot"]] = (
    "full_statement_snapshot"
)

_CANONICAL_METRIC = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_FILING_PERIOD_END = {
    "q1": (3, 31),
    "h1": (6, 30),
    "q3": (9, 30),
    "fy": (12, 31),
}


class StatementType(StrEnum):
    """Financial statements whose line-item dictionaries are stable enough for v1."""

    BALANCE_SHEET = "balance_sheet"
    INCOME_STATEMENT = "income_statement"
    CASH_FLOW_STATEMENT = "cash_flow_statement"


class ConsolidationScope(StrEnum):
    """Entity scope stated by the filing."""

    CONSOLIDATED = "consolidated"
    PARENT_COMPANY = "parent_company"


class FilingType(StrEnum):
    """Canonical calendar-year A-share filing periods supported by v1."""

    Q1 = "q1"
    H1 = "h1"
    Q3 = "q3"
    FY = "fy"


class PeriodBasis(StrEnum):
    """Whether a statement is a point-in-time or year-to-date observation."""

    INSTANT = "instant"
    YEAR_TO_DATE = "year_to_date"


class FundamentalUnit(StrEnum):
    """Closed units for raw statement facts; ratios are not percentages."""

    CURRENCY = "currency"
    SHARES = "shares"
    CURRENCY_PER_SHARE = "currency_per_share"
    DECIMAL_FRACTION = "decimal_fraction"
    MULTIPLE = "multiple"


class RevisionStatus(StrEnum):
    """Position of a filing in its exact statement revision chain."""

    ORIGINAL = "original"
    RESTATED = "restated"


class PublicationTimeBasis(StrEnum):
    """Evidence supporting the normalized publication timestamp."""

    SOURCE_TIMESTAMP = "source_timestamp"
    SOURCE_DATE_END_OF_DAY = "source_date_end_of_day"


class FundamentalStatementIdentity(BaseModel):
    """Exact identity of one financial statement, excluding its revisions."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    statement_type: StatementType
    consolidation_scope: ConsolidationScope
    filing_type: FilingType
    period_basis: PeriodBasis
    period_start: date
    period_end: date

    @model_validator(mode="after")
    def validate_period_shape(self) -> Self:
        if self.period_start > self.period_end:
            raise ValueError("period_start cannot be later than period_end")

        expected_month, expected_day = _FILING_PERIOD_END[self.filing_type.value]
        if (self.period_end.month, self.period_end.day) != (
            expected_month,
            expected_day,
        ):
            raise ValueError(
                "period_end must match the canonical calendar-year filing boundary"
            )

        if self.statement_type is StatementType.BALANCE_SHEET:
            if self.period_basis is not PeriodBasis.INSTANT:
                raise ValueError("balance_sheet requires period_basis=instant")
            if self.period_start != self.period_end:
                raise ValueError("instant balance_sheet requires period_start=period_end")
        else:
            if self.period_basis is not PeriodBasis.YEAR_TO_DATE:
                raise ValueError(
                    "income_statement and cash_flow_statement require "
                    "period_basis=year_to_date"
                )
            if self.period_start != date(self.period_end.year, 1, 1):
                raise ValueError(
                    "year_to_date statements must start on January 1 of period_end year"
                )
        return self

    @property
    def key(self) -> tuple[
        str,
        StatementType,
        ConsolidationScope,
        FilingType,
        PeriodBasis,
        date,
        date,
    ]:
        return (
            self.symbol,
            self.statement_type,
            self.consolidation_scope,
            self.filing_type,
            self.period_basis,
            self.period_start,
            self.period_end,
        )


class FundamentalFactRecord(BaseModel):
    """One metric in a source-asserted atomic financial-statement snapshot."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    schema_version: Literal["fundamental_fact_pit.v1"] = (
        FUNDAMENTAL_FACT_SCHEMA_VERSION
    )
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    statement_type: StatementType
    consolidation_scope: ConsolidationScope
    filing_type: FilingType
    period_basis: PeriodBasis
    period_start: date
    period_end: date
    metric: Annotated[
        str,
        Field(min_length=1, pattern=r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"),
    ]
    value: Annotated[Decimal, Field(allow_inf_nan=False)]
    unit: FundamentalUnit
    currency: Literal["CNY"] | None
    source_company_type: Annotated[
        str,
        Field(
            min_length=1,
            max_length=64,
            pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$",
        ),
    ]
    revision_id: Annotated[str, Field(min_length=1)]
    revision_sequence: Annotated[StrictInt, Field(ge=0, le=2_147_483_647)]
    revision_status: RevisionStatus
    published_at: datetime
    publication_time_basis: PublicationTimeBasis
    source_document_reference: Annotated[str, Field(min_length=1)]
    evidence_kind: Literal["full_statement_snapshot"]
    pit: PITMetadata

    @field_validator("value", mode="before")
    @classmethod
    def require_explicit_finite_decimal(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> Decimal:
        if isinstance(value, bool) or not isinstance(value, Decimal):
            raise ValueError(f"{info.field_name} must be an explicit Decimal")
        if not value.is_finite():
            raise ValueError(f"{info.field_name} must be finite")
        return value

    @field_validator("revision_id", "source_document_reference", mode="before")
    @classmethod
    def strip_nonblank_text(cls, value: Any, info: ValidationInfo) -> Any:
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
    def validate_fact_shape_and_time(self) -> Self:
        # Reuse one canonical identity validator so records and resolver queries
        # cannot silently diverge on statement-period semantics.
        _ = self.statement_identity

        currency_unit = self.unit in {
            FundamentalUnit.CURRENCY,
            FundamentalUnit.CURRENCY_PER_SHARE,
        }
        if currency_unit and self.currency != "CNY":
            raise ValueError("currency and currency_per_share facts require currency=CNY")
        if not currency_unit and self.currency is not None:
            raise ValueError("non-currency facts require currency=None")
        if (
            self.unit is FundamentalUnit.SHARES
            and self.value != self.value.to_integral_value()
        ):
            raise ValueError("shares facts require an integral Decimal value")

        if self.pit.revision_id != self.revision_id:
            raise ValueError("top-level revision_id must equal pit.revision_id")
        expected_status = (
            RevisionStatus.ORIGINAL
            if self.revision_sequence == 0
            else RevisionStatus.RESTATED
        )
        if self.revision_status is not expected_status:
            raise ValueError(
                "revision sequence 0 must be original and later sequences restated"
            )

        local_event_date = self.pit.event_time.astimezone(_SHANGHAI).date()
        if local_event_date != self.period_end:
            raise ValueError("pit.event_time Shanghai date must equal period_end")
        if self.pit.event_time > self.published_at:
            raise ValueError("pit.event_time cannot be later than published_at")
        if self.published_at > self.pit.observed_at:
            raise ValueError("published_at cannot be later than pit.observed_at")
        if (
            self.pit.available_at is not None
            and self.published_at > self.pit.available_at
        ):
            raise ValueError("published_at cannot be later than pit.available_at")
        if (
            self.pit.available_at is not None
            and self.pit.source_updated_at is not None
            and self.pit.source_updated_at > self.pit.available_at
        ):
            raise ValueError("pit.source_updated_at cannot be later than pit.available_at")

        if self.publication_time_basis is PublicationTimeBasis.SOURCE_DATE_END_OF_DAY:
            local_publication = self.published_at.astimezone(_SHANGHAI)
            if local_publication.timetz().replace(tzinfo=None) != time.max:
                raise ValueError(
                    "source_date_end_of_day requires published_at at exact "
                    "Asia/Shanghai end of day"
                )
            next_local_midnight = datetime.combine(
                local_publication.date() + timedelta(days=1),
                time.min,
                tzinfo=_SHANGHAI,
            ).astimezone(UTC)
            if (
                self.pit.available_at is not None
                and self.pit.available_at < next_local_midnight
            ):
                raise ValueError(
                    "source_date_end_of_day availability cannot precede the next "
                    "Asia/Shanghai day"
                )
        return self

    @property
    def statement_identity(self) -> FundamentalStatementIdentity:
        return FundamentalStatementIdentity(
            symbol=self.symbol,
            statement_type=self.statement_type,
            consolidation_scope=self.consolidation_scope,
            filing_type=self.filing_type,
            period_basis=self.period_basis,
            period_start=self.period_start,
            period_end=self.period_end,
        )

    @property
    def primary_key(self) -> tuple[
        str,
        StatementType,
        ConsolidationScope,
        FilingType,
        PeriodBasis,
        date,
        date,
        str,
        str,
    ]:
        return (*self.statement_identity.key, self.metric, self.revision_id)


StatementKey = tuple[
    str,
    StatementType,
    ConsolidationScope,
    FilingType,
    PeriodBasis,
    date,
    date,
]
PrimaryKey = tuple[
    str,
    StatementType,
    ConsolidationScope,
    FilingType,
    PeriodBasis,
    date,
    date,
    str,
    str,
]


def validate_fundamental_fact_history(
    records: Iterable[FundamentalFactRecord],
) -> QualityReport:
    """Validate every statement and revision before any PIT selection occurs."""

    materialized = tuple(records)
    report, _ = _validate_materialized_fundamental_fact_history(materialized)
    return report


def _validate_materialized_fundamental_fact_history(
    materialized: tuple[object, ...],
) -> tuple[QualityReport, tuple[FundamentalFactRecord, ...]]:
    """Return one report and the exact canonical rows that report assessed."""

    issues: list[QualityIssue] = []
    if not materialized:
        issues.append(_issue("EMPTY_DATASET", "fundamental fact history must not be empty"))

    canonical_records: list[FundamentalFactRecord] = []
    for candidate in materialized:
        canonical, validation_issues = _defensively_revalidate_record(candidate)
        issues.extend(validation_issues)
        if canonical is not None:
            canonical_records.append(canonical)

    by_primary_key: dict[PrimaryKey, list[FundamentalFactRecord]] = defaultdict(list)
    by_revision_metric: dict[
        tuple[StatementKey, str, str],
        list[FundamentalFactRecord],
    ] = defaultdict(list)
    by_statement: dict[StatementKey, list[FundamentalFactRecord]] = defaultdict(list)
    by_revision: dict[
        tuple[StatementKey, str],
        list[FundamentalFactRecord],
    ] = defaultdict(list)
    semantics: dict[
        tuple[StatementType, str],
        set[tuple[FundamentalUnit, Literal["CNY"] | None, PeriodBasis]],
    ] = defaultdict(set)
    providers: set[str] = set()

    for record in canonical_records:
        statement_key = record.statement_identity.key
        by_primary_key[record.primary_key].append(record)
        by_revision_metric[(statement_key, record.revision_id, record.metric)].append(
            record
        )
        by_statement[statement_key].append(record)
        by_revision[(statement_key, record.revision_id)].append(record)
        semantics[(record.statement_type, record.metric)].add(
            (record.unit, record.currency, record.period_basis)
        )
        providers.add(record.pit.provider)

        record_key = _record_key(record)
        if record.pit.available_at is None:
            issues.append(
                _issue(
                    "MISSING_AVAILABLE_AT",
                    "fundamental fact has no conservative availability timestamp",
                    *record_key,
                )
            )
        if not _is_nonblank(record.pit.source_record_id):
            issues.append(
                _issue(
                    "MISSING_SOURCE_RECORD_ID",
                    "fundamental fact requires a nonblank source_record_id",
                    *record_key,
                )
            )
        if not _is_nonblank(record.pit.revision_id):
            issues.append(
                _issue(
                    "MISSING_REVISION_ID",
                    "fundamental fact requires a nonblank PIT revision_id",
                    *record_key,
                )
            )
        if record.pit.revision_id != record.revision_id:
            issues.append(
                _issue(
                    "REVISION_ID_MISMATCH",
                    "top-level revision_id does not equal pit.revision_id",
                    *record_key,
                )
            )
        if (
            record.pit.available_at is not None
            and record.published_at > record.pit.available_at
        ):
            issues.append(
                _issue(
                    "PUBLISHED_AFTER_AVAILABILITY",
                    "published_at cannot be later than available_at",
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

    for primary_key in sorted(by_primary_key, key=_primary_key_sort_key):
        duplicates = by_primary_key[primary_key]
        if len(duplicates) > 1:
            issues.append(
                _issue(
                    "DUPLICATE_PRIMARY_KEY",
                    "duplicate fundamental fact primary key",
                    *_primary_key_record_key(primary_key),
                )
            )

    for revision_metric_key in sorted(
        by_revision_metric,
        key=_revision_metric_sort_key,
    ):
        duplicates = by_revision_metric[revision_metric_key]
        if len(duplicates) > 1:
            statement_key, revision_id, metric = revision_metric_key
            issues.append(
                _issue(
                    "DUPLICATE_METRIC_IN_REVISION",
                    "one revision snapshot contains a metric more than once",
                    *_statement_key_record_key(statement_key),
                    metric,
                    revision_id,
                )
            )

    for revision_key in sorted(by_revision, key=_revision_key_sort_key):
        revision_records = by_revision[revision_key]
        bundle_shapes = {_bundle_shape(record) for record in revision_records}
        if len(bundle_shapes) > 1:
            statement_key, revision_id = revision_key
            issues.append(
                _issue(
                    "INCONSISTENT_REVISION_BUNDLE",
                    "rows in one revision do not share exact revision metadata",
                    *_statement_key_record_key(statement_key),
                    revision_id,
                )
            )

    for statement_key in sorted(by_statement, key=_statement_key_sort_key):
        statement_records = by_statement[statement_key]
        issues.extend(_validate_revision_chain(statement_key, statement_records))

    for semantics_key in sorted(semantics, key=_semantics_key_sort_key):
        observed_semantics = semantics[semantics_key]
        if len(observed_semantics) > 1:
            statement_type, metric = semantics_key
            issues.append(
                _issue(
                    "METRIC_SEMANTICS_DRIFT",
                    "statement metric unit, currency or period basis changed",
                    statement_type.value,
                    metric,
                )
            )

    if len(providers) > 1:
        issues.append(
            _issue(
                "MULTIPLE_PRIMARY_PROVIDERS",
                "fundamental_fact_pit.v1 must use exactly one primary provider",
                *sorted(providers),
            )
        )

    report = QualityReport(
        dataset=DatasetName.FUNDAMENTAL_PIT,
        row_count=len(materialized),
        issues=tuple(sorted(issues, key=_issue_sort_key)),
    )
    return report, tuple(canonical_records)


def fundamental_statement_at(
    records: Iterable[FundamentalFactRecord],
    decision_time: datetime,
    *,
    identity: FundamentalStatementIdentity,
    expected_metrics: Iterable[str] | None = None,
) -> tuple[FundamentalFactRecord, ...]:
    """Select one source-asserted atomic revision without cross-revision stitching.

    Without ``expected_metrics``, the resolver returns exactly the facts supplied
    by that revision; v1 has no metric dictionary that can prove completeness.
    """

    normalized_decision_time = _require_aware_utc(decision_time)
    normalized_identity = _revalidate_identity(identity)
    normalized_expected_metrics = _materialize_expected_metrics(expected_metrics)
    materialized_records = tuple(records)

    quality_report, canonical_records = _validate_materialized_fundamental_fact_history(
        materialized_records
    )
    quality_report.raise_for_errors()

    scoped = tuple(
        record
        for record in canonical_records
        if record.statement_identity.key == normalized_identity.key
    )
    if not scoped:
        _raise_query_issues(
            len(materialized_records),
            (
                _issue(
                    "STATEMENT_SCOPE_NOT_FOUND",
                    "requested exact statement identity is absent",
                    *_statement_key_record_key(normalized_identity.key),
                ),
            ),
        )

    revisions: dict[int, list[FundamentalFactRecord]] = defaultdict(list)
    for record in scoped:
        if (
            record.published_at <= normalized_decision_time
            and record.pit.available_at is not None
            and record.pit.available_at <= normalized_decision_time
        ):
            revisions[record.revision_sequence].append(record)

    if not revisions:
        _raise_query_issues(
            len(materialized_records),
            (
                _issue(
                    "NO_AVAILABLE_STATEMENT_REVISION",
                    "no source-asserted statement revision bundle was available "
                    "at decision time",
                    *_statement_key_record_key(normalized_identity.key),
                ),
            ),
        )

    selected_sequence = max(revisions)
    selected = tuple(sorted(revisions[selected_sequence], key=_selected_record_sort_key))

    if normalized_expected_metrics is not None:
        selected_metrics = {record.metric for record in selected}
        missing = tuple(
            metric
            for metric in normalized_expected_metrics
            if metric not in selected_metrics
        )
        if missing:
            _raise_query_issues(
                len(materialized_records),
                tuple(
                    _issue(
                        "EXPECTED_METRIC_MISSING",
                        "selected revision does not contain an expected metric",
                        *_statement_key_record_key(normalized_identity.key),
                        str(selected_sequence),
                        metric,
                    )
                    for metric in missing
                ),
            )

    return selected


def _validate_revision_chain(
    statement_key: StatementKey,
    records: list[FundamentalFactRecord],
) -> tuple[QualityIssue, ...]:
    issues: list[QualityIssue] = []
    revision_ids_by_sequence: dict[int, set[str]] = defaultdict(set)
    sequences_by_revision_id: dict[str, set[int]] = defaultdict(set)
    records_by_sequence: dict[int, list[FundamentalFactRecord]] = defaultdict(list)

    for record in records:
        revision_ids_by_sequence[record.revision_sequence].add(record.revision_id)
        sequences_by_revision_id[record.revision_id].add(record.revision_sequence)
        records_by_sequence[record.revision_sequence].append(record)

        expected_status = (
            RevisionStatus.ORIGINAL
            if record.revision_sequence == 0
            else RevisionStatus.RESTATED
        )
        if record.revision_status is not expected_status:
            issues.append(
                _issue(
                    "REVISION_STATUS_MISMATCH",
                    "revision sequence 0 must be original and later sequences restated",
                    *_record_key(record),
                )
            )

    for sequence in sorted(revision_ids_by_sequence):
        revision_ids = revision_ids_by_sequence[sequence]
        if len(revision_ids) > 1:
            issues.append(
                _issue(
                    "DUPLICATE_REVISION_SEQUENCE",
                    "one revision sequence maps to multiple revision IDs",
                    *_statement_key_record_key(statement_key),
                    str(sequence),
                    *sorted(revision_ids),
                )
            )

    for revision_id in sorted(sequences_by_revision_id):
        sequences = sequences_by_revision_id[revision_id]
        if len(sequences) > 1:
            issues.append(
                _issue(
                    "INCONSISTENT_REVISION_BUNDLE",
                    "one revision ID maps to multiple revision sequences",
                    *_statement_key_record_key(statement_key),
                    revision_id,
                    *(str(sequence) for sequence in sorted(sequences)),
                )
            )

    observed_sequences = sorted(revision_ids_by_sequence)
    first_gap: tuple[int, int] | None = None
    if observed_sequences and observed_sequences[0] != 0:
        first_gap = (0, observed_sequences[0] - 1)
    else:
        for previous_sequence, current_sequence in pairwise(observed_sequences):
            if current_sequence != previous_sequence + 1:
                first_gap = (previous_sequence + 1, current_sequence - 1)
                break
    if first_gap is not None:
        gap_start, gap_end = first_gap
        gap_label = (
            str(gap_start)
            if gap_start == gap_end
            else f"{gap_start}..{gap_end}"
        )
        issues.append(
            _issue(
                "REVISION_SEQUENCE_GAP",
                "revision sequences must be contiguous from zero; first gap shown",
                *_statement_key_record_key(statement_key),
                gap_label,
            )
        )

    comparable: list[tuple[int, datetime, datetime]] = []
    for sequence in observed_sequences:
        sequence_records = records_by_sequence[sequence]
        revision_ids = revision_ids_by_sequence[sequence]
        shapes = {_bundle_shape(record) for record in sequence_records}
        available_values = {record.pit.available_at for record in sequence_records}
        if (
            len(revision_ids) == 1
            and len(shapes) == 1
            and len(available_values) == 1
            and None not in available_values
        ):
            first = sequence_records[0]
            available_at = first.pit.available_at
            if available_at is not None:  # narrowed for mypy and defensive clarity
                comparable.append((sequence, first.published_at, available_at))

    for previous, current in pairwise(comparable):
        if current[1] < previous[1] or current[2] < previous[2]:
            issues.append(
                _issue(
                    "REVISION_TIME_REGRESSION",
                    "published_at and available_at must not regress by revision sequence",
                    *_statement_key_record_key(statement_key),
                    str(previous[0]),
                    str(current[0]),
                )
            )

    return tuple(issues)


def _defensively_revalidate_record(
    candidate: object,
) -> tuple[FundamentalFactRecord | None, tuple[QualityIssue, ...]]:
    if type(candidate) is not FundamentalFactRecord:
        return None, (
            _issue(
                "INVALID_FUNDAMENTAL_RECORD",
                "history contains an object that is not a FundamentalFactRecord",
            ),
        )
    record_key = _defensive_record_key(candidate)
    preflight_issues: list[QualityIssue] = []
    candidate_pit = getattr(candidate, "pit", None)
    if isinstance(candidate_pit, PITMetadata) and not _is_nonblank(
        candidate_pit.revision_id
    ):
        preflight_issues.append(
            _issue(
                "MISSING_REVISION_ID",
                "fundamental fact requires a nonblank PIT revision_id",
                *record_key,
            )
        )
    try:
        canonical = FundamentalFactRecord.model_validate(
            candidate.model_dump(mode="python", warnings=False)
        )
    except (AttributeError, TypeError, ValidationError, ValueError) as error:
        code = _validation_error_code(error)
        preflight_issues.append(
            _issue(
                code,
                "fundamental record failed defensive model revalidation",
                *record_key,
            )
        )
        return None, tuple(sorted(preflight_issues, key=_issue_sort_key))
    return canonical, tuple(sorted(preflight_issues, key=_issue_sort_key))


def _validation_error_code(error: Exception) -> str:
    message = str(error)
    if "top-level revision_id must equal pit.revision_id" in message:
        return "REVISION_ID_MISMATCH"
    if "published_at cannot be later than pit.available_at" in message:
        return "PUBLISHED_AFTER_AVAILABILITY"
    if "pit.source_updated_at cannot be later than pit.available_at" in message:
        return "SOURCE_UPDATED_AFTER_AVAILABILITY"
    if "revision sequence 0 must be original" in message:
        return "REVISION_STATUS_MISMATCH"
    if "source_date_end_of_day" in message:
        return "INVALID_PUBLICATION_TIME_BASIS"
    return "INVALID_FUNDAMENTAL_RECORD"


def _bundle_shape(record: FundamentalFactRecord) -> tuple[object, ...]:
    return (
        record.source_company_type,
        record.revision_sequence,
        record.revision_status,
        record.pit.provider,
        record.published_at,
        record.publication_time_basis,
        record.pit.available_at,
        record.source_document_reference,
        record.evidence_kind,
    )


def _defensive_record_key(candidate: FundamentalFactRecord) -> tuple[str, ...]:
    candidate_symbol = getattr(candidate, "symbol", None)
    candidate_statement_type = getattr(candidate, "statement_type", None)
    candidate_metric = getattr(candidate, "metric", None)
    candidate_revision_id = getattr(candidate, "revision_id", None)
    symbol = (
        candidate_symbol
        if type(candidate_symbol) is str
        else "<invalid-symbol>"
    )
    statement_type = (
        candidate_statement_type.value
        if isinstance(candidate_statement_type, StatementType)
        else "<invalid-statement-type>"
    )
    metric = (
        candidate_metric if type(candidate_metric) is str else "<invalid-metric>"
    )
    revision_id = (
        candidate_revision_id
        if type(candidate_revision_id) is str
        else "<invalid-revision-id>"
    )
    return (symbol, statement_type, metric, revision_id)


def _revalidate_identity(
    identity: FundamentalStatementIdentity,
) -> FundamentalStatementIdentity:
    if type(identity) is not FundamentalStatementIdentity:
        raise ValueError("identity must be an explicit FundamentalStatementIdentity")
    try:
        return FundamentalStatementIdentity.model_validate(
            identity.model_dump(mode="python", warnings=False)
        )
    except (AttributeError, TypeError, ValidationError, ValueError) as error:
        raise ValueError("identity must be a valid FundamentalStatementIdentity") from error


def _materialize_expected_metrics(
    expected_metrics: Iterable[str] | None,
) -> tuple[str, ...] | None:
    if expected_metrics is None:
        return None
    if isinstance(expected_metrics, str):
        raise ValueError("expected_metrics must be an iterable of canonical metrics")
    try:
        materialized = tuple(expected_metrics)
    except TypeError as error:
        raise ValueError(
            "expected_metrics must be an iterable of canonical metrics"
        ) from error
    if not materialized:
        raise ValueError("expected_metrics must not be empty")
    if any(
        type(metric) is not str or _CANONICAL_METRIC.fullmatch(metric) is None
        for metric in materialized
    ):
        raise ValueError("expected_metrics must contain only canonical metrics")
    if len(materialized) != len(set(materialized)):
        raise ValueError("expected_metrics must contain unique metrics")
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
        dataset=DatasetName.FUNDAMENTAL_PIT,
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


def _is_nonblank(value: str | None) -> bool:
    return value is not None and bool(value.strip())


def _statement_key_sort_key(statement_key: StatementKey) -> tuple[str, ...]:
    return _statement_key_record_key(statement_key)


def _statement_key_record_key(statement_key: StatementKey) -> tuple[str, ...]:
    (
        symbol,
        statement_type,
        consolidation_scope,
        filing_type,
        period_basis,
        period_start,
        period_end,
    ) = statement_key
    return (
        symbol,
        statement_type.value,
        consolidation_scope.value,
        filing_type.value,
        period_basis.value,
        period_start.isoformat(),
        period_end.isoformat(),
    )


def _record_key(record: FundamentalFactRecord) -> tuple[str, ...]:
    return (
        *_statement_key_record_key(record.statement_identity.key),
        record.metric,
        record.revision_id,
    )


def _primary_key_sort_key(primary_key: PrimaryKey) -> tuple[str, ...]:
    return _primary_key_record_key(primary_key)


def _primary_key_record_key(primary_key: PrimaryKey) -> tuple[str, ...]:
    statement_key = primary_key[:7]
    metric = primary_key[7]
    revision_id = primary_key[8]
    return (
        *_statement_key_record_key(statement_key),
        metric,
        revision_id,
    )


def _revision_metric_sort_key(
    key: tuple[StatementKey, str, str],
) -> tuple[str, ...]:
    statement_key, revision_id, metric = key
    return (*_statement_key_record_key(statement_key), revision_id, metric)


def _revision_key_sort_key(key: tuple[StatementKey, str]) -> tuple[str, ...]:
    statement_key, revision_id = key
    return (*_statement_key_record_key(statement_key), revision_id)


def _semantics_key_sort_key(key: tuple[StatementType, str]) -> tuple[str, str]:
    statement_type, metric = key
    return (statement_type.value, metric)


def _selected_record_sort_key(record: FundamentalFactRecord) -> tuple[str, str]:
    return (record.metric, record.revision_id)


__all__ = [
    "FUNDAMENTAL_FACT_EVIDENCE_KIND",
    "FUNDAMENTAL_FACT_SCHEMA_VERSION",
    "ConsolidationScope",
    "FilingType",
    "FundamentalFactRecord",
    "FundamentalStatementIdentity",
    "FundamentalUnit",
    "PeriodBasis",
    "PublicationTimeBasis",
    "RevisionStatus",
    "StatementType",
    "fundamental_statement_at",
    "validate_fundamental_fact_history",
]
